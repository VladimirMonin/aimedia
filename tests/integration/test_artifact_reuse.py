"""Reuse of saved artifacts is verified before new download/publication (C3).

Реальные SQLite, Pillow и файлы; подменяются только внешний download fault и
точка final conversion failure. Проверка читает фактически изменённые bytes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fake_provider import FakeImageProvider, FakeScenario
from image_fixtures import png_bytes

from aimedia.application.execution import ImageServices, SyncResult, sync_image
from aimedia.application.prompts.compile import PromptCompiler, inline_source
from aimedia.application.single_image import ImageExecutionSetup, generate_image
from aimedia.artifacts.inputs import LocalManagedInputStorage
from aimedia.artifacts.storage import PillowArtifactStorage
from aimedia.domain import (
    ArtifactKind,
    ArtifactRole,
    Cost,
    ImageGenerationRequest,
    Job,
    JobStatus,
    ModelRef,
    ProviderJobState,
    ProviderModelBinding,
    ProviderRef,
    ProviderResult,
    RemoteArtifact,
    SubmissionResult,
    Usage,
)
from aimedia.storage import PeeweeJobRepository, open_database
from aimedia.storage.ownership import claim_job

CANARY = "reuse_canary_not_a_real_secret"
NOW = datetime(2026, 11, 29, tzinfo=UTC)

RigFactory = Callable[..., "ReuseRig"]


class CountingProvider(FakeImageProvider):
    """Deterministic completed provider с N remote image locators."""

    def __init__(self, *, count: int = 1) -> None:
        super().__init__(FakeScenario.SUCCESS, pending_polls=0)
        self.result = ProviderResult(
            remote_artifacts=[
                RemoteArtifact(kind=ArtifactKind.IMAGE, url=f"https://example.invalid/{i}.png")
                for i in range(count)
            ],
            usage=Usage(output_units=count, raw={"images": count}),
            cost=Cost(amount=Decimal("4.800"), currency="RUB"),
        )

    def _completed_result(self) -> ProviderResult:
        return self.result

    async def submit(self, request: ImageGenerationRequest) -> SubmissionResult:
        returned = await super().submit(request)
        if returned.state is ProviderJobState.COMPLETED:
            return SubmissionResult(
                state=returned.state, result=returned.result, remote_ref=self.remote_ref()
            )
        return returned


class ReuseRig:
    def __init__(self, root: Path, provider: CountingProvider, *, max_images: int) -> None:
        self.root = root
        root.mkdir(parents=True)
        self.provider = provider
        self.manager = open_database(root / "database.sqlite3")
        self.repo = PeeweeJobRepository(self.manager)
        self.inputs = LocalManagedInputStorage(data_root=root)
        self.artifacts = PillowArtifactStorage(data_root=root)
        self.downloads = 0
        prompt = PromptCompiler().compile([inline_source("reuse robot")])
        self.request = ImageGenerationRequest(
            provider=ProviderRef(id=provider.provider_id),
            model=ModelRef(id="reuse-model"),
            prompt=prompt.compiled,
            images=[],
            max_images=max_images,
        )
        self.sources = prompt.sources

    def close(self) -> None:
        self.manager.close()

    def prepare(
        self, request: ImageGenerationRequest, base_name: str | None = None
    ) -> ImageExecutionSetup:
        return ImageExecutionSetup(
            binding=ProviderModelBinding(
                provider_id=request.provider.id, remote_model_id="reuse/remote"
            ),
            gateway=self.provider,
        )

    async def download(self, locator: RemoteArtifact) -> bytes:
        self.downloads += 1
        return png_bytes()

    async def run(self, **kwargs: object) -> Job:
        return await generate_image(
            self.request,
            (),
            repository=self.repo,
            input_storage=self.inputs,
            artifact_storage=self.artifacts,
            prepare_provider=self.prepare,
            download=self.download,
            prompt_sources=self.sources,
            now=lambda: NOW,
            **kwargs,  # type: ignore[arg-type]
        )

    def sync(self) -> SyncResult:
        services = ImageServices(
            repository=self.repo,
            inputs=self.inputs,
            artifacts=self.artifacts,
            prepare=self.prepare,
            sync_gateway=lambda job: self.provider,
            download=self.download,
            claim=lambda job_id: claim_job(self.root, job_id),
        )
        job_id = self.repo.list_recent()[0].id
        assert job_id is not None
        return asyncio.run(sync_image(job_id, services))


@pytest.fixture
def make_rig(tmp_path: Path) -> Iterator[RigFactory]:
    rigs: list[ReuseRig] = []

    def factory(provider: CountingProvider, *, max_images: int = 1) -> ReuseRig:
        rig = ReuseRig(tmp_path / "data", provider, max_images=max_images)
        rigs.append(rig)
        return rig

    yield factory
    for rig in rigs:
        rig.close()


def fail_final_conversion(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Точечная подмена точки final conversion: FINAL не публикуется, ORIGINAL да.

    Возвращает восстановитель для последующего GET-only recovery.
    """
    original_save = PillowArtifactStorage.save
    fail = True

    def failing_save(*args: object, **kwargs: object) -> object:
        if fail and kwargs.get("role") is ArtifactRole.FINAL:
            raise OSError(CANARY)
        return original_save(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(PillowArtifactStorage, "save", failing_save)

    def restore() -> None:
        nonlocal fail
        fail = False

    return restore


def flip_published_byte(path: Path) -> None:
    """Обратимый флип одного байта файла на диске: реальные изменённые bytes."""
    content = bytearray(path.read_bytes())
    content[-5] ^= 0xFF
    path.write_bytes(bytes(content))


def tamper_right_after_save(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Флип опубликованного файла сразу после save: verify остаётся реальным.

    Возвращает восстановитель; сами bytes возвращаются повторным
    `flip_published_byte` (XOR обратим).
    """
    original_save = PillowArtifactStorage.save
    active = True

    def save_then_flip(*args: object, **kwargs: object) -> object:
        artifact = original_save(*args, **kwargs)  # type: ignore[arg-type]
        if active:
            storage = args[0]
            flip_published_byte(storage.resolve_path(artifact))  # type: ignore[union-attr]
        return artifact

    monkeypatch.setattr(PillowArtifactStorage, "save", save_then_flip)

    def restore() -> None:
        nonlocal active
        active = False

    return restore


def _seed_single_output_original_failure(
    make_rig: RigFactory, monkeypatch: pytest.MonkeyPatch
) -> tuple[ReuseRig, Job]:
    """Один output, keep_original: ORIGINAL опубликован и записан, FINAL conversion отказал."""
    rig = make_rig(CountingProvider(count=1))
    restore_save = fail_final_conversion(monkeypatch)
    failed = asyncio.run(rig.run(keep_original=True))
    restore_save()
    assert failed.status is JobStatus.FAILED
    assert failed.error is not None and failed.error.code == "IMAGE_FINALIZATION_FAILED"
    assert failed.remote_ref is not None and failed.cost is not None
    assert [a.role for a in failed.result.artifacts] == [ArtifactRole.ORIGINAL]
    assert rig.downloads == 1
    return rig, failed


def test_missing_original_blocks_single_output_recovery(
    tmp_path: Path, make_rig: RigFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, failed = _seed_single_output_original_failure(make_rig, monkeypatch)
    original = failed.result.artifacts[0]
    (rig.root / original.local_path).unlink()
    outcome = rig.sync()
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "missing"}
    assert outcome.error.retryable is None
    # Job не становится COMPLETED; прежний FAILED error и подтверждённые cost/ref сохранены.
    assert outcome.job.status is JobStatus.FAILED
    assert outcome.job.error == failed.error
    assert outcome.job.cost == failed.cost and outcome.job.remote_ref == failed.remote_ref
    # Новый download/publication не выполнялся; файлов не добавилось.
    assert rig.downloads == 1
    assert rig.provider.submit_count == 1
    assert not list((rig.root / "outputs").rglob("*.png"))


def test_restored_original_allows_get_only_recovery(
    tmp_path: Path, make_rig: RigFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, failed = _seed_single_output_original_failure(make_rig, monkeypatch)
    path = rig.root / failed.result.artifacts[0].local_path
    exact_bytes = path.read_bytes()
    path.unlink()
    path.write_bytes(exact_bytes)
    outcome = rig.sync()
    assert outcome.error is None
    completed = outcome.job
    assert completed.status is JobStatus.COMPLETED
    assert completed.recovery is not None and completed.recovery.previous_error == failed.error
    assert [a.role for a in completed.result.artifacts] == [
        ArtifactRole.ORIGINAL,
        ArtifactRole.FINAL,
    ]
    # Только необходимый FINAL: ORIGINAL не дублируется, стоимость не прибавляется.
    assert rig.downloads == 2
    assert rig.provider.submit_count == 1
    assert completed.cost == failed.cost
    assert len(list((rig.root / "outputs").rglob("*.png"))) == 2


def test_tampered_nonfinal_position_is_recorded_once_without_false_completed(
    tmp_path: Path, make_rig: RigFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-регрессия (C3): verify не-финальной позиции падает сразу после save.

    Дубль артефакта в snapshot ([F0, F0]) пропускал бы обе позиции 2-remote
    GET-only recovery (`index < len(finals)`) и помечал COMPLETED без скачанного
    второго FINAL. Флип байта — на диске после записи, verify остаётся реальным.
    """
    rig = make_rig(CountingProvider(count=2), max_images=2)
    stop_tamper = tamper_right_after_save(monkeypatch)
    failed = asyncio.run(rig.run())
    stop_tamper()
    assert failed.status is JobStatus.FAILED
    assert failed.error is not None and failed.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert failed.error.details == {"reason": "hash_mismatch"}
    # Каждый артефакт ровно один раз в snapshot; вторая позиция не завершилась.
    paths = [a.local_path for a in failed.result.artifacts]
    assert len(paths) == len(set(paths)) == 1
    assert rig.downloads == 1 and rig.provider.submit_count == 1
    assert len(list((rig.root / "outputs").rglob("*.png"))) == 1
    # Точные bytes восстановлены → следующая явная sync завершает обе позиции.
    flip_published_byte(rig.root / paths[0])
    outcome = rig.sync()
    assert outcome.error is None
    completed = outcome.job
    assert completed.status is JobStatus.COMPLETED
    final_paths = [a.local_path for a in completed.result.artifacts]
    assert len(final_paths) == len(set(final_paths)) == 2
    assert rig.downloads == 2 and rig.provider.submit_count == 1


def _seed_partial_final_failure(
    make_rig: RigFactory, *, output_dir: Path | None = None
) -> tuple[ReuseRig, Job]:
    """Historical multi-output partial FINAL: первый файл сохранён, второй download отказал.

    `output_dir` проксирует явный пользовательский `--out`; без него managed-путь.
    """
    rig = make_rig(CountingProvider(count=2), max_images=2)

    async def broken_second(locator: RemoteArtifact) -> bytes:
        rig.downloads += 1
        if rig.downloads == 2:
            raise RuntimeError(CANARY)
        return png_bytes()

    rig.download = broken_second  # type: ignore[method-assign]
    failed = asyncio.run(rig.run(output_dir=output_dir))
    assert failed.status is JobStatus.FAILED
    assert failed.error is not None and failed.error.code == "IMAGE_FINALIZATION_FAILED"
    partials = [a for a in failed.result.artifacts if a.role is ArtifactRole.FINAL]
    assert len(partials) == 1
    return rig, failed


def test_corrupt_partial_final_is_not_reused(tmp_path: Path, make_rig: RigFactory) -> None:
    rig, failed = _seed_partial_final_failure(make_rig)
    partial = failed.result.artifacts[0]
    path = rig.root / partial.local_path
    content = bytearray(path.read_bytes())
    content[-5] ^= 0xFF
    path.write_bytes(bytes(content))
    before = rig.downloads
    outcome = rig.sync()
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "hash_mismatch"}
    assert outcome.job.status is JobStatus.FAILED
    assert outcome.job.error == failed.error
    # Неверный hash отклонён до download/publish следующих позиций.
    assert rig.downloads == before
    assert rig.provider.submit_count == 1
    assert len(list((rig.root / "outputs").rglob("*.png"))) == 1


def test_directory_is_not_verified_artifact(tmp_path: Path, make_rig: RigFactory) -> None:
    rig, failed = _seed_partial_final_failure(make_rig)
    partial = failed.result.artifacts[0]
    path = rig.root / partial.local_path
    path.unlink()
    path.mkdir()
    before = rig.downloads
    outcome = rig.sync()
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "not_regular_file"}
    assert rig.downloads == before
    assert rig.provider.submit_count == 1


