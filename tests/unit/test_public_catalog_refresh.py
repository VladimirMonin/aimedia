"""Offline-тесты developer-скрипта освежения каталожных данных (M4A).

Сеть не используется: transport подменяется fixture-double, а сами fixtures
закрепляют наблюдённые формы ответов `artifacts/metadata/sunburst-flair-catalog-
20261004.json` (каталог Polza `{data, meta{total,totalPages}}`) и
`artifacts/quality/postrelease-v010-20261001/polza-models.json` (pricing-блок
`*_per_million`). Формат OpenRouter endpoints — гипотеза плана; скрипт обязан
отвечать на её несовпадение статусом `incomplete`, а не «модель отсутствует».

Закрепляемые случаи: различение found/not_found/incomplete/changed, обход
страниц в пределах пяти, отказ от произвольного URL (включая общую LLM model
list), отсутствие Authorization и чтения ключей, семантика 404 vs 401/5xx/network,
per-endpoint capabilities OpenRouter без union, запись evidence и candidate diff
без изменения production registry.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from aimedia.registry.builtin import builtin_registry_dir, load_builtin_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_refresh_module() -> object:
    spec = importlib.util.spec_from_file_location(
        "refresh_image_catalog", REPO_ROOT / "scripts" / "refresh_image_catalog.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["refresh_image_catalog"] = module
    spec.loader.exec_module(module)
    return module


refresh = _load_refresh_module()

SUNBURST = "openai/gpt-image-2.6-sunburst"
FLARE = "openai/gpt-image-2.6-flare"

# Enum aspect_ratio production-записи `gpt-image-2-6-sunburst` (15 значений).
ASPECT_RATIO_VALUES = [
    "1:1",
    "3:2",
    "2:3",
    "4:3",
    "3:4",
    "16:9",
    "9:16",
    "21:9",
    "auto",
    "4:5",
    "5:4",
    "2:1",
    "1:2",
    "3:1",
    "1:3",
]


def production_equal_parameters() -> dict[str, object]:
    """Fixture-объявление параметров, равное production binding Polza Sunburst 2.6."""
    return {
        "aspect_ratio": {"values": list(ASPECT_RATIO_VALUES)},
        "quality": {"values": ["auto", "low", "medium", "high", "xhigh", "max"]},
        "background": {"values": ["auto", "transparent", "opaque"]},
        "max_images": {"min": 1, "max": 1, "default": 1},
    }


def polza_catalog_payload(
    entries: list[tuple[str, dict[str, object] | None]],
    *,
    total: int | None = None,
    total_pages: int = 1,
    page: int = 1,
    with_meta: bool = True,
) -> dict[str, object]:
    """Страница image catalog Polza в наблюдённой форме `{data, meta}`."""
    data: list[dict[str, object]] = [
        {"id": rid, "type": "image", "endpoints": ["/api/v1/media"], "parameters": params}
        for rid, params in entries
    ]
    payload: dict[str, object] = {"data": data}
    if with_meta:
        payload["meta"] = {
            "page": page,
            "limit": 100,
            "total": len(data) if total is None else total,
            "totalPages": total_pages,
        }
    return payload


def polza_detail_payload(
    rid: str,
    *,
    parameters: dict[str, object] | None = None,
    endpoints: tuple[str, ...] = ("/api/v1/media",),
    pricing: dict[str, object] | None = None,
) -> dict[str, object]:
    """Exact model detail Polza в наблюдённой форме (pricing-блок `*_per_million`)."""
    return {
        "id": rid,
        "type": "image",
        "endpoints": list(endpoints),
        "parameters": parameters,
        "top_provider": {
            "name": "openai",
            "pricing": pricing
            or {
                "prompt_per_million": "587.808",
                "completion_per_million": "3526.848",
                "currency": "RUB",
            },
        },
    }


def openrouter_catalog_payload(ids: list[str]) -> dict[str, object]:
    """Image models catalog OpenRouter (не общая LLM model list)."""
    return {"data": [{"id": rid} for rid in ids]}


def openrouter_endpoints_payload(rid: str, endpoints: list[dict[str, object]]) -> dict[str, object]:
    """Per-endpoint metadata OpenRouter: capabilities каждого endpoint отдельно."""
    return {"data": {"id": rid, "endpoints": endpoints}}


def _body(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class FakeTransport:
    """Offline transport-double: записывает запросы, отвечает fixture-ответами."""

    def __init__(
        self,
        responses: dict[str, tuple[int, bytes] | Exception],
        default: tuple[int, bytes] = (404, b"{}"),
    ) -> None:
        self.responses = dict(responses)
        self.default = default
        self.calls: list[dict[str, object]] = []

    def __call__(self, request: object, timeout_s: float, max_bytes: int) -> tuple[int, bytes]:
        headers = {
            key.lower(): value
            for key, value in request.header_items()  # type: ignore[attr-defined]
        }
        self.calls.append(
            {
                "method": request.get_method(),  # type: ignore[attr-defined]
                "url": request.full_url,  # type: ignore[attr-defined]
                "headers": headers,
                "timeout": timeout_s,
                "max_bytes": max_bytes,
            }
        )
        spec = self.responses.get(request.full_url, self.default)  # type: ignore[attr-defined]
        if isinstance(spec, Exception):
            raise spec
        return spec


def _run(
    tmp_path: Path,
    responses: dict[str, tuple[int, bytes] | Exception],
    *,
    default: tuple[int, bytes] = (404, b"{}"),
    clock: object | None = None,
) -> tuple[object, FakeTransport]:
    transport = FakeTransport(responses, default=default)
    kwargs: dict[str, object] = {"transport": transport, "out_dir": tmp_path}
    if clock is not None:
        kwargs["clock"] = clock
    report = refresh.run_refresh(**kwargs)  # type: ignore[attr-defined]
    return report, transport


def _target(report: object, provider: str, remote_model_id: str) -> object:
    for target in report.targets:  # type: ignore[attr-defined]
        if target.provider == provider and target.remote_model_id == remote_model_id:
            return target
    raise AssertionError(f"target не найден: {provider} {remote_model_id}")


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_polza_detail_matching_production_is_found(tmp_path: Path) -> None:
    """Fixture-параметры, равные production binding Sunburst 2.6 → status found."""
    report, _ = _run(
        tmp_path,
        {
            refresh.polza_model_detail_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(polza_detail_payload(SUNBURST, parameters=production_equal_parameters())),
            )
        },
    )
    target = _target(report, "polza", SUNBURST)
    assert target.status == refresh.TargetStatus.FOUND  # type: ignore[attr-defined]
    assert target.parameters is not None
    assert set(target.parameters) == {"aspect_ratio", "quality", "background", "max_images"}
    assert target.route == "GET /api/v1/models/{id}"
    assert refresh.polza_model_detail_url(SUNBURST) in target.sources  # type: ignore[attr-defined]
    drift = [c for c in report.candidates if c.change == "parameter-drift"]
    assert [c.canonical_id for c in drift] == ["gpt-image-2-6-sunburst"]
    assert all(not entry.fields for entry in drift)
    assert all(not entry.blocked for entry in drift)


def test_polza_enum_drift_marks_changed_with_field_diff(tmp_path: Path) -> None:
    """Enum каталога без `max` → status changed и явный field diff по values."""
    drifted = production_equal_parameters()
    drifted["quality"] = {"values": ["auto", "low", "medium", "high", "xhigh"]}
    report, _ = _run(
        tmp_path,
        {
            refresh.polza_model_detail_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(polza_detail_payload(SUNBURST, parameters=drifted)),
            )
        },
    )
    target = _target(report, "polza", SUNBURST)
    assert target.status == refresh.TargetStatus.CHANGED  # type: ignore[attr-defined]
    entry = next(c for c in report.candidates if c.remote_model_id == SUNBURST)
    assert entry.change == "parameter-drift"
    assert [f.field for f in entry.fields] == ["parameters.quality.values"]
    diff = entry.fields[0]
    assert diff.production == ["auto", "high", "low", "max", "medium", "xhigh"]
    assert diff.observed == ["auto", "high", "low", "medium", "xhigh"]


@pytest.mark.parametrize(
    ("detail_status", "expected"),
    [
        (404, "not_found"),
        (401, "incomplete"),
        (500, "incomplete"),
        (502, "incomplete"),
    ],
)
def test_absence_only_404_with_complete_scan_proves_absence(
    tmp_path: Path, detail_status: int, expected: str
) -> None:
    """404 + полный скан каталога без записи → not_found; 401/5xx → incomplete."""
    report, transport = _run(
        tmp_path,
        {
            refresh.polza_catalog_url(1): (  # type: ignore[attr-defined]
                200,
                _body(polza_catalog_payload([("qwen/image-2.1", None)], total=1)),
            ),
            refresh.polza_model_detail_url(SUNBURST): (detail_status, b"{}"),  # type: ignore[attr-defined]
            refresh.polza_model_detail_url(FLARE): (detail_status, b"{}"),  # type: ignore[attr-defined]
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([])),
            ),
        },
    )
    calls = [str(call["url"]) for call in transport.calls]
    assert calls.count(refresh.polza_model_detail_url(SUNBURST)) == 1  # type: ignore[attr-defined]
    assert calls.count(refresh.polza_model_detail_url(FLARE)) == 1  # type: ignore[attr-defined]
    target = _target(report, "polza", SUNBURST)
    assert target.status.value == expected
    if expected == "not_found":
        assert any("доказанное отсутствие" in reason for reason in target.reasons)
    else:
        assert any("не proof of absence" in reason for reason in target.reasons)


def test_404_with_total_pages_above_limit_is_incomplete(tmp_path: Path) -> None:
    """totalPages выше предела пяти → incomplete, а не «модель отсутствует»."""
    pages = {
        refresh.polza_catalog_url(page): (  # type: ignore[attr-defined]
            200,
            _body(
                polza_catalog_payload(
                    [(f"other/model-{page}", None)], total=700, total_pages=7, page=page
                )
            ),
        )
        for page in range(1, 6)
    }
    report, transport = _run(
        tmp_path,
        {
            **pages,
            refresh.polza_model_detail_url(SUNBURST): (404, b"{}"),  # type: ignore[attr-defined]
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([])),
            ),
        },
    )
    target = _target(report, "polza", SUNBURST)
    assert target.status == refresh.TargetStatus.INCOMPLETE  # type: ignore[attr-defined]
    assert any("сканирование каталога неполное" in reason for reason in target.reasons)
    catalog_urls = {
        call["url"] for call in transport.calls if "/models/catalog" in str(call["url"])
    }
    assert catalog_urls == {refresh.polza_catalog_url(page) for page in range(1, 6)}  # type: ignore[attr-defined]


def test_404_with_unparsable_catalog_meta_is_incomplete(tmp_path: Path) -> None:
    """Каталог без `meta.total/totalPages` → ответ неполон, отсутствие не доказано."""
    report, _ = _run(
        tmp_path,
        {
            refresh.polza_catalog_url(1): (  # type: ignore[attr-defined]
                200,
                _body(polza_catalog_payload([], with_meta=False)),
            ),
            refresh.polza_model_detail_url(SUNBURST): (404, b"{}"),  # type: ignore[attr-defined]
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([])),
            ),
        },
    )
    target = _target(report, "polza", SUNBURST)
    assert target.status == refresh.TargetStatus.INCOMPLETE  # type: ignore[attr-defined]


def test_network_error_is_incomplete_without_retry(tmp_path: Path) -> None:
    """Ошибка сети на detail → incomplete; URL запрошен ровно один раз, retries нет."""
    detail_url = refresh.polza_model_detail_url(SUNBURST)  # type: ignore[attr-defined]
    report, transport = _run(
        tmp_path,
        {
            refresh.polza_catalog_url(1): (  # type: ignore[attr-defined]
                200,
                _body(polza_catalog_payload([("qwen/image-2.1", None)], total=1)),
            ),
            detail_url: OSError("network down"),
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([])),
            ),
        },
    )
    target = _target(report, "polza", SUNBURST)
    assert target.status == refresh.TargetStatus.INCOMPLETE  # type: ignore[attr-defined]
    assert any(
        "network_error" in reason and "не proof of absence" in reason for reason in target.reasons
    )
    assert [call["url"] for call in transport.calls].count(detail_url) == 1


def test_catalog_pagination_walks_requested_pages(tmp_path: Path) -> None:
    """totalPages=3 → ровно три GET каталога; запись со страницы 2 даёт found."""
    entries = [("other/model-a", None)]
    pages = {
        refresh.polza_catalog_url(page): (  # type: ignore[attr-defined]
            200,
            _body(
                polza_catalog_payload(
                    entries if page == 2 else [(f"other/page-{page}", None)],
                    total=3,
                    total_pages=3,
                    page=page,
                )
            ),
        )
        for page in range(1, 4)
    }
    pages[refresh.polza_catalog_url(2)] = (  # type: ignore[attr-defined]
        200,
        _body(
            polza_catalog_payload(
                [(SUNBURST, production_equal_parameters())], total=3, total_pages=3, page=2
            )
        ),
    )
    report, transport = _run(tmp_path, pages)
    catalog_calls = [
        call["url"] for call in transport.calls if "/models/catalog" in str(call["url"])
    ]
    assert catalog_calls == [refresh.polza_catalog_url(page) for page in range(1, 4)]  # type: ignore[attr-defined]
    target = _target(report, "polza", SUNBURST)
    assert target.status == refresh.TargetStatus.FOUND  # type: ignore[attr-defined]
    assert refresh.polza_catalog_url(2) in target.sources  # type: ignore[attr-defined]


def test_arbitrary_urls_are_rejected_before_fetch(tmp_path: Path) -> None:
    """Произвольный URL, http-схема и общая LLM model list отклоняются до запроса."""
    policy_error = refresh.RefreshPolicyError  # type: ignore[attr-defined]
    for url in (
        "https://evil.example/models",
        "http://polza.ai/api/openapi.json",
        "https://openrouter.ai/api/v1/models",
        "https://polza.ai/api/v1/models/catalog?type=image&limit=100&page=6",
        "https://polza.ai/api/v1/media",
    ):
        with pytest.raises(policy_error):
            refresh.ensure_allowed_url(url)  # type: ignore[attr-defined]
    with pytest.raises(policy_error):
        refresh.polza_model_detail_url("openai/gpt-9000")  # type: ignore[attr-defined]
    with pytest.raises(policy_error):
        refresh.openrouter_endpoints_url("some/provider/model")  # type: ignore[attr-defined]
    transport = FakeTransport({})
    with pytest.raises(policy_error):
        refresh.fetch_public_get(  # type: ignore[attr-defined]
            "https://evil.example/models",
            transport=transport,
            now=refresh._utc_now,  # type: ignore[attr-defined]
        )
    assert transport.calls == []


def test_requests_are_public_get_without_authorization_or_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Транспорт-контракт: GET без заголовков авторизации, env не читается.

    Проверка поведенческая, а не grep по исходнику: на время вызова `run_refresh`
    `os.environ` подменяется ловушкой (любое чтение — AssertionError), а
    синтетические canary-ключи не должны появиться ни в запросах, ни в
    evidence/candidate diff. Ловушка живёт только внутри вызова
    (`monkeypatch.context`): окружение pytest и харнесса она не трогает.
    """

    class _NoReadEnviron:
        def __getitem__(self, key: str) -> object:
            raise AssertionError(f"скрипт прочитал env: {key}")

        def get(self, key: str, default: object = None) -> object:
            raise AssertionError(f"скрипт прочитал env: {key}")

    production = load_builtin_registry()
    transport = FakeTransport(
        {
            refresh.polza_model_detail_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(polza_detail_payload(SUNBURST, parameters=production_equal_parameters())),
            )
        }
    )
    with monkeypatch.context() as patcher:
        patcher.setenv("POLZA_API_KEY", "CANARY-POLZA-KEY")
        patcher.setenv("OPENROUTER_API_KEY", "CANARY-OPENROUTER-KEY")
        patcher.setattr(os, "environ", _NoReadEnviron())
        report = refresh.run_refresh(  # type: ignore[attr-defined]
            transport=transport, out_dir=tmp_path, production=production
        )
    assert transport.calls, "ожидался минимум один запрос"
    for call in transport.calls:
        assert call["method"] == "GET"
        assert call["headers"] == {}
        assert "authorization" not in {key.lower() for key in call["headers"]}
        assert call["timeout"] == 15.0
        assert call["max_bytes"] == 8 * 1024 * 1024
        assert call["url"] in refresh.planned_urls()  # type: ignore[attr-defined]
        assert "CANARY-" not in str(call)
    assert all(
        entry["method"] == "GET" and entry["url"] in refresh.planned_urls()  # type: ignore[attr-defined]
        for entry in json.loads(report.evidence_path.read_text(encoding="utf-8"))["fetches"]
    )
    saved = report.evidence_path.read_text(encoding="utf-8") + report.candidate_path.read_text(
        encoding="utf-8"
    )
    assert "CANARY-POLZA-KEY" not in saved and "CANARY-OPENROUTER-KEY" not in saved


