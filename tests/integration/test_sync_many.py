"""Card C5: sync-many у общего application owner с изоляцией занятого Job.

Реальные SQLite Jobs, реальный `claim_job` (kernel locks) и реальные application
operations (`sync_images`/`sync_image`); подменяется только внешний provider
(`tests/support/fake_provider.py`). Успех параллельности доказывают события и
счётчики, не измерение времени.
"""

from __future__ import annotations

import asyncio
import io
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_provider import FakeImageProvider, FakeScenario
from PIL import Image

from aimedia.application.execution import ImageServices, sync_images
from aimedia.artifacts.inputs import LocalManagedInputStorage
from aimedia.artifacts.storage import PillowArtifactStorage
from aimedia.domain.artifacts import ArtifactKind, RemoteArtifact
from aimedia.domain.costs import Cost, Usage
from aimedia.domain.errors import (
    InvalidParameterValueError,
    JobError,
    JobOwnedError,
    ProviderError,
)
from aimedia.domain.inputs import CompiledPrompt
from aimedia.domain.job import Job, JobResult
from aimedia.domain.ports import ProviderResult
from aimedia.domain.refs import (
    ModelRef,
    ProviderJobState,
    ProviderRef,
    RemoteJobRef,
    RemoteOperation,
)
from aimedia.domain.requests import ImageGenerationRequest
from aimedia.domain.state import JobStatus
from aimedia.storage import PeeweeJobRepository, open_database
from aimedia.storage.errors import StorageError
from aimedia.storage.ownership import claim_job

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
PROVIDER_ID = "fake"


def png_bytes() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(out, format="PNG")
    return out.getvalue()


class GatedProvider(FakeImageProvider):
    """GET-only double: исход по remote id и управляемые async gates."""

    def __init__(self) -> None:
        super().__init__(FakeScenario.PENDING, pending_polls=0, provider_id=PROVIDER_ID)
        self.states: dict[str, ProviderJobState] = {}
        self.gates: dict[str, object] = {}
        self.gets: dict[str, int] = {}

    async def get_status(self, remote_ref: RemoteJobRef) -> ProviderJobState:
        key = remote_ref.remote_job_id
        self.gets[key] = self.gets.get(key, 0) + 1
        gate = self.gates.get(key)
        if gate is not None:
            await gate()  # type: ignore[operator]
        return self.states.get(key, ProviderJobState.COMPLETED)

    async def fetch_result(self, remote_ref: RemoteJobRef) -> ProviderResult:
        self.fetch_count += 1
        return self._completed_result()

    def _completed_result(self) -> ProviderResult:
        return ProviderResult(
            remote_artifacts=[
                RemoteArtifact(
                    kind=ArtifactKind.IMAGE,
                    url="https://example.invalid/fake/result.png",
                    content_type="image/png",
                )
            ],
            usage=Usage(output_units=1.0, raw={"output_units": 1.0}),
            cost=Cost(amount="4.00", currency="RUB"),
        )


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "data"
        self.root.mkdir()
        self.manager = open_database(self.root / "database.sqlite3")
        self.repo = PeeweeJobRepository(self.manager)
        self.inputs = LocalManagedInputStorage(data_root=self.root)
        self.artifacts = PillowArtifactStorage(data_root=self.root)
        self.provider = GatedProvider()

    def close(self) -> None:
        self.manager.close()

    async def download(self, artifact: RemoteArtifact) -> bytes:
        return png_bytes()

    def services(
        self,
        *,
        repository: object | None = None,
        claim: object | None = None,
        sync_gateway: object | None = None,
    ) -> ImageServices:
        return ImageServices(
            repository=repository or self.repo,  # type: ignore[arg-type]
            inputs=self.inputs,
            artifacts=self.artifacts,
            prepare=lambda request, base_name: pytest.fail("sync never prepares a submit"),
            sync_gateway=sync_gateway or (lambda job: self.provider),  # type: ignore[arg-type]
            download=self.download,
            claim=claim or (lambda job_id: claim_job(self.root, job_id)),  # type: ignore[arg-type]
        )


def seed_job(repo: PeeweeJobRepository, remote_job_id: str) -> Job:
    request = ImageGenerationRequest(
        provider=ProviderRef(id=PROVIDER_ID),
        model=ModelRef(id="synthetic-image"),
        prompt=CompiledPrompt(text="robot", source_count=1),
        images=[],
    )
    saved = repo.save(
        Job(
            kind=request.kind,
            provider=request.provider,
            model=request.model,
            request=request,
            inputs=[],
            prompt_sources=[],
            compiled_prompt=request.prompt,
            created_at=NOW,
            remote_model_id="synthetic/image",
            status=JobStatus.SUBMITTED,
            remote_ref=RemoteJobRef(
                provider_id=PROVIDER_ID,
                remote_job_id=remote_job_id,
                operation=RemoteOperation.MEDIA,
            ),
            submitted_at=NOW,
        )
    )
    assert saved.id is not None
    return saved


