"""Whole-stdout JSON, global argv normalization and safe exception boundary."""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import tomllib
from collections.abc import Coroutine, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass
from typing import Any

import typer
from pydantic import ValidationError
from pydantic_settings import SettingsError
from typer import _click as click
from typer._click.exceptions import UsageError
from typer.core import TyperGroup
from typer.exceptions import Abort

from aimedia.application.recovery import RecoveryReceipt, build_recovery_receipt
from aimedia.application.single_image import ImageHistoryError
from aimedia.domain.errors import DomainError, ProviderError
from aimedia.domain.job import Job
from aimedia.logging import active_logger, finish_active, redact
from aimedia.presentation import PublicDocument, public_unconfirmed_execution_view
from aimedia.registry.errors import RegistryError
from aimedia.storage.errors import StorageError

GLOBAL_VALUES = {"--provider", "--config", "--data-dir", "--log-level"}
GLOBAL_FLAGS = {"--json", "--quiet", "--verbose", "--no-color"}
VALUE_OPTIONS = GLOBAL_VALUES | {
    "--prompt",
    "--prompt-file",
    "--image",
    "--model",
    "--resolution",
    "--aspect-ratio",
    "--quality",
    "--background",
    "--format",
    "--native-format",
    "--max-images",
    "--seed",
    "--out",
    "--name",
    "--concurrency",
    "--limit",
    "--status",
    "--wait-timeout",
    "--poll-interval",
    "--file",
    "--receipt",
}


def normalize_args(args: Sequence[str]) -> tuple[list[str], list[tuple[str, str]]]:
    globals_: list[str] = []
    rest: list[str] = []
    sources: list[tuple[str, str]] = []
    values: dict[str, str] = {}
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            rest.extend(args[i:])
            break
        key, sep, inline = token.partition("=")
        if key in VALUE_OPTIONS:
            if sep:
                value = inline
                pair = [token]
            else:
                if i + 1 >= len(args):
                    raise UsageError("Значение опции отсутствует")
                i += 1
                value = args[i]
                pair = [token, value]
            if key in GLOBAL_VALUES:
                if key in values and values[key] != value:
                    raise UsageError("Конфликт глобальных опций")
                if key not in values:
                    globals_.extend(pair)
                    values[key] = value
            else:
                rest.extend(pair)
            if key in {"--prompt", "--prompt-file"}:
                sources.append((key, value))
        elif token in GLOBAL_FLAGS:
            if token not in globals_:
                globals_.append(token)
        else:
            rest.append(token)
        i += 1
    return globals_ + rest, sources


def _json_requested(args: Sequence[str]) -> bool:
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            break
        if token == "--json":
            return True
        key, separator, _ = token.partition("=")
        if key in VALUE_OPTIONS and not separator:
            i += 1
        i += 1
    return False


def _publicly_projected(data: object) -> bool:
    """Данные уже спроецированы функциями `aimedia.presentation`.

    Это не флаг для произвольного словаря: маркер ставит только presentation,
    и повторная blanket-редакция уже построенного публичного Job не должна
    разрушать проверенные числовые счётчики (карточка L1). Прочие потребители
    `emit` — config, models, help, costs, общие ошибки — остаются под редакцией.
    """
    if isinstance(data, PublicDocument):
        return True
    return isinstance(data, list) and all(isinstance(item, PublicDocument) for item in data)


def emit(
    data: object = None,
    *,
    as_json: bool = False,
    ok: bool = True,
    error: dict[str, object] | None = None,
) -> None:
    payload: dict[str, object] = {"ok": ok}
    if data is not None:
        payload["data"] = data
    if error is not None:
        payload["error"] = error
    public = _publicly_projected(data)
    if as_json:
        typer.echo(
            json.dumps(payload if public else redact(payload), ensure_ascii=False, default=str)
        )
    elif error is not None:
        typer.echo(str(error["message"]), err=True)
        if data is not None:
            typer.echo(
                json.dumps(
                    data if public else redact(data), ensure_ascii=False, indent=2, default=str
                )
            )
    elif isinstance(data, str):
        typer.echo(data)
    else:
        typer.echo(
            json.dumps(data if public else redact(data), ensure_ascii=False, indent=2, default=str)
        )


