"""Диагностические события aimedia с обязательной редакцией секретов.

Контракт каналов: stdout принадлежит итоговому пользовательскому документу (в
JSON-режиме — единственному). Диагностика идёт только в stderr; логгер никогда не
пишет в stdout. Разрешённые поля и отличие diagnostics от history/evidence описаны
в `docs/plans/logging-contract.md`.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import sys
import time
import traceback
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, TextIO
from urllib.parse import unquote_plus

from aimedia.usage_metrics import INT_METRIC_KEYS as _INT_METRIC_KEYS

REDACTED = "[REDACTED]"

# Части имён полей, значения которых не попадают в диагностику ни при каких
# условиях. Проверка подстроки сознательно консервативна: лучше перередактировать
# лишнее, чем допустить утечку.
SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "authorization",
    "bearer",
    "cookie",
    "credential",
    "password",
    "secret",
    "token",
)

# Узкое исключение для проверенных числовых метрик usage: точное имя счётчика
# и строго `int` (не bool/str) проходят редакцию, потому что целочисленный
# счётчик не может нести credential. Владелец перечня имён — `usage_metrics`
# (pure-политика метрик); этот seam остаётся исключением диагностики, а не
# владельцем политики. Это НЕ blanket-разрешение любых полей со словом
# `token`: `api_token`/`access_token` и строковое значение под именем
# `input_tokens` по-прежнему редактируются.
USAGE_METRIC_KEYS: tuple[str, ...] = _INT_METRIC_KEYS

# Дополнительные имена query-/fragment-параметров, встречающиеся в signed URL
# (AWS S3/CloudFront, Google Cloud Storage, Azure SAS, OAuth). Совпадение для
# этого набора — точное, чтобы короткие ключи вроде `sig` не сужали чужие имена.
SIGNED_URL_QUERY_KEYS: tuple[str, ...] = (
    "access_key_id",
    "awsaccesskeyid",
    "googleaccessid",
    "key_pair_id",
    "policy",
    "sas",
    "sig",
    "signature",
    "x_amz_credential",
    "x_amz_security_token",
    "x_amz_signature",
    "x_goog_credential",
    "x_goog_security_token",
    "x_goog_signature",
)

# Абсолютный URL c явной схемой. Unicode-хосты и pct-encoded userinfo попадают в
# символьный класс, а пробелы и обрамляющие кавычки/скобки-декорации — нет.
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s<>\"'`]+")
# Пара `key=value` внутри query- или `#fragment`-части.
_QUERY_PAIR_RE = re.compile(r"([^=&;#]+)=([^&;#]*)")
# Пунктуация, которая по смыслу принадлежит предложению, а не URL.
_URL_TRAILING_PUNCTUATION = ".,;!"
# Закрывающие скобки-декорации (markdown/обрамление), но не IPv6-literal `[::1]`.
_URL_CLOSING_TO_OPENING = {")": "(", "]": "[", "}": "{"}

# Разрешённые поля записи события (полный список — в logging-contract.md).
EVENT_FIELDS: tuple[str, ...] = (
    "timestamp_utc",
    "level",
    "event",
    "component",
    "command",
    "job_id",
    "provider",
    "remote_operation",
    "remote_job_id",
    "duration_ms",
    "details",
)

_CORRELATION_FIELDS: tuple[str, ...] = (
    "command",
    "job_id",
    "provider",
    "remote_operation",
    "remote_job_id",
)

LEVEL_ORDER: Mapping[str, int] = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

_CORRELATION: ContextVar[Mapping[str, Any]] = ContextVar("aimedia_log_correlation")
_CORRELATION.set({})

# Машиночитаемый код (ошибки, причины) безопасен как имя: без пробелов и текста.
_MACHINE_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")

# Ограниченный local file sink (карточка L2, `docs/plans/logging-contract.md`):
# предлагаемая политика L2 — ротация и лимит одной записи JSONL-журнала. Лимиты
# живут здесь (владелец file sink), а не в `aimedia.paths`: этот модуль достижим
# из application, которому запрещён platformdirs (`tests/architecture`).
LOG_MAX_FILE_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
LOG_MAX_RECORD_BYTES = 16 * 1024

DIAGNOSTICS_UNAVAILABLE_EVENT = "diagnostics_unavailable"
STDLIB_EVENT_NAME = "stdlib_log"


class DiagnosticsUnavailableReason(StrEnum):
    """Enum-причина недоступности диагностического канала.

    В событие `diagnostics_unavailable` попадает только это значение: текст
    исключения (args, пути, сообщения) запрещён на любом уровне.
    """

    SERIALIZE_FAILED = "serialize_failed"
    WRITE_FAILED = "write_failed"
    FLUSH_FAILED = "flush_failed"
    OPEN_FAILED = "open_failed"
    UNSAFE_PATH = "unsafe_path"
    LOCKED = "locked"


@dataclass(frozen=True)
class LogFilePolicy:
    """Ограничения bounded file sink (предлагаемая политика L2).

    `max_file_bytes` — порог ротации, `backup_count` — число backup-файлов
    `aimedia.log.N`, `max_record_bytes` — лимит одной записи: превышение даёт
    безопасную краткую запись, а не побайтовое обрезание JSON.
    """

    max_file_bytes: int = LOG_MAX_FILE_BYTES
    backup_count: int = LOG_BACKUP_COUNT
    max_record_bytes: int = LOG_MAX_RECORD_BYTES

    def __post_init__(self) -> None:
        if self.max_file_bytes <= 0 or self.max_record_bytes <= 0 or self.backup_count < 1:
            raise ValueError("LogFilePolicy требует положительных лимитов")


@dataclass
class _ChannelState:
    """Отказавшие каналы одного вызова команды и флаг единичного уведомления."""

    failed: set[str] = field(default_factory=set)
    unavailable_notified: bool = False
    closed: bool = False


class _FileSinkRefused(Exception):
    """File sink недоступен: отключается только канал журнала, не команда."""

    def __init__(self, reason: DiagnosticsUnavailableReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _serialize_record(record: Mapping[str, Any]) -> str:
    """Сериализовать запись одной JSONL-строкой; незнакомый объект редактируется."""
    return json.dumps(record, ensure_ascii=False, default=lambda _value: REDACTED) + "\n"


def _compact_record(record: Mapping[str, Any], original_bytes: int) -> dict[str, Any]:
    """Краткая безопасная запись вместо побайтового обрезания JSON.

    Сохраняются event/identity (верхнеуровневые поля) и outcome (целочисленный
    `exit_code` из details), а сам факт сокращения помечается явно.
    """
    compact: dict[str, Any] = {
        key: record[key]
        for key in (
            "timestamp_utc",
            "level",
            "event",
            "component",
            "command",
            "job_id",
            "provider",
            "remote_operation",
            "remote_job_id",
            "duration_ms",
        )
        if key in record
    }
    details: dict[str, Any] = {
        "details_truncated": True,
        "original_size_bytes": int(original_bytes),
    }
    raw_details = record.get("details")
    if isinstance(raw_details, Mapping):
        outcome = raw_details.get("exit_code")
        if type(outcome) is int:
            details["exit_code"] = outcome
    compact["details"] = details
    return compact


def _release_log_lock(lock_stream: BinaryIO) -> None:
    """Снять OS-lock владения журналом; сбой unlock не влияет на исход команды."""
    try:
        lock_stream.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(lock_stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl = importlib.import_module("fcntl")

            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


class _FileLogSink:
    """Bounded JSONL-журнал: один writer на data-root, ротация, лимит записи.

    Владение журналом — отдельный неблокирующий OS-lock на время команды
    (Windows `msvcrt` byte lock / POSIX `flock`, подход `storage.ownership`, не
    Job lock и не SQLite): второй процесс не ждёт чужой команды и не вращает
    чужой открытый файл. Lock-файл не удаляется. Каждый сбой возвращается
    enum-причиной и изолируется вызывающим `EventLogger`.
    """

    def __init__(
        self,
        path: Path,
        policy: LogFilePolicy,
        stream: BinaryIO,
        lock_stream: BinaryIO,
        size: int,
    ) -> None:
        self._path = path
        self._policy = policy
        self._stream = stream
        self._lock_stream = lock_stream
        self._size = size

    @classmethod
    def open(cls, path: Path, policy: LogFilePolicy) -> _FileLogSink:
        """Проверить redirects/symlink/junction и взять ownership ДО открытия файла."""
        directory = path.parent
        for component in (directory, *directory.parents):
            if component.is_symlink() or component.is_junction():
                raise _FileSinkRefused(DiagnosticsUnavailableReason.UNSAFE_PATH)
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise _FileSinkRefused(DiagnosticsUnavailableReason.OPEN_FAILED) from None
        if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_file()):
            raise _FileSinkRefused(DiagnosticsUnavailableReason.UNSAFE_PATH)
        lock_path = Path(str(path) + ".lock")
        if lock_path.is_symlink() or lock_path.is_junction():
            raise _FileSinkRefused(DiagnosticsUnavailableReason.UNSAFE_PATH)
        try:
            lock_stream = lock_path.open("a+b")
        except OSError:
            raise _FileSinkRefused(DiagnosticsUnavailableReason.OPEN_FAILED) from None
        try:
            # Never truncate: a Windows byte-range lock needs a stable first byte.
            if lock_stream.seek(0, os.SEEK_END) == 0:
                lock_stream.write(b"\0")
                lock_stream.flush()
            lock_stream.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock_stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")

                fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock_stream.close()
            raise _FileSinkRefused(DiagnosticsUnavailableReason.LOCKED) from None
        try:
            stream = path.open("ab")
            size = stream.seek(0, os.SEEK_END)
        except OSError:
            _release_log_lock(lock_stream)
            lock_stream.close()
            raise _FileSinkRefused(DiagnosticsUnavailableReason.OPEN_FAILED) from None
        return cls(path, policy, stream, lock_stream, size)

    def write_record(self, record: Mapping[str, Any]) -> DiagnosticsUnavailableReason | None:
        """Записать событие одной JSONL-строкой; сбой возвращается enum-причиной."""
        try:
            line = _serialize_record(record)
            encoded = line.encode("utf-8")
            if len(encoded) > self._policy.max_record_bytes:
                line = _serialize_record(_compact_record(record, len(encoded)))
                encoded = line.encode("utf-8")
        except Exception:
            return DiagnosticsUnavailableReason.SERIALIZE_FAILED
        try:
            if self._size > 0 and self._size + len(encoded) > self._policy.max_file_bytes:
                failure = self._rollover()
                if failure is not None:
                    return failure
            self._stream.write(encoded)
        except Exception:
            return DiagnosticsUnavailableReason.WRITE_FAILED
        self._size += len(encoded)
        try:
            self._stream.flush()
        except Exception:
            return DiagnosticsUnavailableReason.FLUSH_FAILED
        return None

    def _rollover(self) -> DiagnosticsUnavailableReason | None:
        """Ограниченная ротация: текущий файл и не более `backup_count` backup-файлов."""
        try:
            self._stream.close()
            for index in range(self._policy.backup_count, 0, -1):
                older = Path(f"{self._path}.{index}")
                if index == self._policy.backup_count:
                    older.unlink(missing_ok=True)
                elif older.exists():
                    older.replace(Path(f"{self._path}.{index + 1}"))
            if self._path.exists():
                self._path.replace(Path(f"{self._path}.1"))
            self._stream = self._path.open("ab")
            self._size = 0
        except Exception:
            return DiagnosticsUnavailableReason.WRITE_FAILED
        return None

    def close(self) -> None:
        """Flush, close и снятие ownership; вызывается ровно один раз на команду."""
        try:
            self._stream.flush()
        except Exception:
            pass
        try:
            self._stream.close()
        except Exception:
            pass
        _release_log_lock(self._lock_stream)
        try:
            self._lock_stream.close()
        except Exception:
            pass


def _correlation_snapshot() -> dict[str, Any]:
    current = _CORRELATION.get(None)
    return dict(current) if current is not None else {}


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return any(part in normalized for part in SENSITIVE_KEY_PARTS)


def _numeric_usage_metric(key: str, value: Any) -> bool:
    """Узкое исключение редакции: проверенный числовой счётчик usage.

    Проходит только точное имя из `USAGE_METRIC_KEYS` И значение строго `int`
    (не bool, не строка). Иначе значение остаётся под консервативной редакцией.
    """
    return key in USAGE_METRIC_KEYS and type(value) is int


def _is_sensitive_query_key(key: str) -> bool:
    """Чувствителен ли query-/fragment-ключ URL.

    Имя ключа проверяется так, как его разберёт query-parser: один слой
    percent-decoding, а `+` трактуется как пробел-разделитель
    (`unquote_plus` + пробел→`_`). Без этого `%73ig` или
    `X%2DAmz%2DSignature` прошли бы мимо проверки. Затем переиспользуется
    консервативная проверка имён полей (`token`, `secret`, …) и точный список
    signed URL variants.

    Декодируется только имя; исходное написание URL и значения безопасных
    параметров в выводе сохраняются.
    """
    decoded = unquote_plus(key)
    normalized = decoded.replace(" ", "_")
    if _is_sensitive_key(normalized):
        return True
    return normalized.lower().replace("-", "_") in SIGNED_URL_QUERY_KEYS


def _redact_query_pairs(part: str) -> str:
    """Затемнить значения чувствительных пар в query или `#fragment`-части.

    `part` начинается с разделителя (`?`/`#`) и сохраняется как есть, чтобы не
    менять структуру URL. Незнакомое значение удаляется целиком, а ключ и порядок
    остальных пар остаются.
    """
    if not part:
        return part

    def _replace(match: re.Match[str]) -> str:
        key, value = match.group(1), match.group(2)
        if value and _is_sensitive_query_key(key):
            return f"{key}={REDACTED}"
        return match.group(0)

    return part[0] + _QUERY_PAIR_RE.sub(_replace, part[1:])


def _sanitize_url(url: str) -> str:
    """Убрать userinfo и подписи из абсолютного URL, сохранив хост/путь/параметры.

    Обрабатываются только URL с явной схемой (`scheme://`). Границы контракта
    описаны в `docs/plans/logging-contract.md`: это не универсальный DLP, а
    точечная редакция известных носителей credentials.
    """
    scheme_end = url.find("://")
    if scheme_end == -1:
        return url
    scheme = url[: scheme_end + 3]
    rest = url[scheme_end + 3 :]

    fragment = ""
    hash_pos = rest.find("#")
    if hash_pos != -1:
        fragment = rest[hash_pos:]
        rest = rest[:hash_pos]

    query = ""
    query_pos = rest.find("?")
    if query_pos != -1:
        query = rest[query_pos:]
        rest = rest[:query_pos]

    slash_pos = rest.find("/")
    if slash_pos == -1:
        authority, path = rest, ""
    else:
        authority, path = rest[:slash_pos], rest[slash_pos:]

    userinfo_sep = authority.rfind("@")
    if userinfo_sep != -1:
        authority = REDACTED + authority[userinfo_sep:]

    return f"{scheme}{authority}{path}{_redact_query_pairs(query)}{_redact_query_pairs(fragment)}"


def _redact_url_match(match: re.Match[str]) -> str:
    """Отредактировать одно URL-совпадение, вернув хвостовую декорацию на место."""
    url = match.group(0)
    core = url.rstrip(_URL_TRAILING_PUNCTUATION)
    tail = url[len(core) :]
    while core and core[-1] in _URL_CLOSING_TO_OPENING:
        closing = core[-1]
        opening = _URL_CLOSING_TO_OPENING[closing]
        # Парная закрывающая скобка — часть URL (например `[::1]`), одиночная —
        # декорация обрамления и возвращается в текст без редакции.
        if core.count(closing) <= core.count(opening):
            break
        tail = closing + tail
        core = core[:-1]
    return _sanitize_url(core) + tail


def redact_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Убрать известные секреты и URL-credentials из текста.

    Помимо подстановки известных `secrets` выполняется структурная редакция URL:
    userinfo и значения чувствительных query-/fragment-параметров заменяются без
    знания их значения. Хост, путь и безопасные параметры сохраняются.
    """
    result = text
    for secret in secrets:
        if secret:
            result = result.replace(secret, REDACTED)
    return _URL_RE.sub(_redact_url_match, result)


