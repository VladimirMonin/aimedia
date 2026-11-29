"""Конечный developer-скрипт освежения каталожных данных (M4A).

Read-only инструмент подготовки evidence/кандидатов по публичным каталожным
metadata Polza и OpenRouter для двух exact ID GPT Image 2.6. Это НЕ daemon и НЕ
способ переписать bundled registry: скрипт только выполняет public GET и
сохраняет evidence плюс отдельный candidate diff. Включение моделей, назначение
canonical ID/aliases и правка production YAML — решение человека (M4B);
автоматических writes в `src/aimedia/registry/` нет, генерация (POST) не
вызывается ни при каких условиях.

Границы (policy скрипта, а не лимиты сервисов):

- только GET по конечному allowlist известных provider origins
  (`https://polza.ai`, `https://openrouter.ai`) и двух exact 2.6 IDs;
  произвольный URL отклоняется до запроса;
- API-ключи не читаются (скрипт не обращается к окружению и config),
  `Authorization` не отправляется, иные заголовки не добавляются;
- request deadline 15 s, response cap 8 MiB, общий run deadline 180 s, без
  retries: один URL запрашивается ровно один раз;
- Polza: не более 8 GET — image catalog `type=image&limit=100&page=1..5`
  с проверкой `meta.total`/`meta.totalPages`, два exact model detail и
  актуальный OpenAPI;
- OpenRouter: не более 3 GET — image models catalog и два
  `/images/models/{author}/{slug}/endpoints`; capabilities берутся
  **per-endpoint** и не смешиваются (union) между разными providers; общая LLM
  model list (`/api/v1/models`) не запрашивается и отклоняется allowlist;
- неполный ответ, превышение предела страниц, ошибка сети/таймаут, 401 и 5xx
  дают статус `incomplete`, а не «модель отсутствует»; только 404 exact lookup
  при полном сканировании каталога без записи модели даёт `not_found`;
  компактное evidence для 404 хранится без тел ответов.

Статусы (`TargetStatus`): `found` — модель присутствует и разобрана;
`changed` — присутствует, есть reviewed production binding и разобранные
поля отличаются от него; `not_found` — отсутствие доказано (см. выше);
`incomplete` — вывод сделать нельзя. Сравнение `changed` покрывает
parameters-группу production binding по именам, объявленным удалённым
каталогом; имена, которые production держит в `inputs` (prompt/images), в diff
не входят — их отдельный mapping требует решения и остаётся в evidence.

Форматы ответов закреплены offline-fixtures по observed evidence
`artifacts/metadata/sunburst-flair-catalog-20261004.json` (каталог Polza:
`{data, meta{total,totalPages}}`, items с `id`/`parameters`/`top_provider`) и
`artifacts/quality/postrelease-v010-20261001/polza-models.json` (pricing-блок
`*_per_million`). Формат ответа `/api/v1/images/models/{author}/{slug}/endpoints`
— документированная гипотеза плана: при живом несовпадении разбор вернёт
`incomplete`, а не отсутствие модели. Живой refresh этим коммитом НЕ выполнялся:
запуск `main()` — отдельное решение владельца.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from aimedia.registry.builtin import load_builtin_registry
from aimedia.registry.models import ModelRecord, ParameterSpec, ProviderBinding

# --- Policy скрипта: origins, exact IDs, лимиты --------------------------------

POLZA_ORIGIN = "https://polza.ai"
OPENROUTER_ORIGIN = "https://openrouter.ai"

POLZA_CATALOG_LIMIT = 100
MAX_CATALOG_PAGES = 5
MAX_POLZA_GET = 8
MAX_OPENROUTER_GET = 3

REQUEST_DEADLINE_S = 15.0
RESPONSE_CAP_BYTES = 8 * 1024 * 1024
RUN_DEADLINE_S = 180.0

# Два exact 2.6 IDs: allowlist скрипта замкнут на них, другой model ID не
# принимается даже внутренними построителями URL.
TARGET_REMOTE_IDS: tuple[str, ...] = (
    "openai/gpt-image-2.6-sunburst",
    "openai/gpt-image-2.6-flare",
)

POLZA_PROVIDER = "polza"
OPENROUTER_PROVIDER = "openrouter"


class RefreshPolicyError(RuntimeError):
    """Нарушение политики скрипта: произвольный URL, чужой ID, перерасход GET."""


class TargetStatus(StrEnum):
    """Итоговый статус одного target (provider × exact ID) в evidence."""

    FOUND = "found"
    NOT_FOUND = "not_found"
    INCOMPLETE = "incomplete"
    CHANGED = "changed"


class FetchKind(StrEnum):
    """Исход одной попытки public GET (без retries)."""

    OK = "ok"
    HTTP_ERROR = "http_error"
    NETWORK_ERROR = "network_error"
    OVERSIZE = "oversize"
    SKIPPED = "skipped"


Scalar = str | int | float | bool


# --- URL allowlist -------------------------------------------------------------


def polza_catalog_url(page: int) -> str:
    """Image catalog Polza с явным limit=100; страницы вне 1..5 не строятся."""
    if not 1 <= page <= MAX_CATALOG_PAGES:
        raise RefreshPolicyError(f"страница каталога вне предела 1..{MAX_CATALOG_PAGES}: {page}")
    return (
        f"{POLZA_ORIGIN}/api/v1/models/catalog?type=image&limit={POLZA_CATALOG_LIMIT}&page={page}"
    )


def polza_model_detail_url(remote_model_id: str) -> str:
    """Exact model detail Polza; принимаются только два allowlist ID."""
    if remote_model_id not in TARGET_REMOTE_IDS:
        raise RefreshPolicyError(f"model ID вне allowlist: {remote_model_id!r}")
    return f"{POLZA_ORIGIN}/api/v1/models/{remote_model_id}"


def polza_openapi_url() -> str:
    """Актуальный OpenAPI Polza."""
    return f"{POLZA_ORIGIN}/api/openapi.json"


def openrouter_images_catalog_url() -> str:
    """Image models catalog OpenRouter (не общая LLM model list)."""
    return f"{OPENROUTER_ORIGIN}/api/v1/images/models"


def openrouter_endpoints_url(remote_model_id: str) -> str:
    """Per-endpoint metadata OpenRouter для одного exact ID."""
    if remote_model_id not in TARGET_REMOTE_IDS:
        raise RefreshPolicyError(f"model ID вне allowlist: {remote_model_id!r}")
    author, slug = remote_model_id.split("/", 1)
    return f"{OPENROUTER_ORIGIN}/api/v1/images/models/{author}/{slug}/endpoints"


def planned_urls() -> frozenset[str]:
    """Конечный allowlist всех URL, которые скрипт вообще может запросить."""
    urls = {polza_catalog_url(page) for page in range(1, MAX_CATALOG_PAGES + 1)}
    urls |= {polza_model_detail_url(rid) for rid in TARGET_REMOTE_IDS}
    urls |= {polza_openapi_url(), openrouter_images_catalog_url()}
    urls |= {openrouter_endpoints_url(rid) for rid in TARGET_REMOTE_IDS}
    return frozenset(urls)


def ensure_allowed_url(url: str) -> None:
    """Отклонить любой URL вне конечного allowlist (до сетевого запроса)."""
    if url not in planned_urls():
        raise RefreshPolicyError(f"URL вне allowlist: {url!r}")


class GetBudget:
    """Счётчик GET per origin: Polza ≤ 8, OpenRouter ≤ 3, без retries."""

    def __init__(self) -> None:
        self._limits: dict[str, int] = {
            POLZA_ORIGIN: MAX_POLZA_GET,
            OPENROUTER_ORIGIN: MAX_OPENROUTER_GET,
        }
        self._used: dict[str, int] = {POLZA_ORIGIN: 0, OPENROUTER_ORIGIN: 0}

    def take(self, url: str) -> None:
        """Израсходовать один GET; перерасход — отказ до сетевого запроса."""
        ensure_allowed_url(url)
        for origin in self._limits:
            if url.startswith(origin + "/") or url == origin:
                if self._used[origin] >= self._limits[origin]:
                    raise RefreshPolicyError(f"исчерпан лимит GET для {origin}")
                self._used[origin] += 1
                return
        raise RefreshPolicyError(f"origin вне allowlist: {url!r}")

    def used(self, origin: str) -> int:
        return self._used[origin]


# --- Fetch: только public GET, без Authorization и чтения ключей ---------------

Transport = Callable[[urllib.request.Request, float, int], tuple[int, bytes]]


@dataclass(frozen=True)
class FetchOutcome:
    """Исход одного GET: тело ответа живёт только в памяти, в evidence не пишется."""

    url: str
    requested_at: str
    kind: FetchKind
    status: int | None
    body: bytes | None
    bytes_read: int
    detail: str | None = None


def build_get_request(url: str) -> urllib.request.Request:
    """Обычный GET без Authorization и прочих заголовков: только public GET."""
    ensure_allowed_url(url)
    return urllib.request.Request(url, method="GET")


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Redirect-отказ: allowlist действует до запроса, чужой URL не скачивается.

    `redirect_request` возвращает `None`, поэтому 3xx не следует и доходит как
    обычный HTTP-ответ: transport классифицирует его как `(status, body)`, а не
    как скачивание цели-редиректа мимо `ensure_allowed_url`.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_transport_opener() -> urllib.request.OpenerDirector:
    """Opener без авто-редиректов: 3xx возвращается, а не следует."""
    return urllib.request.build_opener(_RefuseRedirects())


def urllib_transport(
    request: urllib.request.Request, timeout_s: float, max_bytes: int
) -> tuple[int, bytes]:
    """Реальный transport: HTTP-ошибки (3xx/4xx/5xx) — `(status, body)`, не исключение.

    Opener/`urlopen` БРОСАЕТ `urllib.error.HTTPError` на любой не-2xx: без ветки
    перехвата живой 404 классифицировался бы как NETWORK_ERROR (status=None) и
    всегда давал бы `incomplete` вместо доказанного отсутствия. Сетевые ошибки
    (`OSError`/`TimeoutError`) по-прежнему пробрасываются наверх и становятся
    `FetchKind.NETWORK_ERROR`. Тело читается с учётом cap (нарушение ловится
    `fetch_public_get` как OVERSIZE). Запуск — отдельное решение владельца.
    """
    opener = build_transport_opener()
    try:
        with opener.open(request, timeout=timeout_s) as response:
            return int(response.status), response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), exc.read(max_bytes + 1)
        finally:
            exc.close()


def fetch_public_get(
    url: str,
    *,
    transport: Transport,
    now: Callable[[], datetime],
    deadline_s: float = REQUEST_DEADLINE_S,
    max_bytes: int = RESPONSE_CAP_BYTES,
) -> FetchOutcome:
    """Один GET с request deadline и response cap; сетевая ошибка не ретраится."""
    request = build_get_request(url)
    requested_at = now().isoformat()
    try:
        status, body = transport(request, deadline_s, max_bytes)
    except (OSError, TimeoutError) as exc:
        # Имя класса ошибки вместо текста: никаких значений из окружения/ответа.
        return FetchOutcome(
            url, requested_at, FetchKind.NETWORK_ERROR, None, None, 0, type(exc).__name__
        )
    if len(body) > max_bytes:
        return FetchOutcome(
            url,
            requested_at,
            FetchKind.OVERSIZE,
            status,
            None,
            len(body),
            "ответ больше response cap",
        )
    kind = FetchKind.OK if status == 200 else FetchKind.HTTP_ERROR
    return FetchOutcome(url, requested_at, kind, status, body, len(body))


# --- Parsing: отдельные чистые функции поверх наблюдённых форматов -------------

_KNOWN_PARAM_KEYS = frozenset({"type", "values", "default", "min", "max", "max_length", "required"})


@dataclass(frozen=True)
class ParameterView:
    """Разобранные поля/типы/enum/limits одного каталожного параметра."""

    name: str
    type: str | None = None
    values: tuple[Scalar, ...] | None = None
    default: Scalar | None = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    max_length: int | None = None
    required: bool | None = None

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.type is not None:
            out["type"] = self.type
        if self.values is not None:
            out["values"] = list(self.values)
        if self.default is not None:
            out["default"] = self.default
        if self.minimum is not None:
            out["min"] = self.minimum
        if self.maximum is not None:
            out["max"] = self.maximum
        if self.max_length is not None:
            out["max_length"] = self.max_length
        if self.required is not None:
            out["required"] = self.required
        return out


@dataclass(frozen=True)
class PolzaCatalogItem:
    """Одна запись image catalog Polza."""

    remote_model_id: str
    parameters: dict[str, ParameterView] | None
    endpoints: tuple[str, ...] | None


@dataclass(frozen=True)
class PolzaCatalogPage:
    """Страница каталога Polza вместе с `meta.total`/`meta.totalPages`."""

    items: tuple[PolzaCatalogItem, ...]
    total: int
    total_pages: int


@dataclass(frozen=True)
class PolzaModelDetail:
    """Exact model detail Polza: identity, параметры, routes, pricing-блок."""

    remote_model_id: str
    parameters: dict[str, ParameterView] | None
    endpoints: tuple[str, ...] | None
    pricing: dict[str, Scalar] | None


@dataclass(frozen=True)
class OpenRouterEndpointView:
    """Capabilities одного endpoint OpenRouter; между providers не смешиваются."""

    provider_name: str | None
    supported_parameters: tuple[str, ...] | None

    def to_json(self) -> dict[str, object]:
        return {
            "provider_name": self.provider_name,
            "supported_parameters": list(self.supported_parameters or ()),
        }


@dataclass(frozen=True)
class OpenRouterEndpoints:
    """Разобранные per-endpoint capabilities одной модели OpenRouter."""

    remote_model_id: str | None
    endpoints: tuple[OpenRouterEndpointView, ...]


def _json_object(body: bytes | None) -> object | None:
    """Разобрать JSON-тело; некорректный JSON — `None` (ответ считается неполным)."""
    if body is None:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _is_scalar(value: object) -> bool:
    """Скаляр JSON: строка, число, bool. Структуры (list/map) — не скаляры."""
    return isinstance(value, (str, int, float, bool))


def parse_parameter_spec(name: str, node: object) -> ParameterView | None:
    """Разобрать одну declaration каталога; неизвестная форма — `None`, не выдумка."""
    if not isinstance(node, Mapping):
        return None
    if not set(node) & _KNOWN_PARAM_KEYS:
        return None
    values: tuple[Scalar, ...] | None = None
    if "values" in node:
        raw_values = node["values"]
        if not isinstance(raw_values, list) or not all(_is_scalar(v) for v in raw_values):
            return None
        values = tuple(raw_values)  # type: ignore[arg-type]
    default = node.get("default")
    if default is not None and not _is_scalar(default):
        return None

    def _number(key: str) -> int | float | None:
        value = node.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value

    minimum = _number("min")
    maximum = _number("max")
    max_length = _number("max_length")
    required = node.get("required")
    if required is not None and not isinstance(required, bool):
        return None
    param_type = node.get("type")
    if param_type is not None and not isinstance(param_type, str):
        return None
    return ParameterView(
        name=name,
        type=param_type,
        values=values,
        default=default,  # type: ignore[arg-type]
        minimum=minimum,
        maximum=maximum,
        max_length=int(max_length) if max_length is not None else None,
        required=required,
    )


def parse_parameter_declarations(node: object) -> dict[str, ParameterView] | None:
    """Разобрать mapping `имя → declaration`; неизвестная форма — `None`."""
    if not isinstance(node, Mapping):
        return None
    parsed: dict[str, ParameterView] = {}
    for name, spec in node.items():
        if not isinstance(name, str):
            return None
        view = parse_parameter_spec(name, spec)
        if view is None:
            return None
        parsed[name] = view
    return parsed


def parse_route_endpoints(node: object) -> tuple[str, ...] | None:
    """Список routes (`/api/v1/media`, ...); несписок — `None`."""
    if not isinstance(node, list) or not all(isinstance(item, str) for item in node):
        return None
    return tuple(node)


def parse_pricing_block(node: object) -> dict[str, Scalar] | None:
    """Плоский pricing-блок (`*_per_million`, `currency`); иные формы — `None`."""
    if not isinstance(node, Mapping):
        return None
    flat: dict[str, Scalar] = {}
    for key, value in node.items():
        if isinstance(key, str) and _is_scalar(value):
            flat[key] = value  # type: ignore[assignment]
    return flat or None


def parse_polza_catalog_page(payload: object) -> PolzaCatalogPage | None:
    """Страница `{data, meta{total,totalPages}}`; иная форма — `None` (incomplete)."""
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    meta = payload.get("meta")
    if not isinstance(data, list) or not isinstance(meta, Mapping):
        return None
    total = meta.get("total")
    total_pages = meta.get("totalPages")
    if isinstance(total, bool) or not isinstance(total, int):
        return None
    if isinstance(total_pages, bool) or not isinstance(total_pages, int):
        return None
    items: list[PolzaCatalogItem] = []
    for entry in data:
        if not isinstance(entry, Mapping):
            return None
        item_id = entry.get("id")
        if not isinstance(item_id, str):
            return None
        raw_parameters = entry.get("parameters")
        parameters = (
            None if raw_parameters is None else parse_parameter_declarations(raw_parameters)
        )
        if raw_parameters is not None and parameters is None:
            return None
        raw_endpoints = entry.get("endpoints")
        endpoints = None if raw_endpoints is None else parse_route_endpoints(raw_endpoints)
        if raw_endpoints is not None and endpoints is None:
            return None
        items.append(PolzaCatalogItem(item_id, parameters, endpoints))
    return PolzaCatalogPage(tuple(items), total, total_pages)


def parse_polza_model_detail(payload: object) -> PolzaModelDetail | None:
    """Exact detail (bare mapping либо `{"data": {...}}`); иная форма — `None`."""
    if isinstance(payload, Mapping) and isinstance(payload.get("data"), Mapping):
        payload = payload["data"]
    if not isinstance(payload, Mapping):
        return None
    model_id = payload.get("id")
    if not isinstance(model_id, str):
        return None
    raw_parameters = payload.get("parameters")
    parameters = None if raw_parameters is None else parse_parameter_declarations(raw_parameters)
    if raw_parameters is not None and parameters is None:
        return None
    raw_endpoints = payload.get("endpoints")
    endpoints = None if raw_endpoints is None else parse_route_endpoints(raw_endpoints)
    if raw_endpoints is not None and endpoints is None:
        return None
    pricing = parse_pricing_block(payload.get("pricing"))
    if pricing is None:
        top_provider = payload.get("top_provider")
        if isinstance(top_provider, Mapping):
            pricing = parse_pricing_block(top_provider.get("pricing"))
    return PolzaModelDetail(model_id, parameters, endpoints, pricing)


def parse_openrouter_images_catalog(payload: object) -> tuple[str, ...] | None:
    """Image models catalog OpenRouter: список exact ID; иная форма — `None`."""
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if not isinstance(data, list):
        return None
    ids: list[str] = []
    for entry in data:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str):
            return None
        ids.append(entry["id"])
    return tuple(ids)


def parse_openrouter_endpoints(payload: object) -> OpenRouterEndpoints | None:
    """`{"data": {"id", "endpoints": [...]}}` с per-endpoint capabilities; иначе `None`."""
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return None
    raw_model_id = data.get("id")
    model_id = raw_model_id if isinstance(raw_model_id, str) else None
    raw_endpoints = data.get("endpoints")
    if not isinstance(raw_endpoints, list):
        return None
    views: list[OpenRouterEndpointView] = []
    for entry in raw_endpoints:
        if not isinstance(entry, Mapping):
            return None
        provider_name = entry.get("provider_name")
        raw_supported = entry.get("supported_parameters")
        supported: tuple[str, ...] | None
        if raw_supported is None:
            supported = None
        elif isinstance(raw_supported, list) and all(isinstance(s, str) for s in raw_supported):
            supported = tuple(raw_supported)
        else:
            return None
        views.append(
            OpenRouterEndpointView(
                provider_name=provider_name if isinstance(provider_name, str) else None,
                supported_parameters=supported,
            )
        )
    return OpenRouterEndpoints(model_id, tuple(views))


def parse_openapi_summary(body: bytes | None) -> dict[str, object] | None:
    """Компактный summary OpenAPI: sha256/размер/`info.version`/число paths."""
    if body is None:
        return None
    summary: dict[str, object] = {
        "sha256": hashlib.sha256(body).hexdigest(),
        "bytes": len(body),
    }
    payload = _json_object(body)
    if isinstance(payload, Mapping):
        info = payload.get("info")
        if isinstance(info, Mapping) and isinstance(info.get("version"), str):
            summary["info_version"] = info["version"]
        paths = payload.get("paths")
        if isinstance(paths, Mapping):
            summary["paths_count"] = len(paths)
    return summary


# --- Сравнение с production binding и candidate diff ---------------------------


@dataclass(frozen=True)
class ModelObservation:
    """Разобранные каталожные данные одного target с указанием источника."""

    parameters: dict[str, ParameterView] | None
    route_endpoints: tuple[str, ...] | None
    or_endpoints: tuple[OpenRouterEndpointView, ...]
    pricing: dict[str, Scalar] | None
    source: str


@dataclass(frozen=True)
class FieldDiff:
    """Одно поле, где наблюдённые данные отличаются от production записи."""

    field: str
    production: object
    observed: object

    def to_json(self) -> dict[str, object]:
        return {"field": self.field, "production": self.production, "observed": self.observed}


@dataclass(frozen=True)
class CandidateEntry:
    """Кандидат изменения каталога; никогда не применяется автоматически."""

    provider: str
    remote_model_id: str
    canonical_id: str | None
    change: str
    fields: tuple[FieldDiff, ...]
    blocked: bool
    blocked_reasons: tuple[str, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "remote_model_id": self.remote_model_id,
            "canonical_id": self.canonical_id,
            "change": self.change,
            "fields": [f.to_json() for f in self.fields],
            "blocked": self.blocked,
            "blocked_reasons": list(self.blocked_reasons),
        }


@dataclass(frozen=True)
class TargetResult:
    """Итог одного target в evidence: статус, exact ID/route, поля и источники."""

    provider: str
    remote_model_id: str
    route: str
    status: TargetStatus
    reasons: tuple[str, ...]
    parameters: dict[str, ParameterView] | None
    endpoints: tuple[str, ...] | None
    or_endpoints: tuple[OpenRouterEndpointView, ...]
    pricing: dict[str, Scalar] | None
    sources: tuple[str, ...]
    checked_at: str

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "remote_model_id": self.remote_model_id,
            "route": self.route,
            "status": self.status.value,
            "reasons": list(self.reasons),
            "parameters": (
                {name: view.to_json() for name, view in self.parameters.items()}
                if self.parameters is not None
                else None
            ),
            "endpoints": list(self.endpoints) if self.endpoints is not None else None,
            "endpoint_capabilities": [v.to_json() for v in self.or_endpoints],
            "pricing": dict(self.pricing) if self.pricing is not None else None,
            "sources": list(self.sources),
            "checked_at": self.checked_at,
        }


def find_production_binding(
    production: Sequence[ModelRecord], provider_id: str, remote_model_id: str
) -> tuple[ModelRecord, ProviderBinding] | None:
    """Найти reviewed production binding по (provider, exact remote ID)."""
    for record in production:
        binding = record.providers.get(provider_id)
        if binding is not None and binding.remote_model_id == remote_model_id:
            return record, binding
    return None


def diff_parameters(
    production: Mapping[str, ParameterSpec],
    observed: Mapping[str, ParameterView],
    *,
    input_names: frozenset[str] = frozenset(),
) -> tuple[FieldDiff, ...]:
    """Сравнить parameters-группу по полям, объявленным удалённым каталогом.

    Имена, которые production держит в `inputs` (prompt/images), в diff не
    входят: их mapping в `InputLimit` требует отдельного решения. Поля,
    объявленные только production (консервативные ограничения), диффом не
    считаются. Enum сравнивается как множество: порядок значений — не изменение.
    """
    diffs: list[FieldDiff] = []
    for name in sorted(observed):
        view = observed[name]
        if name in input_names:
            continue
        spec = production.get(name)
        if spec is None:
            diffs.append(FieldDiff(f"parameters.{name}", None, {"added": True, **view.to_json()}))
            continue
        if view.values is not None and set(spec.values or ()) != set(view.values):
            diffs.append(
                FieldDiff(
                    f"parameters.{name}.values",
                    sorted(str(v) for v in (spec.values or ())),
                    sorted(str(v) for v in view.values),
                )
            )
        if view.type is not None and spec.type.value != view.type:
            diffs.append(FieldDiff(f"parameters.{name}.type", spec.type.value, view.type))
        if view.required is not None and spec.required != view.required:
            diffs.append(FieldDiff(f"parameters.{name}.required", spec.required, view.required))
        if view.default is not None and spec.default != view.default:
            diffs.append(FieldDiff(f"parameters.{name}.default", spec.default, view.default))
        if view.minimum is not None and spec.min != view.minimum:
            diffs.append(FieldDiff(f"parameters.{name}.min", spec.min, view.minimum))
        if view.maximum is not None and spec.max != view.maximum:
            diffs.append(FieldDiff(f"parameters.{name}.max", spec.max, view.maximum))
        if view.max_length is not None and spec.max_length != view.max_length:
            diffs.append(
                FieldDiff(f"parameters.{name}.max_length", spec.max_length, view.max_length)
            )
    return tuple(diffs)


def build_candidate(
    provider: str,
    remote_model_id: str,
    observation: ModelObservation,
    match: tuple[ModelRecord, ProviderBinding] | None,
) -> CandidateEntry:
    """Собрать candidate diff; при недостатке данных для mapping — явный блок.

    Кандидат ничего не применяет: production YAML, aliases и включение моделей
    остаются за решением человека (M4B).
    """
    reasons: list[str] = []
    if match is not None:
        record, binding = match
        if observation.parameters is None:
            reasons.append("параметры каталога не разобраны: данных для сравнения недостаточно")
            fields: tuple[FieldDiff, ...] = ()
        else:
            fields = diff_parameters(
                binding.parameters, observation.parameters, input_names=frozenset(binding.inputs)
            )
        return CandidateEntry(
            provider,
            remote_model_id,
            record.model_id,
            "parameter-drift",
            fields,
            bool(reasons),
            tuple(reasons),
        )

    if provider == POLZA_PROVIDER:
        fields = tuple(
            FieldDiff(f"parameters.{name}", None, view.to_json())
            for name, view in sorted((observation.parameters or {}).items())
        )
        if not observation.parameters:
            reasons.append("нет разобранных параметров модели для mapping")
        if not observation.route_endpoints:
            reasons.append("нет подтверждённого route/endpoints для mapping api_family")
    else:
        fields = tuple(
            FieldDiff(
                f"endpoints[{i}].supported_parameters", None, list(v.supported_parameters or ())
            )
            for i, v in enumerate(observation.or_endpoints)
        )
        if not any(v.supported_parameters for v in observation.or_endpoints):
            reasons.append("нет per-endpoint capabilities для mapping upstream")
        if not any(v.provider_name for v in observation.or_endpoints):
            reasons.append("нет имени upstream провайдера endpoint")
    return CandidateEntry(
        provider, remote_model_id, None, "new-binding", fields, bool(reasons), tuple(reasons)
    )


def evaluate_target(
    provider: str,
    remote_model_id: str,
    route: str,
    observation: ModelObservation | None,
    *,
    absence_proven: bool,
    notes: tuple[str, ...],
    sources: tuple[str, ...],
    production: Sequence[ModelRecord],
    checked_at: str,
) -> tuple[TargetResult, CandidateEntry | None]:
    """Свести наблюдения к статусу found/changed/not_found/incomplete.

    Присутствие модели ≠ разобранные endpoint metadata (M4A): блокированный
    кандидат (данных для mapping недостаточно) даёт `incomplete`, а не `found`;
    `not_found` остаётся только за доказанным отсутствием.
    """
    match = find_production_binding(production, provider, remote_model_id)
    if observation is not None:
        sources = tuple(dict.fromkeys((*sources, observation.source)))
        candidate = build_candidate(provider, remote_model_id, observation, match)
        if candidate.blocked:
            return (
                TargetResult(
                    provider,
                    remote_model_id,
                    route,
                    TargetStatus.INCOMPLETE,
                    notes
                    + (
                        "модель присутствует, но endpoint metadata не разобраны — "
                        "found не заявляется",
                    ),
                    observation.parameters,
                    observation.route_endpoints,
                    observation.or_endpoints,
                    observation.pricing,
                    sources,
                    checked_at,
                ),
                candidate,
            )
        changed = match is not None and bool(candidate.fields)
        return (
            TargetResult(
                provider,
                remote_model_id,
                route,
                TargetStatus.CHANGED if changed else TargetStatus.FOUND,
                notes,
                observation.parameters,
                observation.route_endpoints,
                observation.or_endpoints,
                observation.pricing,
                sources,
                checked_at,
            ),
            candidate,
        )
    if absence_proven:
        return (
            TargetResult(
                provider,
                remote_model_id,
                route,
                TargetStatus.NOT_FOUND,
                notes
                + ("доказанное отсутствие: 404 exact lookup + полный скан каталога без записи",),
                None,
                None,
                (),
                None,
                sources,
                checked_at,
            ),
            None,
        )
    return (
        TargetResult(
            provider,
            remote_model_id,
            route,
            TargetStatus.INCOMPLETE,
            notes + ("вывод сделать нельзя: ответ неполон/ошибка — отсутствие не доказано",),
            None,
            None,
            (),
            None,
            sources,
            checked_at,
        ),
        None,
    )


# --- Run: сбор evidence и candidate diff (read-only относительно registry) ------


@dataclass
class RefreshReport:
    """Результат одного конечного запуска: пути файлов и сырые исходы GET."""

    evidence_path: Path
    candidate_path: Path
    targets: list[TargetResult] = field(default_factory=list)
    candidates: list[CandidateEntry] = field(default_factory=list)
    fetches: list[FetchOutcome] = field(default_factory=list)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _fetch_log_entry(outcome: FetchOutcome) -> dict[str, object]:
    """Компактная запись fetch-лога: без тел ответов и значений окружения."""
    return {
        "url": outcome.url,
        "method": "GET",
        "kind": outcome.kind.value,
        "status": outcome.status,
        "bytes": outcome.bytes_read,
        "requested_at": outcome.requested_at,
        "detail": outcome.detail,
    }


def run_refresh(
    *,
    transport: Transport,
    out_dir: Path,
    production: Sequence[ModelRecord] | None = None,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utc_now,
) -> RefreshReport:
    """Конечный bounded refresh: public GET по allowlist, evidence + candidate diff.

    Ни один путь не пишет в `src/aimedia/registry/`: production каталог
    только читается (`load_builtin_registry`) для сравнения, а все артефакты
    уходят в `out_dir`.
    """
    started = clock()
    budget = GetBudget()
    checked_at = now().isoformat()
    if production is None:
        production = load_builtin_registry()

    report = RefreshReport(
        evidence_path=out_dir / "evidence.json", candidate_path=out_dir / "candidate-diff.json"
    )

    def fetch(url: str) -> FetchOutcome:
        if clock() - started >= RUN_DEADLINE_S:
            outcome = FetchOutcome(
                url,
                now().isoformat(),
                FetchKind.SKIPPED,
                None,
                None,
                0,
                "превышен общий лимит времени запуска",
            )
        else:
            try:
                budget.take(url)
            except RefreshPolicyError as exc:
                outcome = FetchOutcome(
                    url, now().isoformat(), FetchKind.SKIPPED, None, None, 0, str(exc)
                )
            else:
                outcome = fetch_public_get(url, transport=transport, now=now)
        report.fetches.append(outcome)
        return outcome

    # --- Polza: каталог (≤5 страниц), два exact detail, OpenAPI (≤ 8 GET) -------
    catalog_items: dict[str, PolzaCatalogItem] = {}
    item_sources: dict[str, str] = {}
    total_pages_seen: int | None = None
    pages: list[PolzaCatalogPage | None] = []
    page = 1
    while True:
        page_url = polza_catalog_url(page)
        outcome = fetch(page_url)
        parsed = (
            parse_polza_catalog_page(_json_object(outcome.body))
            if outcome.kind is FetchKind.OK
            else None
        )
        pages.append(parsed)
        if parsed is None:
            break
        for item in parsed.items:
            catalog_items.setdefault(item.remote_model_id, item)
            item_sources.setdefault(item.remote_model_id, page_url)
        total_pages_seen = parsed.total_pages
        if page >= min(max(parsed.total_pages, 1), MAX_CATALOG_PAGES):
            break
        page += 1

    scan_complete = (
        total_pages_seen is not None
        and total_pages_seen <= MAX_CATALOG_PAGES
        and len(pages) == max(total_pages_seen, 1)
        and all(p is not None for p in pages)
    )

    openapi_outcome = fetch(polza_openapi_url())
    openapi_summary = (
        parse_openapi_summary(openapi_outcome.body)
        if openapi_outcome.kind is FetchKind.OK
        else None
    )

    for remote_model_id in TARGET_REMOTE_IDS:
        detail_url = polza_model_detail_url(remote_model_id)
        detail_outcome = fetch(detail_url)
        detail = (
            parse_polza_model_detail(_json_object(detail_outcome.body))
            if detail_outcome.kind is FetchKind.OK
            else None
        )
        notes: list[str] = []
        observation: ModelObservation | None = None
        detail_shape_unrecognized = False
        if detail is not None:
            observation = ModelObservation(
                detail.parameters, detail.endpoints, (), detail.pricing, detail_url
            )
        elif detail_outcome.kind is FetchKind.OK:
            detail_shape_unrecognized = True
            notes.append("detail: форма ответа не распознана — данные неполны")
        elif detail_outcome.status == 404:
            notes.append("detail: 404")
        else:
            notes.append(f"detail: {detail_outcome.kind.value} — не proof of absence")
        if openapi_summary is None:
            notes.append("OpenAPI не получен/не разобран: route evidence неполна")
        if observation is None and remote_model_id in catalog_items:
            if detail_shape_unrecognized:
                # Несовпадение формата detail ≠ found: присутствие в каталоге
                # фиксируется presence-only наблюдением, candidate блокируется.
                observation = ModelObservation(None, None, (), None, item_sources[remote_model_id])
                notes.append("модель присутствует в каталоге: endpoint metadata не разобраны")
            else:
                item = catalog_items[remote_model_id]
                observation = ModelObservation(
                    item.parameters, item.endpoints, (), None, item_sources[remote_model_id]
                )
                notes.append("модель найдена в каталоге: наблюдение по записи каталога")
        absence_proven = (
            detail_outcome.status == 404 and scan_complete and remote_model_id not in catalog_items
        )
        if observation is None and not scan_complete:
            notes.append("сканирование каталога неполное (страницы/meta) — отсутствие не доказано")
        result, candidate = evaluate_target(
            POLZA_PROVIDER,
            remote_model_id,
            "GET /api/v1/models/{id}",
            observation,
            absence_proven=absence_proven,
            notes=tuple(notes),
            sources=(detail_url, polza_catalog_url(1), polza_openapi_url()),
            production=production,
            checked_at=checked_at,
        )
        report.targets.append(result)
        if candidate is not None:
            report.candidates.append(candidate)

    # --- OpenRouter: image models catalog и два per-endpoint lookups (≤ 3 GET) --
    or_catalog_url = openrouter_images_catalog_url()
    or_catalog_outcome = fetch(or_catalog_url)
    or_ids = (
        parse_openrouter_images_catalog(_json_object(or_catalog_outcome.body))
        if or_catalog_outcome.kind is FetchKind.OK
        else None
    )
    or_catalog_complete = or_ids is not None

    for remote_model_id in TARGET_REMOTE_IDS:
        endpoints_url = openrouter_endpoints_url(remote_model_id)
        endpoints_outcome = fetch(endpoints_url)
        parsed = (
            parse_openrouter_endpoints(_json_object(endpoints_outcome.body))
            if endpoints_outcome.kind is FetchKind.OK
            else None
        )
        notes = []
        observation = None
        if parsed is not None and parsed.endpoints:
            observation = ModelObservation(None, None, parsed.endpoints, None, endpoints_url)
        elif endpoints_outcome.kind is FetchKind.OK:
            notes.append("endpoints: форма ответа не распознана — данные неполны")
        elif endpoints_outcome.status == 404:
            notes.append("endpoints: 404")
        else:
            notes.append(f"endpoints: {endpoints_outcome.kind.value} — не proof of absence")
        if observation is None and or_ids is not None and remote_model_id in or_ids:
            observation = ModelObservation(None, None, (), None, or_catalog_url)
            notes.append("модель есть в image models catalog: per-endpoint capabilities недоступны")
        absence_proven = (
            endpoints_outcome.status == 404
            and or_catalog_complete
            and remote_model_id not in (or_ids or ())
        )
        if observation is None and not or_catalog_complete:
            notes.append("image models catalog неполный — отсутствие не доказано")
        result, candidate = evaluate_target(
            OPENROUTER_PROVIDER,
            remote_model_id,
            "GET /api/v1/images/models/{author}/{slug}/endpoints",
            observation,
            absence_proven=absence_proven,
            notes=tuple(notes),
            sources=(endpoints_url, or_catalog_url),
            production=production,
            checked_at=checked_at,
        )
        report.targets.append(result)
        if candidate is not None:
            report.candidates.append(candidate)

    _write_outputs(report, checked_at, openapi_summary)
    return report


def _write_outputs(
    report: RefreshReport, checked_at: str, openapi_summary: dict[str, object] | None
) -> None:
    """Записать evidence и отдельный candidate diff; production registry не трогается."""
    report.evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence = {
        "generated_at": checked_at,
        "tool": "scripts/refresh_image_catalog.py",
        "policy": {
            "request_deadline_s": REQUEST_DEADLINE_S,
            "response_cap_bytes": RESPONSE_CAP_BYTES,
            "run_deadline_s": RUN_DEADLINE_S,
            "max_get": {POLZA_PROVIDER: MAX_POLZA_GET, OPENROUTER_PROVIDER: MAX_OPENROUTER_GET},
            "max_catalog_pages": MAX_CATALOG_PAGES,
            "retries": 0,
            "allowlist": sorted(planned_urls()),
        },
        "polza_openapi": openapi_summary,
        "targets": [t.to_json() for t in report.targets],
        "fetches": [_fetch_log_entry(outcome) for outcome in report.fetches],
    }
    report.evidence_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    candidate = {
        "generated_at": checked_at,
        "applied": False,
        "note": (
            "candidate diff НЕ применяется автоматически: production YAML не переписывается "
            "удалёнными данными, aliases не переименовываются, модели не включаются — "
            "решение по M4B за владельцем"
        ),
        "entries": [entry.to_json() for entry in report.candidates],
    }
    report.candidate_path.write_text(
        json.dumps(candidate, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI-обёртка: сохранить evidence/candidate diff в --out-dir (read-only)."""
    parser = argparse.ArgumentParser(
        description="Конечное освежение каталожных metadata (evidence + candidate diff)."
    )
    parser.add_argument(
        "--out-dir", type=Path, required=True, help="каталог для evidence/candidate diff"
    )
    args = parser.parse_args(argv)
    report = run_refresh(transport=urllib_transport, out_dir=args.out_dir)
    for target in report.targets:
        print(f"{target.provider} {target.remote_model_id}: {target.status.value}")
    print(f"evidence: {report.evidence_path}")
    print(f"candidate diff: {report.candidate_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
