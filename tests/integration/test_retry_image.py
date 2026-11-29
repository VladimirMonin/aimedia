"""Card C4: retry как application operation с сохранением execution intent.

Реальные application operations (`execute_image`/`retry_image`), реальные SQLite,
managed inputs и файловая публикация; подменяется только внешний provider
(`tests/support/fake_provider.py`). Новый Job наследует request, проверенные
managed inputs и локальные output options, но не remote ref/cost/usage/
artifacts/status/error исходного Job.
"""

from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_provider import FakeImageProvider, FakeScenario
from PIL import Image

from aimedia.application.execution import (
    ImageOutputOptions,
    ImageServices,
    PreparedImage,
    execute_image,
    read_output_options,
    retry_image,
)
from aimedia.application.inputs.prepare import snapshot_reference_images
from aimedia.application.prompts.compile import PromptCompiler, inline_source
from aimedia.application.single_image import ImageExecutionSetup
from aimedia.artifacts.inputs import LocalManagedInputStorage
from aimedia.artifacts.storage import PillowArtifactStorage
from aimedia.domain.artifacts import ArtifactKind, ArtifactRole, RemoteArtifact
from aimedia.domain.costs import Cost, Usage
from aimedia.domain.errors import InvalidParameterValueError
from aimedia.domain.job import Job
from aimedia.domain.ports import ProviderResult
from aimedia.domain.refs import ModelRef, ProviderModelBinding, ProviderRef
from aimedia.domain.requests import FinalFormat, ImageGenerationRequest, JobKind
from aimedia.domain.state import JobStatus
from aimedia.storage import PeeweeJobRepository, open_database
from aimedia.storage.ownership import claim_job

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
PROVIDER_ID = "fake"


def png_bytes(color: str = "red") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (3, 2), color).save(out, format="PNG")
    return out.getvalue()


class RetryProvider(FakeImageProvider):
    """Async fake с собственным ref на submit; стоимость попытки задаётся явно."""

    def __init__(self) -> None:
        super().__init__(FakeScenario.PENDING, pending_polls=0, provider_id=PROVIDER_ID)
        self.cost_amount = "4.00"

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
            cost=Cost(amount=self.cost_amount, currency="RUB"),
        )


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "data"
        self.root.mkdir()
        self.manager = open_database(self.root / "database.sqlite3")
        self.repo = PeeweeJobRepository(self.manager)
        self.inputs = LocalManagedInputStorage(data_root=self.root)
        self.artifacts = PillowArtifactStorage(data_root=self.root)
        self.provider = RetryProvider()

    def close(self) -> None:
        self.manager.close()

    def prepare(self, request: ImageGenerationRequest, base_name: str | None = None):
        return ImageExecutionSetup(
            binding=ProviderModelBinding(
                provider_id=request.provider.id, remote_model_id="synthetic/image"
            ),
            gateway=self.provider,
        )

    async def download(self, artifact: RemoteArtifact) -> bytes:
        return png_bytes()

    def services(self) -> ImageServices:
        return ImageServices(
            repository=self.repo,
            inputs=self.inputs,
            artifacts=self.artifacts,
            prepare=self.prepare,
            sync_gateway=lambda job: self.provider,
            download=self.download,
            claim=lambda job_id: claim_job(self.root, job_id),
        )


def make_prepared(tmp_path: Path, *, references: bool, final_format: FinalFormat | None = None):
    prompt = PromptCompiler().compile([inline_source("robot")])
    snapshots = ()
    if references:
        source = tmp_path / "ref.png"
        source.write_bytes(png_bytes())
        snapshots = tuple(snapshot_reference_images([source]))
    request = ImageGenerationRequest(
        provider=ProviderRef(id=PROVIDER_ID),
        model=ModelRef(id="synthetic-image"),
        prompt=prompt.compiled,
        images=[snapshot.ref for snapshot in snapshots],
        final_format=final_format,
    )
    return PreparedImage(request, snapshots, prompt.sources)