def redact(value: Any, secrets: Sequence[str] = ()) -> Any:
    """Рекурсивно отредактировать значение, включая вложенные details."""
    if isinstance(value, Mapping):
        return {
            str(key): redact(item, secrets)
            if not _is_sensitive_key(str(key)) or _numeric_usage_metric(str(key), item)
            else REDACTED
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact(item, secrets) for item in value]
    if isinstance(value, BaseException):
        return format_exception(value, secrets)
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


def format_exception(exc: BaseException, secrets: Sequence[str] = ()) -> str:
    """Отформатировать исключение, удалив из трассировки известные секреты."""
    return redact_text("".join(traceback.format_exception(exc)), secrets)


def format_exc_info(
    exc_info: tuple[type[BaseException], BaseException, TracebackType | None]
    | tuple[None, None, None],
    secrets: Sequence[str] = (),
) -> str:
    """Отформатировать `sys.exc_info()`-совместимый кортеж с редакцией секретов.

    `traceback.format_exception` разворачивает всю цепочку `__cause__`/`__context__`
    вместе с аргументами исключений, поэтому одного прохода редакции достаточно и
    для вложенных исключений. Пустой кортеж `(None, None, None)` даёт пустую строку.
    """
    return redact_text("".join(traceback.format_exception(*exc_info)), secrets)


