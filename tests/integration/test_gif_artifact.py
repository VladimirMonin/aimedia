"""Native animated GIF publication (F1-GIF): frames, durations and loop survive persistence.

Приёмка карточки F1-GIF: fixture минимум с двумя визуально разными кадрами и
разными durations; после persistence/reopen все кадры, timing и loop сохранены;
слишком большая/повреждённая анимация отклоняется без повторного POST; результат
остаётся анимацией — ни первый кадр вместо GIF, ни молчаливый re-encode с потерей
timing. Все пробы offline: реальный Pillow/SQLite/filesystem, fake provider.
"""

from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
from pathlib import Path

import pytest
from fake_provider import FakeImageProvider, FakeScenario
from PIL import Image, ImageSequence

from aimedia.application.prompts.compile import PromptCompiler, inline_source
from aimedia.application.single_image import ImageExecutionSetup, generate_image
from aimedia.artifacts import PillowArtifactStorage
from aimedia.artifacts.gif import (
    MAX_ANIMATION_FRAMES,
    MAX_ANIMATION_TOTAL_PIXELS,
    AnimationDecodeError,
    AnimationTooLargeError,
    UnsupportedAnimationError,
    prepare_animated_gif,
)
from aimedia.artifacts.inputs import LocalManagedInputStorage
from aimedia.domain import (
    ArtifactKind,
    CompiledPrompt,
    FinalFormat,
    ImageGenerationRequest,
    Job,
    JobStatus,
    ModelRef,
    ProviderModelBinding,
    ProviderRef,
    ProviderResult,
    RemoteArtifact,
    SubmissionResult,
    Usage,
)
from aimedia.storage import PeeweeJobRepository, open_database

CANARY = "sensitive_CANARY_f1gif_not_a_real_secret"
GIF_MIME_TYPE = "image/gif"

_BIG_PIXEL_GIF: bytes | None = None


def animated_gif_bytes(
    *,
    frames: int = 2,
    durations: tuple[int, ...] = (120, 340),
    loop: int | None = 0,
    size: tuple[int, int] = (8, 8),
) -> bytes:
    """Fixture: визуально разные кадры (red/blue) с разными durations."""
    assert len(durations) == frames
    colors = [(255, 0, 0), (0, 0, 255), (0, 255, 0), (255, 255, 0)]
    images = [Image.new("RGB", size, colors[index % len(colors)]) for index in range(frames)]
    buffer = BytesIO()
    save_options: dict[str, object] = {
        "format": "GIF",
        "save_all": True,
        "append_images": images[1:],
        "duration": list(durations),
    }
    if loop is not None:
        save_options["loop"] = loop
    images[0].save(buffer, **save_options)
    return buffer.getvalue()


def oversized_frames_gif_bytes() -> bytes:
    """65 кадров: ровно на один больше `MAX_ANIMATION_FRAMES`."""
    return animated_gif_bytes(frames=65, durations=(10,) * 65, size=(2, 2))


def big_pixels_gif_bytes() -> bytes:
    """Два кадра 5700x5700: 64 980 000 суммарных decoded pixels > cap."""
    global _BIG_PIXEL_GIF
    if _BIG_PIXEL_GIF is None:
        _BIG_PIXEL_GIF = animated_gif_bytes(durations=(120, 340), size=(5700, 5700))
    return _BIG_PIXEL_GIF


def damaged_gif_bytes() -> bytes:
    """Обрезанная посередине анимация: контейнер распознаётся, кадры не декодируются."""
    return animated_gif_bytes()[:64]


class GifProvider(FakeImageProvider):
    """Fake provider, отдающий один remote image; байты подставляет download."""

    def __init__(self) -> None:
        super().__init__(FakeScenario.SUCCESS)
        self.result = ProviderResult(
            remote_artifacts=[
                RemoteArtifact(
                    kind=ArtifactKind.IMAGE,
                    url=f"https://s3.polza.ai/output/0.gif?sig={CANARY}",
                    content_type=GIF_MIME_TYPE,
                )
            ],
            usage=Usage(output_units=1),
        )

    def _completed_result(self) -> ProviderResult:
        return self.result

    async def submit(self, request: ImageGenerationRequest) -> SubmissionResult:
        returned = await super().submit(request)
        return SubmissionResult(
            state=returned.state, result=self.result, remote_ref=self.remote_ref()
        )