def test_response_cap_marks_oversize(tmp_path: Path) -> None:
    """Ответ больше response cap → OVERSIZE без тела; тело не сохраняется."""
    transport = FakeTransport({refresh.polza_openapi_url(): (200, b"x" * 32)})  # type: ignore[attr-defined]
    outcome = refresh.fetch_public_get(  # type: ignore[attr-defined]
        refresh.polza_openapi_url(),  # type: ignore[attr-defined]
        transport=transport,
        now=refresh._utc_now,  # type: ignore[attr-defined]
        max_bytes=16,
    )
    assert outcome.kind == refresh.FetchKind.OVERSIZE  # type: ignore[attr-defined]
    assert outcome.body is None
    assert outcome.bytes_read == 32


def test_run_deadline_skips_remaining_fetches(tmp_path: Path) -> None:
    """Общий run deadline 180 с: оставшиеся GET пропускаются, статусы incomplete."""
    ticks = [0.0, 0.0, 999.0, 999.0, 999.0, 999.0, 999.0, 999.0, 999.0, 999.0, 999.0]
    clock = iter(ticks).__next__
    report, transport = _run(
        tmp_path,
        {
            refresh.polza_catalog_url(1): (  # type: ignore[attr-defined]
                200,
                _body(polza_catalog_payload([], total=0, total_pages=1)),
            )
        },
        clock=clock,
    )
    assert len(transport.calls) == 1
    assert all(target.status == refresh.TargetStatus.INCOMPLETE for target in report.targets)  # type: ignore[attr-defined]
    skipped = [
        e
        for e in json.loads(report.evidence_path.read_text(encoding="utf-8"))["fetches"]
        if e["kind"] == "skipped"
    ]
    assert skipped and all("общий лимит времени" in str(e["detail"]) for e in skipped)


