"""Resolution alias -> canonical ID и построение effective definition (E03, C05b, M1).

Проверяемые утверждения: alias разрешается в canonical ID; effective definition
строится строго из выбранного binding (canonical identity + ограничения этого
маршрута, без смешивания данных другого provider); missing model/provider дают
явные типизированные ошибки. Сужение `parameter_overrides` для legacy-записей v1
проверяется в `tests/unit/test_registry_v1_compat.py` (владелец — compat).
Все записи здесь синтетические — реальные API ID и лимиты не выдумываются.
"""

from __future__ import annotations

import pytest

from aimedia.registry import (
    DuplicateAliasError,
    EffectiveModelDefinition,
    ModelNotAvailableOnProviderError,
    ModelResolver,
    ModelStatus,
    ParameterSpec,
    ParameterType,
    ProviderBinding,
    UnknownModelError,
    resolve_model,
)
from aimedia.registry.models import ModelRecord


def _binding(
    remote_model_id: str = "synthetic/remote",
    *,
    status: ModelStatus = ModelStatus.ACTIVE,
    parameters: dict[str, ParameterSpec] | None = None,
    api_family: str | None = None,
    upstream: str | None = None,
) -> ProviderBinding:
    return ProviderBinding(
        remote_model_id=remote_model_id,
        api_family=api_family,
        upstream=upstream,
        status=status,
        parameters=parameters if parameters is not None else {"resolution": _resolution_enum()},
    )


def _resolution_enum() -> ParameterSpec:
    return ParameterSpec(type=ParameterType.ENUM, values=("1K", "2K", "4K"), default="2K")


def _record(
    *,
    model_id: str = "synthetic-image",
    aliases: tuple[str, ...] = (),
    providers: dict[str, ProviderBinding] | None = None,
) -> ModelRecord:
    return ModelRecord(
        schema_version=1,
        model_id=model_id,
        name=f"Synthetic {model_id}",
        family="image",
        aliases=aliases,
        providers=providers if providers is not None else {"polza": _binding()},
    )


def test_alias_resolves_to_canonical_id_and_record() -> None:
    """Alias разрешается в канонический ID и базовую запись."""
    resolver = ModelResolver([_record(model_id="synthetic-image", aliases=("syn-img",))])

    assert resolver.canonical_id("syn-img") == "synthetic-image"
    assert resolver.canonical_id("synthetic-image") == "synthetic-image"
    assert resolver.get("syn-img").model_id == "synthetic-image"


def test_unknown_model_raises_typed_error() -> None:
    """Неизвестный ID/alias — явная типизированная ошибка Registry."""
    resolver = ModelResolver([_record(model_id="synthetic-image")])
    with pytest.raises(UnknownModelError) as excinfo:
        resolver.canonical_id("synthetic-absent")
    assert excinfo.value.model_id_or_alias == "synthetic-absent"
    assert excinfo.value.code == "UNKNOWN_MODEL"


def test_unknown_provider_binding_raises_typed_error() -> None:
    """Модель без binding к выбранному provider не разрешается молча."""
    resolver = ModelResolver([_record(model_id="synthetic-image")])
    with pytest.raises(ModelNotAvailableOnProviderError) as excinfo:
        resolver.resolve("synthetic-image", "direct")
    assert excinfo.value.model_id == "synthetic-image"
    assert excinfo.value.provider_id == "direct"
    assert excinfo.value.available == ("polza",)
    assert excinfo.value.code == "MODEL_NOT_AVAILABLE_ON_PROVIDER"


def test_resolve_by_alias_keeps_requested_and_canonical_ids() -> None:
    """Effective definition несёт запрошенное значение и канонический ID."""
    resolver = ModelResolver([_record(model_id="synthetic-image", aliases=("syn-img",))])
    effective = resolver.resolve("syn-img", "polza")

    assert isinstance(effective, EffectiveModelDefinition)
    assert effective.requested_model == "syn-img"
    assert effective.model_id == "synthetic-image"
    assert effective.provider_id == "polza"
    assert effective.remote_model_id == "synthetic/remote"


def test_unknown_bound_stays_none_without_override() -> None:
    """Неизвестное ограничение не превращается в придуманное число."""
    spec = ParameterSpec(type=ParameterType.INTEGER)
    record = _record(providers={"polza": _binding(parameters={"steps": spec})})
    effective = ModelResolver([record]).resolve("synthetic-image", "polza")

    steps = effective.parameters["steps"]
    assert steps.min is None
    assert steps.max is None


def test_effective_definition_reads_only_selected_binding() -> None:
    """Route isolation: ограничения и status берутся из выбранного binding."""
    polza = _binding(
        parameters={"resolution": ParameterSpec(type=ParameterType.ENUM, values=("1K",))},
        api_family="polza-media-v1",
        upstream="mie",
    )
    vendor = _binding(
        "vendor/other",
        status=ModelStatus.DISABLED,
        parameters={"quality": ParameterSpec(type=ParameterType.ENUM, values=("low",))},
    )
    resolver = ModelResolver([_record(providers={"polza": polza, "vendor": vendor})])

    polza_effective = resolver.resolve("synthetic-image", "polza")
    vendor_effective = resolver.resolve("synthetic-image", "vendor")

    assert set(polza_effective.parameters) == {"resolution"}
    assert set(vendor_effective.parameters) == {"quality"}
    assert polza_effective.status is ModelStatus.ACTIVE
    assert vendor_effective.status is ModelStatus.DISABLED
    assert polza_effective.remote_model_id == "synthetic/remote"
    assert vendor_effective.remote_model_id == "vendor/other"
    assert polza_effective.api_family == "polza-media-v1"
    assert polza_effective.upstream == "mie"
    assert vendor_effective.api_family is None and vendor_effective.upstream is None


def test_duplicate_ids_and_aliases_are_rejected_at_construction() -> None:
    """Resolver не допускает двух владельцев ID/alias."""
    with pytest.raises(DuplicateAliasError):
        ModelResolver(
            [
                _record(model_id="synthetic-a", aliases=("shared",)),
                _record(model_id="synthetic-b", aliases=("shared",)),
            ]
        )


def test_resolve_model_convenience_wrapper() -> None:
    """Обёртка `resolve_model` строит resolver и разрешает модель."""
    effective = resolve_model([_record(model_id="synthetic-image")], "synthetic-image", "polza")
    assert effective.model_id == "synthetic-image"
    assert effective.provider_id == "polza"