def gif_request(*, native: bool = True, keep_original: bool = False) -> ImageGenerationRequest:
    return ImageGenerationRequest(
        provider=ProviderRef(id="fake"),
        model=ModelRef(id="synthetic-image"),
        prompt=CompiledPrompt(
            text="A short seamless looping animation of a paper boat", source_count=1
        ),
        output_format="gif" if native else None,
        animation=True if native else None,
        final_format=FinalFormat.GIF if native else None,
    )


def run_generate(
    tmp_path: Path,
    content: bytes,
    request: ImageGenerationRequest,
    *,
    keep_original: bool = False,
) -> tuple[Job, GifProvider, PillowArtifactStorage, PeeweeJobRepository, object]:
    root = tmp_path / "data"
    root.mkdir()
    manager = open_database(root / "database.sqlite3")
    repository = PeeweeJobRepository(manager)
    provider = GifProvider()
    artifacts = PillowArtifactStorage(data_root=root)
    inputs = LocalManagedInputStorage(data_root=root)
    prompt = PromptCompiler().compile([inline_source("boat")])

    def prepare(request: ImageGenerationRequest, base_name: str | None) -> ImageExecutionSetup:
        return ImageExecutionSetup(
            binding=ProviderModelBinding(
                provider_id=request.provider.id, remote_model_id="synthetic/image"
            ),
            gateway=provider,
        )

    async def download(locator: RemoteArtifact) -> bytes:
        return content

    job = asyncio.run(
        generate_image(
            request,
            [],
            repository=repository,
            input_storage=inputs,
            artifact_storage=artifacts,
            prepare_provider=prepare,
            download=download,
            prompt_sources=prompt.sources,
            keep_original=keep_original,
        )
    )
    return job, provider, artifacts, repository, manager


def reopen_animation(path: Path) -> tuple[int, tuple[int, ...], int | None, tuple[tuple, tuple]]:
    """Прочитать сохранённый файл заново: кадры, durations, loop и пиксели двух кадров."""
    with Image.open(path) as image:
        loop = image.info.get("loop")
        durations: list[int] = []
        pixels: list[tuple] = []
        for frame in ImageSequence.Iterator(image):
            frame.load()
            durations.append(int(frame.info.get("duration", 0)))
            pixels.append(frame.convert("RGB").getpixel((0, 0)))
        return image.n_frames, tuple(durations), loop, (pixels[0], pixels[-1])


def test_animation_bounds_are_frozen_conservative_constants() -> None:
    """Константы bounded-валидации зафиксированы и консервативны."""
    assert MAX_ANIMATION_FRAMES == 64
    assert MAX_ANIMATION_TOTAL_PIXELS == 64_000_000


def test_native_gif_persists_all_frames_durations_and_loop(tmp_path: Path) -> None:
    content = animated_gif_bytes()
    job, provider, artifacts, repository, manager = run_generate(tmp_path, content, gif_request())
    try:
        assert job.status is JobStatus.COMPLETED
        assert provider.submit_count == 1
        artifact = job.result.artifacts[0]
        # Native bytes: ни перекодирования, ни первого кадра вместо анимации.
        assert artifact.mime_type == GIF_MIME_TYPE
        assert artifact.local_path is not None and str(artifact.local_path).endswith(".gif")
        assert artifact.sha256 == hashlib.sha256(content).hexdigest()
        assert artifact.size_bytes == len(content)
        assert artifact.metadata["converted"] is False
        assert artifact.metadata["frames"] == 2
        assert artifact.metadata["frame_durations_ms"] == [120, 340]
        assert artifact.metadata["loop"] == 0
        path = artifacts.resolve_path(artifact)
    finally:
        manager.close()
    frames, durations, loop, pixels = reopen_animation(path)
    assert frames == 2
    assert durations == (120, 340)
    assert loop == 0  # 0 = infinite, сохраняется как есть
    assert pixels[0] != pixels[-1]  # кадры визуально разные
    # Persistence/reopen: история Job сохраняет метаданные анимации без потерь.
    with open_database(tmp_path / "data" / "database.sqlite3") as reopened:
        stored = PeeweeJobRepository(reopened).get(job.id)
        assert stored is not None and stored.status is JobStatus.COMPLETED
        saved = stored.result.artifacts[0]
        assert saved.metadata["frames"] == 2
        assert saved.metadata["frame_durations_ms"] == [120, 340]
        assert saved.metadata["loop"] == 0
        assert saved.sha256 == hashlib.sha256(content).hexdigest()


