"""Нормализация legacy-записей Registry schema v1 в полные bindings v2 (карта M1).

Проверяемая граница (шаги 3–4 карты M1): запись v1 сначала строго валидируется
существующей схемой, затем прежние `parameter_overrides` применяются с прежним
запретом расширения, полученный effective набор переносится в полный binding v2.
Для пяти известных bundled Polza records прежний fixed-MIE маршрут закрепляется
явно (`api_family: polza-media-v1`, `upstream: mie`); произвольный старый Polza ID
не становится MIE-моделью и сохраняет прежнюю routing-семантику без закрепления
upstream; неизвестный provider остаётся читаемыми данными без выдуманного adapter
(`api_family: null`, `upstream: null`). Нормализация не ходит в сеть и не изменяет
файл записи.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aimedia.registry import (
    InvalidModelRecordError,
    InvalidProviderOverrideError,
    load_model_file,
    parse_model_record,
)

FIXED_MIE_REMOTE_IDS = (
    "qwen/image-2.1",
    "google/gemini-3.1-flash-image-preview",
    "openai/gpt-5.4-image-2",
    "openai/gpt-image-2.5-sunburst",
    "openai/gpt-image-2.5-flare",
)

_RESOLUTION_PARAMETERS = """\
  resolution:
    type: enum
    values: [1K, 2K, 4K]
    default: 2K
