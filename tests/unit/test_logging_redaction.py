"""Canary-проверки редакции секретов в диагностике.

Один тестовый секрет помещается в сообщение события, во вложенные `details` и в
форматируемое исключение. Проверяется, что он не появляется ни в одном канале:
ни в записи события, ни в stdlib-логе, ни в stdout.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from aimedia.cli.runtime import emit
from aimedia.domain.costs import Usage
from aimedia.domain.errors import JobError
from aimedia.domain.inputs import CompiledPrompt
from aimedia.domain.job import Job
from aimedia.domain.refs import ModelRef, ProviderRef
from aimedia.domain.requests import ImageGenerationRequest, JobKind
from aimedia.logging import (
    REDACTED,
    EventLogger,
    RedactingFilter,
    configure_diagnostics,
    correlation,
    format_exc_info,
    format_exception,
    redact,
    redact_text,
)
from aimedia.presentation import (
    PublicDocument,
    public_error_view,
    public_job_view,
    public_usage_view,
)
from aimedia.usage_metrics import sanitize_usage_metrics

# Намеренный тестовый «секрет». Значение синтетическое и не является реальным
# ключом; оно служит только целью редакции.
CANARY_SECRET = "sk-canary-0123456789abcdef"


def _events(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


def test_redact_text_removes_known_secret() -> None:
    assert CANARY_SECRET not in redact_text(f"prefix {CANARY_SECRET} suffix", (CANARY_SECRET,))
    assert REDACTED in redact_text(f"prefix {CANARY_SECRET}", (CANARY_SECRET,))


def test_redact_removes_sensitive_keys_recursively() -> None:
    value = {"nested": {"deep": [{"api_key": "x", "token": "y", "note": "keep"}]}}
    result = redact(value)
    assert result["nested"]["deep"][0]["api_key"] == REDACTED
    assert result["nested"]["deep"][0]["token"] == REDACTED
    assert result["nested"]["deep"][0]["note"] == "keep"


def test_numeric_usage_counters_pass_narrow_redaction_exception() -> None:
    """Точные int-счётчики usage проходят; строки и соседние credentials — нет.

    Узкое исключение: точное имя `input_tokens`/`output_tokens`/`total_tokens`
    и строго `int`. Это не blanket-разрешение полей со словом `token`.
    """
    value = {
        "input_tokens": 25,
        "output_tokens": 664,
        "total_tokens": 689,
        "input_tokens_str": "sk-not-a-real-key",
        "api_token": "sk-not-a-real-key",
        "access_token": "sk-not-a-real-key",
        "token": "sk-not-a-real-key",
        "nested": {"input_tokens": True, "output_tokens": 1.5},
    }
    result = redact(value)
    assert result["input_tokens"] == 25
    assert result["output_tokens"] == 664
    assert result["total_tokens"] == 689
    assert result["input_tokens_str"] == REDACTED
    assert result["api_token"] == REDACTED
    assert result["access_token"] == REDACTED
    assert result["token"] == REDACTED
    # bool/float под именем счётчика — не проверенная числовая метрика.
    assert result["nested"]["input_tokens"] == REDACTED
    assert result["nested"]["output_tokens"] == REDACTED


def test_usage_counters_survive_event_details_and_stdlib_args() -> None:
    """Счётчики проходят и в запись события, и в `record.args` stdlib-логгера."""
    stream = io.StringIO()
    logger = EventLogger(stream=stream)
    record = logger.event("usage_probe", details={"usage": {"input_tokens": 25, "api_token": "x"}})
    assert record["details"]["usage"]["input_tokens"] == 25
    assert record["details"]["usage"]["api_token"] == REDACTED
    stdlib_logger = logging.getLogger("aimedia.redaction_probe")
    handler = logging.StreamHandler(io.StringIO())
    handler.addFilter(RedactingFilter())
    stdlib_logger.addHandler(handler)
    stdlib_logger.setLevel(logging.DEBUG)
    stdlib_logger.info("counters %s", {"total_tokens": 689, "bearer": "x"})
    written = handler.stream.getvalue()
    assert "689" in written and REDACTED in written


def test_format_exception_redacts_canary() -> None:
    try:
        raise RuntimeError(f"boom {CANARY_SECRET}")
    except RuntimeError as exc:
        formatted = format_exception(exc, (CANARY_SECRET,))
    assert CANARY_SECRET not in formatted
    assert REDACTED in formatted


def test_canary_absent_from_message_details_and_exception() -> None:
    """Сквозная проверка всех внутренних поверхностей одной записи события."""
    stream = io.StringIO()
    logger = EventLogger(stream=stream, secrets=(CANARY_SECRET,))
    record = logger.event(
        "canary",
        details={
            "message": f"provider said {CANARY_SECRET}",
            "nested": {"list": [{"secret": CANARY_SECRET}]},
            "authorization": f"Bearer {CANARY_SECRET}",
        },
    )
    try:
        raise ValueError(f"inner {CANARY_SECRET}")
    except ValueError as exc:
        logger.event("canary_error", details={"outer": {"inner": CANARY_SECRET}}, exc=exc)

    written = stream.getvalue()
    assert CANARY_SECRET not in written
    assert CANARY_SECRET not in json.dumps(record, ensure_ascii=False)
    assert REDACTED in written


def test_canary_absent_from_stdlib_logging() -> None:
    stream = io.StringIO()
    configure_diagnostics(level="DEBUG", secrets=(CANARY_SECRET,), stream=stream)
    logging.getLogger("aimedia.test").error("token=%s", CANARY_SECRET)
    assert CANARY_SECRET not in stream.getvalue()
    assert REDACTED in stream.getvalue()


def test_format_exc_info_redacts_nested_chain() -> None:
    """Форматирование `sys.exc_info()` удаляет секрет из вложенной цепочки причин."""
    try:
        try:
            raise RuntimeError(f"inner {CANARY_SECRET}")
        except RuntimeError as inner:
            raise ValueError(f"outer {CANARY_SECRET}") from inner
    except ValueError:
        import sys

        formatted = format_exc_info(sys.exc_info(), (CANARY_SECRET,))
    assert CANARY_SECRET not in formatted
    # Оба звена цепочки (`inner` и `outer`) прошли редакцию.
    assert formatted.count(REDACTED) == 2


def test_canary_absent_from_stdlib_exc_info() -> None:
    """`Logger.exception`/`exc_info=True` не обходит фильтр редакции.

    Регрессия: `Formatter` строит трассировку после фильтра, поэтому сырой
    `record.exc_info` утёк бы в stderr. Проверяются оба звена вложенной цепочки и
    аргументы сообщения.
    """
    stream = io.StringIO()
    configure_diagnostics(level="DEBUG", secrets=(CANARY_SECRET,), stream=stream)
    logger = logging.getLogger("aimedia.test.exc")
    try:
        try:
            raise RuntimeError(f"inner {CANARY_SECRET}")
        except RuntimeError as inner:
            raise ValueError(f"outer {CANARY_SECRET}") from inner
    except ValueError:
        logger.exception("command failed: token=%s", CANARY_SECRET)

    written = stream.getvalue()
    assert CANARY_SECRET not in written
    assert written.count(REDACTED) == 3
    assert "Traceback (most recent call last)" in written


def test_canary_absent_from_stdlib_exc_info_explicit() -> None:
    """Явный `exc_info=<tuple>` также редактируется до форматирования."""
    stream = io.StringIO()
    configure_diagnostics(level="DEBUG", secrets=(CANARY_SECRET,), stream=stream)
    logger = logging.getLogger("aimedia.test.exc_tuple")
    try:
        raise KeyError(f"missing {CANARY_SECRET}")
    except KeyError:
        import sys

        logger.error("lookup failed", exc_info=sys.exc_info())
    assert CANARY_SECRET not in stream.getvalue()
    assert REDACTED in stream.getvalue()


def test_stdlib_stack_info_is_redacted() -> None:
    """Текст `stack_info` тоже не остаётся сырым в записи."""
    record = logging.LogRecord(
        name="aimedia.test.stack",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="context",
        args=(),
        exc_info=None,
    )
    record.stack_info = f"frame {CANARY_SECRET}"
    assert RedactingFilter((CANARY_SECRET,)).filter(record) is True
    assert CANARY_SECRET not in str(record.stack_info)
    assert REDACTED in str(record.stack_info)


def test_logger_never_writes_to_stdout(capsysbinary: pytest.CaptureFixture[bytes]) -> None:
    """Диагностика уходит в переданный поток, а не в stdout."""
    stream = io.StringIO()
    logger = EventLogger(stream=stream)
    logger.event("channel_check", details={"ok": True})
    captured = capsysbinary.readouterr()
    assert captured.out == b""
    assert "channel_check" in stream.getvalue()


def test_min_level_suppresses_lower_priority_events() -> None:
    stream = io.StringIO()
    logger = EventLogger(stream=stream, min_level="WARNING")
    logger.event("debug_event", level="DEBUG")
    logger.event("warn_event", level="WARNING")
    events = _events(stream)
    assert [event["event"] for event in events] == ["warn_event"]


def test_event_returns_record_even_when_level_suppressed() -> None:
    logger = EventLogger(stream=io.StringIO(), min_level="ERROR")
    record = logger.event("suppressed")
    assert record["event"] == "suppressed"


def test_config_loaded_reports_only_source_names() -> None:
    """`config_loaded` не содержит значений настроек, путей или секрета."""
    stream = io.StringIO()
    logger = EventLogger(stream=stream, secrets=(CANARY_SECRET,))
    logger.config_loaded(("cli", "config", "env", "default"))
    event = _events(stream)[0]
    assert event["details"] == {"sources": ["cli", "config", "env", "default"]}
    assert CANARY_SECRET not in stream.getvalue()


def test_correlation_is_isolated_between_contexts() -> None:
    stream = io.StringIO()
    logger = EventLogger(stream=stream)
    with correlation(job_id="job-a"):
        logger.event("first")
    logger.event("second")
    first, second = _events(stream)
    assert first["job_id"] == "job-a"
    assert "job_id" not in second


def test_child_logger_extends_correlation_without_mutation() -> None:
    parent = EventLogger(stream=io.StringIO())
    child = parent.child(job_id="job-1")
    assert parent.context.job_id is None
    assert child.context.job_id == "job-1"


# --- Структурная редакция URL: значения НЕ переданы в `secrets` ---
# Значения ниже намеренно не регистрируются как секреты: они проверяют, что
# редакция работает по структуре, а не только по известной подстроке.
_SIGNED_URL = (
    "https://user:unknown-password@example.org/path?X-Amz-Signature=unknown-signature&size=1024"
)


def test_url_userinfo_and_signed_query_redacted_without_secrets() -> None:
    """userinfo и signed query-токен удаляются при `secrets=()`.

    Регрессия P1: раньше без известного секрета URL оставался как есть.
    """
    result = redact_text(_SIGNED_URL)
    assert "unknown-password" not in result
    assert "unknown-signature" not in result
    assert result == ("https://[REDACTED]@example.org/path?X-Amz-Signature=[REDACTED]&size=1024")


def test_url_safe_parts_preserved() -> None:
    """Хост, путь и безопасные параметры не теряются."""
    result = redact_text("see https://cdn.example.org/img/cat.png?w=64&h=64 for details")
    assert "https://cdn.example.org/img/cat.png?w=64&h=64" in result


def test_url_common_signed_variants_redacted() -> None:
    """Распространённые signed URL variants редактируются по имени ключа."""
    cases = [
        "https://bucket.example.org/k?X-Amz-Credential=AKIAUNKNOWN",
        "https://bucket.example.org/k?X-Amz-Security-Token=unknown-token",
        "https://storage.example.org/k?X-Goog-Signature=unknown-sig",
        "https://cdn.example.org/k?Signature=unknown",
        "https://cdn.example.org/k?policy=unknown-policy",
    ]
    for url in cases:
        result = redact_text(url)
        assert "unknown" not in result, url
        assert REDACTED in result, url


def test_url_non_sensitive_query_kept() -> None:
    """Нечувствительные параметры и короткие имена вне списка сохраняются."""
    result = redact_text("https://example.org/p?size=1024&format=webp&sig=short")
    assert "size=1024" in result
    assert "format=webp" in result
    # `sig` — точное имя Azure SAS-подписи, поэтому оно редактируется.
    assert "sig=short" not in result
    assert "sig=[REDACTED]" in result


def test_url_trailing_punctuation_preserved() -> None:
    """Точка/запятая конца предложения не съедается редакцией."""
    result = redact_text(f"url {_SIGNED_URL}.")
    assert result.endswith(".")
    assert "size=1024." in result
    assert "unknown-signature" not in result


def test_url_redacted_in_exception_without_secrets() -> None:
    """Signed URL внутри трассировки исключения удаляется без known secrets."""
    try:
        raise RuntimeError(f"fetch failed for {_SIGNED_URL}")
    except RuntimeError as exc:
        formatted = format_exception(exc)
    assert "unknown-password" not in formatted
    assert "unknown-signature" not in formatted
    assert "example.org" in formatted


def test_url_redacted_in_nested_details_without_secrets() -> None:
    """URL внутри вложенных `details` редактируется на сквозном пути события."""
    stream = io.StringIO()
    logger = EventLogger(stream=stream)
    record = logger.event(
        "fetch",
        details={"request": {"urls": [_SIGNED_URL], "message": f"got {_SIGNED_URL}"}},
    )
    serialized = json.dumps(record, ensure_ascii=False)
    assert "unknown-password" not in serialized
    assert "unknown-signature" not in serialized
    assert "unknown-password" not in stream.getvalue()
    assert "unknown-signature" not in stream.getvalue()
    assert "example.org" in serialized


def test_stdlib_signed_url_redacted_without_secrets() -> None:
    """stdlib-логирование без registered secrets не пропускает signed URL."""
    stream = io.StringIO()
    configure_diagnostics(level="DEBUG", stream=stream)
    logging.getLogger("aimedia.test.url").error("provider url: %s", _SIGNED_URL)
    written = stream.getvalue()
    assert "unknown-password" not in written
    assert "unknown-signature" not in written


def test_relative_path_without_scheme_not_mistaken_for_url() -> None:
    """Относительный путь без `scheme://` не считается URL и не искажается."""
    text = "/v1/images?token=still-here"
    assert redact_text(text) == text


def test_url_fragment_sensitive_token_redacted() -> None:
    """Чувствительный параметр в `#fragment` тоже редактируется (OAuth implicit)."""
    result = redact_text("https://app.example.org/cb#access_token=unknown-token&state=abc")
    assert "unknown-token" not in result
    assert "access_token=[REDACTED]" in result
    assert "state=abc" in result
    assert "app.example.org/cb" in result


# --- Percent-encoded имена query-ключей ---
# Имя ключа проверяется после одного слоя decoding, иначе подпись уходит сырой
# при `secrets=()`. Значения намеренно не секреты — проверяется структура.


def test_url_percent_encoded_query_key_redacted_without_secrets() -> None:
    """`%73ig` декодируется в `sig` и редактируется при `secrets=()`."""
    result = redact_text("https://cdn.example.org/p?%73ig=unknown-signature&size=1024")
    assert "unknown-signature" not in result
    # Исходное написание имени и безопасное значение сохраняются.
    assert result == "https://cdn.example.org/p?%73ig=[REDACTED]&size=1024"


def test_url_percent_encoded_token_key_redacted_without_secrets() -> None:
    """`to%6Ben` декодируется в `token` и редактируется без known secrets."""
    result = redact_text("https://example.org/p?to%6Ben=unknown-value&w=64")
    assert "unknown-value" not in result
    assert result == "https://example.org/p?to%6Ben=[REDACTED]&w=64"


def test_url_percent_encoded_signed_variant_redacted_without_secrets() -> None:
    """Mixed-case `X%2DAmz%2DSignature` декодируется и попадает в signed variants."""
    result = redact_text("https://bucket.example.org/k?X%2DAmz%2DSignature=unknown-sig&part=1")
    assert "unknown-sig" not in result
    assert result == "https://bucket.example.org/k?X%2DAmz%2DSignature=[REDACTED]&part=1"


def test_url_plus_encoded_sensitive_key_redacted_without_secrets() -> None:
    """`+` в имени разбирается как пробел: `api+key` → `api key` содержит `api_key`."""
    result = redact_text("https://example.org/p?api+key=unknown-key&w=64")
    assert "unknown-key" not in result
    assert result == "https://example.org/p?api+key=[REDACTED]&w=64"


def test_url_percent_encoded_safe_key_kept() -> None:
    """Percent-encoded нечувствительный ключ и значение не искажаются."""
    result = redact_text("https://example.org/p?si%7Ae=1024&format=webp")
    assert result == "https://example.org/p?si%7Ae=1024&format=webp"


def test_url_percent_encoded_key_redacted_in_nested_details_without_secrets() -> None:
    """Encoded подпись редактируется на сквозном пути EventLogger с `secrets=()`."""
    stream = io.StringIO()
    logger = EventLogger(stream=stream)
    encoded_url = "https://cdn.example.org/p?%73ig=unknown-signature&size=1024"
    record = logger.event("fetch", details={"request": {"url": encoded_url}})
    serialized = json.dumps(record, ensure_ascii=False)
    assert "unknown-signature" not in serialized
    assert "unknown-signature" not in stream.getvalue()
    assert "%73ig=[REDACTED]" in serialized


def test_url_percent_encoded_key_redacted_in_exception_without_secrets() -> None:
    """Encoded подпись в трассировке исключения удаляется без known secrets."""
    encoded_url = "https://cdn.example.org/p?%73ig=unknown-signature&size=1024"
    try:
        raise RuntimeError(f"fetch failed for {encoded_url}")
    except RuntimeError as exc:
        formatted = format_exception(exc)
    assert "unknown-signature" not in formatted
    assert "cdn.example.org" in formatted


def test_stdlib_percent_encoded_signed_url_redacted_without_secrets() -> None:
    """stdlib-логирование не пропускает encoded signed URL без registered secrets."""
    stream = io.StringIO()
    configure_diagnostics(level="DEBUG", stream=stream)
    encoded_url = "https://cdn.example.org/p?%73ig=unknown-signature&size=1024"
    logging.getLogger("aimedia.test.url.encoded").error("provider url: %s", encoded_url)
    written = stream.getvalue()
    assert "unknown-signature" not in written


# --- Карточка L1: политика usage_metrics и публичная проекция ---


def test_reasoning_and_cached_int_counters_pass_narrow_seam() -> None:
    """reasoning/cached входят в точный перечень; соседние credentials — нет."""
    value = {
        "reasoning_tokens": 7,
        "cached_tokens": 0,
        "api_token": "sk-not-a-real-key",
        "access_token": "sk-not-a-real-key",
        "api_key": "sk-not-a-real-key",
        "reasoning_tokens_str": "sk-not-a-real-key",
    }
    result = redact(value)
    assert result["reasoning_tokens"] == 7 and type(result["reasoning_tokens"]) is int
    assert result["cached_tokens"] == 0 and type(result["cached_tokens"]) is int
    assert result["api_token"] == REDACTED
    assert result["access_token"] == REDACTED
    assert result["api_key"] == REDACTED
    assert result["reasoning_tokens_str"] == REDACTED


def test_non_int_metric_values_do_not_pass_seam() -> None:
    """Строка/bool/float под известным именем счётчика — не проверенная метрика."""
    value = {"reasoning_tokens": "7", "cached_tokens": True, "input_tokens": 1.5}
    result = redact(value)
    assert result["reasoning_tokens"] == REDACTED
    assert result["cached_tokens"] == REDACTED
    assert result["input_tokens"] == REDACTED


def test_sanitize_keeps_known_counters_and_drops_unsafe_neighbors() -> None:
    raw = {
        "input_tokens": 17,
        "output_tokens": 0,
        "total_tokens": None,
        "reasoning_tokens": 7,
        "cached_tokens": 0,
        "api_token": 123456,
        "access_token": "sk-not-a-real-key",
        "weird_tokens": 5,
        "body": "opaque-provider-body",
        "nested": {"input_tokens": 1},
        "Base64": "not-a-lowercase-machine-key",
    }
    assert sanitize_usage_metrics(raw) == {
        "input_tokens": 17,
        "output_tokens": 0,
        "total_tokens": None,
        "reasoning_tokens": 7,
        "cached_tokens": 0,
    }


def test_sanitize_rejects_non_finite_and_malformed_metric_values() -> None:
    raw = {
        "ratio": float("inf"),
        "progress": float("nan"),
        "reasoning_tokens": "7",
        "cached_tokens": True,
        "input_tokens": 1.5,
        "cost_rub": "nan",
        "cost": "Infinity",
        "plain_text": "not-a-number",
    }
    assert sanitize_usage_metrics(raw) == {}


def test_sanitize_preserves_flat_safe_numerics_and_null() -> None:
    raw = {
        "images": 2,
        "output_units": 1,
        "warning_count": 0,
        "prepared": True,
        "empty": None,
        "amount": Decimal("2.5"),
    }
    assert sanitize_usage_metrics(raw) == raw


def test_sanitize_keeps_legacy_decimal_string_in_exact_form() -> None:
    """Decimal-строка допустима только для явно перечисленных decimal-метрик."""
    raw = {
        "cost": "2.35299542",
        "cost_rub": "1E+3",
        "api_token": "2.35299542",
        "images_text": "2.35299542",
    }
    safe = sanitize_usage_metrics(raw)
    assert safe == {"cost": "2.35299542", "cost_rub": "1E+3"}
    assert type(safe["cost"]) is str and type(safe["cost_rub"]) is str


def test_public_usage_view_keeps_zero_null_and_reasoning_distinct() -> None:
    usage = Usage(
        input_tokens=17,
        output_tokens=0,
        raw={
            "input_tokens": 17,
            "output_tokens": 0,
            "reasoning_tokens": 7,
            "cached_tokens": None,
            "api_token": CANARY_SECRET,
        },
    )
    view = public_usage_view(usage)
    assert view is not None
    assert view["input_tokens"] == 17 and type(view["input_tokens"]) is int
    assert view["output_tokens"] == 0 and type(view["output_tokens"]) is int
    # Неизвестное значение (null) не подменяется нулём и наоборот.
    assert view["total_tokens"] is None
    assert view["raw"]["reasoning_tokens"] == 7 and type(view["raw"]["reasoning_tokens"]) is int
    assert view["raw"]["cached_tokens"] is None
    assert "api_token" not in view["raw"]


def test_public_usage_view_preserves_legacy_decimal_without_float() -> None:
    """Legacy decimal-метрика выходит точной строковой формой, сосед — не выходит."""
    usage = Usage(raw={"cost": "2.35299542", "cost_rub": "2.35299542", "api_key": CANARY_SECRET})
    view = public_usage_view(usage)
    assert view is not None
    assert view["raw"] == {"cost": "2.35299542", "cost_rub": "2.35299542"}
    assert type(view["raw"]["cost_rub"]) is str


def test_public_usage_view_of_none_stays_none() -> None:
    assert public_usage_view(None) is None


def test_public_error_view_redacts_credential_keys_and_signed_urls() -> None:
    error = JobError(
        code="PROVIDER_ERROR",
        message=f"failed for {_SIGNED_URL}",
        details={"api_key": CANARY_SECRET, "http_status": 503},
    )
    view = public_error_view(error)
    serialized = json.dumps(view, ensure_ascii=False)
    assert view["details"]["api_key"] == REDACTED
    assert view["details"]["http_status"] == 503
    assert "unknown-password" not in serialized
    assert "unknown-signature" not in serialized


def test_public_job_view_projects_usage_and_keeps_prompt_visible() -> None:
    job = Job(
        kind=JobKind.IMAGE_GENERATE,
        provider=ProviderRef(id="polza"),
        model=ModelRef(id="synthetic-image"),
        request=ImageGenerationRequest(
            provider=ProviderRef(id="polza"),
            model=ModelRef(id="synthetic-image"),
            prompt=CompiledPrompt(text="draw a cat", source_count=1),
            images=[],
        ),
        created_at=datetime(2026, 10, 3, tzinfo=UTC),
        usage=Usage(
            input_tokens=17,
            output_tokens=0,
            raw={"reasoning_tokens": 7, "api_token": CANARY_SECRET},
        ),
    )
    view = public_job_view(job)
    assert isinstance(view, PublicDocument)
    assert view["usage"]["input_tokens"] == 17 and type(view["usage"]["input_tokens"]) is int
    assert view["usage"]["raw"]["reasoning_tokens"] == 7
    assert "api_token" not in view["usage"]["raw"]
    # Сознательно сохранённый пользовательский prompt остаётся функцией show.
    assert view["request"]["prompt"]["text"] == "draw a cat"
    assert view["status"] == "created"


def test_emit_keeps_blanket_redaction_for_plain_containers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Маркер не duck-typed: plain dict/список остаются под blanket-редакцией.

    `PublicDocument` ставит только `aimedia.presentation`; произвольный словарь
    или список словарей не получает blanket-разрешения token-полей и проходит
    ту же редакцию, что и раньше (карточка L1).
    """
    emit({"api_token": CANARY_SECRET, "input_tokens_str": 25, "note": "keep"}, as_json=True)
    first = json.loads(capsys.readouterr().out)
    emit([{"api_token": CANARY_SECRET, "bearer": CANARY_SECRET}], as_json=True)
    second = json.loads(capsys.readouterr().out)
    assert first["data"]["api_token"] == REDACTED
    assert first["data"]["input_tokens_str"] == REDACTED
    assert first["data"]["note"] == "keep"
    assert second["data"][0]["api_token"] == REDACTED
    assert second["data"][0]["bearer"] == REDACTED
    assert CANARY_SECRET not in capsys.readouterr().out
