"""Корневое приложение CLI aimedia.

Команды работают без обязательного API key для локальных операций. Диагностика
(`app_started`, `config_loaded`, `command_finished` и события подсистем) идёт в
stderr и bounded file-журнал; в режиме `--json` stdout содержит единственный
JSON-документ и не загрязняется диагностическими записями.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import typer
from pydantic import ValidationError
from pydantic_settings import SettingsError

from aimedia import __version__, paths
from aimedia.bootstrap import LocalApplication
from aimedia.cli.commands import register
from aimedia.cli.runtime import VALUE_OPTIONS, PublicGroup, emit
from aimedia.config import Settings
from aimedia.logging import (
    EventLogger,
    activate,
    configure_diagnostics,
    finish_active,
)

# Код возврата для ошибки настроек. Контракт `04`/baseline E00 закрепляет `4` как
# provider/configuration error; непредвиденные ошибки остаются кодом `1`.
CONFIG_ERROR_EXIT_CODE = 4

app = typer.Typer(
    name="aimedia",
    cls=PublicGroup,
    pretty_exceptions_enable=False,
    help="Локальный CLI генерации изображений через Polza.",
    add_completion=False,
    no_args_is_help=True,
)


def _emit_version(as_json: bool) -> None:
    if as_json:
        payload = {"ok": True, "data": {"version": __version__}}
        typer.echo(json.dumps(payload, ensure_ascii=False))
    else:
        typer.echo(f"aimedia {__version__}")


def _build_settings(
    config_file: str | None,
    data_dir: str | None,
    log_level: str | None,
) -> Settings:
    overrides: dict[str, object] = {}
    if data_dir is not None:
        overrides["data_dir"] = Path(data_dir)
    if log_level is not None:
        overrides["log_level"] = log_level
    return Settings.load(
        cli_overrides=overrides,
        config_file=Path(config_file) if config_file is not None else None,
    )


def _leaf_command_names(ctx: typer.Context) -> list[str]:
    """Имена фактической leaf-команды из разобранных команд Click/Typer.

    Имена разрешаются через зарегистрированное дерево команд (`get_command` по
    токенам нормализованных аргументов), а не восстанавливаются из raw argv:
    значения опций пропускаются, поэтому `image generate`, `image batch`,
    `jobs show` и `jobs sync` различимы без утечки значений опций.
    """
    names: list[str] = []
    command: Any = ctx.command
    tokens = list((ctx.obj or {}).get("normalized_args") or ())
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == "--":
            break
        key, separator, _ = token.partition("=")
        if key in VALUE_OPTIONS and not separator:
            index += 1  # значение опции не является именем команды
            continue
        if separator or token.startswith("-"):
            continue
        get_command = getattr(command, "get_command", None)
        resolved = get_command(ctx, token) if get_command is not None else None
        if resolved is None:
            break
        names.append(resolved.name or token)
        command = resolved
        if getattr(command, "commands", None) is None:
            break
    return names


def _command_path(ctx: typer.Context) -> str:
    """Нормализованный путь команды без значений опций.

    В `app_started`/`command_finished` запрещено писать сырой `sys.argv`: он
    содержит значения опций, которыми может быть ключ (например `--prompt` с
    текстом). Логируется только имя приложения и разобранный путь leaf-команды.
    """
    return " ".join([ctx.command_path, *_leaf_command_names(ctx)])


def _safe_settings_message(exc: Exception) -> str:
    """Собрать безопасное сообщение об ошибке настроек без значений.

    Печатается только перечень незаполненных полей и общая подсказка: сами значения
    (в том числе секрет, ошибочно попавший в переменную настройки) в сообщение не
    попадают.
    """
    fields: set[str] = set()
    if isinstance(exc, ValidationError):
        for error in exc.errors():
            location = error.get("loc") or ()
            if location:
                fields.add(str(location[-1]))
    detail = f"поля: {', '.join(sorted(fields))}" if fields else "проверьте значения"
    return (
        f"Не удалось загрузить настройки ({detail}). "
        "Проверьте переменные AIMEDIA_* и файл, указанный в --config."
    )


def _configure_run(
    settings: Settings, *, command: str, log_file: Path | None = None
) -> EventLogger:
    """Настроить диагностику, записать стартовые события и вернуть logger owner."""
    secret = settings.resolve_api_key()
    logger = configure_diagnostics(
        level=settings.log_level,
        secrets=(secret,) if secret else (),
        command=command,
        log_file=log_file,
    )
    activate(logger)
    logger.app_started(command=command, version=__version__)
    logger.config_loaded(settings.sources)
    return logger


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    config: str | None = typer.Option(
        None,
        "--config",
        help="Альтернативный файл настроек TOML.",
    ),
    data_dir: str | None = typer.Option(
        None,
        "--data-dir",
        help="Явный каталог данных вместо системного.",
    ),
    log_level: str | None = typer.Option(
        None,
        "--log-level",
        help="Уровень диагностики (DEBUG/INFO/WARNING/ERROR/CRITICAL).",
    ),
    json_output: bool = typer.Option(False, "--json"),
    provider: str = typer.Option("polza", "--provider"),
    quiet: bool = typer.Option(False, "--quiet"),
    verbose: bool = typer.Option(False, "--verbose"),
    no_color: bool = typer.Option(False, "--no-color"),
    show_version: bool = typer.Option(
        False,
        "--version",
        help="Показать версию и выйти.",
        is_eager=True,
    ),
) -> None:
    if show_version:
        _emit_version(as_json=json_output)
        raise typer.Exit(code=0)
    if ctx.invoked_subcommand is None:
        return
    try:
        if quiet and verbose:
            raise typer.BadParameter("--quiet и --verbose несовместимы")
        effective_level = log_level or ("DEBUG" if verbose else "WARNING" if quiet else None)
        settings = _build_settings(config, data_dir, effective_level)
    except (ValidationError, SettingsError, tomllib.TOMLDecodeError) as exc:
        # Ошибка настроек возникает до логгера; её нельзя пробрасывать сырой —
        # rich напечатал бы трассировку и включённое в неё значение (потенциальный
        # секрет). Вместо этого — короткое сообщение в stderr и код `4`, а stdout
        # остаётся чистым (в `--json` там нет мусора).
        emit(
            as_json=json_output,
            ok=False,
            error={
                "code": "CONFIGURATION_ERROR",
                "message": _safe_settings_message(exc),
                "details": {},
            },
        )
        raise typer.Exit(code=CONFIG_ERROR_EXIT_CODE) from None
    command = _command_path(ctx)
    leaf = _leaf_command_names(ctx)
    # Обычная help/version — без side effects: file sink для них не открывается.
    log_file = (
        None if not leaf or leaf[-1] in {"version", "help"} else paths.log_file(settings.data_dir)
    )
    logger = _configure_run(settings, command=command, log_file=log_file)
    ctx.obj.update(
        application=LocalApplication(settings, logger=logger),
        provider=provider,
        as_json=json_output,
        no_color=no_color,
        quiet=quiet,
    )


@app.command()
def version(
    ctx: typer.Context,
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Вывести машинно читаемый JSON.",
    ),
) -> None:
    """Показать версию aimedia."""
    _emit_version(as_json=json_output or ctx.obj.get("as_json", False))


def _exit_code_of(exc: SystemExit) -> int:
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


def main() -> None:
    """Точка входа console script `aimedia`."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    exit_code = 0
    try:
        app()
    except SystemExit as exc:
        exit_code = _exit_code_of(exc)
        raise
    except BaseException:  # noqa: BLE001 - фиксируем код до проброса исключения
        exit_code = 1
        raise
    finally:
        finish_active(exit_code)


register(app)
