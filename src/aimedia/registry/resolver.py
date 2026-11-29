"""Разрешение модели и построение effective definition (E03, C05b, M1).

Resolver — отдельная обязанность от parsing YAML (`06-model-registry.md`,
«Resolver»): он переводит alias в канонический ID и строит effective definition
для выбранного provider из canonical identity записи и **полного выбранного
binding** (schema v2).

Ключевой инвариант M1: ограничения, status, pricing и route-поля берутся строго
из одного binding, данные другого provider не смешиваются. Сужение
`parameter_overrides` для legacy-записей v1 выполняется при нормализации
(`aimedia.registry.compat`) с прежним запретом расширения; resolver не выполняет
второго слияния и не вычисляет общий «active» по случайному binding.
"""

from __future__ import annotations

from collections.abc import Iterable

from aimedia.registry.errors import (
    DuplicateAliasError,
    DuplicateModelIdError,
    ModelNotAvailableOnProviderError,
    UnknownModelError,
)
from aimedia.registry.models import (
    EffectiveModelDefinition,
    ModelRecord,
    ProviderBinding,
)


class ModelResolver:
    """Разрешать alias/canonical ID и строить effective definition.

    Resolver принимает уже разобранные и нормализованные записи Registry
    (offline-данные). Он не читает YAML и не ходит в сеть. Для корректности
    `alias -> canonical ID` уникальность ID и alias проверяется при построении:
    два владельца одного alias или один ID на две записи — ошибка, а не
    «победа последней».
    """

    def __init__(self, records: Iterable[ModelRecord]) -> None:
        ordered = tuple(records)
        self._by_id: dict[str, ModelRecord] = {}
        for record in ordered:
            if record.model_id in self._by_id:
                raise DuplicateModelIdError(record.model_id)
            self._by_id[record.model_id] = record

        self._canonical_by_alias: dict[str, str] = {}
        for record in ordered:
            for alias in record.aliases:
                if alias in self._by_id:
                    raise DuplicateAliasError(
                        alias, conflict=f"alias совпадает с каноническим ID {alias!r}"
                    )
                if alias in self._canonical_by_alias:
                    owner = self._canonical_by_alias[alias]
                    raise DuplicateAliasError(alias, conflict=f"alias уже занят записью {owner!r}")
                self._canonical_by_alias[alias] = record.model_id

    def canonical_id(self, model_id_or_alias: str) -> str:
        """Разрешить canonical ID или alias в канонический ID модели."""
        if model_id_or_alias in self._by_id:
            return model_id_or_alias
        canonical = self._canonical_by_alias.get(model_id_or_alias)
        if canonical is None:
            raise UnknownModelError(model_id_or_alias)
        return canonical

    def get(self, model_id_or_alias: str) -> ModelRecord:
        """Вернуть базовую запись Registry по canonical ID или alias."""
        return self._by_id[self.canonical_id(model_id_or_alias)]

    def resolve(self, model_id_or_alias: str, provider_id: str) -> EffectiveModelDefinition:
        """Построить effective definition для выбранного provider.

        Ошибки: :class:`~aimedia.registry.errors.UnknownModelError` — модели нет
        в Registry;
        :class:`~aimedia.registry.errors.ModelNotAvailableOnProviderError` — у
        модели нет binding к provider.
        """
        record = self.get(model_id_or_alias)
        binding = self._select_binding(record, provider_id)
        return EffectiveModelDefinition(
            requested_model=model_id_or_alias,
            model_id=record.model_id,
            provider_id=provider_id,
            remote_model_id=binding.remote_model_id,
            name=record.name,
            family=record.family,
            status=binding.status,
            aliases=record.aliases,
            capabilities=binding.capabilities,
            inputs=binding.inputs,
            outputs=binding.outputs,
            parameters=binding.parameters,
            verification=binding.verification,
            verified_at=binding.verified_at,
            docs=record.docs,
            pricing=binding.pricing,
            api_family=binding.api_family,
            upstream=binding.upstream,
            billing_currency=binding.billing_currency,
            billing_unit=binding.billing_unit,
        )

    @staticmethod
    def _select_binding(record: ModelRecord, provider_id: str) -> ProviderBinding:
        binding = record.providers.get(provider_id)
        if binding is None:
            raise ModelNotAvailableOnProviderError(
                record.model_id, provider_id, available=sorted(record.providers)
            )
        return binding


def resolve_model(
    records: Iterable[ModelRecord], model_id_or_alias: str, provider_id: str
) -> EffectiveModelDefinition:
    """Удобная обёртка: один раз построить resolver и разрешить модель."""
    return ModelResolver(records).resolve(model_id_or_alias, provider_id)


__all__ = [
    "ModelResolver",
    "resolve_model",
]
