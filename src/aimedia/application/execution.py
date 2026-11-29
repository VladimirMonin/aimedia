"""Batch, explicit retry and same-execution sync over domain ports only."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from aimedia.application.inputs.prepare import ReferenceSnapshot, validate_reference_content
from aimedia.application.single_image import (
    _SAFE_CODE_RE,
    ImageAttemptFailed,
    ImageExecutionSetup,
    ImageHistoryError,
    _fail,
    _safe_error,
    _save_confirmed,
    _updated,
    finish_image_result,
    generate_image,
    safe_get,
)
from aimedia.domain.artifacts import RemoteArtifact
from aimedia.domain.errors import (
    DomainError,
    InvalidParameterValueError,
    JobError,
    JobOwnedError,
    ProviderError,
)
from aimedia.domain.inputs import InputRef, PromptSource
from aimedia.domain.job import Job, JobRelation, JobResult
from aimedia.domain.ports import (
    ArtifactStorage,
    JobRepository,
    ManagedInputStorage,
    PollingProviderGateway,
)
from aimedia.domain.refs import ProviderJobState
from aimedia.domain.requests import ImageGenerationRequest
from aimedia.domain.state import JobStatus
from aimedia.logging import EventLogger

RECOVERABLE_ERRORS = frozenset(
    {
        "JOB_TIMEOUT",
        "JOB_WAIT_INTERRUPTED",
        "IMAGE_FINALIZATION_FAILED",
        "PROVIDER_INCOMPLETE_RESULT",
        "ARTIFACT_DOWNLOAD_FAILED",
        "OUTPUT_WRITE_FAILED",
        "LOCAL_CONVERSION_FAILED",
        "ARTIFACT_INTEGRITY_FAILED",
        "PROVIDER_TIMEOUT",
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_RATE_LIMIT",
        "PROVIDER_TRANSPORT_ERROR",
    }
)


def can_sync(job: Job) -> bool:
    return job.remote_ref is not None and (
        job.status in {JobStatus.SUBMITTED, JobStatus.RUNNING}
        or (
            job.status is JobStatus.FAILED
            and job.error is not None
            and job.error.code in RECOVERABLE_ERRORS
        )
    )


@dataclass(frozen=True)
class PreparedImage:
    request: ImageGenerationRequest
    snapshots: tuple[ReferenceSnapshot, ...] = ()
    sources: tuple[PromptSource, ...] = ()


@dataclass(frozen=True)
class ImageServices:
    repository: JobRepository
    inputs: ManagedInputStorage
    artifacts: ArtifactStorage
    prepare: Callable[[ImageGenerationRequest, str | None], ImageExecutionSetup]
    sync_gateway: Callable[[Job], PollingProviderGateway]
    download: Callable[[RemoteArtifact], Awaitable[bytes]]
    claim: Callable[[int], AbstractContextManager[None]]
    # Диагностика на время команды (pass-through существующих seams); источник —
    # composition root, не неявный mutable global.
    logger: EventLogger | None = None


def create_image_job(
    prepared: PreparedImage,
    services: ImageServices,
    *,
    output_dir: Path | None = None,
    base_name: str | None = None,
    keep_original: bool = False,
    relation: JobRelation | None = None,
) -> Job:
    request = prepared.request
    return _save_confirmed(
        services.repository,
        Job(
            kind=request.kind,
            provider=request.provider,
            model=request.model,
            request=request,
            inputs=request.images,
            compiled_prompt=request.prompt,
            prompt_sources=list(prepared.sources),
            relation=relation,
            created_at=datetime.now(UTC),
            result=JobResult(
                metadata={
                    "output": {
                        "directory": str(output_dir) if output_dir else None,
                        "base_name": base_name,
                        "keep_original": keep_original,
                    }
                }
            ),
        ),
    )


async def execute_image(
    prepared: PreparedImage,
    services: ImageServices,
    *,
    created_job: Job | None = None,
    output_dir: Path | None = None,
    base_name: str | None = None,
    keep_original: bool = False,
    relation: JobRelation | None = None,
    poll_interval: float = 1.0,
    wait_timeout: float = 300.0,
) -> Job:
    job = created_job or create_image_job(
        prepared,
        services,
        output_dir=output_dir,
        base_name=base_name,
        keep_original=keep_original,
        relation=relation,
    )
    assert job.id is not None
    with services.claim(job.id):
        # Re-read after acquiring kernel ownership, before any paid work.
        if services.repository.get(job.id) != job or job.status is not JobStatus.CREATED:
            raise ImageHistoryError(job)
        # Per-job immutable child context: два параллельных batch-Job не наследуют
        # идентификатор соседа.
        logger = services.logger.child(job_id=str(job.id)) if services.logger is not None else None
        return await generate_image(
            prepared.request,
            prepared.snapshots,
            repository=services.repository,
            input_storage=services.inputs,
            artifact_storage=services.artifacts,
            prepare_provider=services.prepare,
            download=services.download,
            prompt_sources=prepared.sources,
            created_job=job,
            output_dir=output_dir,
            base_name=base_name,
            keep_original=keep_original,
            relation=relation,
            poll_interval=poll_interval,
            wait_timeout=wait_timeout,
            logger=logger,
        )


async def execute_batch(
    prepared: Sequence[PreparedImage],
    services: ImageServices,
    *,
    concurrency: int = 3,
    output_dir: Path | None = None,
    base_name: str | None = None,
    keep_original: bool = False,
    poll_interval: float = 1.0,
    wait_timeout: float = 300.0,
) -> tuple[Job, ...]:
    if isinstance(concurrency, bool) or not 1 <= concurrency <= 32:
        raise InvalidParameterValueError("Concurrency должна быть от 1 до 32")
    jobs = [
        create_image_job(
            item, services, output_dir=output_dir, base_name=base_name, keep_original=keep_original
        )
        for item in prepared
    ]
    semaphore = asyncio.Semaphore(concurrency)

    async def run(item: PreparedImage, job: Job) -> Job:
        try:
            async with semaphore:
                return await execute_image(
                    item,
                    services,
                    created_job=job,
                    output_dir=output_dir,
                    base_name=base_name,
                    keep_original=keep_original,
                    poll_interval=poll_interval,
                    wait_timeout=wait_timeout,
                )
        except asyncio.CancelledError:
            assert job.id is not None
            persisted = services.repository.get(job.id)
            if persisted and persisted.status is JobStatus.CREATED:
                _save_confirmed(
                    services.repository,
                    _updated(persisted, status=JobStatus.CANCELLED, completed_at=datetime.now(UTC)),
                )
            raise

    tasks = [asyncio.create_task(run(item, job)) for item, job in zip(prepared, jobs, strict=True)]
    try:
        return tuple(await asyncio.gather(*tasks))
    finally:
        # Unexpected infrastructure failure stops unpaid neighbors; expected Job
        # failures are returned above, so they never cancel successful neighbors.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def prepare_retry(job: Job, services: ImageServices) -> PreparedImage:
    if job.id is None:
        raise InvalidParameterValueError("Retry требует сохранённый Job")
    snapshots = []
    refs = []
    for ref in job.inputs:
        # Managed data is authoritative, never reread a deleted/replaced source.
        path = services.inputs.resolve_path(ref)
        assert ref.size_bytes is not None
        with path.open("rb") as stream:
            content = stream.read(ref.size_bytes + 1)
        validate_reference_content(ref, content)
        fresh = InputRef.model_validate({**ref.model_dump(), "managed_path": None})
        refs.append(fresh)
        snapshots.append(ReferenceSnapshot(ref=fresh, content=content))
    request = ImageGenerationRequest.model_validate({**job.request.model_dump(), "images": refs})
    return PreparedImage(request, tuple(snapshots), tuple(job.prompt_sources))


@dataclass(frozen=True)
class ImageOutputOptions:
    """Сохранённый локальный output intent Job (C4): directory/base_name/keep_original.

    Это локальные execution options, не provider data. Отсутствие legacy-полей
    означает явные defaults `None/None/False`.
    """

    directory: Path | None = None
    base_name: str | None = None
    keep_original: bool = False


def read_output_options(job: Job) -> ImageOutputOptions:
    """Прочитать сохранённый output intent строго, без тихого coercion (C4).

    Отсутствующее legacy-metadata даёт defaults `None/None/False`; присутствующее,
    но невалидное значение — безопасный отказ до создания новой платной попытки:
    строка `"false"` не становится `True`, относительный каталог не разрешается
    относительно нового cwd, нестроковое имя отвергается.
    """
    output = job.result.metadata.get("output") if job.result is not None else None
    if output is None:
        return ImageOutputOptions()
    if not isinstance(output, dict):
        raise InvalidParameterValueError("Сохранённые output options повреждены")
    directory = output.get("directory")
    base_name = output.get("base_name")
    keep_original = output.get("keep_original", False)
    if directory is not None and (
        not isinstance(directory, str) or not directory or not Path(directory).is_absolute()
    ):
        raise InvalidParameterValueError("Сохранённый output каталог не абсолютен или повреждён")
    if base_name is not None and (not isinstance(base_name, str) or not base_name):
        raise InvalidParameterValueError("Сохранённое output имя повреждено")
    if type(keep_original) is not bool:
        raise InvalidParameterValueError("Сохранённый keep-original повреждён")
    return ImageOutputOptions(
        directory=Path(directory) if directory is not None else None,
        base_name=base_name,
        keep_original=keep_original,
    )


async def retry_image(
    job_id: int,
    services: ImageServices,
    *,
    poll_interval: float = 1.0,
    wait_timeout: float = 300.0,
) -> Job:
    """Явная новая платная попытка с сохранением execution intent (C4).

    Новый Job наследует provider request, проверенные managed inputs и локальные
    output options; remote ref, cost, usage, готовые artifacts, status и error не
    копируются. Нет parameter overrides и автоматического retry: это не recovery.
    Повреждённый output intent отвергается до создания новой платной попытки.
    """
    original = services.repository.get(job_id)
    if original is None:
        raise InvalidParameterValueError("Job не найден")
    options = read_output_options(original)
    prepared = prepare_retry(original, services)
    return await execute_image(
        prepared,
        services,
        output_dir=options.directory,
        base_name=options.base_name,
        keep_original=options.keep_original,
        relation=JobRelation(parent_job_id=job_id),
        poll_interval=poll_interval,
        wait_timeout=wait_timeout,
    )


@dataclass(frozen=True)
class SyncResult:
    """Outcome of this observation, not the persisted Job's previous failure."""

    job: Job
    error: JobError | None = None


