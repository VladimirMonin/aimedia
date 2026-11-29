"""Нормализация legacy-записей Registry schema v1 в полные bindings v2 (карта M1).

Порядок строго фиксирован карточкой M1: сначала запись v1 **строго валидируется**
существующей схемой (`V1ModelRecord`, `extra="forbid"`), затем применяются
прежние `parameter_overrides` с прежним запретом расширения
(:class:`~aimedia.registry.errors.InvalidProviderOverrideError`), полученный
effective набор переносится в полный binding v2.

Route classification здесь явная и замкнутая: для пяти известных bundled Polza
records прежний fixed-MIE маршрут закрепляется явно (`api_family:
polza-media-v1`, `upstream: mie`); произвольный старый Polza ID не объявляется
MIE-моделью и сохраняет прежнюю routing-семантику автоматического выбора
upstream (`upstream: null`); неизвестный provider остаётся читаемыми данными без
выдуманного adapter (`api_family: null`, `upstream: null`).

Нормализация полностью offline: без сети и без изменения файла записи.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic import (
    ValidationError as PydanticValidationError,
)

from aimedia.registry.errors import (
    InvalidModelRecordError,
    InvalidProviderOverrideError,
    pydantic_error_details,
)
from aimedia.registry.models import (
    ApiFamily,
    CanonicalId,
    CapabilityValue,
    CatalogPricing,
    DocsRef,
    Family,
    InputLimit,
    MetricName,
    ModelRecord,
    ModelStatus,
    ParameterSpec,
    ParameterType,
    ProviderBinding,
    RegistryModel,
    ScalarValue,
    Upstream,
    Verification,
)

# Пять известных bundled Polza records, для которых прежний fixed-MIE маршрут
# закрепляется явно (шаг 4 карты M1). Любой другой Polza ID остаётся legacy
# маршрутом с автоматическим выбором upstream и не становится MIE-моделью.
FIXED_MIE_REMOTE_IDS: frozenset[str] = frozenset(
    {
        "qwen/image-2.1",
        "google/gemini-3.1-flash-image-preview",
        "openai/gpt-5.4-image-2",
        "openai/gpt-image-2.5-sunburst",
        "openai/gpt-image-2.5-flare",
    }
)

_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NUMERIC_TYPES = (ParameterType.INTEGER, ParameterType.NUMBER)


class ParameterOverride(RegistryModel):
    """Сужение параметра для конкретного binding provider в записях schema v1.

    Override может только ограничить базовую модель (уже набор значений, более
    узкие границы, заменённый default); решение о слиянии принимает эта
    нормализация (`normalize_v1_record`), а не загрузчик.
    """

    values: tuple[ScalarValue, ...] | None = None
    min: int | float | None = None
    max: int | float | None = None
    default: ScalarValue | None = None


class V1ProviderBinding(RegistryModel):
    """Binding schema v1: remote ID и прежние `parameter_overrides`."""

    remote_model_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    parameter_overrides: dict[MetricName, ParameterOverride] = Field(default_factory=dict)


class V1ModelRecord(RegistryModel):
    """Строгая схема записи Registry schema v1 (исходная схема до M1).

    Она остаётся неизменной: legacy-файлы валидируются именно ею до какой-либо
    нормализации, поэтому лишнее поле или неверный тип не проходят молча.
    """

    schema_version: int
    model_id: CanonicalId
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    family: Family
    status: ModelStatus
    aliases: tuple[CanonicalId, ...] = ()
    capabilities: dict[MetricName, CapabilityValue] = Field(default_factory=dict)
    inputs: dict[MetricName, InputLimit] = Field(default_factory=dict)
    outputs: dict[MetricName, InputLimit] = Field(default_factory=dict)
    parameters: dict[MetricName, ParameterSpec] = Field(default_factory=dict)
    providers: dict[MetricName, V1ProviderBinding] = Field(default_factory=dict)
    verification: Verification | None = None
    verified_at: date | None = None
    docs: DocsRef | None = None
    pricing: CatalogPricing | None = None

    @field_validator("model_id")
    @classmethod
    def _valid_model_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError(f"канонический ID {value!r} не в форме lowercase-kebab-case")
        return value

    @field_validator("aliases")
    @classmethod
    def _valid_aliases(cls, aliases: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for alias in aliases:
            if not _ID_RE.fullmatch(alias):
                raise ValueError(f"alias {alias!r} не в форме lowercase-kebab-case")
            if alias in seen:
                raise ValueError(f"дублирующийся alias внутри записи: {alias!r}")
            seen.append(alias)
        return aliases

    @model_validator(mode="after")
    def _aliases_exclude_own_id(self) -> V1ModelRecord:
        if self.model_id in self.aliases:
            raise ValueError("alias совпадает с каноническим ID той же модели")
        return self


def parse_v1_record(raw: Mapping[str, Any], *, path: Path | None = None) -> ModelRecord:
    """Строго проверить запись schema v1 и нормализовать её в полный binding v2.

    Сначала — существующая строгая схема v1 (лишнее поле/неверный тип отклоняются),
    затем — прежние `parameter_overrides` с запретом расширения и явная route
    classification. Ошибки схемы остаются `InvalidModelRecordError`, нарушение
    сужения — `InvalidProviderOverrideError`.
    """
    try:
        record = V1ModelRecord.model_validate(raw)
    except PydanticValidationError as exc:
        raise InvalidModelRecordError(path=path, errors=pydantic_error_details(exc)) from exc
    return normalize_v1_record(record)


def normalize_v1_record(record: V1ModelRecord) -> ModelRecord:
    """Перенести strict-валидную запись v1 в полные bindings v2.

    Для каждого binding прежние `parameter_overrides` применяются к базовым
    ограничениям с прежним запретом расширения; между bindings effective наборы
    не наследуются. Route закрепляется явно только для пяти известных bundled
    Polza records; прочие записи сохраняют прежнюю routing-семантику.
    """
    bindings: dict[str, ProviderBinding] = {}
    for provider_id, v1_binding in record.providers.items():
        for name in v1_binding.parameter_overrides:
            if name not in record.parameters:
                raise InvalidProviderOverrideError(
                    name, "override ссылается на несуществующий параметр модели"
                )
        parameters = {
            name: _merge_parameter(name, spec, v1_binding.parameter_overrides.get(name))
            for name, spec in record.parameters.items()
        }
        api_family, upstream = _legacy_route(provider_id, v1_binding.remote_model_id)
        bindings[provider_id] = ProviderBinding(
            remote_model_id=v1_binding.remote_model_id,
            api_family=api_family,
            upstream=upstream,
            status=record.status,
            capabilities=record.capabilities,
            inputs=record.inputs,
            outputs=record.outputs,
            parameters=parameters,
            verification=record.verification,
            verified_at=record.verified_at,
            pricing=record.pricing,
        )
    return ModelRecord(
        schema_version=record.schema_version,
        model_id=record.model_id,
        name=record.name,
        family=record.family,
        aliases=record.aliases,
        docs=record.docs,
        providers=bindings,
    )


def _legacy_route(
    provider_id: str, remote_model_id: str
) -> tuple[ApiFamily | None, Upstream | None]:
    """Явная route classification legacy-записи (шаг 4 карты M1).

    Polza: transport family известна, а fixed-MIE upstream закрепляется только
    для пяти известных bundled records; любой другой Polza ID сохраняет прежний
    автоматический routing. Неизвестный provider остаётся читаемыми данными без
    выдуманного adapter: оба route-поля `None`.
    """
    if provider_id != "polza":
        return None, None
    upstream = Upstream.MIE if remote_model_id in FIXED_MIE_REMOTE_IDS else None
    return ApiFamily.POLZA_MEDIA_V1, upstream


def _merge_parameter(
    name: str, spec: ParameterSpec, override: ParameterOverride | None
) -> ParameterSpec:
    """Слить базовый ParameterSpec с override, разрешив только сужение."""
    if override is None:
        return spec

    if spec.type is ParameterType.ENUM:
        values = _merged_enum_values(name, spec, override)
    else:
        if override.values is not None:
            raise InvalidProviderOverrideError(name, "values применим только к enum-параметру")
        values = spec.values

    if (override.min is not None or override.max is not None) and spec.type not in _NUMERIC_TYPES:
        raise InvalidProviderOverrideError(
            name, "границы min/max применимы только к числовому параметру"
        )
    low = _merged_min(name, spec.min, override.min)
    high = _merged_max(name, spec.max, override.max)
    if low is not None and high is not None and high < low:
        raise InvalidProviderOverrideError(name, "сужение делает max меньше min")

    default: ScalarValue | None = override.default if override.default is not None else spec.default
    _check_default(name, spec.type, values, low, high, default)

    return ParameterSpec(
        type=spec.type,
        values=values,
        min=low,
        max=high,
        max_length=spec.max_length,
        required=spec.required,
        default=default,
        title=spec.title,
        description=spec.description,
        docs=spec.docs,
    )


def _merged_enum_values(
    name: str, spec: ParameterSpec, override: ParameterOverride
) -> tuple[ScalarValue, ...] | None:
    if override.values is None:
        return spec.values
    # enum-инвариант гарантирует непустой `values` у базовой модели.
    assert spec.values is not None
    if not override.values:
        raise InvalidProviderOverrideError(name, "override оставляет enum без значений")
    if not set(override.values).issubset(set(spec.values)):
        raise InvalidProviderOverrideError(name, "override расширяет набор значений enum")
    return override.values


def _merged_min(
    name: str, base: int | float | None, override: int | float | None
) -> int | float | None:
    if override is None:
        return base
    if base is not None and override < base:
        raise InvalidProviderOverrideError(name, "override расширяет нижнюю границу")
    return override


def _merged_max(
    name: str, base: int | float | None, override: int | float | None
) -> int | float | None:
    if override is None:
        return base
    if base is not None and override > base:
        raise InvalidProviderOverrideError(name, "override расширяет верхнюю границу")
    return override


def _check_default(
    name: str,
    parameter_type: ParameterType,
    values: tuple[ScalarValue, ...] | None,
    low: int | float | None,
    high: int | float | None,
    default: ScalarValue | None,
) -> None:
    """Проверить, что effective default входит в суженный допустимый набор."""
    if default is None:
        return
    if parameter_type is ParameterType.ENUM:
        assert values is not None
        if default not in values:
            raise InvalidProviderOverrideError(
                name, f"default {default!r} вне суженного набора значений"
            )
        return
    if parameter_type in _NUMERIC_TYPES:
        if isinstance(default, bool) or not isinstance(default, (int, float)):
            raise InvalidProviderOverrideError(name, f"default {default!r} не числового типа")
        if low is not None and default < low:
            raise InvalidProviderOverrideError(name, f"default {default!r} меньше суженного min")
        if high is not None and default > high:
            raise InvalidProviderOverrideError(name, f"default {default!r} больше суженного max")
        return
    if parameter_type is ParameterType.STRING and not isinstance(default, str):
        raise InvalidProviderOverrideError(name, f"default {default!r} не строкового типа")
    if parameter_type is ParameterType.BOOLEAN and not isinstance(default, bool):
        raise InvalidProviderOverrideError(name, f"default {default!r} не булева типа")


__all__ = [
    "FIXED_MIE_REMOTE_IDS",
    "ParameterOverride",
    "V1ModelRecord",
    "V1ProviderBinding",
    "normalize_v1_record",
    "parse_v1_record",
]
