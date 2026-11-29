"""Public storage failures use one safe JSON envelope and exit 8, not INTERNAL."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from peewee import OperationalError, ProgrammingError, SqliteDatabase
from typer.testing import CliRunner

from aimedia.cli.app import app
from aimedia.storage import PeeweeJobRepository, open_database


@pytest.fixture
def isolated_argv(tmp_path):
    return ["--config", str(tmp_path / "missing.toml"), "--data-dir", str(tmp_path / "data")]


def storage_failure(argv):
    result = CliRunner().invoke(app, [*argv, "--json"])
    assert result.exit_code == 8, (result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert not payload["ok"] and payload["error"]["code"] == "DATABASE_ERROR"
    assert "backend_canary" not in result.stdout + result.stderr


def test_public_history_directory_database_leaf_is_storage_error(tmp_path, isolated_argv):
    (tmp_path / "data" / "database.sqlite3").mkdir(parents=True)
    storage_failure([*isolated_argv, "jobs", "recent"])


def test_public_history_expected_connect_failure_is_storage_error(monkeypatch, isolated_argv):
    def fail(*args, **kwargs):
        raise OperationalError("backend_canary: permission denied")

    monkeypatch.setattr(SqliteDatabase, "connect", fail)
    storage_failure([*isolated_argv, "jobs", "recent"])


def test_public_history_expected_search_failure_is_storage_error(monkeypatch, isolated_argv):
    execute = SqliteDatabase.execute_sql

    def fail_search(self, sql, *args, **kwargs):
        if "jobs_fts MATCH" in sql:
            raise OperationalError("backend_canary: disk read failure")
        return execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(SqliteDatabase, "execute_sql", fail_search)
    storage_failure([*isolated_argv, "jobs", "search", "robot"])


@pytest.mark.parametrize("error_type", [TypeError, ProgrammingError])
def test_public_history_unexpected_backend_bug_is_not_disguised_as_storage(
    monkeypatch, isolated_argv, error_type
):
    def fail(*args, **kwargs):
        raise error_type("backend_canary: programming bug")

    monkeypatch.setattr(SqliteDatabase, "connect", fail)
    result = CliRunner().invoke(app, [*isolated_argv, "jobs", "recent", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "INTERNAL_ERROR"
    assert "backend_canary" not in result.stdout + result.stderr


def test_public_history_corrupt_database_is_storage_error_without_cleanup(tmp_path, isolated_argv):
    root = tmp_path / "data"
    root.mkdir()
    leaf = root / "database.sqlite3"
    content = b"not a SQLite database; disposable bytes"
    leaf.write_bytes(content)
    storage_failure([*isolated_argv, "jobs", "recent"])
    assert leaf.read_bytes() == content


# Карточка C2: реальный disposable Job, SQLite, managed-копия и артефакт —
# без подмены show/resolve_path фиктивным готовым ответом.
def _seed_completed_job_with_copies(tmp_path: Path) -> dict[str, object]:
    from image_fixtures import png_bytes

    from aimedia.application.inputs import snapshot_reference_images
    from aimedia.artifacts.inputs import LocalManagedInputStorage
    from aimedia.artifacts.storage import PillowArtifactStorage
    from aimedia.domain.inputs import CompiledPrompt
    from aimedia.domain.job import Job, JobResult
    from aimedia.domain.refs import ModelRef, ProviderRef
    from aimedia.domain.requests import ImageGenerationRequest, JobKind
    from aimedia.domain.state import JobStatus

    root = tmp_path / "data"
    root.mkdir(parents=True)
    source = tmp_path / "ref.png"
    source.write_bytes(png_bytes())
    snapshots = snapshot_reference_images([source])
    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="seed-history-model"),
        prompt=CompiledPrompt(text="seed robot", source_count=1),
        images=[snapshots[0].ref],
    )
    with open_database(root / "database.sqlite3") as manager:
        repository = PeeweeJobRepository(manager)
        copied = LocalManagedInputStorage(data_root=root).save(
            job_id=1, ref=snapshots[0].ref, content=snapshots[0].content
        )
        artifact = PillowArtifactStorage(data_root=root).save(job_id=1, content=png_bytes())
        job = repository.save(
            Job(
                kind=JobKind.IMAGE_GENERATE,
                status=JobStatus.COMPLETED,
                provider=request.provider,
                model=request.model,
                request=request,
                inputs=[copied],
                compiled_prompt=request.prompt,
                result=JobResult(artifacts=(artifact,)),
                created_at=datetime(2026, 11, 29, tzinfo=UTC),
                completed_at=datetime(2026, 11, 29, tzinfo=UTC),
            )
        )
        return {
            "job_id": job.id,
            "copy": root / copied.managed_path,
            "copy_dir": root / "inputs" / str(job.id),
            "artifact": root / artifact.local_path,
            "content": snapshots[0].content,
        }


def _show_payload(argv: list[str]) -> dict[str, object]:
    result = CliRunner().invoke(app, [*argv, "--json"])
    assert result.exit_code == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def test_show_survives_missing_managed_input(tmp_path, isolated_argv):
    seeded = _seed_completed_job_with_copies(tmp_path)
    Path(seeded["copy"]).unlink()
    payload = _show_payload([*isolated_argv, "jobs", "show", str(seeded["job_id"])])
    assert payload["ok"]
    data = payload["data"]
    # Весь сохранённый snapshot остаётся: one row помечена, не выброшена.
    assert data["status"] == "completed"
    assert data["inputs"][0]["sha256"] is not None
    assert data["inputs"][0]["managed_path"] == "inputs/1/0.png"
    row = data["managed_inputs"][0]
    assert row["position"] == 0 and row["availability"] == "missing" and row["reason"] is None
    artifact_row = data["artifact_files"][0]
    assert artifact_row["exists"] is True and artifact_row["availability"] is None
    # Recent/search/costs остаются доступными при пропавшей копии.
    recent = _show_payload([*isolated_argv, "jobs", "recent"])
    assert recent["data"][0]["id"] == data["id"]
    found = _show_payload([*isolated_argv, "jobs", "search", "robot"])
    assert [item["id"] for item in found["data"]] == [data["id"]]
    costs = _show_payload([*isolated_argv, "jobs", "costs"])
    assert costs["ok"]


def test_show_reports_corrupt_input_without_losing_snapshot(tmp_path, isolated_argv):
    seeded = _seed_completed_job_with_copies(tmp_path)
    content = bytearray(seeded["content"])
    content[60] ^= 0xFF
    Path(seeded["copy"]).write_bytes(bytes(content))
    saved_sha = None
    with open_database(tmp_path / "data" / "database.sqlite3") as manager:
        saved_sha = PeeweeJobRepository(manager).get(seeded["job_id"]).inputs[0].sha256
    payload = _show_payload([*isolated_argv, "jobs", "show", str(seeded["job_id"])])
    row = payload["data"]["managed_inputs"][0]
    assert row["availability"] == "invalid"
    assert row["reason"] == "hash_mismatch"
    # Старый сохранённый SHA остаётся в snapshot.
    assert payload["data"]["inputs"][0]["sha256"] == saved_sha


def test_show_marks_unreadable_copy_as_unreadable_not_missing(tmp_path, isolated_argv, monkeypatch):
    seeded = _seed_completed_job_with_copies(tmp_path)
    copy = Path(seeded["copy"])
    real_open = Path.open

    def permission_fault(self, *args, **kwargs):
        # Точечный permission fault: единственный легально подменяемый случай (C2).
        if self == copy:
            raise PermissionError(13, "Access is denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", permission_fault)
    payload = _show_payload([*isolated_argv, "jobs", "show", str(seeded["job_id"])])
    row = payload["data"]["managed_inputs"][0]
    assert row["availability"] == "unreadable"
    assert row["reason"] == "read_failed"
    # Недоступное не объявляется отсутствующим; сама история не сломана.
    assert row["path"] == str(copy)
    assert payload["data"]["status"] == "completed"
    assert payload["data"]["inputs"][0]["sha256"] is not None


def test_show_does_not_follow_unsafe_locator(tmp_path, isolated_argv):
    seeded = _seed_completed_job_with_copies(tmp_path)
    saved_sha = None
    with open_database(tmp_path / "data" / "database.sqlite3") as manager:
        saved_sha = PeeweeJobRepository(manager).get(seeded["job_id"]).inputs[0].sha256
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "target.png").write_bytes(b"redirect-target-canary")
    copy_dir = Path(seeded["copy_dir"])
    Path(seeded["copy"]).unlink()
    copy_dir.rmdir()
    try:
        copy_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory symlinks unavailable: {exc}")
    payload = _show_payload([*isolated_argv, "jobs", "show", str(seeded["job_id"])])
    row = payload["data"]["managed_inputs"][0]
    # Redirect отклоняется типизированно: путь не рекламируется, target не читается.
    assert row["availability"] == "invalid" and row["reason"] == "unsafe_path"
    assert row["path"] is None
    # Snapshot входа не переписан bytes прочитанного target.
    assert payload["data"]["inputs"][0]["sha256"] == saved_sha
    artifact_row = payload["data"]["artifact_files"][0]
    assert artifact_row["path"] is not None and artifact_row["exists"] is True