def test_unsafe_symlink_partial_is_not_verified(tmp_path: Path, make_rig: RigFactory) -> None:
    """C3 Given/When/Then: unsafe symlink вместо partial FINAL — target не читается."""
    rig, failed = _seed_partial_final_failure(make_rig)
    partial = failed.result.artifacts[0]
    path = rig.root / partial.local_path
    outside = tmp_path / "outside-target.png"
    outside.write_bytes(png_bytes())
    path.unlink()
    try:
        path.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"File symlinks unavailable: {exc}")
    before = rig.downloads
    outcome = rig.sync()
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "unsafe_path"}
    assert rig.downloads == before
    assert rig.provider.submit_count == 1


def test_unsafe_external_leaf_symlink_partial_is_not_verified(
    tmp_path: Path, make_rig: RigFactory
) -> None:
    """C3 Given/When/Then: leaf-symlink вместо файла внешнего output — target не читается.

    Target содержит точные записанные байты: до фикса recovery читал target через
    redirect и завершал Job COMPLETED; отказ по локатору обязан наступать до
    stat/open. Target не изменяется и не публикуется ничего нового.
    """
    out = tmp_path / "user-output"
    out.mkdir()
    rig, failed = _seed_partial_final_failure(make_rig, output_dir=out)
    partial = failed.result.artifacts[0]
    path = partial.local_path
    assert path is not None and path.is_absolute()
    target = tmp_path / "outside-target.png"
    target.write_bytes(png_bytes())
    path.unlink()
    try:
        path.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"File symlinks unavailable: {exc}")
    before = rig.downloads
    outcome = rig.sync()
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "unsafe_path"}
    # Job не COMPLETED: прежний FAILED error сохранён, новый GET не выполнялся.
    assert outcome.job.status is JobStatus.FAILED
    assert outcome.job.error == failed.error
    assert rig.downloads == before
    assert rig.provider.submit_count == 1
    assert {entry.name for entry in out.iterdir()} == {path.name}
    # Target не читался и не изменялся: guard срабатывает до stat/open локатора.
    assert target.read_bytes() == png_bytes()
    assert path.is_symlink()


