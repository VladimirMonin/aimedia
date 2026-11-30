"""Пять новых записей каталога Polza (refresh-new5, public GET 2026-11-29).

Источник фактов — разведка `artifacts/metadata/refresh-new5-20261129/`
(`parsed-contracts.json`, `detail-*.json`, `probe-evidence.json`; все цели found):
exact remote IDs, лимиты, enums и Decimal-цены дословно из публичного каталога
Polza. Записи schema v2, binding `polza` (api_family `polza-media-v1`,
маршрут Polza Media v1), статус `active` после живых проб З.

Закрепляемые контракты: resolution/override/validation новых записей, точные
Decimal-цены каталога, биллинг qwen/image-3 по факту пробы N2 (за output_units,
не за токены), LIVE_VERIFIED N1–N5 (2026-11-29, text-to-image без референсов) и
честные пометки «не разобрано». Записи прежних семи моделей и их wire не
меняются. GIF/animation ни у одной из пяти не заявлены; редактирование по images
и другие разрешения/тиры остаются documented/NOT_LIVE.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from aimedia.domain import (
    CompiledPrompt,
    ImageGenerationRequest,
    InputKind,
    InputRef,
    ModelRef,
    ProviderRef,
)
from aimedia.domain.errors import (
    InvalidParameterValueError,
    TooManyReferenceImagesError,
    UnsupportedCapabilityError,
    UnsupportedParameterError,
)
from aimedia.help.registry import HelpRegistry
from aimedia.providers.polza.media import build_media_request
from aimedia.registry import (
    ModelResolver,
    build_model_list,
    build_model_view,
    render_model_help,
    validate_model_request,
)
from aimedia.registry.builtin import load_builtin_registry
from aimedia.registry.errors import ModelNotAvailableOnProviderError
from aimedia.registry.models import ApiFamily
from aimedia.registry.views import ProvenanceStatus

# Дословные контракты каталога (parsed-contracts.json, 2026-11-29): без выдуманных
# значений — только заявленные моделью enums/границы/цены.
NEW5 = [
    ("seedream-5-5", "bytedance/seedream-5-5"),
    ("qwen-image-3", "qwen/image-3"),
    ("qwen-image-3-pro", "qwen/image-3-pro"),
    ("flux-3-image", "black-forest-labs/flux-3-image"),
    ("flux-3-image-klein", "black-forest-labs/flux-3-image-klein"),
]

# Каталог называет параметр `image_resolution`; локальный контракт и adapter
# используют `resolution` с wire-переименованием `resolution -> image_resolution`.
RESOLUTION_CONTRACT: dict[str, tuple[tuple[str, ...], str | None]] = {
    "seedream-5-5": (("1K", "1.5K", "2K"), "2K"),
    "qwen-image-3": (("1K", "2K"), None),
    "qwen-image-3-pro": (("1K", "2K"), None),
    "flux-3-image": (("768", "1K", "1.5K", "2K", "4K"), None),
    "flux-3-image-klein": (("1K", "2K", "4K"), "1K"),
}

ASPECT_RATIO_CONTRACT: dict[str, tuple[tuple[str, ...], str | None]] = {
    "seedream-5-5": (("1:1", "4:3", "3:4", "16:9", "9:16", "2:3", "3:2", "21:9"), "1:1"),
    "qwen-image-3": (
        (
            "1:1",
            "1:2",
            "1:4",
            "2:1",
            "2:3",
            "3:2",
            "3:4",
            "4:1",
            "4:3",
            "4:5",
            "5:4",
            "9:16",
            "16:9",
        ),
        None,
    ),
    "qwen-image-3-pro": (
        (
            "1:1",
            "1:2",
            "1:4",
            "2:1",
            "2:3",
            "3:2",
            "3:4",
            "4:1",
            "4:3",
            "4:5",
            "5:4",
            "9:16",
            "16:9",
        ),
        None,
    ),
    "flux-3-image": (
        (
            "21:9",
            "2:1",
            "16:9",
            "3:2",
            "7:5",
            "4:3",
            "5:4",
            "1:1",
            "4:5",
            "3:4",
            "5:7",
            "2:3",
            "9:16",
            "1:2",
            "9:21",
            "auto",
        ),
        None,
    ),
    "flux-3-image-klein": (
        ("1:1", "4:3", "3:4", "3:2", "2:3", "16:9", "9:16", "21:9", "9:21"),
        "1:1",
    ),
}

OUTPUT_FORMAT_CONTRACT: dict[str, tuple[tuple[str, ...], str | None] | None] = {
    "seedream-5-5": (("png", "jpeg"), "png"),
    "qwen-image-3": None,
    "qwen-image-3-pro": None,
    "flux-3-image": None,
    "flux-3-image-klein": (("png", "jpeg", "webp"), "png"),
}

# reference images (`images`) и границы выхода: Seedream/FLUX/Klein 0..10, Qwen 0..3.
REFERENCE_MAX = {
    "seedream-5-5": 10,
    "qwen-image-3": 3,
    "qwen-image-3-pro": 3,
    "flux-3-image": 10,
    "flux-3-image-klein": 10,
}
PROMPT_MAX_CHARS: dict[str, int | None] = {
    "seedream-5-5": 5000,
    "qwen-image-3": None,
    "qwen-image-3-pro": None,
    "flux-3-image": None,
    "flux-3-image-klein": 5000,
}
MAX_IMAGES_CONTRACT: dict[str, tuple[int, int, int | None] | None] = {
    "seedream-5-5": None,
    "qwen-image-3": (1, 6, None),
    "qwen-image-3-pro": (1, 6, None),
    "flux-3-image": (1, 1, None),
    "flux-3-image-klein": (1, 4, 1),
}
MULTIPLE_OUTPUTS = {
    "seedream-5-5": False,
    "qwen-image-3": True,
    "qwen-image-3-pro": True,
    "flux-3-image": False,
    "flux-3-image-klein": True,
}
SEED_CONTRACT: dict[str, tuple[int | None, int | None] | None] = {
    "seedream-5-5": None,
    "qwen-image-3": (None, None),
    "qwen-image-3-pro": (None, None),
    "flux-3-image": None,
    "flux-3-image-klein": (0, 2147483647),
}

BY_RESOLUTION_VERBATIM: dict[str, dict[str, str]] = {
    "seedream-5-5": {"1K": "2.70000000", "1.5K": "2.70000000", "2K": "4.72500000"},
    "qwen-image-3-pro": {"1K": "4.73472000", "2K": "8.87760000"},
    "flux-3-image": {
        "768": "4.85308800",
        "1K": "5.68166400",
        "1.5K": "8.28576000",
        "2K": "11.83680000",
        "4K": "71.84937600",
    },
    "flux-3-image-klein": {"1K": "1.20000000", "2K": "1.87500000", "4K": "4.87500000"},
}
UNIT_PARAMETER_CONTRACT: dict[str, str | None] = {
    "seedream-5-5": None,
    "qwen-image-3": None,
    "qwen-image-3-pro": "max_images",
    "flux-3-image": None,
    "flux-3-image-klein": "max_images",
}
# Verbatim-фикстура разведки (parsed-contracts.json, public GET 2026-11-29;
# каталог `artifacts/` вне Git — точные значения закреплены здесь дословно).
QWEN_IMAGE3_PER_MILLION_VERBATIM = {"image_output_per_million": "3551040.00000000"}
# Живые пробы З (2026-11-29, aimedia-api-spike-r0/evidence/case-N*.json): все
# completed, text-to-image без референсов, PNG; cost дословно из cost_rub.
LIVE_CASES = {
    "seedream-5-5": ("N1", "2.7", "1024x1024"),
    "qwen-image-3": ("N2", "3.55104", "1024x1024"),
    "qwen-image-3-pro": ("N3", "4.73472", "1024x1024"),
    "flux-3-image": ("N4", "4.853088", "1024x576"),
    "flux-3-image-klein": ("N5", "1.2", "1024x1024"),
}
# usage пробы N2 дословно (case-N2.json: final.response_sanitized.usage без alias cost).
QWEN_IMAGE3_USAGE_VERBATIM = (
    '{"output_units": 1, "input_tokens": 25, "output_tokens": 4175, '
    '"total_tokens": 4200, "cost_rub": "3.55104"}'
)


# Итог production live smoke (волны И/И2/И3, 2026-11-29): форма async:true
# закреплена после SUBMIT_UNCERTAIN sync-формы; все пять прошли production-run:
# S1 job 195, S5' job 199, S2' job 200, S3' job 201, S4' job 202 -> все active.
# История отказов (jobs 196/197, SUBMIT_UNCERTAIN sync-формы) остаётся в слоях
# verification дословно.
EXPECTED_STATUS = {
    "seedream-5-5": "active",
    "qwen-image-3": "active",
    "qwen-image-3-pro": "active",
    "flux-3-image": "active",
    "flux-3-image-klein": "active",
}
PRODUCTION_LAYER = {
    "seedream-5-5": ("job_id 195", "seedream-5-5.png"),
    "qwen-image-3": ("job_id 200", "qwen-image-3.png", "SUBMIT_UNCERTAIN"),
    "qwen-image-3-pro": ("job_id 201", "qwen-image-3-pro.png", "SUBMIT_UNCERTAIN"),
    "flux-3-image": ("job_id 202", "flux-3-image.png"),
    "flux-3-image-klein": ("job_id 199", "flux-3-image-klein.png"),
}
# Факты волн П/П2/П3 (итерация 2, 2026-11-30) — дословно из
# aimedia-api-spike-r0/evidence/wave-P-summary.json, wave-P3-closure.json, case-N*.json.
WAVE_P_FACTS = {
    "seedream-5-5": (
        "LIVE_VERIFIED N7",
        "3.78 = 2.70+1.08",
        "НАДБАВКА +1.08 ₽ за каждый input-файл ПОДТВЕРЖДЕНА",
        "LIVE_VERIFIED N16",
        "1536x1536",
        "N15",
        "не поддерживает параметр max_images",
        "HTTP 400 подтверждён",
        "списание — unknown до внешней сверки",
    ),
    "qwen-image-3": (
        "LIVE_VERIFIED N8",
        "3.906144 = 3.55104x1.1",
        "+10% за ref (не моделируется в pricing",
        "LIVE_VERIFIED N14",
        "8350=2x4175",
        "7.10208=2x3.55104",
        "LIVE_VERIFIED N20",
        "58.021",
    ),
    "qwen-image-3-pro": (
        "ОТКРЫТЫЙ ФАКТ",
        "gen_2238536135398658049",
        "открыто, cost unknown не ноль",
        "LIVE_VERIFIED N13",
        "9.46944=2x4.73472",
        "LIVE_VERIFIED N21",
        "48.341",
    ),
    "flux-3-image": (
        "LIVE_VERIFIED N10",
        "4.853088 ровно",
        "LIVE_VERIFIED N18",
        "8.28576 ровно",
        "2048x1152",
        "дорогой тир 71.85",
    ),
    "flux-3-image-klein": (
        "LIVE_VERIFIED N11",
        "1.2 ровно",
        "LIVE_VERIFIED N12",
        "2.4=2x1.2",
        "ОТКРЫТЫЙ ФАКТ",
        "gen_2238537403487490049",
        "открыто, cost unknown не ноль",
    ),
}
# Verbatim-фикстура case-N15.json (submit.response_sanitized.error, 2026-11-30):
# HTTP 400 explicit_rejection, max_images=2 у seedream; списание — unknown до
# внешней сверки (billing-полей нет, ledger amount: unknown).
CASE_N15_ERROR_VERBATIM = {
    "code": "BAD_REQUEST",
    "message": "Модель bytedance/seedream-5-5 не поддерживает параметр max_images.",
    "trace_id": "a7a81350-6877-4b5b-a38e-c6c69fa5428f",
}


def resolver() -> ModelResolver:
    return ModelResolver(load_builtin_registry())


def request(model: str, **options: object) -> ImageGenerationRequest:
    fields: dict[str, object] = {
        "provider": ProviderRef(id="polza"),
        "model": ModelRef(id=model),
        "prompt": CompiledPrompt(text="synthetic robot", source_count=1),
        **options,
    }
    return ImageGenerationRequest(**fields)  # type: ignore[arg-type]


def payload(model: str, **options: object) -> dict[str, object]:
    effective = resolver().resolve(model, "polza")
    validated = validate_model_request(effective, request(model, **options))
    return build_media_request(validated, [], max_body_bytes=65536)


def _refs(count: int) -> list[InputRef]:
    return [
        InputRef(
            kind=InputKind.IMAGE,
            path=f"ref{position}.png",
            position=position,
            mime_type="image/png",
        )
        for position in range(count)
    ]


@pytest.mark.parametrize("model,remote", NEW5)
def test_refresh_new5_resolution_and_provider_override(model: str, remote: str) -> None:
    """Canonical resolution и полный binding `polza`: effective строится из одного override."""
    catalog = load_builtin_registry()
    resolve = ModelResolver(catalog)
    assert resolve.canonical_id(model) == model
    effective = resolve.resolve(model, "polza")
    assert effective.model_id == model and effective.requested_model == model
    assert effective.remote_model_id == remote and effective.provider_id == "polza"
    assert effective.api_family is ApiFamily.POLZA_MEDIA_V1
    assert effective.upstream is None
    assert effective.status.value == EXPECTED_STATUS[model]
    assert effective.billing_currency == "RUB"
    assert effective.verification is not None
    assert effective.verification.checked_at == date(2026, 11, 29)
    with pytest.raises(ModelNotAvailableOnProviderError):
        resolve.resolve(model, "openrouter")
    summaries = {summary.id: summary for summary in build_model_list(catalog)}
    assert summaries[model].status == EXPECTED_STATUS[model]
    assert summaries[model].providers == ("polza",)


@pytest.mark.parametrize("model,remote", NEW5)
def test_refresh_new5_views_share_effective_definition(model: str, remote: str) -> None:
    """models show/help читают ту же effective definition: статус по исходу прогона."""
    effective = resolver().resolve(model, "polza")
    view = build_model_view(effective)
    assert view.status == EXPECTED_STATUS[model]
    assert view.remote_model_id == remote
    assert view.provenance.status is ProvenanceStatus.DOCUMENTED
    assert view.provenance.checked_at == date(2026, 11, 29)
    help_text = render_model_help(view)
    assert f"Status: {EXPECTED_STATUS[model]}" in help_text
    assert "Provenance: documented" in help_text


@pytest.mark.parametrize("model", RESOLUTION_CONTRACT)
def test_resolution_parameter_values_and_default_match_catalog(model: str) -> None:
    """Enum/default `resolution` (= каталог `image_resolution`) дословно из каталога."""
    values, default = RESOLUTION_CONTRACT[model]
    effective = resolver().resolve(model, "polza")
    spec = effective.parameters["resolution"]
    assert spec.values == values
    assert spec.default == default
    validate_model_request(effective, request(model, resolution=values[0]))
    with pytest.raises(InvalidParameterValueError):
        validate_model_request(effective, request(model, resolution="8K"))


def test_resolution_maps_to_wire_image_resolution_without_provider_dto() -> None:
    """Adapter переименовывает `resolution -> image_resolution`; маршрут без upstream — без DTO.

    У `qwen/image-3-pro` нет закреплённого upstream, поэтому generic mapping не
    добавляет top-level `provider`; `max_images` заявлен моделью и уходит.
    Change-note (И3): маршрут закреплён по проверенной форме async:true
    (LIVE_VERIFIED N1–N5, G2–G3); sync-форма сервером поддерживается
    (jobs 193/195), но для production не используется.
    """
    built = payload("qwen-image-3-pro", resolution="1K")
    assert built == {
        "model": "qwen/image-3-pro",
        "input": {"prompt": "synthetic robot", "image_resolution": "1K", "max_images": 1},
        "async": True,
    }
    assert list(built) == ["model", "input", "async"]


@pytest.mark.parametrize("model", ASPECT_RATIO_CONTRACT)
def test_aspect_ratio_values_and_default_match_catalog(model: str) -> None:
    values, default = ASPECT_RATIO_CONTRACT[model]
    spec = resolver().resolve(model, "polza").parameters["aspect_ratio"]
    assert spec.values == values
    assert spec.default == default


@pytest.mark.parametrize("model", OUTPUT_FORMAT_CONTRACT)
def test_output_format_where_declared_match_catalog(model: str) -> None:
    contract = OUTPUT_FORMAT_CONTRACT[model]
    parameters = resolver().resolve(model, "polza").parameters
    if contract is None:
        assert "output_format" not in parameters
        return
    values, default = contract
    assert parameters["output_format"].values == values
    assert parameters["output_format"].default == default


@pytest.mark.parametrize("model,remote", NEW5)
def test_reference_prompt_and_output_limits_match_catalog(model: str, remote: str) -> None:
    """Границы входов/выходов дословно: refs 0..10/0..3, prompt 5000 у Seedream/Klein."""
    effective = resolver().resolve(model, "polza")
    assert effective.capabilities["text_to_image"] is True
    references = effective.capabilities["reference_images"]
    assert not isinstance(references, bool)
    assert (references.supported, references.max) == (True, REFERENCE_MAX[model])
    assert effective.capabilities["multiple_outputs"] is MULTIPLE_OUTPUTS[model]
    images = effective.inputs["images"]
    assert (images.supported, images.min, images.max) == (True, 0, REFERENCE_MAX[model])
    prompt = effective.inputs["prompt"]
    assert prompt.required is True and prompt.max_chars == PROMPT_MAX_CHARS[model]
    max_images = MAX_IMAGES_CONTRACT[model]
    if max_images is None:
        assert "max_images" not in effective.parameters
    else:
        low, high, default = max_images
        spec = effective.parameters["max_images"]
        assert (spec.min, spec.max, spec.default) == (low, high, default)
    seed = SEED_CONTRACT[model]
    if seed is None:
        assert "seed" not in effective.parameters
    else:
        spec = effective.parameters["seed"]
        assert (spec.min, spec.max) == seed


@pytest.mark.parametrize("model", PRODUCTION_LAYER)
def test_new5_two_layer_verification_spike_and_production(model: str) -> None:
    """P1-2/P2: verification слоями — contract facts спайка + route facts прогонов.

    Спайк N1–N5 шёл pinned upstream с async:true; production runs — generic payload
    + async:true (upstream не закреплён). История отказов sync-формы (jobs 196/197)
    сохранена дословно; статус записи соответствует факту последнего прогона.
    """
    effective = resolver().resolve(model, "polza")
    assert effective.status.value == EXPECTED_STATUS[model]
    source = effective.verification.source if effective.verification else ""
    for fragment in ("pinned upstream", "async:true"):
        assert fragment in source
    for fragment in PRODUCTION_LAYER[model]:
        assert fragment in source


@pytest.mark.parametrize("model", WAVE_P_FACTS)
def test_new5_wave_p_facts_recorded_verbatim(model: str) -> None:
    """Волны П/П2/П3 (N6–N21): факты в verification дословно, open — как open.

    Референсы/множители/тиры подтверждены живьём; N9/N17 — открытые факты
    (открыто, cost unknown не ноль); N15 — HTTP 400 подтверждён, списание —
    unknown до внешней сверки.
    """
    effective = resolver().resolve(model, "polza")
    source = effective.verification.source if effective.verification else ""
    for fragment in WAVE_P_FACTS[model]:
        assert fragment in source


def test_seedream_max_images_400_fact_pinned_by_case_n15_fixture() -> None:
    """N15 (anti-flake): 400 дословно против фикстуры case-N15; списание unknown.

    Сервер отклоняет >1/параметр max_images у seedream; параметр в записи не
    заявлен (adapter его не отправляет), локально >1 отказывает до POST.
    Billing-полей в case-N15 нет, ledger хранит `amount: unknown` — списание
    остаётся unknown до внешней сверки (unknown не превращается в ноль).
    """
    message = CASE_N15_ERROR_VERBATIM["message"]
    assert message == "Модель bytedance/seedream-5-5 не поддерживает параметр max_images."
    assert CASE_N15_ERROR_VERBATIM["trace_id"] == "a7a81350-6877-4b5b-a38e-c6c69fa5428f"
    effective = resolver().resolve("seedream-5-5", "polza")
    assert "max_images" not in effective.parameters
    source = effective.verification.source if effective.verification else ""
    assert message in source
    for fragment in (
        "max_images=2",
        "HTTP 400",
        "explicit_rejection",
        "HTTP 400 подтверждён",
        "списание — unknown до внешней сверки",
    ):
        assert fragment in source


@pytest.mark.parametrize("model", LIVE_CASES)
def test_new5_live_verified_cases_recorded_verbatim(model: str) -> None:
    """LIVE_VERIFIED N1–N5 (2026-11-29): t2i без референсов, PNG, cost дословно.

    Не усиливается: живьём проверена только text-to-image без референсов;
    редактирование по images и другие разрешения/тиры остаются documented/NOT_LIVE.
    """
    case, cost, size = LIVE_CASES[model]
    effective = resolver().resolve(model, "polza")
    source = effective.verification.source if effective.verification else ""
    for fragment in (
        f"LIVE_VERIFIED {case}",
        "2026-11-29",
        "text-to-image без референсов",
        "PNG",
        size,
        f"cost_rub {cost}",
        "NOT_LIVE",
    ):
        assert fragment in source


@pytest.mark.parametrize("model", REFERENCE_MAX)
def test_reference_images_over_cap_reject_before_submit(model: str) -> None:
    effective = resolver().resolve(model, "polza")
    with pytest.raises(TooManyReferenceImagesError):
        validate_model_request(effective, request(model, images=_refs(REFERENCE_MAX[model] + 1)))


@pytest.mark.parametrize("model", MAX_IMAGES_CONTRACT)
def test_max_images_caps_reject_before_submit(model: str) -> None:
    effective = resolver().resolve(model, "polza")
    limits = MAX_IMAGES_CONTRACT[model]
    if limits is None:
        with pytest.raises(UnsupportedCapabilityError):
            validate_model_request(effective, request(model, max_images=2))
        return
    _, high, _ = limits
    with pytest.raises(InvalidParameterValueError):
        validate_model_request(effective, request(model, max_images=high + 1))


def test_prompt_max_chars_only_where_catalog_declares_it() -> None:
    """Seedream/Klein: 5000 символов — отказ; без заявленного лимита 5001 допустим."""
    for model in ("seedream-5-5", "flux-3-image-klein"):
        effective = resolver().resolve(model, "polza")
        validate_model_request(
            effective, request(model, prompt=CompiledPrompt(text="x" * 5000, source_count=1))
        )
        with pytest.raises(InvalidParameterValueError):
            validate_model_request(
                effective, request(model, prompt=CompiledPrompt(text="x" * 5001, source_count=1))
            )
    for model in ("qwen-image-3", "qwen-image-3-pro", "flux-3-image"):
        effective = resolver().resolve(model, "polza")
        validate_model_request(
            effective, request(model, prompt=CompiledPrompt(text="x" * 5001, source_count=1))
        )


@pytest.mark.parametrize("model,remote", NEW5)
def test_undeclared_gif_animation_and_quality_reject_before_submit(model: str, remote: str) -> None:
    """GIF/animation ни у одной из пяти не заявлены; quality не заявлен — отказ до POST."""
    effective = resolver().resolve(model, "polza")
    with pytest.raises(UnsupportedParameterError):
        validate_model_request(effective, request(model, animation=True))
    with pytest.raises((UnsupportedParameterError, InvalidParameterValueError)):
        validate_model_request(effective, request(model, output_format="gif"))
    with pytest.raises(UnsupportedParameterError):
        validate_model_request(effective, request(model, quality="low"))


@pytest.mark.parametrize("model", SEED_CONTRACT)
def test_seed_parameter_where_catalog_declares_it(model: str) -> None:
    """seed заявлен каталогом у Qwen image-3/pro и Klein; у Seedream/FLUX его нет."""
    effective = resolver().resolve(model, "polza")
    bounds = SEED_CONTRACT[model]
    if bounds is None:
        with pytest.raises(UnsupportedParameterError):
            validate_model_request(effective, request(model, seed=1))
        return
    validate_model_request(effective, request(model, seed=0))
    low, high = bounds
    if high is not None:
        with pytest.raises(InvalidParameterValueError):
            validate_model_request(effective, request(model, seed=high + 1))
    if low is not None:
        with pytest.raises(InvalidParameterValueError):
            validate_model_request(effective, request(model, seed=low - 1))


@pytest.mark.parametrize("model", BY_RESOLUTION_VERBATIM)
def test_by_resolution_pricing_matches_catalog_verbatim(model: str) -> None:
    """Точные Decimal-цены дословно из каталога (по-тирам, без выведенных значений)."""
    effective = resolver().resolve(model, "polza")
    pricing = effective.pricing
    assert pricing is not None
    assert pricing.currency == "RUB"
    assert effective.billing_unit == "image"
    assert {key: str(value) for key, value in pricing.by_resolution.items()} == (
        BY_RESOLUTION_VERBATIM[model]
    )
    assert pricing.unit_parameter == UNIT_PARAMETER_CONTRACT[model]


def test_seedream_default_tier_and_input_surcharge_are_unmodelled_notes() -> None:
    """DEFAULT-тир и надбавка за input-файлы в плоский формат не ложатся — только notes."""
    effective = resolver().resolve("seedream-5-5", "polza")
    pricing = effective.pricing
    assert pricing is not None
    # В pricing только тиры image_resolution; DEFAULT-тир и надбавки не смоделированы.
    assert pricing.published_max == Decimal("4.72500000")
    source = effective.verification.source if effective.verification else ""
    for fragment in (
        "НЕ МОДЕЛИРУЕМОЕ",
        "15.52500000",
        "«+1.08 ₽ за каждый input-файл»",
        "3.78..13.50/5.805..15.525",
    ):
        assert fragment in source


def test_qwen_image3_billed_per_output_unit_with_verbatim_usage() -> None:
    """N2 (LIVE_VERIFIED): списание за output_units = изображения, НЕ за токены.

    Anti-flake: ставка каталога остаётся дословно 3551040.00000000 (числа не
    изменялись), usage пробы — дословно; output_tokens=4175 в расчёте не
    участвует, input_tokens=25 не списаны; UI-маркировка «1M токенов» неточна.
    """
    effective = resolver().resolve("qwen-image-3", "polza")
    assert effective.billing_unit == "image"
    pricing = effective.pricing
    assert pricing is not None and pricing.by_resolution == {}
    per_million = pricing.per_million or {}
    assert set(per_million) == {"image_output_per_million"}
    rate = per_million["image_output_per_million"]
    assert str(rate) == QWEN_IMAGE3_PER_MILLION_VERBATIM["image_output_per_million"]
    assert rate == Decimal("3551040.00000000")
    # Факт списания пробы N2: 3551040.00/1M units x 1 = 3.55104 RUB за изображение.
    assert rate / 1_000_000 == Decimal("3.55104")
    assert pricing.unit_parameter == "max_images"
    source = effective.verification.source if effective.verification else ""
    assert QWEN_IMAGE3_USAGE_VERBATIM in source
    for fragment in (
        "output_units = изображения",
        "3551040.00/1M units x 1 = 3.55104",
        "output_tokens=4175 в расчёте не участвует",
        "input_tokens=25 не списаны",
        "«1M токенов»",
        "неточна",
        "input.max_images 1 = output_units 1 = 1 изображение",
    ):
        assert fragment in source


def test_models_show_qwen3_unit_is_output_units_not_tokens() -> None:
    """P1-1 (Kimi review): `models show qwen-image-3` называет фактическую единицу.

    Единица ставки per_million — единица billing_unit записи (факт N2:
    output_units = изображения, токены в расчёте не участвуют), а не токены;
    число каталога дословно; формулировка token-биллинга 2.6 не меняется.
    """
    view = build_model_view(resolver().resolve("qwen-image-3", "polza"))
    help_text = render_model_help(view)
    assert "per million tokens" not in help_text
    assert "per million output units (= images)" in help_text
    assert "3551040.00000000" in help_text
    assert view.billing_unit == "image"
    token_text = render_model_help(
        build_model_view(resolver().resolve("gpt-image-2-6-sunburst", "polza"))
    )
    assert "per million tokens" in token_text
    assert "per million output units (= images)" not in token_text


def test_flux3_unit_parameter_absent_is_unparsed_note() -> None:
    """unitParam у flux-3-image отсутствует — «не разобрано», без выдуманного значения."""
    effective = resolver().resolve("flux-3-image", "polza")
    pricing = effective.pricing
    assert pricing is not None and pricing.unit_parameter is None
    source = effective.verification.source if effective.verification else ""
    assert "unitParam отсутствует" in source and "«не разобрано»" in source


@pytest.mark.parametrize("model,remote", NEW5)
def test_no_animation_or_gif_declared_for_new5(model: str, remote: str) -> None:
    effective = resolver().resolve(model, "polza")
    assert "animation" not in effective.parameters
    output_format = effective.parameters.get("output_format")
    assert output_format is None or "gif" not in (output_format.values or ())


def test_help_topic_documents_new5_with_honest_notes() -> None:
    """models.capabilities: 5 новых записей с honest-пометками; front matter/related целы."""
    registry = HelpRegistry(provider="polza")
    topic = registry.get("models.capabilities")
    assert topic.related == ("image.generate", "image.references", "getting-started")
    for model, remote in NEW5:
        assert f"`{model}`" in topic.markdown
        assert remote in topic.markdown
        assert f"{{{{model:{model}}}}}" not in topic.markdown  # directives уже разрешены в блоки
    for fragment in (
        "LIVE_VERIFIED N1–N5",
        "text-to-image без референсов",
        "3.55104",
        "4.853088",
        "НЕ МОДЕЛИРУЕМОЕ",
        "«+1.08 ₽ за каждый input-файл»",
        "«1M токенов»",
        "«не разобрано»",
        "4.1902272",
        "не поддерживает параметр max_images",
        "3.906144",
        "открыто, cost unknown не ноль",
        "причина сбоёв 29.11 не доказана",
        "списание — unknown до внешней сверки",
        "дорогой тир 71.85",
    ):
        assert fragment in topic.markdown