def test_openrouter_capabilities_are_per_endpoint_not_union(tmp_path: Path) -> None:
    """Capabilities каждого endpoint сохраняются отдельно, union между providers нет."""
    endpoints_payload = openrouter_endpoints_payload(
        SUNBURST,
        [
            {"provider_name": "openai", "supported_parameters": ["quality"]},
            {"provider_name": "azure", "supported_parameters": ["complexity", "background"]},
        ],
    )
    report, _ = _run(
        tmp_path,
        {
            refresh.openrouter_endpoints_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(endpoints_payload),
            )
        },
    )
    target = _target(report, "openrouter", SUNBURST)
    assert target.status == refresh.TargetStatus.FOUND  # type: ignore[attr-defined]
    caps = [tuple(v.supported_parameters) for v in target.or_endpoints]
    assert caps == [("quality",), ("complexity", "background")]
    assert ("quality", "complexity", "background") not in caps
    entry = next(
        c for c in report.candidates if c.remote_model_id == SUNBURST and c.provider == "openrouter"
    )
    assert entry.change == "new-binding"
    assert [f.field for f in entry.fields] == [
        "endpoints[0].supported_parameters",
        "endpoints[1].supported_parameters",
    ]
    assert not entry.blocked


def test_openrouter_presence_without_capabilities_blocks_candidate(tmp_path: Path) -> None:
    """Модель в каталоге без per-endpoint capabilities → `incomplete` и блок кандидата.

    Присутствие в каталоге ≠ разобранные endpoint metadata (M4A): по одному
    факту присутствия `found` не заявляется, candidate явно блокируется.
    """
    report, _ = _run(
        tmp_path,
        {
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([SUNBURST])),
            )
        },
    )
    target = _target(report, "openrouter", SUNBURST)
    assert target.status == refresh.TargetStatus.INCOMPLETE  # type: ignore[attr-defined]
    assert target.status is not refresh.TargetStatus.NOT_FOUND  # type: ignore[attr-defined]
    assert any("endpoint metadata не разобраны" in reason for reason in target.reasons)
    entry = next(
        c for c in report.candidates if c.provider == "openrouter" and c.remote_model_id == SUNBURST
    )
    assert entry.blocked
    assert any("per-endpoint capabilities" in reason for reason in entry.blocked_reasons)