def test_busy_job_does_not_cancel_independent_sync(tmp_path: Path) -> None:
    """GWT: занятый Job получает JOB_OWNED без изменения; сосед завершается."""
    rig = Rig(tmp_path)
    try:
        busy = seed_job(rig.repo, "aig_busy")
        ready = seed_job(rig.repo, "aig_ready")
        busy_observed = asyncio.Event()

        @contextmanager
        def observing_claim(job_id: int):
            try:
                with claim_job(rig.root, job_id):
                    yield
            except JobOwnedError:
                busy_observed.set()
                raise

        async def after_busy() -> None:
            await busy_observed.wait()

        # Наблюдение соседа выполняется строго ПОСЛЕ исхода занятости.
        rig.provider.gates["aig_ready"] = after_busy

        async def go() -> object:
            return await sync_images(
                rig.services(claim=observing_claim), job_ids=[busy.id, ready.id], concurrency=2
            )

        # Реальный kernel lock удержан вторым настоящим владельцем этого Job.
        with claim_job(rig.root, busy.id):
            results = asyncio.run(go())
        busy_result, ready_result = results  # type: ignore[misc]
        assert busy_result.job.id == busy.id
        assert busy_result.error is not None
        assert busy_result.error.code == "JOB_OWNED"
        assert busy_result.error.retryable is True
        # Актуальный snapshot; занятость не делает Job FAILED и не пишет error.
        assert busy_result.job == rig.repo.get(busy.id)
        assert busy_result.job.status is JobStatus.SUBMITTED
        assert busy_result.job.error is None
        # Независимый Job завершился GET-only наблюдением после исхода занятости.
        assert ready_result.error is None
        assert ready_result.job.status is JobStatus.COMPLETED
        assert rig.provider.gets == {"aig_ready": 1}
        assert rig.provider.submit_count == 0 and rig.provider.cancel_count == 0
        # retryable:true по умолчанию; явный аргумент пробрасывается (оба значения).
        assert JobOwnedError().to_job_error().retryable is True
        assert JobOwnedError().to_job_error(retryable=None).retryable is None
    finally:
        rig.close()


def test_gateway_uses_job_reread_under_ownership(tmp_path: Path) -> None:
    """GWT: между selection и claim запись меняется → gateway видит reread, COMPLETED — no-op."""
    rig = Rig(tmp_path)
    try:
        job = seed_job(rig.repo, "aig_reread")
        captured: list[Job] = []
        mutated = False

        @contextmanager
        def mutating_claim(job_id: int) -> object:
            nonlocal mutated
            if not mutated:
                mutated = True
                current = rig.repo.get(job_id)
                assert current is not None
                rig.repo.save(
                    Job.model_validate(
                        {**current.model_dump(), "remote_model_id": "synthetic/other"}
                    )
                )
            with claim_job(rig.root, job_id):
                yield

        def capture(current: Job) -> object:
            captured.append(current)
            return rig.provider

        results = asyncio.run(
            sync_images(rig.services(claim=mutating_claim, sync_gateway=capture), job_ids=[job.id])
        )
        assert [item.job.id for item in results] == [job.id]
        assert results[0].error is None and results[0].job.status is JobStatus.COMPLETED
        # Временный provider получает перечитанную запись, а не snapshot selection.
        assert [item.remote_model_id for item in captured] == ["synthetic/other"]

        other = seed_job(rig.repo, "aig_done")
        completed = False

        @contextmanager
        def completing_claim(job_id: int) -> object:
            nonlocal completed
            if not completed:
                completed = True
                current = rig.repo.get(job_id)
                assert current is not None
                final = rig.artifacts.save(job_id=job_id, content=png_bytes())
                rig.repo.save(
                    Job.model_validate(
                        {
                            **current.model_dump(),
                            "status": "completed",
                            "completed_at": NOW,
                            "error": None,
                            "result": JobResult(artifacts=(final,)).model_dump(),
                        }
                    )
                )
            with claim_job(rig.root, job_id):
                yield

        def no_gateway(current: Job) -> object:
            pytest.fail("COMPLETED Job не требует gateway или HTTP")

        gets_before = dict(rig.provider.gets)
        results = asyncio.run(
            sync_images(
                rig.services(claim=completing_claim, sync_gateway=no_gateway), job_ids=[other.id]
            )
        )
        # Завершён другим owner между selection и claim: local no-op, ноль HTTP.
        assert results[0].error is None and results[0].job.status is JobStatus.COMPLETED
        assert rig.provider.gets == gets_before
    finally:
        rig.close()