def _current_snapshot(services: ImageServices, job: Job) -> Job:
    """Актуальный snapshot Job для per-job outcome без выдуманных строк (C5)."""
    if job.id is None:
        return job
    persisted = services.repository.get(job.id)
    return persisted if persisted is not None else job


async def _sync_attempt(job: Job, services: ImageServices) -> SyncResult:
    """Одна попытка sync-one: ожидаемый отказ попытки не отменяет соседей (C5).

    Обычная занятость (`JOB_OWNED`, retryable), validation/guard-отказ одного Job
    и ожидаемый отказ provider/gateway одного Job остаются per-job outcome с
    актуальным snapshot без изменения записи. Общая авария storage,
    `ImageHistoryError` и programming error пробрасываются: скрытого catch-all нет.
    """
    assert job.id is not None
    try:
        return await sync_image(job.id, services)
    except JobOwnedError as exc:
        # Занятость execution owner: Job не становится FAILED.
        return SyncResult(_current_snapshot(services, job), exc.to_job_error())
    except ProviderError as exc:
        # Ожидаемый отказ provider/gateway одного Job (например без ключа) —
        # per-job outcome, а не общая авария с отменой соседних GET-tasks.
        return SyncResult(_current_snapshot(services, job), exc.error)
    except DomainError as exc:
        return SyncResult(_current_snapshot(services, job), exc.to_job_error())