def test_shape_mismatch_is_incomplete_with_blocked_candidate(tmp_path: Path) -> None:
    """HTTP 200 с изменённой формой ответа → `incomplete` (candidate blocked), не found/not_found.

    Несовпадение формата ≠ found даже при присутствии модели и разобранных
    данных каталога. `not_found` остаётся только за подтверждённым 404 + полным
    сканом: FLARE (404 + полный скан) — not_found, mismatch-таргеты — incomplete.
    """
    changed_detail = {"result": {"model": SUNBURST, "controls": production_equal_parameters()}}
    changed_endpoints = {"data": {"id": SUNBURST, "caps": [{"provider_name": "openai"}]}}
    report, _ = _run(
        tmp_path,
        {
            refresh.polza_model_detail_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(changed_detail),
            ),
            refresh.polza_catalog_url(1): (  # type: ignore[attr-defined]
                200,
                _body(polza_catalog_payload([(SUNBURST, production_equal_parameters())], total=1)),
            ),
            refresh.openrouter_endpoints_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(changed_endpoints),
            ),
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([SUNBURST])),
            ),
        },
    )
    for provider in ("polza", "openrouter"):
        target = _target(report, provider, SUNBURST)
        assert target.status == refresh.TargetStatus.INCOMPLETE  # type: ignore[attr-defined]
        assert any("форма ответа не распознана" in reason for reason in target.reasons)
        assert any("endpoint metadata не разобраны" in reason for reason in target.reasons)
        entry = next(
            c for c in report.candidates if c.provider == provider and c.remote_model_id == SUNBURST
        )
        assert entry.blocked
    assert _target(report, "polza", FLARE).status == refresh.TargetStatus.NOT_FOUND  # type: ignore[attr-defined]


