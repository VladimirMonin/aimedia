"""Subprocess-проверки запуска CLI без ключа, БД и сети."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from offline_policy import child_process_env

TIMEOUT_SECONDS = 120


def _clean_env(cwd: Path) -> dict[str, str]:
    """Окружение CLI-ребёнка из общей политики.

    `child_process_env()` удаляет секреты (включая алиас из
    `AIMEDIA_POLZA_API_KEY_ENV`) и добавляет в `PYTHONPATH` каталог offline-guard,
    поэтому дочерний CLI тоже не выходит во внешнюю сеть.
    """
    env = child_process_env()
    for name in (
        "AIMEDIA_DATA_DIR",
        "AIMEDIA_LIVE_ENABLED",
        "AIMEDIA_LOG_LEVEL",
        "AIMEDIA_POLZA_API_KEY_ENV",
        "AIMEDIA_CONFIG",
    ):
        env.pop(name, None)
    # The explicit environment locator prevents reading installed user settings.
    # No config source is reported for this nonexistent file.
    env["AIMEDIA_CONFIG"] = str(cwd / "missing-settings.toml")
    return env


def _run(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "aimedia", *args],
        cwd=str(cwd),
        env=_clean_env(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )


def test_help_runs_without_key(tmp_path: Path) -> None:
    result = _run(["--help"], cwd=tmp_path)
    assert result.returncode == 0
    assert "aimedia" in result.stdout.lower()
    assert "version" in result.stdout


def test_version_json_is_single_document(tmp_path: Path) -> None:
    result = _run(["version", "--json"], cwd=tmp_path)
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["data"]["version"]


def test_version_human(tmp_path: Path) -> None:
    result = _run(["version"], cwd=tmp_path)
    assert result.returncode == 0
    assert result.stdout.strip().startswith("aimedia ")


def test_help_does_not_create_user_data(tmp_path: Path) -> None:
    data_dir = tmp_path / "user-data"
    env = _clean_env(tmp_path)
    env["AIMEDIA_DATA_DIR"] = str(data_dir)
    result = subprocess.run(
        [sys.executable, "-m", "aimedia", "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 0
    assert not data_dir.exists()


@pytest.mark.parametrize("args", [["version", "--json"], ["--help"]])
def test_cli_reports_no_ansi(tmp_path: Path, args: list[str]) -> None:
    result = _run(args, cwd=tmp_path)
    assert result.returncode == 0
    assert "\x1b[" not in result.stdout


def test_help_emits_no_diagnostics(tmp_path: Path) -> None:
    """Обычная справка не производит диагностического шума в stderr."""
    result = _run(["--help"], cwd=tmp_path)
    assert result.returncode == 0
    assert result.stderr.strip() == ""


def test_version_json_keeps_diagnostics_off_stdout(tmp_path: Path) -> None:
    """В `--json` stdout — один документ, диагностика уходит в stderr."""
    result = _run(["version", "--json"], cwd=tmp_path)
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is True

    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]
    names = [event["event"] for event in events]
    assert "app_started" in names
    assert "config_loaded" in names
    assert "command_finished" in names
    config_event = next(event for event in events if event["event"] == "config_loaded")
    assert config_event["details"]["sources"] == ["env", "default"]
    assert events[-1]["details"]["exit_code"] == 0


def test_version_json_stderr_has_no_api_key(tmp_path: Path) -> None:
    """Даже при экспортированном ключе диагностика не печатает его значение."""
    env = _clean_env(tmp_path)
    env["POLZA_API_KEY"] = "sk-canary-0123456789abcdef"
    result = subprocess.run(
        [sys.executable, "-m", "aimedia", "version", "--json"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 0
    assert env["POLZA_API_KEY"] not in result.stderr
    assert env["POLZA_API_KEY"] not in result.stdout


# Синтетический canary. Он не является реальным ключом и служит только целью
# проверки: секрет, ошибочно переданный в значение настройки, не должен утечь.
CANARY_SECRET = "sk-canary-e01-diagnostics-0123456789"


def test_invalid_log_level_as_env_is_safe_config_error(tmp_path: Path) -> None:
    """Canary в `AIMEDIA_LOG_LEVEL` даёт код `4`, а не трассировку с секретом.

    Ошибка настроек возникает до настройки логгера; если пробросить её сырой,
    rich напечатает трассировку, включающую недопустимое значение. Контракт
    baseline E00: конфигурационная ошибка — код `4`, stdout не засорён.
    """
    env = _clean_env(tmp_path)
    env["AIMEDIA_LOG_LEVEL"] = CANARY_SECRET
    result = subprocess.run(
        [sys.executable, "-m", "aimedia", "version", "--json"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 4
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CONFIGURATION_ERROR"
    assert CANARY_SECRET not in result.stdout
    assert CANARY_SECRET not in result.stderr
    assert "Traceback" not in result.stderr
    assert "log_level" in payload["error"]["message"]


def test_invalid_log_level_as_option_is_safe_config_error(tmp_path: Path) -> None:
    """Canary в значении `--log-level` также не отражается в выводе."""
    result = _run(["--log-level", CANARY_SECRET, "version", "--json"], cwd=tmp_path)
    assert result.returncode == 4
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CONFIGURATION_ERROR"
    assert CANARY_SECRET not in result.stdout
    assert CANARY_SECRET not in result.stderr
    assert "Traceback" not in result.stderr


def test_app_started_omits_option_values(tmp_path: Path) -> None:
    """`app_started` логирует только путь команды и не дублирует значения опций.

    Сырой `sys.argv` содержал бы значение `--data-dir`, и в него мог бы попасть
    ключ. Диагностика должна содержать нормализованное имя команды, а само
    значение остаться только в фактически переданной опции.
    """
    secret_path = str(tmp_path / CANARY_SECRET)
    result = _run(["--data-dir", secret_path, "version", "--json"], cwd=tmp_path)
    assert result.returncode == 0
    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]
    started = next(event for event in events if event["event"] == "app_started")
    assert CANARY_SECRET not in json.dumps(started, ensure_ascii=False)
    assert started["command"].endswith("version")
    assert "aimedia" in started["command"]
    assert CANARY_SECRET not in result.stderr
    assert CANARY_SECRET not in result.stdout


SINK_FAULT_CANARY = "sink_fault_canary_" + "not_a_real_value"

SINK_FAULT_LAUNCHER = '''
import contextlib
import io
import json
import os
import sys

CANARY = "sink_fault_canary_" + "not_a_real_value"


class FailingStream:
    """stderr с управляемым отказом write/flush в выбранной точке команды."""

    def __init__(self, inner, mode):
        self._inner = inner
        self.mode = mode
        self.armed = True
        self.records = 0

    def write(self, text):
        if self.armed:
            if self.mode == "startup" and self.records == 0:
                raise RuntimeError("fault " + CANARY)
            if self.mode == "write" and self.records == 2 and '"event"' in text:
                raise RuntimeError("fault " + CANARY)
            if self.mode == "terminal" and "command_finished" in text:
                raise RuntimeError("fault " + CANARY)
        written = self._inner.write(text)
        if '"event"' in text:
            self.records += 1
        return written

    def flush(self):
        if self.armed and self.mode == "flush":
            raise RuntimeError("fault " + CANARY)
        return self._inner.flush()

    def reconfigure(self, **kwargs):
        return None

    def __getattr__(self, name):
        return getattr(self._inner, name)


def run(argv):
    from aimedia.cli.app import main

    sys.argv = ["aimedia"] + argv
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        try:
            main()
        except SystemExit as exc:
            return (exc.code if isinstance(exc.code, int) else 1), buffer.getvalue()
    return 0, buffer.getvalue()


outputs = {}
real = sys.stderr
for name, key, arm in (("first", "SINK_FAULT_FIRST", True), ("second", "SINK_FAULT_SECOND", False)):
    sys.stderr = FailingStream(real, os.environ["SINK_FAULT_MODE"]) if arm else real
    code, stdout = run(json.loads(os.environ[key]))
    outputs[name] = {"code": code, "stdout": stdout}
sys.stderr = real
print(json.dumps(outputs, ensure_ascii=False))
'''

INTERNAL_FAULT_CANARY_PROMPT = "internal_fault_canary_prompt"
INTERNAL_FAULT_CANARY_PATH = "C:/internal_fault_canary_dir"
INTERNAL_FAULT_CANARY_SECRET = "sk-internal-fault-canary"

INTERNAL_FAULT_LAUNCHER = """
import contextlib
import io
import json
import sys