def job_exit(code: str) -> int:
    if code == "REMOTE_GENERATION_FAILED":
        return 5
    if code in {"JOB_TIMEOUT", "PROVIDER_TIMEOUT"}:
        return 6
    if code == "JOB_WAIT_INTERRUPTED":
        return 130
    if code.startswith("PROVIDER_") or code in {"SUBMIT_UNCERTAIN", "UNKNOWN_PROVIDER"}:
        return 4
    if code == "JOB_OWNED":
        # Занятость execution owner (C5): exit storage, но отдельный code и своё
        # сообщение — это не повреждение истории.
        return 8
    if code in {
        "IMAGE_FINALIZATION_FAILED",
        "INPUT_ARCHIVE_FAILED",
        "OUTPUT_WRITE_FAILED",
        "ARTIFACT_DOWNLOAD_FAILED",
        "ARTIFACT_INTEGRITY_FAILED",
        "INPUT_FILE_NOT_FOUND",
        "UNSUPPORTED_INPUT_FORMAT",
    }:
        return 7
    return 3


@dataclass(frozen=True)
class InterruptedExecution:
    """Типизированный результат прерванного запуска с известным снимком истории.

    Прерывание перехвачено внутри coroutine boundary — до выхода из
    `asyncio.Runner`, который настоящий SIGINT может преобразовать в новое
    исключение без исходной цепочки. Так известный `ImageHistoryError.job`
    доходит до внешней публичной границы и переживает её.
    """

    job: Job


def run_interruptible(coro: Coroutine[Any, Any, Job]) -> Job | InterruptedExecution:
    """Запустить coroutine, сохранив известный снимок истории при прерывании.

    Прерывание без известного снимка пробрасывается как есть: semantics
    interruption сохраняется обычной границей (exit 130).
    """

    async def carrier() -> Job | InterruptedExecution:
        try:
            return await coro
        except (KeyboardInterrupt, asyncio.CancelledError) as exc:
            cause = exc.__cause__
            if isinstance(cause, ImageHistoryError):
                return InterruptedExecution(cause.job)
            raise

    return asyncio.run(carrier())


def _history_explanation(job: Job, receipt: RecoveryReceipt | None) -> str:
    """Пояснение human-режима: разрешённые идентификаторы без обещаний сверх фактов."""
    lines = ["Локальная история Job не подтверждена; повторный submit не выполнялся."]
    if receipt is None:
        lines.append("Удалённый идентификатор неизвестен: восстановление по нему невозможно.")
        return "\n".join(lines)
    ref = receipt.remote_ref
    operation = ref.operation
    assert operation is not None  # RecoveryReceipt валидирует документированную operation
    lines.append(
        "Полный JSON-envelope напечатан в stdout: сохраните его в файл целиком и "
        f"выполните aimedia jobs reconcile {receipt.job_id} --receipt ФАЙЛ --json."
    )
    lines.append(f"Известный remote job: {ref.remote_job_id} (operation: {operation.value}).")
    return "\n".join(lines)


def emit_history_failure(*, as_json: bool, code: str, message: str, job: Job) -> None:
    """Один envelope history-отказа с типизированными details (карточка C1).

    JSON-режим — обычный единственный stdout-envelope. Human-режим —
    документированное исключение human-контракта: пояснение и разрешённые
    идентификаторы идут в stderr, а полный пригодный для `--receipt`
    JSON-envelope печатается в stdout целиком, без ручной обёртки и повторной
    генерации. Bare receipt вместо envelope не печатается.
    """
    receipt = build_recovery_receipt(job)
    details: dict[str, object] = {"unconfirmed_execution": public_unconfirmed_execution_view(job)}
    if receipt is not None:
        details["recovery_receipt"] = receipt.model_dump(mode="json")
    error: dict[str, object] = {"code": code, "message": message, "details": details}
    if as_json:
        emit(as_json=True, ok=False, error=error)
        return
    typer.echo(_history_explanation(job, receipt), err=True)
    typer.echo(json.dumps(redact({"ok": False, "error": error}), ensure_ascii=False, default=str))


# Машиночитаемое имя безопасно как имя класса: без пробелов, путей и текста.
_FAULT_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def _log_unexpected_fault(exc: BaseException) -> None:
    """Неожиданная внутренняя ошибка: безопасные type/stage/code, без args/traceback.

    Prompt, локальные абсолютные пути, raw response и exception args/cause
    запрещены даже DEBUG-уровнем: в запись попадает только проверенное имя
    класса исключения, стадия и машинный код.
    """
    logger = active_logger()
    if logger is None:
        return
    name = type(exc).__name__
    logger.event(
        "internal_error",
        level="ERROR",
        details={
            "stage": "command",
            "code": "INTERNAL_ERROR",
            "error_type": name if _FAULT_TYPE_RE.fullmatch(name) else "Exception",
        },
    )


