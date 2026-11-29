"""Anti-flake сверки замороженного `expected_cli_contract.json` с деревом.

Контракт составлен вручную и не должен генериться из пакета; эти тесты держат
его равным фактическому дереву: Registry schema v2 (записи, маршруты, controls,
гиф-ветка), packaged help-темы и exit-контракт `cli/runtime.py`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from aimedia.cli.app import CONFIG_ERROR_EXIT_CODE, app
from aimedia.cli.runtime import job_exit
from aimedia.help.registry import HelpRegistry
from aimedia.providers.polza.media import request as media_request
from aimedia.registry.builtin import load_builtin_registry
from aimedia.registry.models import ModelStatus

CONTRACT_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "release" / "expected_cli_contract.json"
)


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def _records_by_id() -> dict[str, Any]:
    return {record.model_id: record for record in load_builtin_registry()}


def _wire_map() -> dict[str, str | None]:
    """Фактический mapping adapter: control домена → поле Polza `input`."""
    wire: dict[str, str | None] = {name: field for name, field in media_request._STABLE_FIELDS}
    wire[media_request._MAX_IMAGES_PARAMETER] = media_request._MAX_IMAGES_PARAMETER
    # `nsfw_checker` — documentation-only: в wire-контракт adapter не входит.
    wire["nsfw_checker"] = None
    return wire


def test_contract_twelve_records_match_registry_tree(contract: dict[str, Any]) -> None:
    records = _records_by_id()
    entries = contract["models"]
    assert len(entries) == 12
    assert sorted(entry["model_id"] for entry in entries) == sorted(records)
    for entry in entries:
        record = records[entry["model_id"]]
        binding = record.providers["polza"]
        assert entry["schema_version"] == record.schema_version == 2
        assert entry["status"] == binding.status.value == ModelStatus.ACTIVE.value
        assert entry["remote_model_id"] == binding.remote_model_id


def test_contract_routes_and_controls_match_registry_tree(contract: dict[str, Any]) -> None:
    records = _records_by_id()
    wire = _wire_map()
    for entry in contract["models"]:
        binding = records[entry["model_id"]].providers["polza"]
        route = entry["route"]
        assert route["api_family"] == binding.api_family.value == "polza-media-v1"
        assert route["upstream"] == (binding.upstream.value if binding.upstream else None)
        assert set(entry["controls"]) == set(binding.parameters)
        assert entry["controls"] == {name: wire.get(name) for name in binding.parameters}
        assert sorted(entry["required_controls"]) == sorted(
            name for name, spec in binding.parameters.items() if spec.required
        )


def test_contract_gif_branch_matches_native_gif_models(contract: dict[str, Any]) -> None:
    records = _records_by_id()
    entries = {entry["model_id"]: entry for entry in contract["models"]}
    top = contract["gif_branch"]
    assert top["cli_option"] == "--native-format" and top["value"] == "gif"
    assert top["help_topic"] == "image.generate"
    assert top["wire"] == {"output_format": "gif", "animation": True}

    gif_models = []
    for model_id, entry in sorted(entries.items()):
        binding = records[model_id].providers["polza"]
        formats = binding.parameters.get("output_format")
        declares_gif = (
            formats is not None
            and formats.values is not None
            and "gif" in [str(value) for value in formats.values]
        )
        if declares_gif:
            gif_models.append(model_id)
        if entry["gif_branch"] is None:
            assert not declares_gif, model_id
        else:
            assert declares_gif, model_id
            assert "animation" in binding.parameters
            assert entry["gif_branch"]["cli_option"] == top["cli_option"]
            assert entry["gif_branch"]["value"] == top["value"]
            assert entry["gif_branch"]["wire"] == top["wire"]
    assert gif_models == top["models"] == ["gpt-image-2-6-flare", "gpt-image-2-6-sunburst"]


def test_contract_help_topics_match_packaged_help(contract: dict[str, Any]) -> None:
    topics = [topic.topic for topic in HelpRegistry().list()]
    assert contract["help_topics"] == topics
    assert len(topics) == 11


def test_contract_exit_codes_match_cli_runtime(contract: dict[str, Any]) -> None:
    codes = contract["exit_codes"]
    assert codes == {
        "success": 0,
        "internal": 1,
        "argv": 2,
        "validation": 3,
        "provider_config": 4,
        "remote_failure": 5,
        "timeout": 6,
        "local_files_artifacts": 7,
        "database": 8,
        "partial_batch": 9,
        "interrupt": 130,
    }
    assert job_exit("INVALID_PARAMETER_VALUE") == codes["validation"]
    assert job_exit("REMOTE_GENERATION_FAILED") == codes["remote_failure"]
    assert job_exit("JOB_TIMEOUT") == codes["timeout"]
    assert job_exit("PROVIDER_TIMEOUT") == codes["timeout"]
    assert job_exit("JOB_WAIT_INTERRUPTED") == codes["interrupt"]
    assert job_exit("PROVIDER_AUTHENTICATION") == codes["provider_config"]
    assert job_exit("SUBMIT_UNCERTAIN") == codes["provider_config"]
    assert job_exit("UNKNOWN_PROVIDER") == codes["provider_config"]
    assert job_exit("ARTIFACT_DOWNLOAD_FAILED") == codes["local_files_artifacts"]
    assert job_exit("OUTPUT_WRITE_FAILED") == codes["local_files_artifacts"]
    assert job_exit("JOB_OWNED") == codes["database"]
    assert CONFIG_ERROR_EXIT_CODE == codes["provider_config"]


@pytest.mark.parametrize("case_index", [0, 1])
def test_contract_invalid_input_envelopes_observed_on_cli(
    tmp_path: Path, contract: dict[str, Any], case_index: int
) -> None:
    """Каждый замороженный invalid-input энвелоп наблюдаем на живом CLI."""
    case = contract["invalid_input_envelopes"][case_index]
    argv = [
        "--config",
        str(tmp_path / "missing.toml"),
        "--data-dir",
        str(tmp_path / "data"),
        "--json",
        *case["argv"],
    ]
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == case["exit_code"] == contract["exit_codes"]["validation"]
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == case["error_code"]
    assert payload["error"]["details"] == {}


def test_contract_argv_error_matches_exit_contract(
    tmp_path: Path, contract: dict[str, Any]
) -> None:
    argv = [
        "--config",
        str(tmp_path / "missing.toml"),
        "--data-dir",
        str(tmp_path / "data"),
        "--json",
        "jobs",
        "show",
        "0",
    ]
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == contract["exit_codes"]["argv"]
    assert json.loads(result.stdout)["error"]["code"] == "INVALID_ARGUMENT"
