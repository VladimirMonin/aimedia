"""Offline-тесты логики `scripts/smoke_installed.py`: шаги, энвелопы, чек-лист.

Реальная установка wheel/venv здесь не выполняется: проверяется замороженный
чек-лист шагов, формат checksums `<hash>  *<name>`, разбор JSON-энвелопов,
сканирование members архивов, изоляция окружения и argv-чек-лист установленных
команд (явные config/data каталоги, все 12 записей и все help-темы из
замороженного контракта). Отдельно — negative-сценарий каскада: отказ раннего
шага помечает зависимые шаги без traceback, report.json пишется всегда.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "release" / "expected_cli_contract.json"
)


def _load_smoke_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "smoke_installed", REPO_ROOT / "scripts" / "smoke_installed.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["smoke_installed"] = module
    spec.loader.exec_module(module)
    return module


smoke = _load_smoke_module()


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def test_smoke_steps_frozen_checklist() -> None:
    """Чек-лист шагов заморожен и покрывает все группы приёмки."""
    assert smoke.SMOKE_STEPS == (
        "verify-assets",
        "archive-members",
        "create-venv",
        "install-wheel",
        "installed-metadata",
        "cli-version",
        "cli-help",
        "cli-help-topics",
        "cli-models",
        "cli-providers",
        "cli-config",
        "cli-history-empty",
        "cli-invalid-input",
        "cli-gif-help",
        "provenance-checksums",
    )


def test_checksum_line_and_checksums_file_format(tmp_path: Path) -> None:
    """Формат provenance: `<hash>  *<name>` (SHA256SUMS), без изменений."""
    digest = "a" * 64
    line = smoke.checksum_line("aimedia-0.2.0-py3-none-any.whl", digest)
    assert line == f"{digest}  *aimedia-0.2.0-py3-none-any.whl"
    target = tmp_path / "SHA256SUMS"
    smoke.write_checksums(
        target,
        [
            ("aimedia-0.2.0-py3-none-any.whl", digest),
            ("aimedia-0.2.0.tar.gz", "b" * 64),
        ],
    )
    lines = target.read_text(encoding="utf-8").splitlines()
    assert lines == [
        f"{digest}  *aimedia-0.2.0-py3-none-any.whl",
        f"{'b' * 64}  *aimedia-0.2.0.tar.gz",
    ]
    parsed = smoke.parse_checksums("\n".join(lines) + "\n")
    assert parsed == {
        "aimedia-0.2.0-py3-none-any.whl": digest,
        "aimedia-0.2.0.tar.gz": "b" * 64,
    }


def test_parse_envelope_accepts_one_json_document_only() -> None:
    assert smoke.parse_envelope('{"ok": true, "data": {"version": "0.2.0"}}') == {
        "ok": True,
        "data": {"version": "0.2.0"},
    }
    for noise in (
        "просто текст",
        '{"ok": true}\n{"ok": true}',
        "[1, 2]",
        '{"ok": true} хвост',
    ):
        with pytest.raises(smoke.SmokeFailure):
            smoke.parse_envelope(noise)


def test_envelope_errors_check_success_and_error_shapes() -> None:
    ok_payload = {"ok": True, "data": {"version": "0.2.0"}}
    assert smoke.envelope_errors(ok_payload, ok=True) == []
    error_payload = {
        "ok": False,
        "error": {"code": "INVALID_PARAMETER_VALUE", "message": "x", "details": {}},
    }
    assert smoke.envelope_errors(error_payload, ok=False, code="INVALID_PARAMETER_VALUE") == []
    assert smoke.envelope_errors(error_payload, ok=False, code="UNKNOWN_MODEL") != []
    assert smoke.envelope_errors(error_payload, ok=True) != []
    assert smoke.envelope_errors({"ok": True, "error": {"code": "x"}}, ok=True) != []
    assert smoke.envelope_errors({"data": {}}, ok=True) != []
    broken = {"ok": False, "error": {"code": "X", "message": "m"}}
    assert smoke.envelope_errors(broken, ok=False, code="X") != []
    broken_details = {
        "ok": False,
        "error": {"code": "X", "message": "m", "details": []},
    }
    assert smoke.envelope_errors(broken_details, ok=False, code="X") != []


def test_forbidden_archive_members_flag_env_db_and_private_dirs() -> None:
    assert smoke.forbidden_member_reason("aimedia/config.py", wheel=True) is None
    assert (
        smoke.forbidden_member_reason("aimedia/registry/data/qwen-image-3.yaml", wheel=True) is None
    )
    assert smoke.forbidden_member_reason("aimedia-0.2.0.dist-info/METADATA", wheel=True) is None
    # Секреты и БД не входят ни в один архив.
    assert smoke.forbidden_member_reason(".env", wheel=False) is not None
    assert smoke.forbidden_member_reason("aimedia-0.2.0/.env", wheel=False) is not None
    assert smoke.forbidden_member_reason("aimedia-0.2.0/data.sqlite3", wheel=False) is not None
    assert smoke.forbidden_member_reason("aimedia/history.db", wheel=True) is not None
    assert (
        smoke.forbidden_member_reason("aimedia/__pycache__/config.cpython-312.pyc", wheel=True)
        is not None
    )
    # Приватные каталоги агентов/истории и верхнеуровневый artifacts — лишнее.
    for member in (
        "aimedia-0.2.0/.pi/state.json",
        "aimedia-0.2.0/.serena/project.yml",
        "aimedia-0.2.0/retrospectives/r.md",
        "aimedia-0.2.0/aimedia-api-spike-r0/evidence.json",
        "aimedia-0.2.0/artifacts/quality/summary.json",
    ):
        assert smoke.forbidden_member_reason(member, wheel=False) is not None, member
    # Корневой публичный шаблон разрешён, шаблоны вложенные — нет.
    assert smoke.forbidden_member_reason("aimedia-0.2.0/.env.example", wheel=False) is None
    assert smoke.forbidden_member_reason("templates/.env.example", wheel=False) is not None
    # В wheel не входят чужие деревья; в sdist исходники/тесты/доки допустимы.
    assert smoke.forbidden_member_reason("tests/unit/test_settings.py", wheel=True) is not None
    assert smoke.forbidden_member_reason("docs/plans/README.md", wheel=True) is not None
    assert (
        smoke.forbidden_member_reason("aimedia-0.2.0/tests/unit/test_settings.py", wheel=False)
        is None
    )
    assert smoke.forbidden_member_reason("aimedia-0.2.0/docs/plans/README.md", wheel=False) is None


def test_scan_archive_members_collects_member_reason_pairs() -> None:
    problems = smoke.scan_archive_members(
        ["aimedia/config.py", ".env", "aimedia/history.db"], wheel=True
    )
    assert len(problems) == 2
    assert all(": " in problem for problem in problems)
    assert smoke.scan_archive_members(["aimedia/config.py"], wheel=True) == []


def test_smoke_env_scrubs_secrets_and_proxy_with_masking() -> None:
    """T1-политика: секреты/proxy удаляются по именам, PYTHONPATH — только guard."""
    base = {
        "POLZA_API_KEY": "canary_secret_value",
        "OPENROUTER_API_KEY": "canary_other_secret",
        "AIMEDIA_POLZA_API_KEY_ENV": "CANARY_ALIAS",
        "CANARY_ALIAS": "canary_alias_secret",
        "HTTP_PROXY": "http://canary.invalid:8080",
        "https_proxy": "http://canary.invalid:8081",
        "NO_PROXY": "localhost",
        "PYTHONPATH": "C:/src",
        "PATH": "C:/bin",
    }
    env, removed = smoke.smoke_env(base)
    # PYTHONPATH — только guard-каталог, без src/checkout.
    assert env["PYTHONPATH"] == smoke.GUARD_DIR
    assert [part for part in env["PYTHONPATH"].split(os.pathsep) if part] == [smoke.GUARD_DIR]
    for name in (
        "POLZA_API_KEY",
        "OPENROUTER_API_KEY",
        "CANARY_ALIAS",
        "HTTP_PROXY",
        "https_proxy",
        "NO_PROXY",
    ):
        assert name not in env
    assert set(removed) == {
        "POLZA_API_KEY",
        "OPENROUTER_API_KEY",
        "CANARY_ALIAS",
        "HTTP_PROXY",
        "https_proxy",
        "NO_PROXY",
    }
    # Маскировка: значения секретов не попадают ни в имена, ни в окружение ребёнка.
    joined = json.dumps(sorted(removed)) + json.dumps(env, ensure_ascii=False)
    assert "canary_secret_value" not in joined
    assert "canary_other_secret" not in joined
    assert "canary_alias_secret" not in joined
    assert "canary.invalid" not in joined
    # Родительское окружение не мутируется.
    assert base["POLZA_API_KEY"] == "canary_secret_value"
    assert base["PYTHONPATH"] == "C:/src"


def test_cli_checklist_is_argv_lists_with_explicit_isolated_dirs(
    tmp_path: Path, contract: dict[str, Any]
) -> None:
    work_dir = tmp_path / "work"
    checks = smoke.build_cli_checks(
        aimedia_bin=Path("venv") / "Scripts" / "aimedia.exe",
        work_dir=work_dir,
        contract=contract,
    )
    assert checks
    for check in checks:
        assert isinstance(check.argv, tuple)
        assert all(isinstance(part, str) for part in check.argv)
        assert not any(";" in part for part in check.argv), check.name
        if check.name == "version-flag":
            continue
        # Каждая установленная команда работает с явными owned config/data.
        assert "--config" in check.argv and "--data-dir" in check.argv
        config = check.argv[check.argv.index("--config") + 1]
        data = check.argv[check.argv.index("--data-dir") + 1]
        assert Path(config).is_absolute() and Path(config).is_relative_to(work_dir)
        assert Path(data).is_absolute() and Path(data).is_relative_to(work_dir)


def test_cli_checklist_covers_models_topics_invalid_and_gif(
    tmp_path: Path, contract: dict[str, Any]
) -> None:
    checks = smoke.build_cli_checks(
        aimedia_bin=Path("venv") / "Scripts" / "aimedia.exe",
        work_dir=tmp_path / "work",
        contract=contract,
    )
    by_name = {check.name: check for check in checks}
    models = [entry["model_id"] for entry in contract["models"]]
    topics = list(contract["help_topics"])
    assert len(models) == 12
    for model_id in models:
        check = by_name[f"models-show-{model_id}"]
        assert check.argv[-1] == model_id
        assert check.expect_exit == contract["exit_codes"]["success"]
    for topic in topics:
        assert by_name[f"help-topic-raw-{topic}"].argv[-2:] == (topic, "--raw")
        assert by_name[f"help-topic-json-{topic}"].argv[-1] == topic
    for case in contract["invalid_input_envelopes"]:
        check = by_name[f"invalid-input-{case['name']}"]
        assert check.expect_exit == case["exit_code"] == contract["exit_codes"]["validation"]
        assert check.expect_code == case["error_code"]
        assert tuple(check.argv[-len(case["argv"]) :]) == tuple(case["argv"])
    gif = by_name["gif-branch-help"]
    assert gif.argv[-2:] == ("generate", "--help")
    assert gif.expect_exit == contract["exit_codes"]["success"]
    assert by_name["history-empty-json"].argv[-2:] == ("jobs", "recent")


def test_gif_help_errors_require_native_format_mention() -> None:
    """Гиф-ветка: help обязан упоминать `--native-format gif` (F1-GIF)."""
    assert smoke.gif_help_errors("Использование: --native-format [gif]") == []
    assert smoke.gif_help_errors("справка без гиф-ветки") != []
    assert smoke.gif_help_errors("--native-format") != []
    assert smoke.gif_help_errors("gif") != []


def test_run_command_preserves_raw_exit_without_shell(tmp_path: Path) -> None:
    import inspect

    result = smoke.run_command(
        [sys.executable, "-c", "raise SystemExit(7)"],
        env={"PYTHONPATH": smoke.GUARD_DIR},
        cwd=tmp_path,
    )
    assert result.returncode == 7
    source = inspect.getsource(smoke.run_command)
    assert "shell=False" in source
    assert "shell=True" not in source


def test_wheel_version_and_sdist_version_parsing() -> None:
    assert smoke.archive_version("aimedia-0.2.0-py3-none-any.whl") == "0.2.0"
    assert smoke.archive_version("aimedia-0.2.0.tar.gz") == "0.2.0"
    assert smoke.archive_version("что-то.другое") is None


def test_run_smoke_missing_assets_marks_cascade_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Каскадный отказ: ранний шаг упал — зависимые шаги помечены, report.json всегда.

    Контракт скрипта: при отсутствии/порче ассетов `run_smoke` не уносится
    traceback'ом (KeyError зависимых шагов становится StepResult с именем типа),
    а `report.json` пишется всегда и содержит код каждого шага.
    """

    def failing_run_command(
        argv, *, env, cwd, timeout: float = 300.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(argv), returncode=7, stdout="", stderr="")

    monkeypatch.setattr(smoke, "run_command", failing_run_command)
    (tmp_path / "assets").mkdir()
    report_dir = tmp_path / "report"

    exit_code = smoke.run_smoke(
        assets_dir=tmp_path / "assets", work_dir=tmp_path / "work", report_dir=report_dir
    )

    assert exit_code != 0
    report_file = report_dir / "report.json"
    assert report_file.is_file()
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert [step["name"] for step in report["steps"]] == list(smoke.SMOKE_STEPS)
    by_name = {step["name"]: step for step in report["steps"]}
    assert by_name["verify-assets"]["exit_code"] != 0
    assert by_name["create-venv"]["exit_code"] == 1
    for name in (
        "archive-members",
        "install-wheel",
        "installed-metadata",
        "cli-version",
        "cli-models",
        "provenance-checksums",
    ):
        step = by_name[name]
        assert step["exit_code"] == 1
        assert step["detail"] == "KeyError", (name, step["detail"])