def test_oversized_animation_rejected_without_second_post(tmp_path: Path) -> None:
    content = oversized_frames_gif_bytes()
    with pytest.raises(AnimationTooLargeError):
        prepare_animated_gif(content)
    job, provider, artifacts, repository, manager = run_generate(tmp_path, content, gif_request())
    try:
        assert job.status is JobStatus.FAILED
        assert job.error is not None and job.error.code == "IMAGE_FINALIZATION_FAILED"
        # Отказ локальный: повторного платного POST не было и файл не публикуется.
        assert provider.submit_count == 1
        assert job.result is None or not job.result.artifacts
    finally:
        manager.close()


def test_damaged_animation_rejected_without_second_post(tmp_path: Path) -> None:
    content = damaged_gif_bytes()
    with pytest.raises(AnimationDecodeError):
        prepare_animated_gif(content)
    job, provider, artifacts, repository, manager = run_generate(tmp_path, content, gif_request())
    try:
        assert job.status is JobStatus.FAILED
        assert job.error is not None and job.error.code == "IMAGE_FINALIZATION_FAILED"
        assert provider.submit_count == 1
        assert job.result is None or not job.result.artifacts
    finally:
        manager.close()


def test_total_decoded_pixels_cap_rejects_large_animation() -> None:
    content = big_pixels_gif_bytes()
    with pytest.raises(AnimationTooLargeError):
        prepare_animated_gif(content)
    # Граница подтверждается и явным узким лимитом на дешёвой фикстуре.
    with pytest.raises(AnimationTooLargeError):
        prepare_animated_gif(animated_gif_bytes(), max_frames=2, max_total_pixels=100)


def test_non_gif_bytes_are_refused_typed() -> None:
    """Не-GIF контейнер получает типизированный отказ, а не молчаливую подмену."""
    raster = BytesIO()
    Image.new("RGB", (3, 2), "red").save(raster, format="PNG")
    with pytest.raises(UnsupportedAnimationError):
        prepare_animated_gif(raster.getvalue())


def test_keep_original_preserves_original_animation(tmp_path: Path) -> None:
    content = animated_gif_bytes()
    job, provider, artifacts, repository, manager = run_generate(
        tmp_path, content, gif_request(), keep_original=True
    )
    try:
        assert job.status is JobStatus.COMPLETED
        saved = job.result.artifacts
        assert [artifact.role.value for artifact in saved] == ["original", "final"]
        for artifact in saved:
            assert artifact.mime_type == GIF_MIME_TYPE
            assert str(artifact.local_path).endswith(".gif")
            assert artifact.sha256 == hashlib.sha256(content).hexdigest()
            assert artifact.metadata["frames"] == 2
            frames, durations, loop, pixels = reopen_animation(artifacts.resolve_path(artifact))
            assert (frames, durations, loop) == (2, (120, 340), 0)
            assert pixels[0] != pixels[-1]
    finally:
        manager.close()


def test_absent_native_policy_does_not_silently_accept_gif(tmp_path: Path) -> None:
    """Отсутствие `--native-format` ≠ явное значение: гифка без политики не публикуется."""
    content = animated_gif_bytes()
    job, provider, artifacts, repository, manager = run_generate(
        tmp_path, content, gif_request(native=False)
    )
    try:
        assert job.status is JobStatus.FAILED
        assert job.error is not None and job.error.code == "IMAGE_FINALIZATION_FAILED"
        assert provider.submit_count == 1
        assert job.result is None or not job.result.artifacts
    finally:
        manager.close()
