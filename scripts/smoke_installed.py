#!/usr/bin/env python
"""Установленная приёмка aimedia: чистый venv, wheel и CLI вне checkout.

Д-шаг релизного инструментария: скрипт принимает **уже собранные** ассеты
(`wheel`, `sdist`, `runtime-constraints.txt`), сам ничего не собирает и не
публикует. Проверки выполняются по замороженному контракту
`tests/fixtures/release/expected_cli_contract.json` (12 записей каталога,
11 packaged help-тем, exit-контракты, гиф-ветка F1-GIF).

Изоляция по TEST/RELEASE-контрактам:

- установка wheel идёт в **disposable venv** во временном каталоге; обычный
  пользовательский uv tool root не используется;
- все команды CLI запускаются вне checkout, `PYTHONPATH` — только каталог
  offline-guard (`tests/offline`, `sitecustomize.py`), не `src`;
- секреты и proxy-переменные удаляются T1-политикой
  (`tests/offline/offline_policy.py`): печатаются только имена удалённых
  переменных, значения не читаются и не логируются;
- явные owned `--config`/`--data-dir`/`--file` указывают внутрь рабочего
  каталога; пользовательский data-root и системный `settings.toml` не читаются
  и не изменяются; платных запросов нет, история остаётся пустой.

Команды запускаются списком argv через `subprocess` без `shell=True`; скрипт
возвращает сырой exit code первой провалившейся проверки и сохраняет каждый
сырой код в `report.json`. Формат checksums — `<hash>  *<name>` (SHA256SUMS).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

# Общая T1-политика живёт рядом с тестами и импортируется по пути: скрипт
# запускается обычным Python-процессом, а не через pytest.
OFFLINE_POLICY_PATH = REPO_ROOT / "tests" / "offline" / "offline_policy.py"
CONTRACT_PATH = REPO_ROOT / "tests" / "fixtures" / "release" / "expected_cli_contract.json"

CONSTRAINTS_NAME = "runtime-constraints.txt"
CHECKSUMS_NAME = "SHA256SUMS"

# Замороженный чек-лист шагов приёмки. Порядок обязателен: конфигурация
# создаётся до её чтения, архивы проверяются до установки.
SMOKE_STEPS: tuple[str, ...] = (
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

# Python для disposable venv той же минорной версии, что `requires-python`.
VENV_PYTHON_VERSION = "3.12"

_WHEEL_NAME_RE = re.compile(r"^aimedia-(?P<version>.+)-py3-none-any\.whl$")
_SDIST_NAME_RE = re.compile(r"^aimedia-(?P<version>.+)\.tar\.gz$")
_SDIST_ROOT_RE = re.compile(r"^aimedia-[^/]+$")
_CHECKSUM_LINE_RE = re.compile(r"^(?P<hash>[0-9a-f]{64})  \*(?P<name>.+)$")

# Приватные каталоги агентов/истории и кешей не входят ни в один архив.
_ARCHIVE_DIR_FORBIDDEN = frozenset(
    {".pi", ".serena", "retrospectives", "aimedia-api-spike-r0", "__pycache__", ".venv"}
)
_ARCHIVE_SUFFIX_FORBIDDEN = (".pyc", ".pyo", ".sqlite3", ".db")
# В wheel не входят чужие деревья: только пакет `aimedia` и dist-info.
_WHEEL_FOREIGN_TREES = frozenset(
    {
        "tests",
        "docs",
        "scripts",
        "instructions",
        ".github",
        "aimedia-api-spike-r0",
        "retrospectives",
    }
)

# `importlib.metadata`: версия установленного пакета и отсутствие editable-режима
# (direct_url.json с `dir_info` означает editable/локальный каталог, не wheel).
_METADATA_PROBE = (
    "import json\n"
    "from importlib.metadata import distribution\n"
    "dist = distribution('aimedia')\n"
    "direct_url = dist.read_text('direct_url.json') or ''\n"
    "print(json.dumps({'version': dist.version, 'editable': '\"dir_info\"' in direct_url}))\n"
)


class SmokeFailure(Exception):
    """Проверка не пройдена: безопасное сообщение без секретов и сырого вывода."""


@dataclass(frozen=True)
class CliCheck:
    """Одна установленная команда с ожидаемым exit/envelope-кодом."""

    name: str
    argv: tuple[str, ...]
    expect_exit: int = 0
    expect_code: str | None = None


@dataclass
class StepResult:
    """Итог шага с сырым exit code."""

    name: str
    exit_code: int
    detail: str = ""


@dataclass
class SmokeReport:
    steps: list[StepResult] = field(default_factory=list)
    removed_env: tuple[str, ...] = ()
    assets: dict[str, str] = field(default_factory=dict)


def load_offline_policy() -> ModuleType:
    """Загрузить общую T1-политику `tests/offline/offline_policy.py`."""
    spec = importlib.util.spec_from_file_location("offline_policy", OFFLINE_POLICY_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - защита от повреждения репо
        raise RuntimeError(f"Не удалось загрузить offline-политику: {OFFLINE_POLICY_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["offline_policy"] = module
    spec.loader.exec_module(module)
    return module


offline_policy = load_offline_policy()
GUARD_DIR = offline_policy.GUARD_DIR


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checksum_line(name: str, digest: str) -> str:
    """Строка SHA256SUMS формата `<hash>  *<name>`."""
    return f"{digest}  *{name}"


def write_checksums(path: Path, entries: Sequence[tuple[str, str]]) -> None:
    path.write_text(
        "".join(checksum_line(name, digest) + "\n" for name, digest in entries),
        encoding="utf-8",
    )


def parse_checksums(text: str) -> dict[str, str]:
    """Разобрать SHA256SUMS; любая строка вне формата — отказ, не пропуск."""
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _CHECKSUM_LINE_RE.fullmatch(line)
        if match is None:
            raise SmokeFailure(f"Строка checksums вне формата <hash>  *<name>: {line!r}")
        parsed[match.group("name")] = match.group("hash")
    return parsed


def parse_envelope(stdout: str) -> dict[str, Any]:
    """Ровно один JSON-объект на весь stdout (контракт help cli.json)."""
    try:
        document = json.loads(stdout)
    except ValueError:
        raise SmokeFailure("stdout не является одним JSON-документом") from None
    if not isinstance(document, dict):
        raise SmokeFailure("JSON-энвелоп должен быть объектом")
    return document


def envelope_errors(payload: Mapping[str, Any], *, ok: bool, code: str | None = None) -> list[str]:
    """Расхождения энвелопа с публичным контрактом; пустой список — соответствие."""
    errors: list[str] = []
    if payload.get("ok") is not ok:
        errors.append(f"ok={payload.get('ok')!r}, ожидалось {ok!r}")
    if ok:
        if "error" in payload:
            errors.append("успех несёт ветвь error")
        if "data" not in payload:
            errors.append("успех без ветви data")
        return errors
    error = payload.get("error")
    if not isinstance(error, dict):
        errors.append("отказ без ветви error")
        return errors
    for key in ("code", "message", "details"):
        if key not in error:
            errors.append(f"error без поля {key}")
    if "details" in error and not isinstance(error["details"], dict):
        errors.append("details не является объектом")
    if code is not None and error.get("code") != code:
        errors.append(f"error.code={error.get('code')!r}, ожидалось {code!r}")
    return errors


def gif_help_errors(output: str) -> list[str]:
    """Гиф-ветка F1-GIF: help обязан упоминать `--native-format` и `gif`."""
    errors: list[str] = []
    if "--native-format" not in output:
        errors.append("help не упоминает --native-format")
    if "gif" not in output:
        errors.append("help не упоминает gif")
    return errors


def _package_parts(name: str, *, wheel: bool) -> list[str]:
    parts = [part for part in name.replace("\\", "/").split("/") if part]
    if (
        not wheel
        and len(parts) > 1
        and _SDIST_ROOT_RE.fullmatch(parts[0]) is not None
        and not parts[0].endswith(".dist-info")
    ):
        parts = parts[1:]
    return parts


def forbidden_member_reason(name: str, *, wheel: bool) -> str | None:
    """Почему member архива запрещён; `None` — member допустим.

    Секреты (`.env`), БД, кеши и приватные каталоги агентов не входят ни в один
    архив; корневой публичный `.env.example` допустим (Git-ignore исключение
    `!/.env.example`); в wheel не входят чужие деревья (tests/docs/scripts).
    """
    parts = _package_parts(name, wheel=wheel)
    if not parts:
        return "empty-path"
    filename = parts[-1]
    for part in parts:
        if part in _ARCHIVE_DIR_FORBIDDEN:
            return f"private-dir:{part}"
    if filename == ".env":
        return "secret-env"
    if filename.startswith(".env.") and not (filename == ".env.example" and len(parts) == 1):
        return "secret-env-template"
    if filename.endswith(_ARCHIVE_SUFFIX_FORBIDDEN):
        return "cache-or-database-file"
    if parts[0] == "artifacts":
        return "top-level-artifacts"
    if wheel and parts[0] in _WHEEL_FOREIGN_TREES:
        return f"wheel-foreign-tree:{parts[0]}"
    return None


def scan_archive_members(names: Iterable[str], *, wheel: bool) -> list[str]:
    """Все запрещённые members с причинами, в формате `member: reason`."""
    problems = []
    for name in names:
        reason = forbidden_member_reason(name, wheel=wheel)
        if reason is not None:
            problems.append(f"{name}: {reason}")
    return problems


def archive_version(filename: str) -> str | None:
    """Версия из имени wheel/sdist; иные имена не разбираются."""
    for pattern in (_WHEEL_NAME_RE, _SDIST_NAME_RE):
        match = pattern.fullmatch(filename)
        if match is not None:
            return match.group("version")
    return None


def smoke_env(base: Mapping[str, str] | None = None) -> tuple[dict[str, str], tuple[str, ...]]:
    """Окружение дочерних проверок: секреты/proxy удалены, PYTHONPATH — guard.

    Возвращаются только **имена** удалённых переменных (маскировка): значения
    секретов не читаются и не попадают ни в отчёт, ни в окружение ребёнка.
    `PYTHONPATH` содержит ровно каталог offline-guard — не `src`, не checkout.
    """
    env = dict(os.environ if base is None else base)
    removed = list(offline_policy.scrub_secret_env(env))
    removed.extend(offline_policy.scrub_proxy_env(env))
    for name in ("AIMEDIA_CONFIG", "AIMEDIA_DATA_DIR"):
        if name in env:
            del env[name]
            removed.append(name)
    env["PYTHONPATH"] = GUARD_DIR
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["UV_OFFLINE"] = "1"
    return env, tuple(removed)


def run_command(
    argv: Sequence[str], *, env: Mapping[str, str], cwd: Path, timeout: float = 300.0
) -> subprocess.CompletedProcess[str]:
    """Запустить команду списком argv без shell и вернуть сырой exit code."""
    return subprocess.run(
        list(argv),
        cwd=str(cwd),
        env=dict(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=timeout,
    )


def build_cli_checks(
    *, aimedia_bin: Path, work_dir: Path, contract: Mapping[str, Any]
) -> tuple[CliCheck, ...]:
    """Чек-лист установленных команд: version/help/темы/модели/config/история.

    Все команды (кроме eager `--version`, который выходит до настроек) получают
    явные owned `--config` и `--data-dir` внутри `work_dir`; пользовательский
    data-root и системный TOML не читаются.
    """
    binary = str(aimedia_bin)
    config = work_dir / "config" / "settings.toml"
    data_dir = work_dir / "data"
    isolated = ("--config", str(config), "--data-dir", str(data_dir))
    success = int(contract["exit_codes"]["success"])
    checks: list[CliCheck] = [
        CliCheck("version-flag", (binary, "--version"), success),
        CliCheck("version-json", (binary, *isolated, "--json", "version"), success),
        CliCheck(
            "help-human-getting-started",
            (binary, *isolated, "help", "getting-started"),
            success,
        ),
        CliCheck("help-list-json", (binary, *isolated, "--json", "help"), success),
    ]
    for topic in contract["help_topics"]:
        checks.append(
            CliCheck(
                f"help-topic-raw-{topic}", (binary, *isolated, "help", topic, "--raw"), success
            )
        )
        checks.append(
            CliCheck(
                f"help-topic-json-{topic}", (binary, *isolated, "--json", "help", topic), success
            )
        )
    checks.append(
        CliCheck("models-list-json", (binary, *isolated, "--json", "models", "list"), success)
    )
    for entry in contract["models"]:
        model_id = entry["model_id"]
        checks.append(
            CliCheck(
                f"models-show-{model_id}",
                (binary, *isolated, "--json", "models", "show", model_id),
                success,
            )
        )
    checks.append(
        CliCheck("providers-list-json", (binary, *isolated, "--json", "providers", "list"), success)
    )
    checks.append(
        CliCheck(
            "config-init",
            (binary, *isolated, "--json", "config", "init", "--file", str(config)),
            success,
        )
    )
    checks.append(
        CliCheck("config-show-json", (binary, *isolated, "--json", "config", "show"), success)
    )
    checks.append(
        CliCheck(
            "config-validate-json", (binary, *isolated, "--json", "config", "validate"), success
        )
    )
    checks.append(
        CliCheck("history-empty-json", (binary, *isolated, "--json", "jobs", "recent"), success)
    )
    for case in contract["invalid_input_envelopes"]:
        checks.append(
            CliCheck(
                f"invalid-input-{case['name']}",
                (binary, *isolated, "--json", *case["argv"]),
                int(case["exit_code"]),
                str(case["error_code"]),
            )
        )
    checks.append(
        CliCheck("gif-branch-help", (binary, *isolated, "image", "generate", "--help"), success)
    )
    return tuple(checks)


def _require(errors: Sequence[str], context: str) -> None:
    if errors:
        raise SmokeFailure(f"{context}: " + "; ".join(errors))


def _invoke(
    check: CliCheck, *, env: Mapping[str, str], work_dir: Path
) -> subprocess.CompletedProcess[str]:
    completed = run_command(check.argv, env=env, cwd=work_dir)
    if completed.returncode != check.expect_exit:
        raise SmokeFailure(
            f"{check.name}: raw exit {completed.returncode}, ожидалось {check.expect_exit}"
        )
    return completed


def run_smoke(
    *, assets_dir: Path, work_dir: Path | None = None, report_dir: Path | None = None
) -> int:
    """Выполнить чек-лист приёмки и вернуть сырой exit code первого отказа."""
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    work = (work_dir or Path(tempfile.mkdtemp(prefix="aimedia-installed-smoke-"))).absolute()
    work.mkdir(parents=True, exist_ok=True)
    report_root = (report_dir or work).absolute()
    report_root.mkdir(parents=True, exist_ok=True)
    env, removed = smoke_env()
    report = SmokeReport(removed_env=removed)

    state: dict[str, Any] = {}
    handlers = {
        "verify-assets": lambda: _step_verify_assets(assets_dir, contract, state),
        "archive-members": lambda: _step_archive_members(state),
        "create-venv": lambda: _step_create_venv(env, work, state),
        "install-wheel": lambda: _step_install_wheel(env, work, state),
        "installed-metadata": lambda: _step_installed_metadata(env, work, state),
        "cli-version": lambda: _step_cli_version(contract, env, work, state),
        "cli-help": lambda: _step_cli_help(contract, env, work, state),
        "cli-help-topics": lambda: _step_cli_help_topics(contract, env, work, state),
        "cli-models": lambda: _step_cli_models(contract, env, work, state),
        "cli-providers": lambda: _step_cli_providers(contract, env, work, state),
        "cli-config": lambda: _step_cli_config(contract, env, work, state),
        "cli-history-empty": lambda: _step_cli_history_empty(contract, env, work, state),
        "cli-invalid-input": lambda: _step_cli_invalid_input(contract, env, work, state),
        "cli-gif-help": lambda: _step_cli_gif_help(contract, env, work, state),
        "provenance-checksums": lambda: _step_provenance(state, report, report_root),
    }

    overall = 0
    for step in SMOKE_STEPS:
        try:
            detail = handlers[step]()
            result = StepResult(name=step, exit_code=0, detail=detail)
        except SmokeFailure as exc:
            result = StepResult(name=step, exit_code=1, detail=str(exc))
        except subprocess.TimeoutExpired:
            result = StepResult(name=step, exit_code=1, detail="Таймаут дочернего процесса")
        except Exception as exc:
            # Каскадный отказ шага (KeyError по state раннего шага и т.п.) не
            # должен уносить smoke traceback'ом: шаг помечается именем типа, а
            # report.json пишется всегда, включая каскад.
            result = StepResult(name=step, exit_code=1, detail=type(exc).__name__)
        report.steps.append(result)
        if result.exit_code != 0 and overall == 0:
            overall = result.exit_code
    report.assets.update(state.get("digests", {}))

    (report_root / "report.json").write_text(
        json.dumps(asdict(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for step in report.steps:
        status = "ok" if step.exit_code == 0 else f"FAIL({step.exit_code})"
        print(f"[{status}] {step.name}: {step.detail}", file=sys.stderr)
    return overall


def _step_verify_assets(
    assets_dir: Path, contract: Mapping[str, Any], state: dict[str, Any]
) -> str:
    wheels = sorted(assets_dir.glob("*.whl"))
    sdists = sorted(assets_dir.glob("*.tar.gz"))
    constraints = assets_dir / CONSTRAINTS_NAME
    if len(wheels) != 1 or len(sdists) != 1:
        raise SmokeFailure(
            f"Ожидаются ровно один wheel и один sdist в {assets_dir}: "
            f"wheel={len(wheels)}, sdist={len(sdists)}"
        )
    if not constraints.is_file():
        raise SmokeFailure(f"Нет файла constraints: {constraints}")
    wheel_version = archive_version(wheels[0].name)
    sdist_version = archive_version(sdists[0].name)
    if wheel_version is None or sdist_version is None or wheel_version != sdist_version:
        raise SmokeFailure(
            f"Имена архивов не согласованы: wheel={wheels[0].name}, sdist={sdists[0].name}"
        )
    state.update(wheel=wheels[0], sdist=sdists[0], constraints=constraints, version=wheel_version)
    return f"wheel+sdist {wheel_version}, constraints {CONSTRAINTS_NAME}"


def _step_archive_members(state: dict[str, Any]) -> str:
    with zipfile.ZipFile(state["wheel"]) as archive:
        wheel_names = archive.namelist()
    with tarfile.open(state["sdist"]) as archive:
        sdist_names = archive.getnames()
    problems = scan_archive_members(wheel_names, wheel=True)
    problems.extend(scan_archive_members(sdist_names, wheel=False))
    if problems:
        raise SmokeFailure("Запрещённые members архивов: " + "; ".join(problems))
    return f"wheel {len(wheel_names)} members, sdist {len(sdist_names)} members, чисто"


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _aimedia_bin(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "aimedia.exe"
    return venv_dir / "bin" / "aimedia"


def _step_create_venv(env: Mapping[str, str], work: Path, state: dict[str, Any]) -> str:
    venv_dir = work / "venv"
    completed = run_command(
        ["uv", "--no-config", "venv", "--python", VENV_PYTHON_VERSION, str(venv_dir)],
        env=env,
        cwd=work,
    )
    if completed.returncode != 0:
        raise SmokeFailure(f"uv venv raw exit {completed.returncode}")
    state.update(
        venv_dir=venv_dir, venv_python=_venv_python(venv_dir), aimedia_bin=_aimedia_bin(venv_dir)
    )
    return f"disposable venv {venv_dir}"


def _step_install_wheel(env: Mapping[str, str], work: Path, state: dict[str, Any]) -> str:
    completed = run_command(
        [
            "uv",
            "--no-config",
            "pip",
            "install",
            "--offline",
            "--python",
            str(state["venv_python"]),
            "--constraints",
            str(state["constraints"]),
            str(state["wheel"]),
        ],
        env=env,
        cwd=work,
    )
    if completed.returncode != 0:
        raise SmokeFailure(f"uv pip install raw exit {completed.returncode}")
    return f"установлен {state['wheel'].name} с constraints"


def _step_installed_metadata(env: Mapping[str, str], work: Path, state: dict[str, Any]) -> str:
    completed = run_command([str(state["venv_python"]), "-c", _METADATA_PROBE], env=env, cwd=work)
    if completed.returncode != 0:
        raise SmokeFailure(f"проверка importlib.metadata raw exit {completed.returncode}")
    try:
        probe = json.loads(completed.stdout)
    except ValueError:
        raise SmokeFailure("importlib.metadata probe не вернул JSON") from None
    if probe.get("version") != state["version"]:
        raise SmokeFailure(
            f"версия установки {probe.get('version')!r} != {state['version']!r} из wheel"
        )
    if probe.get("editable") is not False:
        raise SmokeFailure("установка распознана как editable, ожидался обычный wheel")
    return f"importlib.metadata version {state['version']}, не editable"


def _checks_by_name(
    contract: Mapping[str, Any], work: Path, state: dict[str, Any]
) -> dict[str, CliCheck]:
    return {
        check.name: check
        for check in build_cli_checks(
            aimedia_bin=state["aimedia_bin"], work_dir=work, contract=contract
        )
    }


def _step_cli_version(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    human = _invoke(checks["version-flag"], env=env, work_dir=work)
    if f"aimedia {state['version']}" not in human.stdout:
        raise SmokeFailure("человеческий --version не называет версию пакета")
    machine = _invoke(checks["version-json"], env=env, work_dir=work)
    payload = parse_envelope(machine.stdout)
    _require(envelope_errors(payload, ok=True), "version --json")
    if payload["data"].get("version") != state["version"]:
        raise SmokeFailure("version --json называет другую версию")
    return f"--version и version --json: {state['version']}"


def _step_cli_help(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    human = _invoke(checks["help-human-getting-started"], env=env, work_dir=work)
    if not human.stdout.strip():
        raise SmokeFailure("human help пуст")
    machine = _invoke(checks["help-list-json"], env=env, work_dir=work)
    payload = parse_envelope(machine.stdout)
    _require(envelope_errors(payload, ok=True), "help --json")
    topics = [item.get("topic") for item in payload["data"]]
    if topics != list(contract["help_topics"]):
        raise SmokeFailure(f"список help-тем {topics!r} != замороженному контракту")
    return f"human help и список {len(topics)} тем"


def _step_cli_help_topics(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    for topic in contract["help_topics"]:
        raw = _invoke(checks[f"help-topic-raw-{topic}"], env=env, work_dir=work)
        if not raw.stdout.strip() or raw.stdout.startswith("---"):
            raise SmokeFailure(f"тема {topic}: --raw пуст или несёт front matter")
        machine = _invoke(checks[f"help-topic-json-{topic}"], env=env, work_dir=work)
        payload = parse_envelope(machine.stdout)
        _require(envelope_errors(payload, ok=True), f"help {topic} --json")
        data = payload["data"]
        if data.get("topic") != topic:
            raise SmokeFailure(f"help --json вернул тему {data.get('topic')!r} вместо {topic!r}")
        if data.get("markdown") != raw.stdout:
            raise SmokeFailure(f"тема {topic}: markdown JSON != --raw")
    return f"{len(contract['help_topics'])} тем: raw == json markdown"


def _step_cli_models(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    listed = parse_envelope(_invoke(checks["models-list-json"], env=env, work_dir=work).stdout)
    _require(envelope_errors(listed, ok=True), "models list --json")
    expected_ids = sorted(entry["model_id"] for entry in contract["models"])
    listed_ids = sorted(item.get("id") for item in listed["data"])
    if listed_ids != expected_ids:
        raise SmokeFailure(f"models list {listed_ids!r} != 12 записям контракта")
    for entry in contract["models"]:
        model_id = entry["model_id"]
        payload = parse_envelope(
            _invoke(checks[f"models-show-{model_id}"], env=env, work_dir=work).stdout
        )
        _require(envelope_errors(payload, ok=True), f"models show {model_id} --json")
        data = payload["data"]
        if data.get("id") != model_id or data.get("remote_model_id") != entry["remote_model_id"]:
            raise SmokeFailure(f"models show {model_id}: идентификаторы не равны контракту")
        if sorted(data.get("parameters", {})) != sorted(entry["controls"]):
            raise SmokeFailure(f"models show {model_id}: controls != контракту")
    return f"models list + {len(contract['models'])} models show"


def _step_cli_providers(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    payload = parse_envelope(_invoke(checks["providers-list-json"], env=env, work_dir=work).stdout)
    _require(envelope_errors(payload, ok=True), "providers list --json")
    entries = {item.get("id"): item for item in payload["data"]}
    if "polza" not in entries:
        raise SmokeFailure("providers list не называет polza")
    if entries["polza"].get("configured") is not False:
        raise SmokeFailure("providers list считает ключ настроенным: секрет попал в окружение")
    return "providers: polza, ключ не настроен (секрет scrubbed)"


def _step_cli_config(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    config_path = work / "config" / "settings.toml"
    created = parse_envelope(_invoke(checks["config-init"], env=env, work_dir=work).stdout)
    _require(envelope_errors(created, ok=True), "config init --json")
    if Path(created["data"].get("path", "")) != config_path:
        raise SmokeFailure(
            f"config init вернул {created['data'].get('path')!r}, ожидался owned {config_path}"
        )
    if not config_path.is_file():
        raise SmokeFailure("config init не создал owned TOML")
    for name in ("config-show-json", "config-validate-json"):
        payload = parse_envelope(_invoke(checks[name], env=env, work_dir=work).stdout)
        _require(envelope_errors(payload, ok=True), name)
    return f"config init/show/validate: {config_path.name}"


def _step_cli_history_empty(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    payload = parse_envelope(_invoke(checks["history-empty-json"], env=env, work_dir=work).stdout)
    _require(envelope_errors(payload, ok=True), "jobs recent --json")
    if payload["data"] != []:
        raise SmokeFailure("история не пуста: платных запросов не было, список должен быть []")
    return "история пуста ([])"


def _step_cli_invalid_input(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    for case in contract["invalid_input_envelopes"]:
        check = checks[f"invalid-input-{case['name']}"]
        payload = parse_envelope(_invoke(check, env=env, work_dir=work).stdout)
        _require(
            envelope_errors(payload, ok=False, code=str(case["error_code"])),
            f"invalid-input {case['name']}",
        )
    return f"{len(contract['invalid_input_envelopes'])} invalid-input энвелопа, exit 3"


def _step_cli_gif_help(
    contract: Mapping[str, Any], env: Mapping[str, str], work: Path, state: dict[str, Any]
) -> str:
    checks = _checks_by_name(contract, work, state)
    command_help = _invoke(checks["gif-branch-help"], env=env, work_dir=work)
    _require(gif_help_errors(command_help.stdout), "image generate --help")
    topic = contract["gif_branch"]["help_topic"]
    raw = _invoke(checks[f"help-topic-raw-{topic}"], env=env, work_dir=work)
    _require(gif_help_errors(raw.stdout), f"help {topic} --raw")
    return "гиф-ветка упомянута в CLI help и help-теме"


def _step_provenance(state: dict[str, Any], report: SmokeReport, report_root: Path) -> str:
    assets = {
        state["wheel"].name: sha256_file(state["wheel"]),
        state["sdist"].name: sha256_file(state["sdist"]),
        CONSTRAINTS_NAME: sha256_file(state["constraints"]),
    }
    target = report_root / CHECKSUMS_NAME
    write_checksums(target, list(assets.items()))
    if parse_checksums(target.read_text(encoding="utf-8")) != assets:
        raise SmokeFailure("SHA256SUMS не перечитывается в исходные хэши")
    published = state["wheel"].parent / CHECKSUMS_NAME
    if published.is_file():
        expected = parse_checksums(published.read_text(encoding="utf-8"))
        for name, digest in assets.items():
            if expected.get(name) != digest:
                raise SmokeFailure(f"опубликованный SHA256SUMS расходится по {name}")
    state["digests"] = assets
    report.assets.update(assets)
    return f"SHA256SUMS формата <hash>  *<name>: {len(assets)} ассета"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Установленная приёмка aimedia (без платных вызовов)."
    )
    parser.add_argument("--assets-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--report-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    return run_smoke(
        assets_dir=args.assets_dir.absolute(),
        work_dir=args.work_dir,
        report_dir=args.report_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
