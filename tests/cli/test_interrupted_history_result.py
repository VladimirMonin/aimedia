"""Ветка `confirmed=True` `interrupted_history_result`: подтверждённый снимок истории.

Регрессия T2: прерванный запуск, чей снимок совпал с фактической историей,
сохраняет прежний публичный результат прерывания (details пустые) и **не**
печатает ложное `history_confirmed:false`; несовпавший снимок остаётся на
прежней ветке с `unconfirmed_execution`. Обе ветки — exit 130, без traceback.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import typer

from aimedia.bootstrap import LocalApplication
from aimedia.cli.commands import interrupted_history_result
from aimedia.config import Settings
from aimedia.domain.errors import JobError
from aimedia.domain.inputs import CompiledPrompt
from aimedia.domain.job import Job
from aimedia.domain.refs import ModelRef, ProviderRef
from aimedia.domain.requests import ImageGenerationRequest, JobKind
from aimedia.domain.state import JobStatus


@pytest.fixture
def application(tmp_path):
    settings = Settings.load(
        cli_overrides={"data_dir": tmp_path / "data"},
        config_file=tmp_path / "missing.toml",
    )
    local = LocalApplication(settings)
    try:
        yield local
    finally:
        local.close()


def saved_failed_job(local: LocalApplication) -> Job:
    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="qwen-image-2-1"),
        prompt=CompiledPrompt(text="robot", source_count=1),
    )
    job = Job(
        kind=JobKind.IMAGE_GENERATE,
        status=JobStatus.FAILED,
        provider=request.provider,
        model=request.model,
        request=request,
        compiled_prompt=request.prompt,
        error=JobError(code="REMOTE_GENERATION_FAILED", message="failed write canary"),
        created_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
        completed_at=datetime(2026, 11, 29, 12, 1, tzinfo=UTC),
    )
    return local.history().save(job)


def test_confirmed_snapshot_keeps_public_interrupt_result(application, capsys):
    """Совпадение снимка с историей: подтверждённая запись, без ложного `history_confirmed`."""
    saved = saved_failed_job(application)
    snapshot = application.history().get(saved.id)
    ctx = SimpleNamespace(obj={"application": application, "as_json": True, "emitted": False})

    with pytest.raises(typer.Exit) as exit_info:
        interrupted_history_result(ctx, snapshot)

    assert exit_info.value.exit_code == 130
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": False,
        "error": {
            "code": "JOB_WAIT_INTERRUPTED",
            "message": "Локальное ожидание прервано; remote cancel не отправлен",
            "details": {},
        },
    }
    assert "history_confirmed" not in json.dumps(payload, ensure_ascii=False)
    assert "unconfirmed_execution" not in json.dumps(payload, ensure_ascii=False)
    assert ctx.obj["emitted"] is True
    assert ctx.obj["error_code"] == "JOB_WAIT_INTERRUPTED"


def test_unconfirmed_snapshot_marks_history_unconfirmed(application, capsys):
    """Несовпавший снимок остаётся на прежней ветке с `history_confirmed:false`."""
    saved = saved_failed_job(application)
    snapshot = application.history().get(saved.id)
    drifted = snapshot.model_copy(update={"created_at": snapshot.created_at + timedelta(seconds=5)})
    ctx = SimpleNamespace(obj={"application": application, "as_json": True, "emitted": False})

    with pytest.raises(typer.Exit) as exit_info:
        interrupted_history_result(ctx, drifted)

    assert exit_info.value.exit_code == 130
    payload = json.loads(capsys.readouterr().out)
    error = payload["error"]
    assert error["code"] == "JOB_WAIT_INTERRUPTED"
    unconfirmed = error["details"]["unconfirmed_execution"]
    assert unconfirmed["history_confirmed"] is False
    assert unconfirmed["status"] == "failed"