def _select_sync_jobs(services: ImageServices, job_ids: Sequence[int] | None) -> list[Job]:
    """Выбор и порядок Jobs: повторы удаляются, весь selection проверяется сразу (C5)."""
    if job_ids is None:
        candidates = services.repository.list_recent(
            limit=2**31 - 1, statuses=[JobStatus.SUBMITTED, JobStatus.RUNNING, JobStatus.FAILED]
        )
        return [job for job in candidates if can_sync(job)]
    ordered: list[int] = []
    for job_id in job_ids:
        if job_id not in ordered:
            ordered.append(job_id)
    selected: list[Job] = []
    for job_id in ordered:
        job = services.repository.get(job_id)
        if job is None:
            # Общий отказ до gateway/GET остальных; фиктивных Job/SyncResult нет.
            raise InvalidParameterValueError("Job не найден")
        selected.append(job)
    return selected


async def sync_images(
    services: ImageServices,
    *,
    job_ids: Sequence[int] | None = None,
    concurrency: int = 3,
) -> tuple[SyncResult, ...]:
    """Best-effort GET-only наблюдение многих Jobs одним application owner (C5).

    `job_ids=None` — прежний выбор eligible SUBMITTED/RUNNING/recoverable FAILED;
    явные IDs проходят общий preflight selection. Обычная занятость одного Job не
    прерывает наблюдение независимых Jobs. Пустой выбор и COMPLETED не требуют
    gateway/key/HTTP. Общая авария storage, `ImageHistoryError` и programming
    error — fail-fast: отменяются/дожидаются только собственные локальные tasks,
    сохранённые факты SQLite не теряются, remote cancel и submit не вызываются.
    """
    if type(concurrency) is not int or not 1 <= concurrency <= 32:
        raise InvalidParameterValueError("Concurrency должна быть от 1 до 32")
    jobs = _select_sync_jobs(services, job_ids)
    outcomes: list[SyncResult | None] = [None] * len(jobs)
    semaphore = asyncio.Semaphore(concurrency)

    async def run(index: int, job: Job) -> None:
        # Semaphore удерживается вокруг всего sync-one flow.
        async with semaphore:
            outcomes[index] = await _sync_attempt(job, services)

    tasks = [asyncio.create_task(run(index, job)) for index, job in enumerate(jobs)]
    try:
        await asyncio.gather(*tasks)
    finally:
        # Общая авария: дождаться/отменить только свои tasks; remote cancel нет.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return tuple(outcome for outcome in outcomes if outcome is not None)