def test_openrouter_absence_is_not_found_with_complete_catalog(tmp_path: Path) -> None:
    """404 endpoints + полный image models catalog без записи → not_found."""
    report, _ = _run(
        tmp_path,
        {
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([])),
            )
        },
    )
    target = _target(report, "openrouter", SUNBURST)
    assert target.status == refresh.TargetStatus.NOT_FOUND  # type: ignore[attr-defined]


def test_build_candidate_blocks_new_binding_when_mapping_data_missing() -> None:
    """Нет параметров/routes (Polza) или capabilities (OpenRouter) → явный блок."""
    polza_thin = refresh.ModelObservation(None, None, (), None, "src")  # type: ignore[attr-defined]
    polza_entry = refresh.build_candidate(  # type: ignore[attr-defined]
        "polza", SUNBURST, polza_thin, None
    )
    assert polza_entry.blocked
    assert "нет разобранных параметров модели для mapping" in polza_entry.blocked_reasons
    assert (
        "нет подтверждённого route/endpoints для mapping api_family" in polza_entry.blocked_reasons
    )

    polza_rich = refresh.ModelObservation(  # type: ignore[attr-defined]
        production_equal_parameters_view(), ("/api/v1/media",), (), None, "src"
    )
    assert not refresh.build_candidate("polza", SUNBURST, polza_rich, None).blocked  # type: ignore[attr-defined]

    or_thin = refresh.ModelObservation(  # type: ignore[attr-defined]
        None,
        None,
        (refresh.OpenRouterEndpointView(None, None),),  # type: ignore[attr-defined]
        None,
        "src",
    )
    or_entry = refresh.build_candidate("openrouter", SUNBURST, or_thin, None)  # type: ignore[attr-defined]
    assert or_entry.blocked
    assert "нет per-endpoint capabilities для mapping upstream" in or_entry.blocked_reasons
    assert "нет имени upstream провайдера endpoint" in or_entry.blocked_reasons


