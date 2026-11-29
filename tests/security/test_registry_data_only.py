"""Строгий data-only загрузчик Model Registry не исполняет Python-конструкторы.

Проверяется именно безопасность разбора YAML: явные теги `!!python/...`,
`%TAG`-директивы и попытки исполнить callable отклоняются типизированной ошибкой
до построения объектов (`docs/plans/README.md`, E03; тест
`tests/security/test_registry_data_only.py`).

Fixtures синтетические: они не объявляют ни одной реальной модели, API ID или
лимита.
"""

from __future__ import annotations

import pytest

from aimedia.registry import UnsafeYamlTagError, builtin_registry_dir, parse_model_record
from aimedia.registry.errors import DuplicateYamlKeyError, InvalidRegistryFileError

# Production-записи refresh-new5 (каталог Polza 2026-11-29): их YAML-тексты обязаны
# оставаться data-only документами без явных тегов и директив.
REFRESH_NEW5_FILES = (
    "seedream-5-5.yaml",
    "qwen-image-3.yaml",
    "qwen-image-3-pro.yaml",
    "flux-3-image.yaml",
    "flux-3-image-klein.yaml",
)


def test_python_object_apply_tag_is_rejected() -> None:
    """`!!python/object/apply` не исполняется и распознаётся как запрещённый тег."""
    text = "schema_version: 1\nid: ok\nevil: !!python/object/apply:os.system ['echo hi']\n"
    with pytest.raises(UnsafeYamlTagError) as excinfo:
        parse_model_record(text)
    assert "python/object/apply" in excinfo.value.tag
    assert excinfo.value.code == "UNSAFE_YAML_TAG"


def test_python_name_tag_is_rejected() -> None:
    """`!!python/name` (импорт callable без вызова) тоже запрещён."""
    text = "schema_version: 1\nid: ok\nhandler: !!python/name:os.system\n"
    with pytest.raises(UnsafeYamlTagError):
        parse_model_record(text)


@pytest.mark.parametrize(
    "tag",
    ["!!omap", "!!set", "!!binary", "!!pairs"],
)
def test_non_scalar_core_tags_are_rejected(tag: str) -> None:
    """Разрешены только скаляры/seq/map ядра: агрегатные теги не принимаются."""
    text = f"schema_version: 1\nid: ok\nvalue: {tag} [a, b]\n"
    with pytest.raises(UnsafeYamlTagError):
        parse_model_record(text)


def test_tag_directive_is_rejected() -> None:
    """`%TAG` позволяет подменить префикс и обойти allowlist, поэтому запрещён."""
    text = "%TAG !e! tag:example.com,2020:\n---\nschema_version: 1\nid: ok\nv: !e!thing x\n"
    with pytest.raises(UnsafeYamlTagError):
        parse_model_record(text)


def test_duplicate_yaml_key_is_rejected() -> None:
    """Один ключ дважды в одном mapping — явная ошибка, а не последнее значение."""
    text = "schema_version: 1\nid: a\nname: First\nname: Second\nfamily: image\nstatus: active\n"
    with pytest.raises(DuplicateYamlKeyError) as excinfo:
        parse_model_record(text)
    assert excinfo.value.key == "name"
    assert excinfo.value.code == "DUPLICATE_YAML_KEY"


def test_nested_duplicate_key_is_rejected() -> None:
    """Дубликат внутри вложенного mapping также обнаруживается."""
    text = (
        "schema_version: 1\n"
        "id: a\n"
        "name: A\n"
        "family: image\n"
        "status: active\n"
        "inputs:\n"
        "  images:\n"
        "    max: 4\n"
        "    max: 2\n"
    )
    with pytest.raises(DuplicateYamlKeyError):
        parse_model_record(text)


def test_multiple_documents_are_rejected() -> None:
    """Один файл — одна модель: второй документ отклоняется."""
    text = (
        "schema_version: 1\nid: a\nname: A\nfamily: image\nstatus: active\n"
        "---\n"
        "schema_version: 1\nid: b\nname: B\nfamily: image\nstatus: active\n"
    )
    with pytest.raises(InvalidRegistryFileError):
        parse_model_record(text)


@pytest.mark.parametrize("second_document", ["---\n", "---\nnull\n"])
def test_empty_second_document_is_rejected(second_document: str) -> None:
    text = "schema_version: 1\nid: a\nname: A\nfamily: image\nstatus: active\n"
    text += second_document
    with pytest.raises(InvalidRegistryFileError, match="один документ, найдено 2") as excinfo:
        parse_model_record(text)
    assert excinfo.value.code == "INVALID_REGISTRY_FILE"


def test_non_mapping_document_is_rejected() -> None:
    """Документ-список не является записью Registry."""
    with pytest.raises(InvalidRegistryFileError):
        parse_model_record("- schema_version\n- 1\n")


def test_safe_scalar_tags_still_load() -> None:
    """Allowlist не ломает обычный data-only документ."""
    text = (
        "schema_version: 1\n"
        "id: synthetic-one\n"
        "name: Synthetic One\n"
        "family: image\n"
        "status: active\n"
        "capabilities:\n"
        "  text_to_image: true\n"
    )
    record = parse_model_record(text)
    assert record.model_id == "synthetic-one"


def test_python_object_apply_tag_is_rejected_in_schema_v2() -> None:
    """Data-only режим одинаково строг для schema v2 (M1)."""
    text = (
        "schema_version: 2\nid: ok\nname: N\nfamily: image\n"
        "evil: !!python/object/apply:os.system ['echo hi']\n"
    )
    with pytest.raises(UnsafeYamlTagError) as excinfo:
        parse_model_record(text)
    assert excinfo.value.code == "UNSAFE_YAML_TAG"


@pytest.mark.parametrize("tag", ["!!omap", "!!set", "!!binary"])
def test_non_scalar_core_tags_are_rejected_in_schema_v2(tag: str) -> None:
    text = f"schema_version: 2\nid: ok\nname: N\nfamily: image\nvalue: {tag} [a, b]\n"
    with pytest.raises(UnsafeYamlTagError):
        parse_model_record(text)


def test_duplicate_key_and_tag_directive_are_rejected_in_schema_v2() -> None:
    with pytest.raises(DuplicateYamlKeyError):
        parse_model_record("schema_version: 2\nid: a\nname: First\nname: Second\nfamily: image\n")
    with pytest.raises(UnsafeYamlTagError):
        parse_model_record(
            "%TAG !e! tag:example.com,2020:\n---\n"
            "schema_version: 2\nid: ok\nname: N\nfamily: image\nv: !e!thing x\n"
        )


def test_refresh_new5_production_files_are_data_only_documents() -> None:
    """Новые файлы каталога 2026-11-29 — data-only: без `!!`-тегов и `%TAG`-директив."""
    for name in REFRESH_NEW5_FILES:
        text = (builtin_registry_dir() / name).read_text(encoding="utf-8")
        assert "!!" not in text and "%TAG" not in text
        record = parse_model_record(text)
        assert record.model_id == name.removesuffix(".yaml")
        assert set(record.providers) == {"polza"}