CANARY_PROMPT = "internal_fault_canary_prompt"
CANARY_PATH = "C:/internal_fault_canary_dir"
CANARY_SECRET = "sk-internal-fault-canary"

import aimedia.cli.commands as commands


def explode(*args, **kwargs):
    try:
        raise ValueError("cause holds " + CANARY_SECRET)
    except ValueError as cause:
        raise RuntimeError(CANARY_PROMPT, CANARY_PATH, CANARY_SECRET) from cause


commands.execute_image = explode

from aimedia.cli.app import main

sys.argv = [
    "aimedia",
    "image",
    "generate",
    "--json",
    "--log-level",
    "DEBUG",
    "--model",
    "qwen-image-2-1",
    "--allow-experimental",
    "--prompt",
    "robot",
    "--poll-interval",
    "0.01",
]
buffer = io.StringIO()
with contextlib.redirect_stdout(buffer):
    try:
        main()
        code = 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
print(json.dumps({"exit": code, "stdout": buffer.getvalue()}, ensure_ascii=False))
"""


def _launcher_env(cwd: Path, **extra: str) -> dict[str, str]:
    env = _clean_env(cwd)
    env.update(PYTHONIOENCODING="utf-8", **extra)
    return env


@pytest.mark.parametrize("mode", ["startup", "write", "flush", "terminal"])
@pytest.mark.parametrize(
    "argv,code",
    [(["models", "list", "--json"], 0), (["jobs", "show", "not-an-int", "--json"], 2)],
)
def test_sink_fault_preserves_stdout_exit_and_next_invocation(
    tmp_path: Path, mode: str, argv: list[str], code: int
) -> None:
    """Сбой любого sink не меняет продуктовый исход и не пишет raw traceback.

    Настоящий CLI (`aimedia.cli.app:main`) выполняется дважды: первый вызов с
    падающим stderr (startup/write/flush/terminal), второй — с восстановленным
    потоком. Оба вызова сохраняют исходный exit и единственный корректный stdout
    JSON; file sink независим от отказа stderr и сохраняет оба terminal.
    """
    launcher = tmp_path / "sink_fault_launch.py"
    launcher.write_text(SINK_FAULT_LAUNCHER, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(launcher)],
        cwd=str(tmp_path),
        env=_launcher_env(
            tmp_path,
            SINK_FAULT_MODE=mode,
            SINK_FAULT_FIRST=json.dumps(argv),
            SINK_FAULT_SECOND=json.dumps(argv),
            AIMEDIA_DATA_DIR=str(tmp_path / "data"),
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    runs = json.loads(result.stdout)
    outputs = [runs["first"]["stdout"], runs["second"]["stdout"]]
    assert runs["first"]["code"] == code and runs["second"]["code"] == code
    # один корректный stdout JSON на каждый вызов, несмотря на сбой sink
    first_doc = json.loads(outputs[0])
    second_doc = json.loads(outputs[1])
    assert first_doc["ok"] is (code == 0) and second_doc["ok"] is (code == 0)

    combined = result.stdout + result.stderr + "".join(outputs)
    assert "Traceback" not in combined  # без raw traceback
    assert SINK_FAULT_CANARY not in combined

    # следующий вызов работает: его диагностика пишется в stderr
    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]
    assert [event["event"] for event in events].count("app_started") >= 1
    finished = [event for event in events if event["event"] == "command_finished"]
    assert finished and finished[-1]["details"]["exit_code"] == code

    # file sink независим от отказа stderr: оба terminal сохранены, уведомление одно
    log_records = [
        json.loads(line)
        for line in (tmp_path / "data" / "logs" / "aimedia.log")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    terminals = [record for record in log_records if record["event"] == "command_finished"]
    assert [record["details"]["exit_code"] for record in terminals] == [code, code]
    assert terminals[-1]["command"].endswith(" ".join(argv[:2]))
    notices = [record for record in log_records if record["event"] == "diagnostics_unavailable"]
    assert len(notices) == 1  # одно ограниченное безопасное событие на отказ канала
    assert SINK_FAULT_CANARY not in (tmp_path / "data" / "logs" / "aimedia.log").read_text(
        encoding="utf-8"
    )


def test_unexpected_fault_logs_safe_type_stage_code_without_sentinels(tmp_path: Path) -> None:
    """Неожиданная внутренняя ошибка: безопасные type/stage/code, без args/cause.

    У infrastructure boundary возбуждается исключение с synthetic prompt/путём и
    секретом в args и cause. При DEBUG остаются только безопасные тип, стадия и
    машинный код; запрещённые sentinel-значения отсутствуют в stdout, stderr и
    лог-файле.
    """
    launcher = tmp_path / "internal_fault_launch.py"
    launcher.write_text(INTERNAL_FAULT_LAUNCHER, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(launcher)],
        cwd=str(tmp_path),
        env=_launcher_env(tmp_path, AIMEDIA_DATA_DIR=str(tmp_path / "data")),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    run = json.loads(result.stdout)
    assert run["exit"] == 1
    payload = json.loads(run["stdout"])
    assert payload["ok"] is False and payload["error"]["code"] == "INTERNAL_ERROR"

    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]
    faults = [event for event in events if event["event"] == "internal_error"]
    assert faults
    assert faults[-1]["level"] == "ERROR"
    assert faults[-1]["details"] == {
        "stage": "command",
        "code": "INTERNAL_ERROR",
        "error_type": "RuntimeError",
    }

    log_text = (tmp_path / "data" / "logs" / "aimedia.log").read_text(encoding="utf-8")
    combined = result.stdout + result.stderr + run["stdout"] + log_text
    for sentinel in (
        INTERNAL_FAULT_CANARY_PROMPT,
        INTERNAL_FAULT_CANARY_PATH,
        INTERNAL_FAULT_CANARY_SECRET,
        "Traceback",
    ):
        assert sentinel not in combined


BOTH_SINKS_CANARY = "both_sinks_canary_" + "not_a_real_value"


BOTH_SINKS_FAULT_LAUNCHER = '''
import contextlib
import io
import json
import os
import sys

CANARY = "both_sinks_canary_" + "not_a_real_value"


class FailingStream:
    """Мёртвый либо падающий на terminal stderr."""

    def __init__(self, inner, mode):
        self._inner = inner
        self.mode = mode
        self.writes = 0

    def write(self, text):
        self.writes += 1
        if self.mode == "always":
            raise RuntimeError("fault " + CANARY)
        if self.mode == "terminal" and "command_finished" in text:
            raise RuntimeError("fault " + CANARY)
        return self._inner.write(text)

    def flush(self):
        if self.mode == "always":
            raise RuntimeError("fault " + CANARY)
        return self._inner.flush()

    def reconfigure(self, **kwargs):
        return None

    def __getattr__(self, name):
        return getattr(self._inner, name)


real_stderr = sys.stderr
sys.stderr = FailingStream(real_stderr, os.environ.get("SINK_FAULT_MODE", "terminal"))
from aimedia.cli.app import main

sys.argv = ["aimedia", "models", "list", "--json"]
buffer = io.StringIO()
with contextlib.redirect_stdout(buffer):
    try:
        main()
        code = 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
sys.stderr = real_stderr
print(json.dumps({"exit": code, "stdout": buffer.getvalue()}, ensure_ascii=False))
'''


@pytest.mark.parametrize("mode,notices", [("always", 0), ("terminal", 1)])
def test_both_failed_channels_keep_product_result_without_new_notifications(
    tmp_path: Path, mode: str, notices: int
) -> None:
    """P2-4: отказ ОБОИХ каналов сохраняет продуктовый исход без новых уведомлений.

    File sink отказывает (недоступный каталог журнала), stderr падает целиком
    либо на terminal: stdout JSON/exit корректны, `diagnostics_unavailable` не
    выдумывается в закрытые каналы, рекурсии/повторных попыток нет.
    """
    data = tmp_path / "data"
    data.mkdir()
    (data / "logs").write_text("not a directory", encoding="utf-8")
    launcher = tmp_path / "both_sinks_fault_launch.py"
    launcher.write_text(BOTH_SINKS_FAULT_LAUNCHER, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(launcher)],
        cwd=str(tmp_path),
        env=_launcher_env(tmp_path, AIMEDIA_DATA_DIR=str(data), SINK_FAULT_MODE=mode),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    run = json.loads(result.stdout)
    assert run["exit"] == 0
    payload = json.loads(run["stdout"])  # один корректный stdout JSON
    assert payload["ok"] is True
    events = [json.loads(line) for line in result.stderr.splitlines() if line.strip()]
    found = [event for event in events if event["event"] == "diagnostics_unavailable"]
    # уведомление допускается только при живом канале; в закрытые не выдумывается
    assert len(found) == notices
    for notice in found:
        assert notice["details"] == {"channel": "file", "reason": "open_failed"}
    # terminal не выдумывается в мёртвые каналы
    assert not [event for event in events if event["event"] == "command_finished"]
    combined = result.stdout + result.stderr + run["stdout"]
    assert "Traceback" not in combined and BOTH_SINKS_CANARY not in combined
    assert (data / "logs").read_text(encoding="utf-8") == "not a directory"
