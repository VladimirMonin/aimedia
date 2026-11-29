"""Пять новых записей каталога Polza (refresh-new5, public GET 2026-11-29).

Источник фактов — разведка `artifacts/metadata/refresh-new5-20261129/`
(`parsed-contracts.json`, `detail-*.json`, `probe-evidence.json`; все цели found):
exact remote IDs, лимиты, enums и Decimal-цены дословно из публичного каталога
Polza. Записи schema v2, binding `polza` (api_family `polza-media-v1`,
маршрут Polza Media v1), статус `experimental` — живых проб нет,
непроверённые модели не активируются.

Закрепляемые контракты: resolution/override/validation новых записей, точные
Decimal-цены каталога (anti-flake для аномальной ставки qwen/image-3) и честные
пометки трёх «не разобрано». Записи прежних семи моделей, провайдерский код и
fingerprint не меняются; платных/live запросов нет. GIF/animation ни у одной из
пяти не заявлены — только документированные ограничения каталога.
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
from aimedia.registry.models import ApiFamily, ModelStatus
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
# каталог `artifacts/` вне Git — точные значения закреплены здесь дословно, включая
# подозрительную точность ставки: см. anti-flake-тест ниже).
QWEN_IMAGE3_PER_MILLION_VERBATIM = {"image_output_per_million": "3551040.00000000"}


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
    assert effective.status is ModelStatus.EXPERIMENTAL
    assert effective.billing_currency == "RUB"
    assert effective.verification is not None
    assert effective.verification.checked_at == date(2026, 11, 29)
    with pytest.raises(ModelNotAvailableOnProviderError):
        resolve.resolve(model, "openrouter")
    summaries = {summary.id: summary for summary in build_model_list(catalog)}
    assert summaries[model].status == "experimental"
    assert summaries[model].providers == ("polza",)


@pytest.mark.parametrize("model,remote", NEW5)
def test_refresh_new5_views_share_effective_definition(model: str, remote: str) -> None:
    """models show/help читают ту же effective definition: experimental, documented, не live."""
    effective = resolver().resolve(model, "polza")
    view = build_model_view(effective)
    assert view.status == "experimental"
    assert view.remote_model_id == remote
    assert view.provenance.status is ProvenanceStatus.DOCUMENTED
    assert view.provenance.checked_at == date(2026, 11, 29)
    help_text = render_model_help(view)
    assert "Status: experimental" in help_text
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
    добавляет top-level `provider`/`async`; `max_images` заявлен моделью и уходит.
    """
    built = payload("qwen-image-3-pro", resolution="1K")
    assert built == {
        "model": "qwen/image-3-pro",
        "input": {"prompt": "synthetic robot", "image_resolution": "1K", "max_images": 1},
    }
    assert list(built) == ["model", "input"]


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


def test_resolution_values_outside_archived_image_input_dto_refuse_before_http() -> None:
    """1.5K/768 входят в каталог моделей, но вне archived-enum ImageInputDto.

    Фактическое ограничение замороженного adapter (волна Ж не меняла провайдерский
    код): registry-валидация принимает документированные значения, но mapper
    отклоняет их типизированным отказом до HTTP — без платного POST.
    """
    for model, value in (("seedream-5-5", "1.5K"), ("flux-3-image", "768")):
        effective = resolver().resolve(model, "polza")
        validated = validate_model_request(effective, request(model, resolution=value))
        with pytest.raises(InvalidParameterValueError):
            build_media_request(validated, [], max_body_bytes=65536)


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


def test_qwen_image3_token_rate_matches_recon_fixture_verbatim() -> None:
    """Anti-flake: ставка qwen/image-3 ровно как в каталоге — аномалию не «исправляем»."""
    effective = resolver().resolve("qwen-image-3", "polza")
    assert effective.billing_unit == "token"
    pricing = effective.pricing
    assert pricing is not None and pricing.by_resolution == {}
    per_million = pricing.per_million or {}
    assert set(per_million) == {"image_output_per_million"}
    rate = per_million["image_output_per_million"]
    assert str(rate) == QWEN_IMAGE3_PER_MILLION_VERBATIM["image_output_per_million"]
    assert rate == Decimal("3551040.00000000")
    assert rate != Decimal("3551.04")
    source = effective.verification.source if effective.verification else ""
    for fragment in ("usage-контракт неполный", "×1000", "3551.04", "НЕ доказано"):
        assert fragment in source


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
        "документировано из публичного каталога Polza 2026-11-29, live НЕ проверялись",
        "НЕ МОДЕЛИРУЕМОЕ",
        "«+1.08 ₽ за каждый input-файл»",
        "×1000",
        "«не разобрано»",
    ):
        assert fragment in topic.markdown
