"""Типизированные DTO записей Model Registry: схема v2 и effective definition.

Схема описана в `docs/plans/06-model-registry.md`; schema v2 (карта M1) хранит в
записи только identity (`model_id`, `name`, `family`, `aliases`, `docs`), а полное
effective описание маршрута — в `providers.<provider_id>`: `remote_model_id`,
API family, upstream, route-specific status, capabilities/inputs/outputs/
parameters, verification и pricing. Между bindings не наследуются ограничения и
цены. Один YAML-документ — одна логическая модель. Модели Registry неизменяемы и
запрещают лишние поля (`extra="forbid"`), чтобы опечатка или незапланированное
расширение схемы не проходили молча.

Инварианты:

- неизвестное ограничение остаётся ``None``, а не превращается в придуманное число;
- binding хранит только binding к конкретной модели через provider (remote ID,
  route и ограничения), но не provider config (ключи, base URL, timeout);
- провенанс (`verification`/`verified_at`) подтверждает свежесть данных, но не
  выдаёт наличие YAML-записи за проверенную поддержку модели;
- model status **route-specific** и живёт внутри binding: общий «active» по
  случайному binding не вычисляется (M1).
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from aimedia.domain.base import CurrencyCode, ExactDecimal

# Канонический ID и alias: lowercase-kebab-case (`06-model-registry.md`,
# «Требования к ID»). Одно написание на концепт — точек, слэшей и подчёркиваний нет.
_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

CanonicalId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
MetricName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

# Значения enum/параметров: только скаляры YAML без вложенных структур.
ScalarValue = str | int | float | bool


class Family(StrEnum):
    """Modality логической модели."""

    IMAGE = "image"
    AUDIO = "audio"
    TEXT = "text"
    EMBEDDING = "embedding"
    VIDEO = "video"


class ModelStatus(StrEnum):
    """Жизненный статус конкретного binding (маршрута) Registry."""

    ACTIVE = "active"
    EXPERIMENTAL = "experimental"
    DEPRECATED = "deprecated"
    DISABLED = "disabled"


class ApiFamily(StrEnum):
    """Закрытый набор transport families (schema v2; таблица контракта M1).

    Состав набора заморожен контрактом M1 до начала правки M2; новая family
    получает значение вместе с контрактом, но **не** разрешает произвольный
    endpoint: submit требует работающего adapter выбранной семьи. Guard
    submit-пути (mapper) типизированно отказывает и для `null`, и для семьи без
    adapter. `null` у binding означает читаемые legacy metadata без исполняемого
    adapter и не разрешает submit.
    """

    POLZA_MEDIA_V1 = "polza-media-v1"
    OPENROUTER_IMAGES_V1 = "openrouter-images-v1"


class Upstream(StrEnum):
    """Явно закреплённый upstream slug маршрута.

    Рассматриваемые маршруты закрепляют `mie` (fixed Polza MIE) или `openai`;
    `None` сохраняет только прежнее явно допустимое автоматическое routing
    legacy binding.
    """

    MIE = "mie"
    OPENAI = "openai"


class ParameterType(StrEnum):
    """Базовые типы параметров Registry."""

    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    ENUM = "enum"


class RegistryModel(BaseModel):
    """Базовая неизменяемая модель вывода Registry."""

    model_config = ConfigDict(frozen=True, extra="forbid")


def _is_canonical_id(value: str) -> bool:
    return _ID_RE.fullmatch(value) is not None


class ParameterSpec(RegistryModel):
    """Описание одного параметра модели.

    `min`/`max`/`default` необязательны: неизвестное ограничение остаётся `None`.
    Для `enum` список `values` обязателен, а `default` обязан входить в него.
    """

    type: ParameterType
    values: tuple[ScalarValue, ...] | None = None
    min: int | float | None = None
    max: int | float | None = None
    max_length: int | None = None
    required: bool = False
    default: ScalarValue | None = None
    title: str | None = None
    description: str | None = None
    docs: str | None = None

    @field_validator("values")
    @classmethod
    def _unique_values(
        cls, values: tuple[ScalarValue, ...] | None
    ) -> tuple[ScalarValue, ...] | None:
        if values is None:
            return None
        if not values:
            raise ValueError("enum-параметр требует непустой список values")
        seen: list[ScalarValue] = []
        for value in values:
            if value in seen:
                raise ValueError(f"дублирующееся значение параметра: {value!r}")
            seen.append(value)
        return values

    @model_validator(mode="after")
    def _check_consistency(self) -> ParameterSpec:
        if self.type is ParameterType.ENUM and self.values is None:
            raise ValueError("enum-параметр требует список values")
        if self.type is not ParameterType.ENUM and self.values is not None:
            raise ValueError("values допустим только для enum-параметра")
        if self.min is not None and self.max is not None and self.max < self.min:
            raise ValueError("max параметра меньше min")
        if self.default is not None:
            self._check_default()
        return self

    def _check_default(self) -> None:
        default = self.default
        if self.type is ParameterType.ENUM:
            assert self.values is not None  # гарантировано выше
            if default not in self.values:
                raise ValueError(f"default {default!r} отсутствует в enum values")
            return
        type_ok = {
            ParameterType.STRING: isinstance(default, str),
            ParameterType.INTEGER: isinstance(default, int) and not isinstance(default, bool),
            ParameterType.NUMBER: isinstance(default, (int, float))
            and not isinstance(default, bool),
            ParameterType.BOOLEAN: isinstance(default, bool),
        }[self.type]
        if not type_ok:
            raise ValueError(f"default {default!r} не соответствует типу {self.type.value}")
        if isinstance(default, (int, float)) and not isinstance(default, bool):
            if self.min is not None and default < self.min:
                raise ValueError("default параметра меньше min")
            if self.max is not None and default > self.max:
                raise ValueError("default параметра больше max")


class InputLimit(RegistryModel):
    """Количественные ограничения одного типа входа/выхода."""

    supported: bool | None = None
    required: bool | None = None
    min: int | None = None
    max: int | None = None
    max_chars: int | None = None
    formats: tuple[str, ...] | None = None

    @model_validator(mode="after")
    def _check_bounds(self) -> InputLimit:
        if self.min is not None and self.max is not None and self.max < self.min:
            raise ValueError("max входа/выхода меньше min")
        return self


class CapabilityNode(RegistryModel):
    """Структурированная capability: поддержка плюс количественные границы.

    Единое написание границ — `min`/`max`; неизвестная граница остаётся `None`.
    """

    supported: bool
    min: int | None = None
    max: int | None = None

    @model_validator(mode="after")
    def _check_bounds(self) -> CapabilityNode:
        if self.min is not None and self.max is not None and self.max < self.min:
            raise ValueError("max capability меньше min")
        return self


CapabilityValue = bool | CapabilityNode

# Документированные ставки токенного тарифа RUB за миллион (источник — exact-детали
# каталога Polza GPT Image 2.6, public GET 2026-11-29; точные имена полей каталога
# зафиксированы в verification.source записей 2.6). Другие имена не принимаются.
_PER_MILLION_KEYS: frozenset[str] = frozenset(
    {
        "prompt_per_million",
        "completion_per_million",
        "image_input_per_million",
        "image_output_per_million",
    }
)


class Verification(RegistryModel):
    """Провенанс сведений о модели: когда и из какого источника они получены."""

    checked_at: date
    source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class DocsRef(RegistryModel):
    """Ссылка на документацию модели внутри репозитория."""

    overview: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CatalogPricing(RegistryModel):
    """Published tariff metadata, never actual billing or a future cost guarantee.

    Two strictly separated documentation groups: ``by_resolution`` — RUB per image
    for a chosen MIE (legacy five builtins), ``per_million`` — RUB per one million
    units of the record's ``billing_unit`` (tokens for token-billed routes like
    GPT Image 2.6; output units = images for image-billed routes like
    qwen/image-3 — факт пробы N2, токены в расчёте не участвуют). At least one
    group must be declared; a group is never derived from the other and never
    computes actual cost — actual billing comes only from the provider response.
    """

    currency: str
    by_resolution: dict[str, ExactDecimal] = Field(default_factory=dict)
    per_million: dict[str, ExactDecimal] | None = None
    unit_parameter: str | None = None

    @property
    def published_max(self) -> ExactDecimal:
        """Ceiling of resolution tiers; defined only for ``by_resolution`` tariffs."""
        if not self.by_resolution:
            raise ValueError("published_max определён только для тарифов по разрешению")
        return max(self.by_resolution.values())

    @model_validator(mode="after")
    def _valid_prices(self) -> CatalogPricing:
        groups = (self.by_resolution, self.per_million or {})
        if not any(groups):
            raise ValueError("Catalog pricing must declare at least one published tariff group")
        if any(value < 0 for group in groups for value in group.values()):
            raise ValueError("Catalog pricing must contain nonnegative published amounts")
        if self.per_million is not None:
            if not self.per_million or set(self.per_million) - _PER_MILLION_KEYS:
                raise ValueError(
                    "per_million принимает только документированные ставки за миллион "
                    "единиц billing_unit записи (токены/изображения)"
                )
        return self


class ProviderBinding(RegistryModel):
    """Полный binding логической модели к provider (schema v2).

    Содержит полное effective описание одного маршрута: `remote_model_id`, API
    family и upstream выбранного route, route-specific status, effective
    capabilities/inputs/outputs/parameters, провенанс, billing-метаданные route и
    published pricing. Между bindings не наследуются ограничения и цены.

    Не содержит provider config: ключей, base URL и HTTP timeout здесь быть не
    должно (`06-model-registry.md`, «Provider binding — не provider adapter config»).
    `billing_currency`/`billing_unit` — небольшие метаданные route для объяснения
    стоимости (RUB/image либо RUB/token), а не вычислительный движок тарифов.
    """

    remote_model_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    api_family: ApiFamily | None = None
    upstream: Upstream | None = None
    status: ModelStatus
    capabilities: dict[MetricName, CapabilityValue] = Field(default_factory=dict)
    inputs: dict[MetricName, InputLimit] = Field(default_factory=dict)
    outputs: dict[MetricName, InputLimit] = Field(default_factory=dict)
    parameters: dict[MetricName, ParameterSpec] = Field(default_factory=dict)
    verification: Verification | None = None
    verified_at: date | None = None
    billing_currency: CurrencyCode | None = None
    billing_unit: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = (
        None
    )
    pricing: CatalogPricing | None = None


class ModelRecord(RegistryModel):
    """Одна логическая модель Registry (schema v2).

    `model_id` — канонический локальный ID (`06-model-registry.md`, «Канонический
    Model ID»), `providers` — полные bindings к provider с их remote ID и route.
    Запись хранит только identity; status и ограничения route-specific и живут в
    binding. `schema_version` — версия исходного документа (1 нормализуется через
    `aimedia.registry.compat`, 2 читается напрямую).
    """

    schema_version: int
    model_id: CanonicalId
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    family: Family
    aliases: tuple[CanonicalId, ...] = ()
    docs: DocsRef | None = None
    providers: dict[MetricName, ProviderBinding] = Field(default_factory=dict)

    @field_validator("model_id")
    @classmethod
    def _valid_model_id(cls, value: str) -> str:
        if not _is_canonical_id(value):
            raise ValueError(f"канонический ID {value!r} не в форме lowercase-kebab-case")
        return value

    @field_validator("aliases")
    @classmethod
    def _valid_aliases(cls, aliases: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for alias in aliases:
            if not _is_canonical_id(alias):
                raise ValueError(f"alias {alias!r} не в форме lowercase-kebab-case")
            if alias in seen:
                raise ValueError(f"дублирующийся alias внутри записи: {alias!r}")
            seen.append(alias)
        return aliases

    @model_validator(mode="after")
    def _aliases_exclude_own_id(self) -> ModelRecord:
        if self.model_id in self.aliases:
            raise ValueError("alias совпадает с каноническим ID той же модели")
        return self


class EffectiveModelDefinition(RegistryModel):
    """Итоговое описание модели для выбранного provider.

    Строится из canonical identity записи и **полного выбранного binding** — это
    тот объект, с которым работает validation (`06-model-registry.md`,
    «Effective Model Definition»), views и adapter, а не сырая запись Registry.
    Ограничения, status, pricing и route-поля берутся строго из одного binding:
    данные другого provider не смешиваются (M1).

    `remote_model_id` переносится из binding без переименования: mapping в поля
    API выполняет provider adapter (решение baseline D07), а не Registry.
    `verification`/`verified_at` переносятся без изменений как происхождение
    сведений (документированные данные); отдельного доказательства живой
    поддержки схема v0.1 не содержит и не выдумывает его.
    """

    requested_model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    model_id: CanonicalId
    provider_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    remote_model_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    family: Family
    status: ModelStatus
    aliases: tuple[CanonicalId, ...] = ()
    capabilities: dict[MetricName, CapabilityValue] = Field(default_factory=dict)
    inputs: dict[MetricName, InputLimit] = Field(default_factory=dict)
    outputs: dict[MetricName, InputLimit] = Field(default_factory=dict)
    parameters: dict[MetricName, ParameterSpec] = Field(default_factory=dict)
    verification: Verification | None = None
    verified_at: date | None = None
    docs: DocsRef | None = None
    pricing: CatalogPricing | None = None
    api_family: ApiFamily | None = None
    upstream: Upstream | None = None
    billing_currency: CurrencyCode | None = None
    billing_unit: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = (
        None
    )


__all__ = [
    "ApiFamily",
    "EffectiveModelDefinition",
    "CanonicalId",
    "CapabilityNode",
    "CapabilityValue",
    "DocsRef",
    "Family",
    "InputLimit",
    "ModelRecord",
    "ModelStatus",
    "ParameterSpec",
    "ParameterType",
    "ProviderBinding",
    "RegistryModel",
    "ScalarValue",
    "Upstream",
    "Verification",
]