def _redact_log_args(args: Any, secrets: Sequence[str]) -> Any:
    """Отредактировать `record.args`, сохранив тип контейнера.

    `redact()` нормализует `tuple` в `list` ради JSON, но `record.args` участвует в
    подстановке `msg % args`: смена кортежа на список ломает форматирование и может
    раскрыть аргументы сырыми. Поэтому кортеж и mapping сохраняют свой тип.
    """
    if isinstance(args, tuple):
        return tuple(_redact_log_args(item, secrets) for item in args)
    if isinstance(args, Mapping):
        return {
            key: _redact_log_args(value, secrets)
            if not _is_sensitive_key(str(key)) or _numeric_usage_metric(str(key), value)
            else REDACTED
            for key, value in args.items()
        }
    return redact(args, secrets)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class EventContext:
    """Корреляция события: команда и идентификаторы будущего Job."""

    command: str | None = None
    job_id: str | None = None
    provider: str | None = None
    remote_operation: str | None = None
    remote_job_id: str | None = None


@dataclass(frozen=True)
class EventLogger:
    """Логгер структурированных событий с редакцией секретов.

    Значения секретов используются только как цели редакции и никогда не попадают
    в запись: `config_loaded` получает исключительно имена источников.
    """

    component: str = "cli"
    stream: TextIO = field(default_factory=lambda: sys.stderr)
    secrets: tuple[str, ...] = ()
    min_level: str = "INFO"
    context: EventContext = field(default_factory=EventContext)
    file_sink: _FileLogSink | None = None
    state: _ChannelState = field(default_factory=_ChannelState)

    def child(self, **context: Any) -> EventLogger:
        """Вернуть логгер с расширенной корреляцией, не меняя исходный."""
        merged = {name: getattr(self.context, name) for name in _CORRELATION_FIELDS}
        merged.update({k: v for k, v in context.items() if v is not None})
        return replace(self, context=EventContext(**merged))

    def allows(self, level: str) -> bool:
        """Проверить, проходит ли уровень порог логирования."""
        return LEVEL_ORDER.get(level, 0) >= LEVEL_ORDER.get(self.min_level, 0)

    def event(
        self,
        event: str,
        *,
        level: str = "INFO",
        details: Mapping[str, Any] | None = None,
        exc: BaseException | None = None,
        duration_ms: int | None = None,
        omit_correlation_fields: Sequence[str] = (),
        **overrides: Any,
    ) -> dict[str, Any]:
        """Собрать и (при достаточном уровне) записать событие, вернув запись.

        `omit_correlation_fields` удаляет унаследованные поля для событий, где
        значение нельзя безопасно брать из context или correlation. Сериализация,
        write, flush, rotation и close изолированы в этом owner-е: сбой любого
        канала не выходит наружу и не меняет продуктовый результат команды.
        """
        try:
            record = self._build_record(
                event,
                level=level,
                details=details,
                exc=exc,
                duration_ms=duration_ms,
                omit_correlation_fields=omit_correlation_fields,
                overrides=overrides,
            )
        except Exception:
            # Идентичность события сохраняется даже при отказе сборки записи.
            record = {
                "timestamp_utc": _utc_now(),
                "level": level,
                "event": event,
                "component": self.component,
            }
        if self.allows(level):
            self.deliver(record)
        return record

    def _build_record(
        self,
        event: str,
        *,
        level: str,
        details: Mapping[str, Any] | None,
        exc: BaseException | None,
        duration_ms: int | None,
        omit_correlation_fields: Sequence[str],
        overrides: Mapping[str, Any],
    ) -> dict[str, Any]:
        effective: dict[str, Any] = {
            name: getattr(self.context, name) for name in _CORRELATION_FIELDS
        }
        effective.update(_correlation_snapshot())
        effective.update({k: v for k, v in overrides.items() if v is not None})
        for name in omit_correlation_fields:
            effective.pop(name, None)

        safe_details = redact(dict(details or {}), self.secrets)
        if exc is not None:
            safe_details["exception"] = format_exception(exc, self.secrets)

        record: dict[str, Any] = {
            "timestamp_utc": _utc_now(),
            "level": level,
            "event": event,
            "component": self.component,
        }
        for name in _CORRELATION_FIELDS:
            value = effective.get(name)
            if value is not None:
                record[name] = redact_text(str(value), self.secrets)
        if duration_ms is not None:
            record["duration_ms"] = int(duration_ms)
        if safe_details:
            record["details"] = safe_details
        return record

    def deliver(self, record: Mapping[str, Any]) -> None:
        """Передать готовую запись в каналы; отказ канала изолирован и ограничен."""
        state = self.state
        if state.closed:
            # После close поздние записи не дают ложных `diagnostics_unavailable`
            # и не пишут в закрытый sink.
            return
        if "stderr" not in state.failed:
            reason = self._write_stream(record)
            if reason is not None:
                self._mark_failed("stderr", reason)
        if self.file_sink is not None and "file" not in state.failed:
            reason = self.file_sink.write_record(record)
            if reason is not None:
                self._mark_failed("file", reason)

    def _write_stream(self, record: Mapping[str, Any]) -> DiagnosticsUnavailableReason | None:
        try:
            line = _serialize_record(record)
        except Exception:
            return DiagnosticsUnavailableReason.SERIALIZE_FAILED
        try:
            self.stream.write(line)
        except Exception:
            return DiagnosticsUnavailableReason.WRITE_FAILED
        try:
            self.stream.flush()
        except Exception:
            return DiagnosticsUnavailableReason.FLUSH_FAILED
        return None

    def _mark_failed(self, channel: str, reason: DiagnosticsUnavailableReason) -> None:
        self.state.failed.add(channel)
        self._report_unavailable(channel, reason)

    def _report_unavailable(self, channel: str, reason: DiagnosticsUnavailableReason) -> None:
        """Одно ограниченное безопасное событие на отказ канала, без рекурсии.

        При отказе обоих каналов продуктовый исход команды просто сохраняется:
        писать некуда, повторных попыток и рекурсивного логирования нет.
        """
        state = self.state
        if state.unavailable_notified:
            return
        targets = [name for name in ("stderr", "file") if name not in state.failed]
        if self.file_sink is None:
            targets = [name for name in targets if name != "file"]
        if not targets:
            return
        state.unavailable_notified = True
        notice: dict[str, Any] = {
            "timestamp_utc": _utc_now(),
            "level": "WARNING",
            "event": DIAGNOSTICS_UNAVAILABLE_EVENT,
            "component": self.component,
            "details": {"channel": channel, "reason": reason.value},
        }
        for name in _CORRELATION_FIELDS:
            value = getattr(self.context, name)
            if value is not None:
                notice[name] = redact_text(str(value), self.secrets)
        for target in targets:
            try:
                if target == "stderr":
                    self.stream.write(_serialize_record(notice))
                    self.stream.flush()
                elif self.file_sink is not None:
                    self.file_sink.write_record(notice)
            except Exception:
                return

    def close(self) -> None:
        """Снять stdlib-handler и освободить ресурсы; сбой close изолирован.

        Handler снимается, а вместо него остаётся `NullHandler`: поздние
        `aimedia.*`-записи (включая дочерние логгеры) не доходят до закрытого
        sink (ложных `diagnostics_unavailable` нет) и не уходят в
        `logging.lastResort` сырым текстом мимо редакции.
        """
        self.state.closed = True
        stdlib_logger = logging.getLogger("aimedia")
        for handler in list(stdlib_logger.handlers):
            if isinstance(handler, _JsonEventHandler):
                stdlib_logger.removeHandler(handler)
        stdlib_logger.addHandler(logging.NullHandler())
        if self.file_sink is not None:
            try:
                self.file_sink.close()
            except Exception:
                pass

    def app_started(self, *, command: str, version: str) -> dict[str, Any]:
        """Событие запуска команды. Не содержит конфигурационных значений."""
        return self.event(
            "app_started",
            command=command,
            details={"version": version},
        )

    def config_loaded(self, sources: Sequence[str]) -> dict[str, Any]:
        """Событие загрузки конфигурации: только имена источников, без значений."""
        return self.event("config_loaded", details={"sources": list(sources)})

    def command_finished(
        self, *, exit_code: int, duration_ms: int, error_code: str | None = None
    ) -> dict[str, Any]:
        """Terminal вызова команды: INFO для успеха, WARNING для отказа, ERROR для fault.

        На WARNING/ERROR сохраняется машинный код ошибки, а не только пустой
        stderr: exit code остаётся продуктовым исходом, `error_code` — его
        безопасное имя.
        """
        level = "INFO" if exit_code == 0 else ("ERROR" if exit_code == 1 else "WARNING")
        details: dict[str, Any] = {"exit_code": int(exit_code)}
        if error_code is not None and _MACHINE_CODE_RE.fullmatch(error_code):
            details["error_code"] = error_code
        return self.event(
            "command_finished",
            level=level,
            duration_ms=duration_ms,
            details=details,
        )