"""


def _v1(providers: str, *, parameters: str = "", model_id: str = "synthetic-legacy") -> str:
    body = (
        "schema_version: 1\n"
        f"model_id: {model_id}\n"
        "name: Synthetic legacy\n"
        "family: image\n"
        "status: active\n"
    )
    if parameters:
        body += "parameters:\n" + parameters
    body += "providers:\n" + providers
    return body


def _binding_yaml(
    provider: str = "polza",
    remote_model_id: str = "synthetic/legacy",
    overrides: str = "",
) -> str:
    body = f"  {provider}:\n    remote_model_id: {remote_model_id}\n"
    if overrides:
        body += "    parameter_overrides:\n" + overrides
    return body


@pytest.mark.parametrize("remote_model_id", FIXED_MIE_REMOTE_IDS)
def test_v1_five_bundled_polza_records_get_explicit_fixed_mie_route(remote_model_id: str) -> None:
    """Для пяти известных bundled Polza records прежний fixed-MIE маршрут закреплён явно."""
    record = parse_model_record(_v1(_binding_yaml(remote_model_id=remote_model_id)))
    binding = record.providers["polza"]
    assert binding.api_family == "polza-media-v1"
    assert binding.upstream == "mie"
    assert binding.remote_model_id == remote_model_id
    assert binding.status.value == "active"


def test_v1_arbitrary_polza_id_keeps_legacy_auto_routing_semantics() -> None:
    """Произвольный старый Polza ID не объявляется MIE-моделью: upstream не закрепляется."""
    record = parse_model_record(_v1(_binding_yaml(remote_model_id="synthetic/not-mie")))
    binding = record.providers["polza"]
    assert binding.api_family == "polza-media-v1"
    assert binding.upstream is None
    assert binding.remote_model_id == "synthetic/not-mie"


def test_v1_unknown_provider_stays_readable_without_invented_adapter() -> None:
    """Неизвестный provider остаётся читаемыми данными без выдуманного adapter."""
    record = parse_model_record(
        _v1(_binding_yaml(provider="unknown-service", remote_model_id="vendor/model"))
    )
    binding = record.providers["unknown-service"]
    assert binding.api_family is None
    assert binding.upstream is None
    assert binding.remote_model_id == "vendor/model"


def test_v1_top_level_metadata_moves_into_binding() -> None:
    """Бывшие top-level pricing/verification/capabilities становятся полями binding."""
    text = (
        _v1(
            _binding_yaml(remote_model_id="qwen/image-2.1"),
            parameters=_RESOLUTION_PARAMETERS,
            model_id="legacy-metadata",
        )
        + "capabilities:\n  text_to_image: true\n"
        "inputs:\n  prompt:\n    supported: true\n    max_chars: 5000\n"
        "outputs:\n  images:\n    supported: true\n"
        "verification:\n  checked_at: 2026-10-01\n  source: public docs\n"
        "pricing:\n  currency: RUB\n  by_resolution:\n    1K: '4'\n"
    )
    record = parse_model_record(text)
    binding = record.providers["polza"]
    assert binding.capabilities == {"text_to_image": True}
    assert binding.inputs["prompt"].max_chars == 5000
    assert binding.outputs["images"].supported is True
    assert binding.verification is not None and binding.verification.source == "public docs"
    assert binding.pricing is not None and binding.pricing.currency == "RUB"
    assert binding.status.value == "active"
    assert record.model_id == "legacy-metadata" and record.name == "Synthetic legacy"


def test_v1_parameter_overrides_narrow_effective_parameters() -> None:
    """Прежние `parameter_overrides` сужают effective набор, который уходит в binding."""
    text = _v1(
        _binding_yaml(overrides="      resolution:\n        values: [1K]\n        default: 1K\n"),
        parameters=_RESOLUTION_PARAMETERS,
    )
    binding = parse_model_record(text).providers["polza"]
    resolution = binding.parameters["resolution"]
    assert resolution.values == ("1K",)
    assert resolution.default == "1K"


def test_v1_parameter_override_expansion_is_rejected() -> None:
    """Прежний запрет расширения сохранён: override, расширяющий enum, отклоняется."""
    text = _v1(
        _binding_yaml(overrides="      resolution:\n        values: [1K, 8K]\n"),
        parameters=_RESOLUTION_PARAMETERS,
    )
    with pytest.raises(InvalidProviderOverrideError) as excinfo:
        parse_model_record(text)
    assert excinfo.value.parameter == "resolution"
    assert excinfo.value.code == "INVALID_PROVIDER_OVERRIDE"


def test_v1_empty_enum_override_is_rejected() -> None:
    text = _v1(
        _binding_yaml(overrides="      resolution:\n        values: []\n"),
        parameters=_RESOLUTION_PARAMETERS,
    )
    with pytest.raises(InvalidProviderOverrideError) as excinfo:
        parse_model_record(text)
    assert "без значений" in excinfo.value.reason


def test_v1_default_outside_narrowed_set_is_rejected() -> None:
    text = _v1(
        _binding_yaml(overrides="      resolution:\n        values: [1K]\n        default: 2K\n"),
        parameters=_RESOLUTION_PARAMETERS,
    )
    with pytest.raises(InvalidProviderOverrideError):
        parse_model_record(text)


def test_v1_base_default_outside_narrowed_set_is_rejected() -> None:
    """Override сужает values, default не переопределён → базовый default вне набора.

    Регрессия M1 review P2-2: цепочка «`default` остаётся от базовой модели →
    `_check_default` отказывает» покрыта явно; прежний кейс жил в
    test_model_resolution и был потерян при переносе override-семантики в compat.
    """
    text = _v1(
        _binding_yaml(overrides="      resolution:\n        values: [1K]\n"),
        parameters=_RESOLUTION_PARAMETERS,
    )
    with pytest.raises(InvalidProviderOverrideError) as excinfo:
        parse_model_record(text)
    assert excinfo.value.parameter == "resolution"
    assert "default" in excinfo.value.reason


def test_v1_numeric_override_cannot_widen_bounds() -> None:
    parameters = "  steps:\n    type: integer\n    min: 0\n    max: 100\n"
    for override in ("        min: -1\n", "        max: 200\n"):
        text = _v1(
            _binding_yaml(overrides="      steps:\n" + override),
            parameters=parameters,
        )
        with pytest.raises(InvalidProviderOverrideError):
            parse_model_record(text)


def test_v1_override_can_declare_bound_when_base_unknown() -> None:
    """Override может объявить документированную границу, если база неизвестна."""
    text = _v1(
        _binding_yaml(overrides="      steps:\n        min: 1\n        max: 5\n"),
        parameters="  steps:\n    type: integer\n",
    )
    steps = parse_model_record(text).providers["polza"].parameters["steps"]
    assert (steps.min, steps.max) == (1, 5)


def test_v1_override_of_unknown_parameter_is_rejected() -> None:
    text = _v1(
        _binding_yaml(overrides="      absent:\n        max: 1\n"),
        parameters=_RESOLUTION_PARAMETERS,
    )
    with pytest.raises(InvalidProviderOverrideError) as excinfo:
        parse_model_record(text)
    assert excinfo.value.parameter == "absent"


def test_v1_values_override_on_non_enum_parameter_is_rejected() -> None:
    text = _v1(
        _binding_yaml(overrides="      steps:\n        values: [1, 2]\n"),
        parameters="  steps:\n    type: integer\n    min: 0\n    max: 10\n",
    )
    with pytest.raises(InvalidProviderOverrideError):
        parse_model_record(text)


def test_v1_multi_binding_record_keeps_independent_effective_sets() -> None:
    """Между bindings не наследуются ограничения: у каждого свой effective набор."""
    providers = _binding_yaml(
        provider="polza",
        remote_model_id="qwen/image-2.1",
        overrides="      resolution:\n        values: [1K]\n        default: 1K\n",
    ) + _binding_yaml(provider="other-service", remote_model_id="vendor/model")
    record = parse_model_record(_v1(providers, parameters=_RESOLUTION_PARAMETERS))
    polza = record.providers["polza"]
    other = record.providers["other-service"]
    assert polza.parameters["resolution"].values == ("1K",)
    assert other.parameters["resolution"].values == ("1K", "2K", "4K")
    assert polza.upstream == "mie" and other.upstream is None


def test_v1_normalization_does_not_rewrite_the_file(tmp_path: Path) -> None:
    """Нормализация offline и не изменяет файл записи."""
    path = tmp_path / "legacy.yaml"
    path.write_text(_v1(_binding_yaml(remote_model_id="qwen/image-2.1")), encoding="utf-8")
    before = path.read_bytes()
    first = load_model_file(path)
    second = load_model_file(path)
    assert path.read_bytes() == before
    assert first == second
    assert first.providers["polza"].upstream == "mie"


def test_v1_record_still_fails_strict_schema_before_normalization() -> None:
    """Строгая валидация v1 сохраняется: лишнее поле не проходит в нормализацию."""
    text = _v1(_binding_yaml() + "  polza_extra:\n    remote_model_id: x\n    api_key: canary\n")
    with pytest.raises(InvalidModelRecordError):
        parse_model_record(text)