def request_intent(request: ImageGenerationRequest) -> ImageGenerationRequest:
    """Request без локаторов managed-копий: сам intent и provenance источников."""
    data = request.model_dump()
    for ref in data["images"]:
        ref["managed_path"] = None
    return ImageGenerationRequest.model_validate(data)


def test_retry_preserves_execution_output_intent(tmp_path: Path) -> None:
    """GWT: out/name/keep-original и формат переживают retry; invalid — отказ до попытки."""
    rig = Rig(tmp_path)
    try:
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        prepared = make_prepared(tmp_path, references=False, final_format=FinalFormat.WEBP)
        original = asyncio.run(
            execute_image(
                prepared,
                rig.services(),
                output_dir=out_dir,
                base_name="portrait",
                keep_original=True,
                poll_interval=0.01,
                wait_timeout=5.0,
            )
        )
        assert original.status is JobStatus.COMPLETED
        assert {path.name for path in out_dir.iterdir()} == {
            "portrait.webp",
            "portrait_original.png",
        }
        before = {path.name: path.read_bytes() for path in out_dir.iterdir()}
        rig.provider.cost_amount = "7.00"
        retried = asyncio.run(
            retry_image(original.id, rig.services(), poll_interval=0.01, wait_timeout=5.0)
        )
        assert retried.id != original.id
        assert retried.relation is not None
        assert retried.relation.parent_job_id == original.id
        assert read_output_options(retried) == ImageOutputOptions(
            directory=out_dir, base_name="portrait", keep_original=True
        )
        assert retried.request == original.request
        assert [
            artifact.role for artifact in (retried.result.artifacts if retried.result else ())
        ] == [
            ArtifactRole.ORIGINAL,
            ArtifactRole.FINAL,
        ]
        # Занятое имя получает no-clobber suffix; исходные файлы и Job не тронуты.
        after = {path.name: path.read_bytes() for path in out_dir.iterdir()}
        assert set(after) == {
            "portrait.webp",
            "portrait_original.png",
            "portrait_002.webp",
            "portrait_original_002.png",
        }
        assert after["portrait.webp"] == before["portrait.webp"]
        assert after["portrait_original.png"] == before["portrait_original.png"]
        assert original.cost == Cost(amount="4.00", currency="RUB")
        assert retried.cost == Cost(amount="7.00", currency="RUB")
        assert retried.error is None and retried.status is JobStatus.COMPLETED
        assert rig.repo.get(original.id) == original
        assert rig.provider.submit_count == 2

        # Present-but-invalid metadata: безопасный отказ до создания новой попытки.
        jobs_before = list(rig.repo.list_recent(limit=100))
        for corrupted_output in (
            {"directory": None, "base_name": "portrait", "keep_original": "false"},
            {"directory": "relative/out", "base_name": None, "keep_original": False},
            {"directory": None, "base_name": 17, "keep_original": False},
        ):
            corrupted = Job.model_validate(
                {
                    **original.model_dump(),
                    "result": {
                        **(original.result.model_dump() if original.result else {}),
                        "metadata": {"output": corrupted_output},
                    },
                }
            )
            saved = rig.repo.save(corrupted)
            with pytest.raises(InvalidParameterValueError):
                read_output_options(saved)
            with pytest.raises(InvalidParameterValueError):
                asyncio.run(retry_image(saved.id, rig.services()))
            rig.repo.save(original)
        assert rig.provider.submit_count == 2
        assert list(rig.repo.list_recent(limit=100)) == jobs_before
    finally:
        rig.close()