def test_legacy_unhashed_partial_is_explicitly_unverifiable(
    tmp_path: Path, make_rig: RigFactory
) -> None:
    rig, failed = _seed_partial_final_failure(make_rig)
    # Legacy snapshot без записанных hash/size: история читаема, но reuse недоказуем.
    data = failed.model_dump()
    data["result"]["artifacts"][0]["sha256"] = None
    data["result"]["artifacts"][0]["size_bytes"] = None
    legacy = rig.repo.save(Job.model_validate(data))
    assert rig.repo.get(legacy.id) == legacy
    before = rig.downloads
    outcome = rig.sync()
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "unverifiable"}
    assert rig.downloads == before
    # Скрытого backfill метаданных по текущему файлу нет.
    assert rig.repo.get(legacy.id) == legacy
    path = rig.root / legacy.result.artifacts[0].local_path
    assert path.read_bytes() == png_bytes()


def test_billing_facts_confirmed_before_reuse_failure_survive_reopen(
    tmp_path: Path, make_rig: RigFactory
) -> None:
    """C3 Given/When/Then: cost неизвестен, GET вернул новые billing facts, partial повреждён.

    Состояние recovery после прерывания: попытка не terminal, billing неизвестен,
    partial записан. Billing подтверждается до reuse-проверки, поэтому новые
    authoritative факты переживают reopen вместе с текущим integrity failure.
    """
    rig, seeded = _seed_partial_final_failure(make_rig)
    data = seeded.model_dump()
    data["cost"] = None
    data["usage"] = None
    data["status"] = JobStatus.SUBMITTED
    data["error"] = None
    data["completed_at"] = None
    recovered = rig.repo.save(Job.model_validate(data))
    assert recovered.cost is None and recovered.usage is None
    partial = recovered.result.artifacts[0]
    path = rig.root / partial.local_path
    flip_published_byte(path)
    before_downloads, before_posts = rig.downloads, rig.provider.submit_count
    outcome = rig.sync()
    # Текущий integrity failure; GET-only — повторного POST нет.
    assert outcome.error is not None
    assert outcome.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert outcome.error.details == {"reason": "hash_mismatch"}
    assert rig.downloads == before_downloads
    assert rig.provider.submit_count == before_posts == 1
    # После reopen доступны новые authoritative billing facts и текущий отказ.
    with open_database(rig.root / "database.sqlite3") as reopened:
        stored = PeeweeJobRepository(reopened).get(seeded.id)
    assert stored is not None and stored.status is JobStatus.FAILED
    assert stored.cost is not None and stored.cost.amount == Decimal("4.800")
    assert stored.usage is not None
    assert stored.error is not None and stored.error.code == "ARTIFACT_INTEGRITY_FAILED"
    assert stored.error.details == {"reason": "hash_mismatch"}
    assert len([a for a in stored.result.artifacts if a.role is ArtifactRole.FINAL]) == 1
