"""Изоляция секретов от test import, collection и дочерних процессов.

Все значения — синтетические canary. Настоящий `.env` не читается: тесты
работают только с переменными, которые сами устанавливают.

Проверяется три слоя для секретов двух провайдеров (Polza и OpenRouter):

1. `tests/conftest.py` очищает окружение до collection и в каждом тесте;
2. `offline_policy.secret_env_names()` учитывает оба имени по умолчанию и алиасы
   из `AIMEDIA_POLZA_API_KEY_ENV` и `AIMEDIA_OPENROUTER_API_KEY_ENV`;
3. `scripts/quality.py` и `offline_policy.child_process_env()` не передают секреты
   ни одному дочернему процессу.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from offline_policy import (
    API_KEY_ENV_LOCATOR,
    OPENROUTER_API_KEY_ENV_LOCATOR,
    SECRET_ENV_VARS,
    child_process_env,
    secret_env_names,
)

TIMEOUT_SECONDS = 60

REPO_ROOT = Path(__file__).resolve().parents[2]

CANARY_DEFAULT_NAME = "sk-canary-default-name-0123456789"
CANARY_OR_DEFAULT_NAME = "sk-or-canary-default-name-0123456789"
CANARY_ALIAS_NAME = "sk-canary-alias-name-0123456789"
CANARY_OR_ALIAS_NAME = "sk-or-canary-alias-name-0123456789"
CANARY_ALIAS_VAR = "AIMEDIA_TEST_ALIAS_KEY"
CANARY_OR_ALIAS_VAR = "AIMEDIA_TEST_OR_ALIAS_KEY"


def _load_quality_module() -> object:
    spec = importlib.util.spec_from_file_location(
        "quality_secret_probe", REPO_ROOT / "scripts" / "quality.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["quality_secret_probe"] = module
    spec.loader.exec_module(module)
    return module


def _load_conftest_fresh() -> object:
    """Импортировать `tests/conftest.py` заново, как при старте pytest."""
    spec = importlib.util.spec_from_file_location(
        "conftest_secret_probe", REPO_ROOT / "tests" / "conftest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["conftest_secret_probe"] = module
    spec.loader.exec_module(module)
    return module


def test_conftest_scrubs_secrets_at_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Импорт `conftest` очищает окружение до collection тестовых модулей.

    Это тот же момент, в который pytest подключает conftest: тестовый модуль и
    сам сбор тестов уже не видят значения ключей.
    """
    monkeypatch.setenv("POLZA_API_KEY", CANARY_DEFAULT_NAME)
    monkeypatch.setenv(API_KEY_ENV_LOCATOR, CANARY_ALIAS_VAR)
    monkeypatch.setenv(CANARY_ALIAS_VAR, CANARY_ALIAS_NAME)
    monkeypatch.setenv("OPENROUTER_API_KEY", CANARY_OR_DEFAULT_NAME)
    monkeypatch.setenv(OPENROUTER_API_KEY_ENV_LOCATOR, CANARY_OR_ALIAS_VAR)
    monkeypatch.setenv(CANARY_OR_ALIAS_VAR, CANARY_OR_ALIAS_NAME)

    _load_conftest_fresh()

    assert "POLZA_API_KEY" not in os.environ
    assert CANARY_ALIAS_VAR not in os.environ
    assert "OPENROUTER_API_KEY" not in os.environ
    assert CANARY_OR_ALIAS_VAR not in os.environ
    assert SECRET_ENV_VARS == ("POLZA_API_KEY", "OPENROUTER_API_KEY")


def test_secret_env_names_includes_defaults_and_aliases() -> None:
    names = secret_env_names(
        {
            "AIMEDIA_POLZA_API_KEY_ENV": "POLZA_CUSTOM",
            "POLZA_CUSTOM": "x",
            "AIMEDIA_OPENROUTER_API_KEY_ENV": "OR_CUSTOM",
            "OR_CUSTOM": "y",
        }
    )
    assert names == ("POLZA_API_KEY", "OPENROUTER_API_KEY", "POLZA_CUSTOM", "OR_CUSTOM")