def production_equal_parameters_view() -> dict[str, object]:
    """Разобранные declarations fixture `production_equal_parameters` (как в evidence)."""
    parsed = refresh.parse_parameter_declarations(production_equal_parameters())  # type: ignore[attr-defined]
    assert parsed is not None
    return parsed  # type: ignore[return-value]


def test_evidence_and_candidate_written_without_registry_changes(tmp_path: Path) -> None:
    """Evidence и candidate diff пишутся в out_dir; production registry не изменяется."""
    registry_dir = builtin_registry_dir()
    before = _tree_digest(registry_dir)
    report, _ = _run(
        tmp_path,
        {
            refresh.polza_model_detail_url(SUNBURST): (  # type: ignore[attr-defined]
                200,
                _body(polza_detail_payload(SUNBURST, parameters=production_equal_parameters())),
            )
        },
    )
    assert _tree_digest(registry_dir) == before
    assert report.evidence_path.is_file()
    assert report.candidate_path.is_file()
    candidate = json.loads(report.candidate_path.read_text(encoding="utf-8"))
    assert candidate["applied"] is False
    assert "не применяется автоматически" in candidate["note"].lower()
    assert candidate["entries"], "ожидался минимум один candidate entry"
    evidence = json.loads(report.evidence_path.read_text(encoding="utf-8"))
    assert evidence["policy"]["retries"] == 0
    assert evidence["policy"]["max_get"] == {"polza": 8, "openrouter": 3}
    assert evidence["policy"]["request_deadline_s"] == 15.0
    assert evidence["policy"]["response_cap_bytes"] == 8 * 1024 * 1024
    assert evidence["policy"]["run_deadline_s"] == 180.0
    assert len(evidence["targets"]) == 4
    for entry in evidence["fetches"]:
        assert set(entry) == {"url", "method", "kind", "status", "bytes", "requested_at", "detail"}
    for target in evidence["targets"]:
        assert target["checked_at"]
        assert target["sources"]


