"""GPT Image 2.6 Sunburst/Flare: Media v1 openai-pinned bindings; offline, no live calls.

Наблюдённый контракт — живая R0-проба 29.11.2026 (`aimedia-api-spike-r0`,
независимый ревью PASS). Здесь только offline-проверки: exact request payload,
upstream pin `openai` (не MIE), pre-HTTP отказы, aliases, согласованность
views/YAML, usage round-trip через историю и узкое L1-исключение редакции для
числовых счётчиков. Пять прежних MIE-маршрутов не меняются — их регрессия
остаётся в `test_polza_priced_routing.py`/`test_polza_gpt25.py`/`test_polza_mie_count.py`.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from aimedia.application.single_image import _with_result
from aimedia.cli.runtime import redact
from aimedia.domain import (
    CompiledPrompt,
    ImageGenerationRequest,
    InputKind,
    InputRef,
    Job,
    JobStatus,
    ModelRef,
    ProviderRef,
    RemoteJobRef,
    RemoteOperation,
    Usage,
)
from aimedia.domain.errors import (
    DomainError,
    InvalidParameterValueError,
    UnsupportedCapabilityError,
    UnsupportedParameterError,
)
from aimedia.logging import REDACTED
from aimedia.providers.polza.gateway import POLZA_API_BASE_URL, PolzaProviderGateway
from aimedia.providers.polza.media import (
    build_media_request,
    decode_media_json,
    normalize_media_result,
    serialize_media_request,
)
from aimedia.registry import (
    ModelResolver,
    build_model_list,
    build_model_view,
    render_model_help,
    validate_model_request,
)
from aimedia.registry.builtin import load_builtin_registry
from aimedia.registry.views import ProvenanceStatus
from aimedia.storage import PeeweeJobRepository, open_database

MODELS = [
    ("gpt-image-2-6-sunburst", "openai/gpt-image-2.6-sunburst", "sunburst-2-6"),
    ("gpt-image-2-6-flare", "openai/gpt-image-2.6-flare", "flare-2-6"),
]
# Живая R0-проба (case-P01/P02): t2i quality=low, usage и cost_rub точно из ответа.
LIVE_USAGE = {
    "output_units": 1,
    "input_tokens": 25,
    "output_tokens": 664,
    "total_tokens": 689,
    "cost_rub": "2.35652227",
    "cost": "2.35652227",
}
SYNTHETIC_CREDENTIAL = "sk-gpt26-binding-canary-not-a-real-key"
REMOTE_ID = "gen_2238241717429604353"

# Волна Ц: published-ставки 2.6 после дрейфа каталога +0.69% (2026-11-29).
# Verbatim-фикстура капчура wave В (artifacts/metadata/refresh-20261129/evidence.json;
# каталог `artifacts/` вне Git — точные строки закреплены здесь дословно).
PRICING_26_REFRESH_20261129 = {
    "prompt_per_million": "591.84000000",
    "completion_per_million": "3551.04000000",
    "image_input_per_million": "946.94400000",
    "image_output_per_million": "3551.04000000",
}
# Прежние значения (действовали на транзакции 18–29.11: jobs 193/194, G2/G3).
PRICING_26_BEFORE_DRIFT = {
    "prompt_per_million": "587.808",
    "completion_per_million": "3526.848",
    "image_input_per_million": "940.4928",
    "image_output_per_million": "3526.848",
}


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_26_pricing_matches_refresh_20261129_verbatim_and_drifted(
    model: str, remote: str, alias: str
) -> None:
    """Волна Ц: новые ставки дословно против капчура; anti-flake новое != старое.

    Фикстура не тривиальна: каждая ставка отличается от прежней (дрейф +0.69%);
    прежние значения остаются в verification.source как история транзакций
    18–29.11 (jobs 193/194, G2/G3) — история не затирается.
    """
    effective = resolver().resolve(alias, "polza")
    pricing = effective.pricing
    assert pricing is not None and pricing.per_million is not None
    assert {key: str(value) for key, value in pricing.per_million.items()} == (
        PRICING_26_REFRESH_20261129
    )
    for key, old in PRICING_26_BEFORE_DRIFT.items():
        assert PRICING_26_REFRESH_20261129[key] != old
        assert Decimal(PRICING_26_REFRESH_20261129[key]) != Decimal(old)
    source = effective.verification.source if effective.verification else ""
    assert (
        "обновлено по публичному каталогу 2026-11-29 "
        "(capture artifacts/metadata/refresh-20261129/)" in source
    )
    assert (
        "предыдущие значения 587.808/3526.848/940.4928 действовали на транзакции "
        "18–29.11 (jobs 193/194, G2/G3)" in source
    )


def resolver() -> ModelResolver:
    return ModelResolver(load_builtin_registry())


def request(model: str, **options: object) -> ImageGenerationRequest:
    return ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id=model),
        prompt=CompiledPrompt(text="synthetic robot", source_count=1),
        **options,
    )


def payload(model: str, **options: object) -> dict[str, object]:
    effective = resolver().resolve(model, "polza")
    validated = validate_model_request(effective, request(model, **options))
    return build_media_request(validated, [], max_body_bytes=65536)


def submit(model: str, calls: list[httpx.Request], **options: object) -> object:
    """Один gateway submit через MockTransport; ошибки provider возвращаются, не бросаются."""

    async def run() -> object:
        def respond(sent: httpx.Request) -> httpx.Response:
            calls.append(sent)
            return httpx.Response(
                200,
                json={"id": "synthetic-gpt26", "object": "media.generation", "status": "pending"},
            )

        effective = resolver().resolve(model, "polza")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = PolzaProviderGateway(
                client=client,
                api_key=SYNTHETIC_CREDENTIAL,
                effective=effective,
                max_body_bytes=65536,
                max_response_bytes=4096,
            )
            try:
                return await gateway.submit(request(model, **options))
            except DomainError as exc:
                return exc

    return asyncio.run(run())


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_exact_openai_route_payload_single_post_and_bytes(model: str, remote: str, alias: str):
    """Маршрут R0-пробы: pin openai, без fallbacks, async; один POST каноническими байтами."""
    expected = {
        "model": remote,
        "input": {"prompt": "synthetic robot", "max_images": 1},
        "provider": {"only": ["openai"], "allow_fallbacks": False},
        "async": True,
    }
    built = payload(alias)
    assert built == expected
    assert list(built) == ["model", "input", "provider", "async"]
    calls: list[httpx.Request] = []
    submit(alias, calls)
    assert len(calls) == 1
    sent = calls[0]
    assert sent.method == "POST" and str(sent.url) == f"{POLZA_API_BASE_URL}/media"
    assert sent.content == serialize_media_request(expected)
    assert json.loads(sent.content)["provider"] == {"only": ["openai"], "allow_fallbacks": False}


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_explicit_controls_map_to_input_fields(model: str, remote: str, alias: str):
    """Явный выбор quality/background/aspect_ratio уходит в input; None поля не пишет.

    `2:1` входит в 15 значений каталога 2.6 и отсутствует в archived-снапшоте
    ImageInputDto — допустимый набор берётся из ParameterSpec модели.
    """
    built = payload(
        alias, quality="low", background="transparent", aspect_ratio="2:1", max_images=1
    )
    assert built["input"] == {
        "prompt": "synthetic robot",
        "aspect_ratio": "2:1",
        "quality": "low",
        "background": "transparent",
        "max_images": 1,
    }
    calls: list[httpx.Request] = []
    submit(alias, calls, quality="low", background="transparent", aspect_ratio="2:1")
    assert len(calls) == 1
    assert json.loads(calls[0].content)["input"]["quality"] == "low"


@pytest.mark.parametrize("quality", ["auto", "low", "medium", "high", "xhigh", "max"])
@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_catalog_quality_values_pass_model_enum(model: str, remote: str, alias: str, quality: str):
    """Допустимый набор quality — enum ParameterSpec модели, не глобальный enum схемы."""
    assert payload(alias, quality=quality)["input"]["quality"] == quality


@pytest.mark.parametrize("background", ["auto", "transparent", "opaque"])
@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_catalog_background_values_pass_model_enum(
    model: str, remote: str, alias: str, background: str
):
    assert payload(alias, background=background)["input"]["background"] == background


@pytest.mark.parametrize("model,remote,alias", MODELS)
@pytest.mark.parametrize("options", [{"quality": "ultra"}, {"background": "blurry"}])
def test_unsupported_quality_background_refuse_before_http(
    model: str, remote: str, alias: str, options: dict[str, str]
):
    """Явное неподдержанное значение — локальный отказ до HTTP."""
    calls: list[httpx.Request] = []
    error = submit(alias, calls, **options)
    assert isinstance(error, InvalidParameterValueError)
    assert calls == []
    assert error.details["parameter"] in {"quality", "background"}
    assert error.details["allowed"]  # допустимый набор из ParameterSpec, не глобальный


def test_mie_models_still_have_no_quality_or_background():
    """У MIE-маршрутов quality/background по-прежнему не заявлены; отказ до HTTP."""
    for model in ("gpt-image-2-5-sunburst", "gpt-image-2-5-flare", "gpt-5-4-image-2-mie"):
        for options in ({"quality": "low"}, {"background": "opaque"}):
            calls: list[httpx.Request] = []
            error = submit(model, calls, **options)
            assert isinstance(error, UnsupportedParameterError), (model, options)
            assert calls == []


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_product_cap_one_output_refuses_more_before_http(model: str, remote: str, alias: str):
    calls: list[httpx.Request] = []
    error = submit(alias, calls, max_images=2)
    assert isinstance(error, InvalidParameterValueError)
    assert calls == []


def test_new_aliases_do_not_touch_25_aliases():
    """Ровно два новых alias; прежние `sunburst`/`flare`/`flair` указывают на 2.5."""
    resolve = resolver()
    for alias, canonical in [
        ("sunburst-2-6", "gpt-image-2-6-sunburst"),
        ("flare-2-6", "gpt-image-2-6-flare"),
        ("gpt-image-2-6-sunburst", "gpt-image-2-6-sunburst"),
        ("gpt-image-2-6-flare", "gpt-image-2-6-flare"),
        ("sunburst", "gpt-image-2-5-sunburst"),
        ("flare", "gpt-image-2-5-flare"),
        ("flair", "gpt-image-2-5-flare"),
    ]:
        assert resolve.canonical_id(alias) == canonical


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_views_match_yaml_record(model: str, remote: str, alias: str):
    """models list/show и help читают ту же запись: статусы, enums, тариф, провенанс."""
    effective = resolver().resolve(alias, "polza")
    view = build_model_view(effective)
    assert view.status == "active"
    assert view.provider_id == "polza" and view.remote_model_id == remote
    assert view.aliases == (alias,)
    assert view.inputs["prompt"].max_chars is None  # каталог 2.6 не объявляет лимит
    assert view.inputs["images"].max == 16
    assert view.parameters["quality"].values == (
        "auto",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert view.parameters["background"].values == ("auto", "transparent", "opaque")
    assert "2:1" in view.parameters["aspect_ratio"].values
    assert len(view.parameters["aspect_ratio"].values) == 15
    assert view.parameters["max_images"].max == 1
    # Токенный тариф: только per_million-ставки, без by_resolution-тиров.
    assert view.pricing is not None and view.pricing.by_resolution == {}
    assert view.pricing.per_million == {
        "prompt_per_million": Decimal("591.84000000"),
        "completion_per_million": Decimal("3551.04000000"),
        "image_input_per_million": Decimal("946.94400000"),
        "image_output_per_million": Decimal("3551.04000000"),
    }
    assert view.provenance.status is ProvenanceStatus.DOCUMENTED
    assert view.provenance.checked_at is not None
    assert "spike-r0" in view.provenance.source
    help_text = render_model_help(view)
    assert "per million tokens" in help_text
    assert "Published maximum" not in help_text
    summaries = {summary.id: summary for summary in build_model_list(load_builtin_registry())}
    assert summaries[model].providers == ("polza",)
    assert summaries[model].status == "active"


def _live_response_text() -> str:
    """Completed-конверт в форме живой R0-пробы: data как список url на s3.polza.ai."""
    return json.dumps(
        {
            "id": REMOTE_ID,
            "object": "media.generation",
            "status": "completed",
            "created": 1795942420,
            "model": "openai/gpt-image-2.6-sunburst",
            "data": [{"url": "https://s3.polza.ai/t/synthetic-gpt26.png"}],
            "usage": dict(LIVE_USAGE),
        }
    )


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_usage_counters_round_trip_history_and_public_json(model: str, remote: str, alias: str):
    """response → normalization → persistence → публичный JSON: счётчики живут как int.

    Cost берётся только из `cost_rub` ответа и не выводится из токенов
    (расхождение 41≠44 токена в P03 — тому причина). Соседний synthetic
    credential в публичном JSON по-прежнему редактируется.
    """
    result = normalize_media_result(decode_media_json(_live_response_text()))
    assert result.usage is not None
    assert result.usage.input_tokens == 25 and type(result.usage.input_tokens) is int
    assert result.usage.total_tokens == 689
    assert result.cost is not None
    assert result.cost.amount == Decimal("2.35652227")  # ровно cost_rub, не расчёт по токенам
    assert result.cost.currency == "RUB"

    job = Job(
        kind="image.generate",
        status=JobStatus.RUNNING,
        provider=ProviderRef(id="polza"),
        model=ModelRef(id=model),
        remote_model_id=remote,
        request=request(model),
        compiled_prompt=CompiledPrompt(text="synthetic robot", source_count=1),
        remote_ref=RemoteJobRef(
            provider_id="polza", remote_job_id=REMOTE_ID, operation=RemoteOperation.MEDIA
        ),
        submitted_at=datetime(2026, 11, 29, 9, 0, tzinfo=UTC),
        created_at=datetime(2026, 11, 29, 8, 59, tzinfo=UTC),
    )
    billed = _with_result(job, result)
    assert billed.usage is not None
    assert billed.usage.raw["input_tokens"] == 25 and type(billed.usage.raw["input_tokens"]) is int

    with tempfile.TemporaryDirectory() as tmp:
        manager = open_database(Path(tmp) / "history.sqlite3")
        try:
            repository = PeeweeJobRepository(manager)
            saved = repository.save(billed)
            read_back = repository.get(saved.id)
        finally:
            manager.close()
    assert read_back.usage is not None
    assert type(read_back.usage.input_tokens) is int and read_back.usage.input_tokens == 25
    assert read_back.usage.raw["total_tokens"] == 689
    assert read_back.cost is not None and read_back.cost.amount == Decimal("2.35652227")

    # Публичный JSON (`jobs show`/emit): счётчики проходят redact как int.
    public = redact(read_back.model_dump(mode="json"))
    usage_view = public["usage"]
    assert type(usage_view["input_tokens"]) is int and usage_view["input_tokens"] == 25
    assert type(usage_view["output_tokens"]) is int and usage_view["output_tokens"] == 664
    assert type(usage_view["total_tokens"]) is int and usage_view["total_tokens"] == 689
    assert type(usage_view["raw"]["input_tokens"]) is int
    # Соседний synthetic credential редачится тем же seam'ом.
    neighbor = redact(
        {
            "usage": Usage(
                input_tokens=1, raw={"api_token": SYNTHETIC_CREDENTIAL, "input_tokens": 2}
            ).model_dump(mode="json"),
            "error": {"details": {"access_token": SYNTHETIC_CREDENTIAL}},
        }
    )
    assert SYNTHETIC_CREDENTIAL not in json.dumps(neighbor)
    assert neighbor["usage"]["input_tokens"] == 1
    assert neighbor["usage"]["raw"]["api_token"] == REDACTED
    assert neighbor["usage"]["raw"]["input_tokens"] == 2
    assert neighbor["error"]["details"]["access_token"] == REDACTED


# --- F1-GIF (решение владельца 29.11.2026; живые пробы G1/G2/G3) ------------


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_animated_gif_native_payload_matches_probe_wire_shape(model: str, remote: str, alias: str):
    """Гиф-ветка отправляет ровно поля живой пробы G2/G3: output_format=gif + animation=true.

    Кадро-контролы G3 (`frame_count=4`, `frame_duration_ms=400`) сервер
    проигнорировал (пришло 9×200 мс): в binding/CLI они не включаются, а
    `max_images=1` добавляет production-путь по CN-05 поверх payload пробы.
    """
    # Change-note (И3): маршрут закреплён по проверенной форме async:true
    # (LIVE_VERIFIED N1–N5, G2–G3); sync-форма сервером поддерживается
    # (jobs 193/195), но для production не используется.
    expected = {
        "model": remote,
        "input": {
            "prompt": "synthetic robot",
            "output_format": "gif",
            "animation": True,
            "max_images": 1,
        },
        "provider": {"only": ["openai"], "allow_fallbacks": False},
        "async": True,
    }
    built = payload(alias, output_format="gif", animation=True)
    assert built == expected
    assert list(built) == ["model", "input", "provider", "async"]
    calls: list[httpx.Request] = []
    submit(alias, calls, output_format="gif", animation=True)
    assert len(calls) == 1
    assert calls[0].content == serialize_media_request(expected)
    sent = json.loads(calls[0].content)["input"]
    assert "frame_count" not in sent and "frame_duration_ms" not in sent


@pytest.mark.parametrize("model,remote,alias", MODELS)
def test_animated_gif_with_reference_refused_before_http(model: str, remote: str, alias: str):
    """Кейс G1: гифка+images запрещена сервером, поэтому локальный отказ до POST."""
    calls: list[httpx.Request] = []
    error = submit(
        alias,
        calls,
        output_format="gif",
        animation=True,
        images=[InputRef(kind=InputKind.IMAGE, path="ref.png", position=0, mime_type="image/png")],
    )
    assert isinstance(error, UnsupportedCapabilityError)
    assert error.details["parameter"] == "--image"
    assert calls == []