class PublicGroup(TyperGroup):
    """The same boundary applies to installed entrypoint and CliRunner."""

    def main(
        self,
        args: Sequence[str] | None = None,
        prog_name: str | None = None,
        complete_var: str | None = None,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
        **kwargs: Any,
    ) -> Any:
        raw = list(sys.argv[1:] if args is None else args)
        as_json = _json_requested(raw)
        exit_code = 0
        code: str | None = None
        local = None
        try:
            normalized, sources = normalize_args(raw)
            context = kwargs.setdefault("obj", {})
            context.update(
                sources=sources, as_json=as_json, emitted=False, normalized_args=normalized
            )
            local = context
            kwargs["standalone_mode"] = False
            if as_json and "--help" in normalized:
                captured = io.StringIO()
                with redirect_stdout(captured):
                    result = super().main(
                        args=normalized,
                        prog_name=prog_name,
                        complete_var=complete_var,
                        windows_expand_args=False,
                        **kwargs,
                    )
                emit({"help": captured.getvalue()}, as_json=True)
            else:
                result = super().main(
                    args=normalized,
                    prog_name=prog_name,
                    complete_var=complete_var,
                    windows_expand_args=False,
                    **kwargs,
                )
            if isinstance(result, int):
                exit_code = result
                # Locked Typer converts KeyboardInterrupt into return code 130
                # even in non-standalone mode. Emit the missing public result.
                if result == 130 and not context.get("emitted"):
                    code = "JOB_WAIT_INTERRUPTED"
                    emit(
                        as_json=as_json,
                        ok=False,
                        error={
                            "code": "JOB_WAIT_INTERRUPTED",
                            "message": "Локальное ожидание прервано; remote cancel не отправлен",
                            "details": {},
                        },
                    )
                raise SystemExit(result)
            return result
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else 1
            raise
        except click.ClickException:
            # Parser values can contain secrets: never echo raw Click messages.
            exit_code, code, message = (
                2,
                "INVALID_ARGUMENT",
                "Неверные аргументы; используйте --help",
            )
        except (KeyboardInterrupt, asyncio.CancelledError, Abort):
            exit_code, code, message = (
                130,
                "JOB_WAIT_INTERRUPTED",
                "Локальное ожидание прервано; remote cancel не отправлен",
            )
        except ProviderError as exc:
            exit_code, code, message = job_exit(exc.error.code), exc.error.code, exc.error.message
        except DomainError as exc:
            error = exc.to_job_error()
            exit_code, code, message = job_exit(error.code), error.code, error.message
        except RegistryError as exc:
            exit_code, code, message = (
                3,
                exc.code,
                "Модель/provider не найдены или каталог невалиден",
            )
        except ImageHistoryError as exc:
            # History не подтверждена (C1): типизированный carrier отдельно от
            # обычной storage-ошибки — снимок знания и, когда ref пригоден, receipt.
            emit_history_failure(
                as_json=as_json,
                code="DATABASE_ERROR",
                message="История не подтверждена; повторный submit запрещён",
                job=exc.job,
            )
            code = "DATABASE_ERROR"
            exit_code = 8
            raise SystemExit(exit_code) from None
        except StorageError:
            exit_code, code, message = (
                8,
                "DATABASE_ERROR",
                "История не подтверждена; повторный submit запрещён",
            )
        except (ValidationError, SettingsError, tomllib.TOMLDecodeError):
            exit_code, code, message = 4, "CONFIGURATION_ERROR", "Не удалось загрузить настройки"
        except OSError:
            exit_code, code, message = (
                7,
                "OUTPUT_WRITE_FAILED",
                "Локальная файловая операция не выполнена",
            )
        except Exception as exc:
            exit_code, code, message = 1, "INTERNAL_ERROR", "Непредвиденная внутренняя ошибка"
            _log_unexpected_fault(exc)
        finally:
            if local and local.get("application"):
                local["application"].close()
            if code is None and local and isinstance(local.get("error_code"), str):
                code = local["error_code"]
            finish_active(exit_code, code)
        # Click's standalone boundary must not print usage before our JSON.
        # super.main below is always invoked with standalone_mode=False.
        emit(as_json=as_json, ok=False, error={"code": code, "message": message, "details": {}})
        raise SystemExit(exit_code)