def test_secret_env_names_ignores_blank_alias() -> None:
    assert secret_env_names(
        {"AIMEDIA_POLZA_API_KEY_ENV": "   ", "AIMEDIA_OPENROUTER_API_KEY_ENV": ""}
    ) == ("POLZA_API_KEY", "OPENROUTER_API_KEY")


def test_secret_env_names_deduplicates_repeated_aliases() -> None:
    """Одинаковый alias двух locator-ов не даёт дублей в списке имён."""
    names = secret_env_names(
        {
            "AIMEDIA_POLZA_API_KEY_ENV": "SHARED_KEY",
            "AIMEDIA_OPENROUTER_API_KEY_ENV": "SHARED_KEY",
        }
    )
    assert names == ("POLZA_API_KEY", "OPENROUTER_API_KEY", "SHARED_KEY")


def test_secret_env_names_skips_alias_equal_to_default() -> None:
    """Alias, совпадающий с именем по умолчанию, не дублируется."""
    names = secret_env_names(
        {
            "AIMEDIA_POLZA_API_KEY_ENV": "POLZA_API_KEY",
            "AIMEDIA_OPENROUTER_API_KEY_ENV": "OPENROUTER_API_KEY",
        }
    )
    assert names == ("POLZA_API_KEY", "OPENROUTER_API_KEY")


def test_child_process_env_drops_all_secret_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLZA_API_KEY", CANARY_DEFAULT_NAME)
    monkeypatch.setenv(API_KEY_ENV_LOCATOR, CANARY_ALIAS_VAR)
    monkeypatch.setenv(CANARY_ALIAS_VAR, CANARY_ALIAS_NAME)
    monkeypatch.setenv("OPENROUTER_API_KEY", CANARY_OR_DEFAULT_NAME)
    monkeypatch.setenv(OPENROUTER_API_KEY_ENV_LOCATOR, CANARY_OR_ALIAS_VAR)
    monkeypatch.setenv(CANARY_OR_ALIAS_VAR, CANARY_OR_ALIAS_NAME)

    env = child_process_env()
    assert "POLZA_API_KEY" not in env
    assert CANARY_ALIAS_VAR not in env
    assert "OPENROUTER_API_KEY" not in env
    assert CANARY_OR_ALIAS_VAR not in env
    # Локаторы не содержат значений ключей и переносятся как есть.
    assert env[API_KEY_ENV_LOCATOR] == CANARY_ALIAS_VAR
    assert env[OPENROUTER_API_KEY_ENV_LOCATOR] == CANARY_OR_ALIAS_VAR