def test_not_found_evidence_stays_compact(tmp_path: Path) -> None:
    """Для доказанного 404 — компактное evidence без параметров и тел ответов."""
    report, _ = _run(
        tmp_path,
        {
            refresh.polza_catalog_url(1): (  # type: ignore[attr-defined]
                200,
                _body(polza_catalog_payload([("qwen/image-2.1", None)], total=1)),
            ),
            refresh.openrouter_images_catalog_url(): (  # type: ignore[attr-defined]
                200,
                _body(openrouter_catalog_payload([])),
            ),
        },
    )
    target = _target(report, "polza", FLARE)
    assert target.status == refresh.TargetStatus.NOT_FOUND  # type: ignore[attr-defined]
    target_json = target.to_json()
    assert target_json["parameters"] is None
    assert target_json["pricing"] is None
    evidence_text = report.evidence_path.read_text(encoding="utf-8")
    assert '"status": 404' in evidence_text
    assert "base64" not in evidence_text


def test_builtin_records_are_loaded_read_only() -> None:
    """Production-каталог читается существующим loader: два 2.6 target есть в записи."""
    production = load_builtin_registry()
    matched = [
        record.model_id
        for record in production
        for binding in record.providers.values()
        if binding.remote_model_id in (SUNBURST, FLARE)
    ]
    assert set(matched) == {"gpt-image-2-6-sunburst", "gpt-image-2-6-flare"}


class _LocalHttpProbe(BaseHTTPRequestHandler):
    """Локальный HTTP-эмулятор реального transport: 404 и 302 → /target, счётчик hits.

    Только loopback (offline-guard разрешает), ни один запрос не уходит наружу.
    """

    hits: dict[str, int] = {}

    def do_GET(self) -> None:
        cls = type(self)
        cls.hits[self.path] = cls.hits.get(self.path, 0) + 1
        if self.path == "/missing":
            self.send_response(404)
            body = b"{}"
        elif self.path == "/start":
            self.send_response(302)
            self.send_header("Location", "/target")
            body = b""
        elif self.path == "/target":
            self.send_response(200)
            body = b"REDIRECT-BODY"
        else:
            self.send_response(200)
            body = b"{}"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: object) -> None:
        pass


@pytest.fixture
def local_http_probe() -> Iterator[str]:
    """Поднять loopback-сервер и вернуть его base URL; всегда останавливать."""
    _LocalHttpProbe.hits = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LocalHttpProbe)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_urllib_transport_real_http_404_returns_status_tuple(local_http_probe: str) -> None:
    """MUST-FIX 1: реальный HTTPError 404 возвращается как (status, body).

    `urlopen`/opener БРОСАЕТ `urllib.error.HTTPError` на 4xx/5xx: без ветки
    перехвата живой 404 классифицировался бы как NETWORK_ERROR и всегда давал
    бы `incomplete`. Контракт `tuple[int, bytes]` закреплён на реальном
    transport (локальный HTTP-сервер), не только на FakeTransport.
    """
    request = urllib.request.Request(local_http_probe + "/missing", method="GET")
    status, body = refresh.urllib_transport(request, 5.0, 1024)  # type: ignore[attr-defined]
    assert status == 404
    assert isinstance(body, bytes)


def test_urllib_transport_does_not_follow_redirects(local_http_probe: str) -> None:
    """MUST-FIX 2: 30x не следует — цель-редирект не запрашивается, 3xx — (status, body)."""
    request = urllib.request.Request(local_http_probe + "/start", method="GET")
    status, body = refresh.urllib_transport(request, 5.0, 1024)  # type: ignore[attr-defined]
    assert status == 302
    assert body != b"REDIRECT-BODY"
    assert _LocalHttpProbe.hits.get("/target") is None