async def sync_image(job_id: int, services: ImageServices) -> SyncResult:
    """No submit method is called anywhere in the sync path.

    Единственная same-job финализация: guards выполняются до gateway, временный
    provider строится по сохранённым IDs после claim и reread, не по текущему alias.
    """
    with services.claim(job_id):
        job = services.repository.get(job_id)
        if job is None:
            raise InvalidParameterValueError("Job не найден")
        if job.status is JobStatus.COMPLETED:
            return SyncResult(job)
        if job.remote_ref is None or job.status is JobStatus.CANCELLED:
            raise InvalidParameterValueError("Нет известного remote execution для sync")
        if not can_sync(job):
            raise InvalidParameterValueError("Этот failure не восстанавливается в том же Job")
        # Per-job immutable child context: параллельные Jobs не наследуют
        # идентификатор соседа; storage events свои узкие правила сохраняют.
        logger = services.logger.child(job_id=str(job_id)) if services.logger is not None else None
        recovering = job.status is JobStatus.FAILED
        gateway = services.sync_gateway(job)

        def recovery_event(name: str, **details: object) -> None:
            if logger is not None and recovering:
                logger.event(name, details={"stage": "sync", **details})

        if recovering:
            started: dict[str, object] = {}
            previous_code = job.error.code if job.error is not None else None
            if previous_code is not None and _SAFE_CODE_RE.fullmatch(previous_code):
                started["previous_code"] = previous_code
            recovery_event("recovery_started", **started)
        try:
            state = await safe_get(
                lambda: gateway.get_status(job.remote_ref),  # type: ignore[arg-type]
                logger=logger,
            )
            if state is ProviderJobState.COMPLETED:
                result = await safe_get(
                    lambda: gateway.fetch_result(job.remote_ref),  # type: ignore[arg-type]
                    logger=logger,
                )
                options = read_output_options(job)
                finished = await finish_image_result(
                    job,
                    result,
                    repository=services.repository,
                    artifact_storage=services.artifacts,
                    download=services.download,
                    output_dir=options.directory,
                    base_name=options.base_name,
                    keep_original=options.keep_original,
                    recovery=job.status is JobStatus.FAILED,
                    raise_on_failure=True,
                )
                if finished.status is JobStatus.COMPLETED:
                    recovery_event("recovery_completed")
                else:
                    recovery_event("recovery_failed", reason="attempt_failed")
                return SyncResult(finished)
            if state is ProviderJobState.RUNNING and job.status is JobStatus.SUBMITTED:
                return SyncResult(
                    _save_confirmed(
                        services.repository,
                        _updated(job, status=JobStatus.RUNNING, started_at=datetime.now(UTC)),
                    )
                )
            if state in (ProviderJobState.FAILED, ProviderJobState.CANCELLED):
                error = JobError(code="REMOTE_GENERATION_FAILED", message="Remote image failed")
                recovery_event(
                    "recovery_failed", reason="remote_failed", code="REMOTE_GENERATION_FAILED"
                )
                return SyncResult(_fail(services.repository, job, error, datetime.now(UTC)), error)
            # FAILED remains terminal during a running observation; original error retained.
            recovery_event("recovery_failed", reason="still_running")
            return SyncResult(job)
        except ImageAttemptFailed as exc:
            recovery_event("recovery_failed", reason="attempt_failed", code=exc.error.code)
            return SyncResult(exc.job, exc.error)
        except ProviderError as exc:
            error = _safe_error(exc.error, "Provider sync failed")
            recovery_event("recovery_failed", reason="attempt_failed", code=error.code)
            return SyncResult(_fail(services.repository, job, error, datetime.now(UTC)), error)