@contextmanager
def correlation(**fields: Any) -> Iterator[None]:
    """Изолировать корреляцию событий в текущем контексте выполнения.

    `contextvars` не даёт контексту одного batch-Job перетечь в соседний
    coroutine или поток.
    """
    current = _correlation_snapshot()
    current.update({k: v for k, v in fields.items() if v is not None})
    token = _CORRELATION.set(current)
    try:
        yield
    finally:
        _CORRELATION.reset(token)


class RedactingFilter(logging.Filter):
    """Фильтр stdlib-логирования, вырезающий секреты из сообщений."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self.secrets: tuple[str, ...] = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        """Отредактировать все поверхности записи до её форматирования.

        `Formatter` строит трассировку из `record.exc_info`/`record.stack_info` уже
        после фильтра, поэтому сырой `exc_info` обязан быть заменён заранее
        отредактированным текстом. Иначе секрет из `except`-ветки попадает в stderr
        в обход редакции.
        """
        record.msg = redact_text(str(record.msg), self.secrets)
        record.args = _redact_log_args(record.args, self.secrets)
        if record.exc_info:
            record.exc_text = format_exc_info(record.exc_info, self.secrets)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text, self.secrets)
        if record.stack_info:
            record.stack_info = redact_text(str(record.stack_info), self.secrets)
        return True


class _JsonEventHandler(logging.Handler):
    """Строка stdlib-логирования `aimedia.*` в том же JSON-контракте, что события.

    Фильтр `RedactingFilter` заменяет `exc_info`/`stack_info` отредактированным
    текстом до этого форматирования, поэтому запись с `exc_info` не обходит
    политику редакции, а рядом с JSONL не появляется строковый формат.
    """

    def __init__(self, logger: EventLogger) -> None:
        super().__init__()
        self._logger = logger

    def emit(self, record: logging.LogRecord) -> None:
        try:
            details: dict[str, Any] = {"message": record.getMessage()}
            if record.exc_text:
                details["exception"] = record.exc_text
            if record.stack_info:
                details["stack"] = record.stack_info
            # Уровень logger owner-а — последний фильтр: stdlib-запись дочернего
            # логгера с пониженным уровнем не обходит `min_level`.
            if self._logger.allows(record.levelname):
                self._logger.deliver(
                    {
                        "timestamp_utc": datetime.fromtimestamp(record.created, UTC)
                        .isoformat(timespec="milliseconds")
                        .replace("+00:00", "Z"),
                        "level": record.levelname,
                        "event": STDLIB_EVENT_NAME,
                        "component": record.name,
                        "details": details,
                    }
                )
        except Exception:
            return


def configure_diagnostics(
    *,
    level: str = "INFO",
    secrets: Sequence[str] = (),
    stream: TextIO | None = None,
    command: str | None = None,
    log_file: Path | None = None,
    file_policy: LogFilePolicy | None = None,
) -> EventLogger:
    """Настроить диагностические каналы (stderr + bounded file) и вернуть логгер.

    Каналы независимы: отказ журнального пути отключает только file sink, а stderr
    и продуктовый исход команды сохраняются (одно безопасное событие
    `diagnostics_unavailable` с enum-причиной). Обычная справка и `version`
    вызываются без file sink — без side effects на файловой системе.
    """
    target = stream if stream is not None else sys.stderr
    file_sink: _FileLogSink | None = None
    refusal: DiagnosticsUnavailableReason | None = None
    if log_file is not None:
        try:
            file_sink = _FileLogSink.open(Path(log_file), file_policy or LogFilePolicy())
        except _FileSinkRefused as exc:
            refusal = exc.reason
    event_logger = EventLogger(
        stream=target,
        secrets=tuple(s for s in secrets if s),
        min_level=level,
        context=EventContext(command=command),
        file_sink=file_sink,
    )

    stdlib_logger = logging.getLogger("aimedia")
    stdlib_logger.handlers.clear()
    handler = _JsonEventHandler(event_logger)
    handler.addFilter(RedactingFilter(event_logger.secrets))
    stdlib_logger.addHandler(handler)
    stdlib_logger.setLevel(LEVEL_ORDER.get(level, LEVEL_ORDER["INFO"]))
    stdlib_logger.propagate = False
    if refusal is not None:
        event_logger._mark_failed("file", refusal)
    return event_logger


@dataclass
class _RunState:
    logger: EventLogger
    started_monotonic: float


_ACTIVE: ContextVar[_RunState | None] = ContextVar("aimedia_active_logger", default=None)


def activate(logger: EventLogger) -> None:
    """Сделать логгер активным и засечь начало команды."""
    _ACTIVE.set(_RunState(logger=logger, started_monotonic=time.monotonic()))


def active_logger() -> EventLogger | None:
    """Вернуть активный логгер текущего контекста, если он есть."""
    state = _ACTIVE.get()
    return None if state is None else state.logger


def finish_active(exit_code: int, error_code: str | None = None) -> dict[str, Any] | None:
    """Записать единственный terminal и освободить ресурсы; идемпотентно.

    Повторный вызов (cleanup консольной точки входа) ничего не пишет и не
    закрывает ресурсы дважды.
    """
    state = _ACTIVE.get()
    if state is None:
        return None
    _ACTIVE.set(None)
    duration_ms = int((time.monotonic() - state.started_monotonic) * 1000)
    try:
        return state.logger.command_finished(
            exit_code=exit_code, duration_ms=duration_ms, error_code=error_code
        )
    finally:
        state.logger.close()
