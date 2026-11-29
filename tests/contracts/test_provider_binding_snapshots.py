"""M1: сохранённый route Job и конверт request_json v2 поверх существующей истории.

Проверяемые опасности карты M1: flat-история читается без Registry; snapshot v2
живёт в существующем `request_json` (без новой SQL-колонки) и возвращает
`Job.request` прежним request DTO; неизвестная версия snapshot — типизированная
storage-ошибка без потери строки; GET recovery использует записанные IDs и
документированную operation `media`, а не текущий каталог; `resolved_binding`
несёт ровно четыре идентификатора маршрута — без credentials, base URL, raw wire
JSON и capabilities dump.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from aimedia.bootstrap import LocalApplication
from aimedia.config import Settings
from aimedia.domain import (
    CompiledPrompt,
    ImageGenerationRequest,
    Job,
    JobKind,
    JobStatus,
    ModelRef,
    ProviderJobState,
    ProviderRef,
    RemoteJobRef,
    RemoteOperation,
)
from aimedia.domain.refs import ResolvedBinding
from aimedia.registry import UnknownModelError
from aimedia.storage import PeeweeJobRepository, UnknownRequestSnapshotVersionError, open_database

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
CANARY = "snapshot_canary_not_a_real_credential"


def _request() -> ImageGenerationRequest:
    return ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-snapshot-model"),
        prompt=CompiledPrompt(text="synthetic robot", source_count=1),
    )


def _job(**overrides: object) -> Job:
    payload: dict[str, object] = {
        "kind": JobKind.IMAGE_GENERATE,
        "provider": ProviderRef(id="polza"),
        "model": ModelRef(id="synthetic-snapshot-model"),
        "remote_model_id": "synthetic/snapshot",
        "request": _request(),
        "created_at": NOW,
    }
    payload.update(overrides)
    return Job(**payload)  # type: ignore[arg-type]


def _flat_request_json(job: Job) -> str:
    """Исторический flat request_json одной записи (до конверта M1)."""
    return json.dumps(
        job.request.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _set_request_json(manager, job_id: int, text: str) -> None:
    manager.database.execute_sql("UPDATE jobs SET request_json = ? WHERE id = ?", (text, job_id))


def test_resolved_binding_carries_only_route_identifiers() -> None:
    """Snapshot route: только provider_id, remote_model_id, api_family, upstream."""
    binding = ResolvedBinding(
        provider_id="polza",
        remote_model_id="openai/gpt-5.4-image-2",
        api_family="polza-media-v1",
        upstream="mie",
    )
    assert json.loads(binding.model_dump_json()) == {
        "provider_id": "polza",
        "remote_model_id": "openai/gpt-5.4-image-2",
        "api_family": "polza-media-v1",
        "upstream": "mie",
    }
    for forbidden in ("api_key", "base_url", "wire", "capabilities", "credentials"):
        with pytest.raises(ValueError):
            ResolvedBinding.model_validate(
                {
                    "provider_id": "polza",
                    "remote_model_id": "synthetic/snapshot",
                    forbidden: CANARY,
                }
            )


def test_v2_envelope_keeps_request_dto_and_resolved_binding(tmp_path) -> None:
    """Конверт `{"snapshot_version":2,...}` пишется в существующий request_json."""
    manager = open_database(tmp_path / "database.sqlite3")
    try:
        repository = PeeweeJobRepository(manager)
        binding = ResolvedBinding(
            provider_id="polza",
            remote_model_id="synthetic/snapshot",
            api_family="polza-media-v1",
            upstream="mie",
        )
        saved = repository.save(_job(resolved_binding=binding))
        assert saved.id is not None
        row = manager.database.execute_sql(
            "SELECT request_json FROM jobs WHERE id = ?", (saved.id,)
        ).fetchone()
        envelope = json.loads(row[0])
        assert envelope["snapshot_version"] == 2
        assert envelope["resolved_binding"] == json.loads(binding.model_dump_json())
        # Публичный Job.request — прежний request DTO, а не конверт.
        read_back = repository.get(saved.id)
        assert isinstance(read_back.request, ImageGenerationRequest)
        assert read_back.request == _request()
        assert read_back.resolved_binding == binding
    finally:
        manager.close()


def test_flat_history_request_reads_with_absent_binding(tmp_path) -> None:
    """Исторический flat request читается; отсутствующие поля snapshot — `None`."""
    manager = open_database(tmp_path / "database.sqlite3")
    try:
        repository = PeeweeJobRepository(manager)
        saved = repository.save(_job(resolved_binding=None))
        assert saved.id is not None
        _set_request_json(manager, saved.id, _flat_request_json(saved))
        read_back = repository.get(saved.id)
        assert read_back is not None
        assert read_back.request == _request()
        assert read_back.resolved_binding is None
    finally:
        manager.close()


def test_unknown_snapshot_version_is_typed_error_and_keeps_row(tmp_path) -> None:
    """Неизвестная версия snapshot — понятная storage-ошибка; строка не теряется."""
    manager = open_database(tmp_path / "database.sqlite3")
    try:
        repository = PeeweeJobRepository(manager)
        saved = repository.save(_job())
        assert saved.id is not None
        unknown = json.dumps(
            {"snapshot_version": 3, "request": {"future": CANARY}, "resolved_binding": None},
            ensure_ascii=False,
        )
        _set_request_json(manager, saved.id, unknown)
        with pytest.raises(UnknownRequestSnapshotVersionError):
            repository.get(saved.id)
        # Данные не переписаны и не удалены: прежний документ на месте.
        row = manager.database.execute_sql(
            "SELECT request_json FROM jobs WHERE id = ?", (saved.id,)
        ).fetchone()
        assert json.loads(row[0])["snapshot_version"] == 3
    finally:
        manager.close()


def test_get_recovery_uses_recorded_remote_ids_without_current_catalog(
    tmp_path, monkeypatch
) -> None:
    """GET recovery — по записанным IDs и operation `media`, без текущего каталога."""
    monkeypatch.setenv("SYNTHETIC_SNAPSHOT_KEY_ENV", "synthetic_snapshot_canary_key")
    settings = Settings(data_dir=tmp_path / "data", polza_api_key_env="SYNTHETIC_SNAPSHOT_KEY_ENV")
    app = LocalApplication(settings)
    try:
        repository = app.history()
        job = repository.save(
            _job(
                status=JobStatus.SUBMITTED,
                submitted_at=NOW,
                remote_ref=RemoteJobRef(
                    provider_id="polza",
                    remote_job_id="synthetic_removed_1",
                    operation=RemoteOperation.MEDIA,
                ),
            )
        )
        # Каталог не содержит записанной модели: resolver отказывает.
        with pytest.raises(UnknownModelError):
            app.resolver.resolve("synthetic-snapshot-model", "polza")
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                200,
                json={
                    "id": "synthetic_removed_1",
                    "object": "media.generation",
                    "status": "pending",
                },
            )

        async def run() -> ProviderJobState:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                gateway = app.sync_gateway(job, client)
                return await gateway.get_status(job.remote_ref)

        state = asyncio.run(run())
        assert isinstance(state, ProviderJobState)
        assert len(calls) == 1
        assert calls[0].method == "GET"
        assert calls[0].url.path.endswith("/media/synthetic_removed_1")
    finally:
        app.close()