def test_child_process_cannot_read_secret_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ребёнок не получает canary-значения ни под каким именем."""
    monkeypatch.setenv("POLZA_API_KEY", CANARY_DEFAULT_NAME)
    monkeypatch.setenv(API_KEY_ENV_LOCATOR, CANARY_ALIAS_VAR)
    monkeypatch.setenv(CANARY_ALIAS_VAR, CANARY_ALIAS_NAME)
    monkeypatch.setenv("OPENROUTER_API_KEY", CANARY_OR_DEFAULT_NAME)
    monkeypatch.setenv(OPENROUTER_API_KEY_ENV_LOCATOR, CANARY_OR_ALIAS_VAR)
    monkeypatch.setenv(CANARY_OR_ALIAS_VAR, CANARY_OR_ALIAS_NAME)

    code = "import json, os\nprint(json.dumps({k: v for k, v in os.environ.items()}))\n"
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=child_process_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )
    assert completed.returncode == 0, completed.stderr
    for canary in (
        CANARY_DEFAULT_NAME,
        CANARY_ALIAS_NAME,
        CANARY_OR_DEFAULT_NAME,
        CANARY_OR_ALIAS_NAME,
    ):
        assert canary not in completed.stdout
        assert canary not in completed.stderr


def test_safe_config_and_data_settings_survive_child_env_scrubbing() -> None:
    """Безопасные config/data settings не исчезают из-за широкого правила удаления."""
    parent = {
        "AIMEDIA_CONFIG": "tmp-settings.toml",
        "AIMEDIA_DATA_DIR": "tmp-aimedia-data",
        "POLZA_API_KEY": CANARY_DEFAULT_NAME,
        "OPENROUTER_API_KEY": CANARY_OR_DEFAULT_NAME,
        "HTTP_PROXY": "http://127.0.0.1:9/never-read",
    }
    env = child_process_env(parent)
    assert env["AIMEDIA_CONFIG"] == "tmp-settings.toml"
    assert env["AIMEDIA_DATA_DIR"] == "tmp-aimedia-data"


def test_quality_harness_scrubs_before_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """`quality.sanitize_process_env()` удаляет оба провайдера и proxy до проверок."""
    quality = _load_quality_module()
    monkeypatch.setenv("POLZA_API_KEY", CANARY_DEFAULT_NAME)
    monkeypatch.setenv(API_KEY_ENV_LOCATOR, CANARY_ALIAS_VAR)
    monkeypatch.setenv(CANARY_ALIAS_VAR, CANARY_ALIAS_NAME)
    monkeypatch.setenv("OPENROUTER_API_KEY", CANARY_OR_DEFAULT_NAME)
    monkeypatch.setenv(OPENROUTER_API_KEY_ENV_LOCATOR, CANARY_OR_ALIAS_VAR)
    monkeypatch.setenv(CANARY_OR_ALIAS_VAR, CANARY_OR_ALIAS_NAME)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9/never-read")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9/never-read")

    removed = quality.sanitize_process_env()
    # Windows нормализует ключи `os.environ` в верхний регистр, поэтому имена
    # сравниваются без учёта регистра; сами значения по-прежнему не читаются.
    removed_upper = {name.upper() for name in removed}
    for name in (
        "POLZA_API_KEY",
        CANARY_ALIAS_VAR,
        "OPENROUTER_API_KEY",
        CANARY_OR_ALIAS_VAR,
        "HTTP_PROXY",
        "https_proxy",
    ):
        assert name.upper() in removed_upper
        assert name not in os.environ
    # Возвращаются только имена, не значения.
    assert all(CANARY_DEFAULT_NAME not in name for name in removed)
    assert all(CANARY_ALIAS_NAME not in name for name in removed)
    assert all(CANARY_OR_DEFAULT_NAME not in name for name in removed)
    assert all(CANARY_OR_ALIAS_NAME not in name for name in removed)


def test_quality_child_env_has_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверки harness получают окружение без секретов и с guard в PYTHONPATH."""
    quality = _load_quality_module()
    monkeypatch.setenv("POLZA_API_KEY", CANARY_DEFAULT_NAME)
    monkeypatch.setenv(API_KEY_ENV_LOCATOR, CANARY_ALIAS_VAR)
    monkeypatch.setenv(CANARY_ALIAS_VAR, CANARY_ALIAS_NAME)
    monkeypatch.setenv("OPENROUTER_API_KEY", CANARY_OR_DEFAULT_NAME)
    monkeypatch.setenv(OPENROUTER_API_KEY_ENV_LOCATOR, CANARY_OR_ALIAS_VAR)
    monkeypatch.setenv(CANARY_OR_ALIAS_VAR, CANARY_OR_ALIAS_NAME)
    quality.sanitize_process_env()

    code = (
        "from offline_policy import socket_guard_installed\n"
        "import os\n"
        "print('POLZA', 'POLZA_API_KEY' in os.environ)\n"
        f"print('POLZA_ALIAS', '{CANARY_ALIAS_VAR}' in os.environ)\n"
        "print('OR', 'OPENROUTER_API_KEY' in os.environ)\n"
        f"print('OR_ALIAS', '{CANARY_OR_ALIAS_VAR}' in os.environ)\n"
        "print('GUARD', socket_guard_installed())\n"
    )
    fake = quality.Check("probe", [sys.executable, "-c", code])
    result = quality.run_check(fake, cwd=REPO_ROOT)
    assert result.exit_code == 0, result.stderr
    assert "POLZA False" in result.stdout
    assert "POLZA_ALIAS False" in result.stdout
    assert "OR False" in result.stdout
    assert "OR_ALIAS False" in result.stdout
    assert "GUARD True" in result.stdout
    for canary in (
        CANARY_DEFAULT_NAME,
        CANARY_ALIAS_NAME,
        CANARY_OR_DEFAULT_NAME,
        CANARY_OR_ALIAS_NAME,
    ):
        assert canary not in result.stdout
        assert canary not in result.stderr