def test_sync_many_deduplicates_explicit_ids(tmp_path: Path) -> None:
    """GWT: повторы удаляются с сохранением порядка; absent ID — общий отказ без GET."""
    rig = Rig(tmp_path)
    try:
        first = seed_job(rig.repo, "aig_first")
        second = seed_job(rig.repo, "aig_second")

        results = asyncio.run(
            sync_images(rig.services(), job_ids=[first.id, second.id, first.id], concurrency=1)
        )
        assert [item.job.id for item in results] == [first.id, second.id]
        # Не больше одного observation на ID.
        assert rig.provider.gets == {"aig_first": 1, "aig_second": 1}

        def no_gateway(current: Job) -> object:
            pytest.fail("пустой selection и preflight selection не создают gateway")

        assert asyncio.run(sync_images(rig.services(sync_gateway=no_gateway), job_ids=[])) == ()
        gets_before = dict(rig.provider.gets)
        with pytest.raises(InvalidParameterValueError):
            asyncio.run(
                sync_images(
                    rig.services(sync_gateway=no_gateway), job_ids=[first.id, 999999], concurrency=1
                )
            )
        # Общий отказ до gateway/GET остальных: ноль HTTP и без выдуманных строк.
        assert rig.provider.gets == gets_before
        for bad_concurrency in (0, 33, True, 2.5, 2.0):
            with pytest.raises(InvalidParameterValueError):
                asyncio.run(sync_images(rig.services(), job_ids=[], concurrency=bad_concurrency))
    finally:
        rig.close()


def test_gateway_provider_error_is_per_job_outcome(tmp_path: Path) -> None:
    """GWT: ожидаемый отказ provider/gateway одного Job не обрывает sync-many."""
    rig = Rig(tmp_path)
    try:
        keyless = seed_job(rig.repo, "aig_keyless")
        ready = seed_job(rig.repo, "aig_ready_error")

        def gateway_for(current: Job) -> object:
            if current.id == keyless.id:
                # Как bootstrap.sync_gateway без настроенного API key.
                raise ProviderError(
                    JobError(
                        code="PROVIDER_AUTHENTICATION",
                        message="Задайте API key через настроенную переменную окружения",
                    )
                )
            return rig.provider

        results = asyncio.run(
            sync_images(
                rig.services(sync_gateway=gateway_for),
                job_ids=[keyless.id, ready.id],
                concurrency=2,
            )
        )
        keyless_result, ready_result = results  # type: ignore[misc]
        # Per-job outcome с ошибкой провайдера: без fail-fast и без записи FAILED.
        assert keyless_result.error is not None
        assert keyless_result.error.code == "PROVIDER_AUTHENTICATION"
        assert keyless_result.job == rig.repo.get(keyless.id)
        assert keyless_result.job.status is JobStatus.SUBMITTED
        assert keyless_result.job.error is None
        # Независимый сосед завершился, запрещённых действий нет.
        assert ready_result.error is None
        assert ready_result.job.status is JobStatus.COMPLETED
        assert rig.provider.gets == {"aig_ready_error": 1}
        assert rig.provider.submit_count == 0 and rig.provider.cancel_count == 0
    finally:
        rig.close()


def test_common_storage_failure_stops_owned_tasks(tmp_path: Path) -> None:
    """GWT: общая авария storage — fail-fast; свои tasks отменены, факты SQLite целы."""
    rig = Rig(tmp_path)
    try:
        gated = seed_job(rig.repo, "aig_gated")
        faulty = seed_job(rig.repo, "aig_faulty")
        gated_before = rig.repo.get(gated.id)
        faulty_before = rig.repo.get(faulty.id)
        gated_started = asyncio.Event()
        gated_cancelled = asyncio.Event()
        release = asyncio.Event()  # не выставляется: gated остаётся в полёте

        async def gate_forever() -> None:
            gated_started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                gated_cancelled.set()
                raise

        rig.provider.gates["aig_gated"] = gate_forever

        class FaultingRepository:
            """Общая авария storage на чтении — не per-job ошибка попытки."""

            def __init__(self, real: PeeweeJobRepository) -> None:
                self.real = real
                self.armed = False

            def get(self, job_id: int) -> Job | None:
                if self.armed and job_id == faulty.id and gated_started.is_set():
                    raise StorageError("Соединение storage потеряно")
                return self.real.get(job_id)

            def save(self, job: Job) -> Job:
                return self.real.save(job)

            def list_recent(self, **kwargs: object) -> object:
                return self.real.list_recent(**kwargs)  # type: ignore[arg-type]

        repository = FaultingRepository(rig.repo)

        async def go() -> object:
            repository.armed = True
            return await sync_images(
                rig.services(repository=repository),
                job_ids=[gated.id, faulty.id],
                concurrency=2,
            )

        with pytest.raises(StorageError):
            asyncio.run(go())
        # Скрытого catch-all нет: собственные tasks отменены/дожданны.
        assert gated_cancelled.is_set()
        assert rig.repo.get(gated.id) == gated_before
        assert rig.repo.get(faulty.id) == faulty_before
        assert rig.provider.submit_count == 0 and rig.provider.cancel_count == 0
        with claim_job(rig.root, gated.id), claim_job(rig.root, faulty.id):
            pass  # kernel locks отпущены
    finally:
        rig.close()