def test_retry_uses_new_managed_inputs_and_clean_result(tmp_path: Path) -> None:
    """GWT: новые managed копии из проверенных bytes; исходник и старые факты не участвуют."""
    rig = Rig(tmp_path)
    try:
        source = tmp_path / "ref.png"
        prepared = make_prepared(tmp_path, references=True)
        original = asyncio.run(
            execute_image(prepared, rig.services(), poll_interval=0.01, wait_timeout=5.0)
        )
        assert original.status is JobStatus.COMPLETED
        first_copy = original.inputs[0].managed_path
        assert first_copy is not None
        original_bytes = rig.inputs.resolve_path(original.inputs[0]).read_bytes()
        # Исходник изменён: retry обязан брать bytes проверенной managed копии.
        source.write_bytes(png_bytes("blue"))
        rig.provider.cost_amount = "7.00"
        retried = asyncio.run(
            retry_image(original.id, rig.services(), poll_interval=0.01, wait_timeout=5.0)
        )
        assert retried.inputs[0].managed_path != first_copy
        assert rig.inputs.resolve_path(retried.inputs[0]).read_bytes() == original_bytes
        # Переносится тот же request с тем же provenance; managed-локаторы — новые копии.
        assert request_intent(retried.request) == request_intent(original.request)
        assert retried.request.images[0].path == original.request.images[0].path
        assert retried.cost == Cost(amount="7.00", currency="RUB")
        assert retried.usage is not None
        assert retried.error is None and retried.status is JobStatus.COMPLETED
        old_paths = {
            artifact.local_path
            for artifact in (original.result.artifacts if original.result else ())
        }
        new_paths = {
            artifact.local_path for artifact in (retried.result.artifacts if retried.result else ())
        }
        assert old_paths and new_paths and old_paths.isdisjoint(new_paths)
        assert rig.repo.get(original.id) == original
        assert rig.provider.submit_count == 2

        # Недоступная managed копия не восстанавливается из исходника.
        rig.inputs.resolve_path(original.inputs[0]).unlink()
        jobs_before = list(rig.repo.list_recent(limit=100))
        with pytest.raises(ValueError):
            asyncio.run(retry_image(original.id, rig.services()))
        assert rig.provider.submit_count == 2
        assert list(rig.repo.list_recent(limit=100)) == jobs_before
        assert rig.repo.get(original.id) == original
        assert source.read_bytes() == png_bytes("blue")
    finally:
        rig.close()


def test_legacy_retry_output_defaults_are_explicit(tmp_path: Path) -> None:
    """GWT: legacy без output metadata — явные defaults; строка "false" не становится True."""
    rig = Rig(tmp_path)
    try:
        prompt = PromptCompiler().compile([inline_source("robot")])
        request = ImageGenerationRequest(
            provider=ProviderRef(id=PROVIDER_ID),
            model=ModelRef(id="synthetic-image"),
            prompt=prompt.compiled,
            images=[],
        )
        legacy = rig.repo.save(
            Job(
                kind=JobKind.IMAGE_GENERATE,
                provider=request.provider,
                model=request.model,
                request=request,
                inputs=[],
                prompt_sources=list(prompt.sources),
                compiled_prompt=request.prompt,
                created_at=NOW,
            )
        )
        assert legacy.result is None
        assert read_output_options(legacy) == ImageOutputOptions(None, None, False)
        retried = asyncio.run(
            retry_image(legacy.id, rig.services(), poll_interval=0.01, wait_timeout=5.0)
        )
        assert retried.status is JobStatus.COMPLETED
        assert read_output_options(retried) == ImageOutputOptions(None, None, False)
        finals = [artifact for artifact in (retried.result.artifacts if retried.result else ())]
        assert [artifact.role for artifact in finals] == [ArtifactRole.FINAL]
        assert finals[0].local_path.parts == ("outputs", str(retried.id), "result.png")

        # Present-but-invalid bool: отказ, а не тихий coercion строки в True.
        jobs_before = list(rig.repo.list_recent(limit=100))
        submits = rig.provider.submit_count
        coerced = rig.repo.save(
            Job.model_validate(
                {
                    **legacy.model_dump(),
                    "result": {"metadata": {"output": {"keep_original": "false"}}},
                }
            )
        )
        with pytest.raises(InvalidParameterValueError):
            read_output_options(coerced)
        with pytest.raises(InvalidParameterValueError):
            asyncio.run(retry_image(coerced.id, rig.services()))
        rig.repo.save(legacy)
        assert rig.provider.submit_count == submits
        assert list(rig.repo.list_recent(limit=100)) == jobs_before
    finally:
        rig.close()
