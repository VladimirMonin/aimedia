"""View/help/JSON и effective definition используют один объект (E03, C05b3).

Проверяемые утверждения этапа E03 (`docs/plans/README.md`):
`tests/contracts/test_model_views.py` — справка/JSON отражают ту же effective
definition, которую использует validation; provider override меняет согласованно
и проверку, и рендер; неизвестное ограничение остаётся null/unknown; локальный
WebP не объявляется native-возможностью модели.

Все записи синтетические: реальные API ID и лимиты не выдумываются.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fake_provider import FakeImageProvider
from image_fixtures import jpeg_bytes, png_bytes

from aimedia.application.inputs import prepare_reference_images
from aimedia.domain import (
    CompiledPrompt,
    FinalFormat,
    ImageGenerationRequest,
    InputKind,
    InputRef,
    InvalidParameterValueError,
    Job,
    JobKind,
    ModelRef,
    ProviderRef,
    TooManyReferenceImagesError,
    UnsupportedCapabilityError,
    UnsupportedInputFormatError,
)
from aimedia.registry import (
    CapabilityNode,
    InputLimit,
    ModelResolver,
    ModelStatus,
    ParameterSpec,
    ParameterType,
    ProviderBinding,
    ProviderRequiredError,
    UnknownModelError,
    build_model_list,
    build_model_view,
    render_model_help,
    validate_model_request,
)
from aimedia.registry.models import ModelRecord
from aimedia.registry.views import ProvenanceStatus

PROMPT = CompiledPrompt(text="synthetic prompt", source_count=1)
CREATED_AT = datetime(2026, 9, 28, 8, 0, tzinfo=UTC)


def _resolution_enum() -> ParameterSpec:
    return ParameterSpec(type=ParameterType.ENUM, values=("1K", "2K", "4K"), default="2K")


def _binding(
    *,
    remote_model_id: str = "synthetic/remote",
    status: ModelStatus = ModelStatus.ACTIVE,
    capabilities: dict[str, bool | CapabilityNode] | None = None,
    inputs: dict[str, InputLimit] | None = None,
    outputs: dict[str, InputLimit] | None = None,
    parameters: dict[str, ParameterSpec] | None = None,
    verification_source: str | None = None,
    checked_at: date | None = None,
    api_family: str | None = None,
    upstream: str | None = None,
) -> ProviderBinding:
    """Полный binding v2: effective ограничения и provenance живут в binding."""
    from aimedia.registry.models import Verification

    verification = None
    if verification_source is not None:
        verification = Verification(
            checked_at=checked_at or date(2026, 1, 1), source=verification_source
        )
    return ProviderBinding(
        remote_model_id=remote_model_id,
        api_family=api_family,
        upstream=upstream,
        status=status,
        capabilities=capabilities or {},
        inputs=inputs or {},
        outputs=outputs or {},
        parameters=parameters if parameters is not None else {"resolution": _resolution_enum()},
        verification=verification,
    )


def _record(
    *,
    model_id: str = "synthetic-image",
    aliases: tuple[str, ...] = (),
    capabilities: dict[str, bool | CapabilityNode] | None = None,
    inputs: dict[str, InputLimit] | None = None,
    outputs: dict[str, InputLimit] | None = None,
    parameters: dict[str, ParameterSpec] | None = None,
    binding: ProviderBinding | None = None,
    bindings: dict[str, ProviderBinding] | None = None,
    verification_source: str | None = None,
    checked_at: date | None = None,
) -> ModelRecord:
    if bindings is None:
        bindings = {
            "polza": binding
            or _binding(
                capabilities=capabilities,
                inputs=inputs,
                outputs=outputs,
                parameters=parameters,
                verification_source=verification_source,
                checked_at=checked_at,
            )
        }
    return ModelRecord(
        schema_version=1,
        model_id=model_id,
        name=f"Synthetic {model_id}",
        family="image",
        aliases=aliases,
        providers=bindings,
    )


def _effective(record: ModelRecord):
    return ModelResolver([record]).resolve(record.model_id, "polza")


def _request(*, resolution: str | None = None, final_format: FinalFormat | None = None):
    return ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        prompt=PROMPT,
        resolution=resolution,
        final_format=final_format,
    )


def test_binding_parameters_change_both_validation_and_json() -> None:
    """Один effective набор binding меняет и реально проверяемый набор, и JSON.

    Это доказывает, что help/JSON не имеют второй таблицы допустимых значений:
    `4K` исчезает из view и одновременно становится невалидным для validation.
    """
    binding = _binding(
        remote_model_id="synthetic/narrowed",
        parameters={
            "resolution": ParameterSpec(type=ParameterType.ENUM, values=("1K", "2K"), default="2K")
        },
    )
    effective = _effective(_record(binding=binding))
    view = build_model_view(effective)

    assert view.parameters["resolution"].values == ("1K", "2K")
    assert view.remote_model_id == "synthetic/narrowed"

    with pytest.raises(InvalidParameterValueError) as excinfo:
        validate_model_request(effective, _request(resolution="4K"))
    assert excinfo.value.details["allowed"] == ["1K", "2K"]
    assert list(excinfo.value.details["allowed"]) == list(view.parameters["resolution"].values)

    validated = validate_model_request(effective, _request(resolution="1K"))
    assert validated.model_id == "synthetic-image"


def test_inputs_image_limit_matches_json_and_blocks_submit() -> None:
    effective = _effective(
        _record(
            capabilities={"reference_images": CapabilityNode(supported=True, max=4)},
            inputs={"images": InputLimit(min=0, max=1)},
        )
    )
    payload = json.loads(build_model_view(effective).model_dump_json())
    assert payload["inputs"]["images"]["max"] == 1
    assert payload["capabilities"]["reference_images"]["max"] == 4
    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        prompt=PROMPT,
        images=[
            InputRef(kind=InputKind.IMAGE, path=f"ref-{index}.png", position=index)
            for index in range(2)
        ],
    )
    provider = FakeImageProvider()
    try:
        validate_model_request(effective, request)
    except TooManyReferenceImagesError as exc:
        assert exc.details["max_references"] == payload["inputs"]["images"]["max"]
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0


def test_prompt_max_chars_matches_json_and_blocks_submit() -> None:
    effective = _effective(_record(inputs={"prompt": InputLimit(max_chars=7)}))
    payload = json.loads(build_model_view(effective).model_dump_json())
    prompt = CompiledPrompt(text="abc\n\ndef", source_count=2)
    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        prompt=prompt,
    )
    provider = FakeImageProvider()

    assert payload["inputs"]["prompt"]["max_chars"] == 7
    try:
        validate_model_request(effective, request)
    except InvalidParameterValueError as exc:
        assert exc.details == {
            "parameter": "prompt",
            "length": len(prompt.text),
            "max_chars": payload["inputs"]["prompt"]["max_chars"],
        }
        assert prompt.text not in str(exc)
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0


def test_input_formats_match_json_and_block_jpeg_submit(tmp_path: Path) -> None:
    effective = _effective(_record(inputs={"images": InputLimit(formats=("png",))}))
    payload = json.loads(build_model_view(effective).model_dump_json())
    png_path = tmp_path / "ref.png"
    jpeg_path = tmp_path / "ref.jpg"
    png_path.write_bytes(png_bytes())
    jpeg_path.write_bytes(jpeg_bytes())
    images = prepare_reference_images([png_path, jpeg_path])
    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        prompt=PROMPT,
        images=list(images),
    )
    provider = FakeImageProvider()

    assert payload["inputs"]["images"]["formats"] == ["png"]
    assert [image.mime_type for image in images] == ["image/png", "image/jpeg"]
    try:
        validate_model_request(effective, request)
    except UnsupportedInputFormatError as exc:
        assert exc.details == {
            "parameter": "--image",
            "mime_type": "image/jpeg",
            "allowed_formats": payload["inputs"]["images"]["formats"],
        }
        assert str(jpeg_path) not in str(exc)
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0
    assert validate_model_request(effective, request.model_copy(update={"images": [images[0]]}))


def test_binding_max_images_min_matches_json_and_blocks_submit() -> None:
    binding = _binding(
        remote_model_id="synthetic/narrowed",
        parameters={"max_images": ParameterSpec(type=ParameterType.INTEGER, min=2, max=4)},
    )
    effective = _effective(_record(binding=binding))
    payload = json.loads(build_model_view(effective).model_dump_json())
    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        prompt=PROMPT,
        max_images=1,
    )
    provider = FakeImageProvider()

    assert payload["parameters"]["max_images"]["min"] == 2
    try:
        validate_model_request(effective, request)
    except InvalidParameterValueError as exc:
        assert exc.details == {
            "parameter": "max_images",
            "value": 1,
            "min": payload["parameters"]["max_images"]["min"],
        }
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0
    assert validate_model_request(effective, request.model_copy(update={"max_images": 2})).request


def test_outputs_images_limit_matches_json_and_blocks_submit() -> None:
    effective = _effective(_record(outputs={"images": InputLimit(min=1, max=1)}))
    payload = json.loads(build_model_view(effective).model_dump_json())
    assert payload["outputs"]["images"]["min"] == 1
    assert payload["outputs"]["images"]["max"] == 1

    request = ImageGenerationRequest(
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        prompt=PROMPT,
        max_images=2,
    )
    provider = FakeImageProvider()
    try:
        validate_model_request(effective, request)
    except InvalidParameterValueError as exc:
        assert exc.details["max"] == payload["outputs"]["images"]["max"]
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0


@pytest.mark.parametrize(
    ("section", "name", "limit", "expected_error", "details"),
    [
        (
            "inputs",
            "images",
            InputLimit(required=True),
            InvalidParameterValueError,
            {"parameter": "--image", "requested": 0, "min_references": 1},
        ),
        (
            "inputs",
            "prompt",
            InputLimit(supported=False),
            UnsupportedCapabilityError,
            {"parameter": "prompt"},
        ),
        (
            "outputs",
            "images",
            InputLimit(supported=False),
            UnsupportedCapabilityError,
            {"parameter": "max_images"},
        ),
    ],
)
def test_required_and_unsupported_io_view_matches_pre_submit_validation(
    section: str, name: str, limit: InputLimit, expected_error: type[Exception], details: dict
) -> None:
    effective = _effective(_record(**{section: {name: limit}}))
    payload = json.loads(build_model_view(effective).model_dump_json())
    assert payload[section][name]["required"] == limit.required
    assert payload[section][name]["supported"] == limit.supported
    provider = FakeImageProvider()
    request = _request()
    try:
        validate_model_request(effective, request)
    except expected_error as exc:
        assert exc.details == details
        assert PROMPT.text not in str(exc)
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0


def test_multiple_outputs_min_view_matches_pre_submit_validation() -> None:
    effective = _effective(
        _record(capabilities={"multiple_outputs": CapabilityNode(supported=True, min=2, max=4)})
    )
    payload = json.loads(build_model_view(effective).model_dump_json())
    assert payload["capabilities"]["multiple_outputs"]["min"] == 2
    request = _request().model_copy(update={"max_images": 1})
    provider = FakeImageProvider()
    try:
        validate_model_request(effective, request)
    except InvalidParameterValueError as exc:
        assert exc.details["min"] == payload["capabilities"]["multiple_outputs"]["min"]
    else:
        asyncio.run(provider.submit(request))
    assert provider.submit_count == 0


def test_required_parameter_and_string_length_view_match_pre_submit_validation() -> None:
    effective = _effective(
        _record(
            parameters={
                "quality": ParameterSpec(type=ParameterType.STRING, required=True, max_length=4)
            }
        )
    )
    payload = json.loads(build_model_view(effective).model_dump_json())
    assert payload["parameters"]["quality"]["required"] is True
    assert payload["parameters"]["quality"]["default"] is None
    assert payload["parameters"]["quality"]["max_length"] == 4
    provider = FakeImageProvider()
    missing = _request()
    too_long = missing.model_copy(update={"quality": "secret-value"})
    for request, expected in (
        (missing, {"parameter": "quality", "required": True}),
        (too_long, {"parameter": "quality", "length": 12, "max_length": 4}),
    ):
        try:
            validate_model_request(effective, request)
        except InvalidParameterValueError as exc:
            assert exc.details == expected
            assert "secret-value" not in str(exc)
        else:
            asyncio.run(provider.submit(request))
    assert provider.submit_count == 0


def test_help_and_json_render_same_narrowed_values() -> None:
    """Human-help и JSON выводятся из одной view и не расходятся по значениям."""
    binding = _binding(
        remote_model_id="synthetic/narrowed",
        parameters={
            "resolution": ParameterSpec(type=ParameterType.ENUM, values=("1K",), default="1K")
        },
    )
    effective = _effective(_record(binding=binding))
    view = build_model_view(effective)
    help_text = render_model_help(view)

    for value in view.parameters["resolution"].values or ():
        assert value in help_text
    assert "4K" not in help_text
    assert "4K" not in view.model_dump_json()


def test_view_is_pure_json_without_internal_objects() -> None:
    """JSON view содержит только скаляры: enum → строка, кортеж → массив, date → ISO."""
    effective = _effective(
        _record(
            capabilities={"reference_images": CapabilityNode(supported=True, max=4)},
            verification_source="provider_docs",
            checked_at=date(2026, 9, 28),
        )
    )
    view = build_model_view(effective)
    payload = json.loads(view.model_dump_json())

    assert payload["family"] == "image"
    assert payload["status"] == "active"
    assert payload["parameters"]["resolution"]["values"] == ["1K", "2K", "4K"]
    assert payload["capabilities"]["reference_images"]["max"] == 4
    assert payload["provenance"]["checked_at"] == "2026-09-28"
    assert "Path" not in view.model_dump_json()


def test_unknown_limits_stay_null_in_json_and_unknown_in_help() -> None:
    """Неизвестная граница остаётся null/«not documented», а не придуманным числом."""
    effective = _effective(
        _record(
            capabilities={"reference_images": CapabilityNode(supported=True)},
            parameters={"seed": ParameterSpec(type=ParameterType.INTEGER)},
        )
    )
    view = build_model_view(effective)
    payload = json.loads(view.model_dump_json())

    assert payload["capabilities"]["reference_images"]["max"] is None
    assert payload["parameters"]["seed"]["min"] is None
    assert payload["parameters"]["seed"]["max"] is None
    help_text = render_model_help(view)
    assert "max not documented" in help_text or "no documented bound" in help_text


def test_local_webp_processing_not_advertised_as_native_provider_format() -> None:
    """Локальный WebP не появляется как native-возможность модели.

    Модель документирует только provider output `png`/`jpeg`; `--format webp` —
    локальный `final_format` (baseline D08). View не должен показывать `webp` как
    поддержанный моделью, но локальный запрос остаётся валидным.
    """
    effective = _effective(
        _record(
            parameters={
                "output_format": ParameterSpec(
                    type=ParameterType.ENUM, values=("png", "jpeg"), default="png"
                )
            }
        )
    )
    view = build_model_view(effective)
    payload = json.loads(view.model_dump_json())

    assert "webp" not in json.dumps(payload)
    assert "webp" not in render_model_help(view)
    assert payload["parameters"]["output_format"]["values"] == ["png", "jpeg"]

    # Локальная конвертация WebP не проверяется против provider output.
    validated = validate_model_request(
        effective, _request(final_format=FinalFormat.WEBP, resolution=None)
    )
    assert validated.request.final_format is FinalFormat.WEBP


def test_provenance_distinguishes_documented_from_unverified() -> None:
    """`documented` (источник + дата) отличается от `unverified` без провенанса."""
    documented = build_model_view(
        _effective(_record(verification_source="provider_docs", checked_at=date(2026, 9, 28)))
    )
    unverified = build_model_view(_effective(_record()))

    assert documented.provenance.status is ProvenanceStatus.DOCUMENTED
    assert documented.provenance.source == "provider_docs"
    assert documented.provenance.checked_at == date(2026, 9, 28)
    assert unverified.provenance.status is ProvenanceStatus.UNVERIFIED
    assert unverified.provenance.source is None


def test_model_list_is_derived_from_records_without_second_table() -> None:
    """`models list` строится из загруженных записей, без hardcoded списка."""
    summaries = build_model_list(
        [
            _record(model_id="synthetic-b", aliases=("syn-b",)),
            _record(model_id="synthetic-a"),
        ]
    )
    assert [summary.id for summary in summaries] == ["synthetic-a", "synthetic-b"]
    assert summaries[1].aliases == ("syn-b",)
    assert summaries[0].providers == ("polza",)


def test_model_list_status_is_route_specific_and_requires_explicit_provider() -> None:
    """M1: несколько bindings требуют явного provider; общий status не вычисляется."""
    multi = _record(
        bindings={
            "polza": _binding(status=ModelStatus.ACTIVE),
            "vendor": _binding(remote_model_id="vendor/other", status=ModelStatus.DISABLED),
        }
    )
    with pytest.raises(ProviderRequiredError):
        build_model_list([multi])
    polza_summaries = build_model_list([multi], provider_id="polza")
    assert polza_summaries[0].status == "active"
    vendor_summaries = build_model_list([multi], provider_id="vendor")
    assert vendor_summaries[0].status == "disabled"
    # Запись без binding к выбранному provider не попадает в список этого provider.
    assert build_model_list([multi], provider_id="absent") == ()


def test_view_is_route_isolated_for_two_providers_of_one_model() -> None:
    """Route isolation: view и validation каждого provider не смешивают controls."""
    record = _record(
        bindings={
            "polza": _binding(
                parameters={
                    "resolution": ParameterSpec(
                        type=ParameterType.ENUM, values=("1K", "2K"), default="1K"
                    )
                }
            ),
            "vendor": _binding(
                remote_model_id="vendor/other",
                status=ModelStatus.EXPERIMENTAL,
                parameters={"quality": ParameterSpec(type=ParameterType.ENUM, values=("low",))},
            ),
        }
    )
    resolver = ModelResolver([record])
    polza_view = build_model_view(resolver.resolve(record.model_id, "polza"))
    vendor_view = build_model_view(resolver.resolve(record.model_id, "vendor"))

    assert set(polza_view.parameters) == {"resolution"}
    assert set(vendor_view.parameters) == {"quality"}
    assert polza_view.status == "active" and vendor_view.status == "experimental"
    assert polza_view.remote_model_id == "synthetic/remote"
    assert vendor_view.remote_model_id == "vendor/other"
    # Показанный набор совпадает с реально проверяемым на каждом route.
    with pytest.raises(InvalidParameterValueError) as excinfo:
        validate_model_request(
            resolver.resolve(record.model_id, "polza"), _request(resolution="4K")
        )
    assert list(excinfo.value.details["allowed"]) == list(
        polza_view.parameters["resolution"].values
    )
    assert "quality" not in render_model_help(polza_view).split("Parameters:")[1].split("\n\n")[0]


def test_saved_job_survives_removed_registry_record_without_resolver() -> None:
    """Удалённая из Registry модель не ломает чтение сохранённого Job.

    История хранит snapshot `model_id`/`remote_model_id`/provider, поэтому Job
    читается из сохранённого JSON без обращения к Registry. Resolver над пустым
    каталогом (запись удалена) — для сравнения — не может разрешить модель, но
    сериализация Job от него не зависит (`06-model-registry.md`, «Историческая
    воспроизводимость»).
    """
    effective = _effective(_record(model_id="synthetic-removed"))
    request = ImageGenerationRequest(
        provider=ProviderRef(id=effective.provider_id),
        model=ModelRef(id=effective.model_id),
        prompt=PROMPT,
    )
    saved = Job(
        id=7,
        kind=JobKind.IMAGE_GENERATE,
        provider=ProviderRef(id=effective.provider_id),
        model=ModelRef(id=effective.model_id),
        remote_model_id=effective.remote_model_id,
        request=request,
        created_at=CREATED_AT,
    )

    # Пустой Registry после удаления записи: resolver модель не знает.
    with pytest.raises(UnknownModelError):
        ModelResolver([]).resolve("synthetic-removed", "polza")

    # Сохранённый Job читается из snapshot и сохраняет remote_model_id.
    restored = Job.model_validate_json(saved.model_dump_json())
    assert restored.model.id == "synthetic-removed"
    assert restored.remote_model_id == "synthetic/remote"
    assert restored.request.model.id == "synthetic-removed"
