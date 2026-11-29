"""Bounded local file sink: real emit -> filter -> formatter -> file.

Проверяется карточка L2, часть 4: JSONL в `paths.log_file(data_dir)` с
ограниченной ротацией и размером записи, безопасное сокращение oversized
записи (без побайтового обрезания JSON и без потери terminal), отказ
недоступного/перенаправленного пути только для file sink и межпроцессное
владение журналом одним писателем на data-root.
"""

from __future__ import annotations

import io
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

import pytest
from offline_policy import child_process_env

from aimedia.logging import (
    LogFilePolicy,
    activate,
    configure_diagnostics,
    finish_active,
)

TIMEOUT_SECONDS = 60


def _records(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _all_records(log: Path, backup_count: int) -> list[dict[str, object]]:
    paths = [log, *(Path(f"{log}.{index}") for index in range(backup_count, 0, -1))]
    return [record for path in paths if path.exists() for record in _records(path)]


def _run_env(data_dir: Path, cwd: Path) -> dict[str, str]:
    env = child_process_env()
    env.update(
        AIMEDIA_DATA_DIR=str(data_dir),
        AIMEDIA_CONFIG=str(cwd / "missing-settings.toml"),
        PYTHONIOENCODING="utf-8",
    )
    return env


def test_file_sink_rolls_over_bounded_and_keeps_valid_json_and_terminal(tmp_path: Path) -> None:
    """Реальные emit -> filter -> formatter -> file с rollover и повторным запуском."""
    log = tmp_path / "data" / "logs" / "aimedia.log"
    policy = LogFilePolicy(max_file_bytes=900, backup_count=2, max_record_bytes=4096)
    logger = configure_diagnostics(
        level="DEBUG", stream=io.StringIO(), log_file=log, file_policy=policy
    )
    activate(logger)
    for index in range(12):
        logger.event("probe", details={"index": index, "payload": "x" * 200})
    logging.getLogger("aimedia.test.file").warning("stdlib line %s", "ok")
    finish_active(0)
    finish_active(0)  # идемпотентно: второй вызов не добавляет второй terminal

    backups = [Path(f"{log}.{index}") for index in range(1, policy.backup_count + 1)]
    present = [path for path in (log, *reversed(backups)) if path.exists()]
    assert len(present) >= 2  # rollover реально произошёл на нескольких записях
    assert len(present) <= policy.backup_count + 1  # число файлов ограничено
    for path in present:
        # размер ограничен политикой (плюс не более одной записи сверх порога)
        assert path.stat().st_size <= policy.max_file_bytes + policy.max_record_bytes

    records = _all_records(log, policy.backup_count)
    assert records and all(record.get("event") for record in records)
    terminals = [record for record in records if record["event"] == "command_finished"]
    assert len(terminals) == 1  # один terminal на вызов команды
    assert terminals[0]["details"]["exit_code"] == 0
    # terminal не потерян при ротации: он в текущем (последнем) файле
    assert any(record["event"] == "command_finished" for record in _records(log))

    # stdlib-маршрут `aimedia.*`: filter -> formatter -> тот же JSON-контракт
    stdlib = [record for record in records if record["event"] == "stdlib_log"]
    assert stdlib and stdlib[0]["component"] == "aimedia.test.file"
    assert stdlib[0]["details"]["message"] == "stdlib line ok"

    # повторный запуск после close/flush пишет в тот же журнал
    second = configure_diagnostics(
        level="DEBUG", stream=io.StringIO(), log_file=log, file_policy=policy
    )
    activate(second)
    second.event("second_run")
    finish_active(0)
    assert any(record["event"] == "second_run" for record in _records(log))


def test_oversized_record_is_compacted_not_byte_truncated(tmp_path: Path) -> None:
    """Запись > лимита сокращается безопасно: identity/outcome и признак сокращения."""
    log = tmp_path / "data" / "logs" / "aimedia.log"
    policy = LogFilePolicy(max_file_bytes=10_000, backup_count=1, max_record_bytes=300)
    logger = configure_diagnostics(stream=io.StringIO(), log_file=log, file_policy=policy)
    activate(logger)
    logger.child(job_id="7").event("big_record", details={"payload": "x" * 4000, "exit_code": 7})
    finish_active(0)

    # ни одной строки с побайтово обрезанным JSON: каждая строка парсится целиком
    for line in log.read_text(encoding="utf-8").splitlines():
        json.loads(line)
    records = _records(log)
    big = next(record for record in records if record["event"] == "big_record")
    assert big["job_id"] == "7"  # identity сохранена
    assert big["details"]["exit_code"] == 7  # outcome сохранён
    assert big["details"]["details_truncated"] is True
    assert "payload" not in big["details"]
    assert any(record["event"] == "command_finished" for record in records)  # terminal цел


def test_unavailable_log_directory_disables_only_file_sink(tmp_path: Path) -> None:
    """Недоступный каталог журнала: отказ file sink не влияет на продуктовый исход."""
    blocked = tmp_path / "data" / "logs"
    blocked.parent.mkdir(parents=True)
    blocked.write_text("not a directory", encoding="utf-8")
    stream = io.StringIO()
    logger = configure_diagnostics(stream=stream, log_file=blocked / "aimedia.log")
    activate(logger)
    record = logger.event("product_result", details={"ok": True})
    finish_active(0)

    assert record["event"] == "product_result"  # продуктовый результат не зависит от I/O refusal
    events = [json.loads(line) for line in stream.getvalue().splitlines() if line]
    names = [event["event"] for event in events]
    assert "product_result" in names and "command_finished" in names
    notices = [event for event in events if event["event"] == "diagnostics_unavailable"]
    assert len(notices) == 1  # одно ограниченное безопасное событие
    assert notices[0]["details"] == {"channel": "file", "reason": "open_failed"}
    assert not (blocked / "aimedia.log").exists()
    assert blocked.read_text(encoding="utf-8") == "not a directory"  # не пишет поверх чужого


def _make_redirect(link: Path, target: Path) -> None:
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_redirected_log_directory_is_refused(tmp_path: Path) -> None:
    """Перенаправленный (symlink/junction) каталог журнала отключает только file sink."""
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    redirect = data / "logs"
    try:
        _make_redirect(redirect, outside)
    except (AttributeError, NotImplementedError, OSError):  # pragma: no cover - платформа
        pytest.skip("создание redirect недоступно в этой среде")

    stream = io.StringIO()
    logger = configure_diagnostics(stream=stream, log_file=redirect / "aimedia.log")
    activate(logger)
    logger.event("kept_on_stderr")
    finish_active(0)

    events = [json.loads(line) for line in stream.getvalue().splitlines() if line]
    assert any(event["event"] == "kept_on_stderr" for event in events)
    notices = [event for event in events if event["event"] == "diagnostics_unavailable"]
    assert len(notices) == 1
    assert notices[0]["details"] == {"channel": "file", "reason": "unsafe_path"}
    assert list(outside.iterdir()) == []  # запись вне выбранного root запрещена


def test_non_regular_log_leaf_is_refused(tmp_path: Path) -> None:
    """Каталог на месте лог-файла (non-regular leaf) — отказ file sink до открытия."""
    log = tmp_path / "data" / "logs" / "aimedia.log"
    log.parent.mkdir(parents=True)
    log.mkdir()
    stream = io.StringIO()
    logger = configure_diagnostics(stream=stream, log_file=log)
    activate(logger)
    logger.event("kept_on_stderr")
    finish_active(0)

    events = [json.loads(line) for line in stream.getvalue().splitlines() if line]
    notices = [event for event in events if event["event"] == "diagnostics_unavailable"]
    assert len(notices) == 1
    assert notices[0]["details"] == {"channel": "file", "reason": "unsafe_path"}
    assert list(log.iterdir()) == []  # в non-regular leaf ничего не пишется


def test_stdlib_records_respect_min_level_on_both_channels(tmp_path: Path) -> None:
    """P2-1: stdlib-запись `aimedia.*` не обходит уровень `EventLogger.min_level`.

    Дочерний логгер с явно пониженным уровнем пропускает запись через свой gate;
    уровень logger owner-а остаётся последним фильтром для обоих каналов.
    """
    log = tmp_path / "data" / "logs" / "aimedia.log"
    stream = io.StringIO()
    logger = configure_diagnostics(level="INFO", stream=stream, log_file=log)
    activate(logger)
    child = logging.getLogger("aimedia.level_case")
    child.setLevel(logging.DEBUG)
    child.debug("hidden below min_level")
    child.info("visible at min_level")
    finish_active(0)

    for text in (stream.getvalue(), log.read_text(encoding="utf-8")):
        assert "hidden below min_level" not in text
        assert "visible at min_level" in text


def test_late_stdlib_record_after_close_is_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P2-2: поздняя stdlib-запись после close не даёт ложных событий и шума.

    Закрытый logger owner не пишет в закрытый sink, не выдаёт
    `diagnostics_unavailable` и не роняет исключение; сырой текст не уходит и в
    настоящий stderr (мимо редакции).
    """
    log = tmp_path / "data" / "logs" / "aimedia.log"
    stream = io.StringIO()
    logger = configure_diagnostics(stream=stream, log_file=log)
    activate(logger)
    logger.event("before_close")
    finish_active(0)
    file_before = log.read_text(encoding="utf-8")
    stream_before = stream.getvalue()

    logging.getLogger("aimedia.late").warning("late %s", "sk-late-canary-9b1e")

    assert log.read_text(encoding="utf-8") == file_before  # нет записи в закрытый sink
    assert stream.getvalue() == stream_before  # нет ложных событий
    assert "diagnostics_unavailable" not in stream_before + file_before
    captured = capsys.readouterr()
    assert "sk-late-canary-9b1e" not in stream.getvalue() + log.read_text(encoding="utf-8")
    assert "sk-late-canary-9b1e" not in captured.err


_HOLDER = """
import sys, time
from pathlib import Path
from aimedia.logging import activate, configure_diagnostics, finish_active

log, ready, release = (Path(argument) for argument in sys.argv[1:4])
logger = configure_diagnostics(log_file=log)
activate(logger)
logger.event("holder_started")
ready.write_text("ready", encoding="utf-8")
deadline = time.monotonic() + 60
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
finish_active(0)
"""


def test_second_process_keeps_channels_and_skips_busy_file_log(tmp_path: Path) -> None:
    """Один file-writer на data-root: второй процесс не блокируется и не портит журнал."""
    data = tmp_path / "data"
    log = data / "logs" / "aimedia.log"
    ready, release = tmp_path / "ready", tmp_path / "release"
    env = _run_env(data, tmp_path)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(log), str(ready), str(release)],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            assert holder.poll() is None
            time.sleep(0.02)
        assert ready.exists()
        before = log.read_bytes()
        second = subprocess.run(
            [sys.executable, "-m", "aimedia", "models", "list", "--json"],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=TIMEOUT_SECONDS,
        )
        assert second.returncode == 0, second.stderr
        assert json.loads(second.stdout)["ok"] is True  # stdout/exit сохранены
        events = [json.loads(line) for line in second.stderr.splitlines() if line.strip()]
        names = [event["event"] for event in events]
        assert "app_started" in names and "command_finished" in names  # stderr-канал жив
        notices = [event for event in events if event["event"] == "diagnostics_unavailable"]
        assert len(notices) == 1
        assert notices[0]["details"] == {"channel": "file", "reason": "locked"}
        assert log.read_bytes() == before  # журнал первого процесса не портится
    finally:
        release.write_text("release", encoding="utf-8")
        _, holder_stderr = holder.communicate(timeout=TIMEOUT_SECONDS)
    assert holder.returncode == 0, holder_stderr

    # после освобождения следующий запуск пишет файл журнала
    third = subprocess.run(
        [sys.executable, "-m", "aimedia", "models", "list", "--json"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=TIMEOUT_SECONDS,
    )
    assert third.returncode == 0, third.stderr
    assert any(record["event"] == "command_finished" for record in _records(log))
