"""Единая pure-политика скалярных usage-метрик.

Владелец точного перечня известных числовых metric-имён и правил их
типобезопасного сохранения/вывода (карточка L1). Один и тот же helper
используется application до persistence (`_with_result`) и presentation при
выводе Job, включая legacy decimal round-trip; два расходящихся фильтра не
создаются. Модуль сам не импортирует application/presentation, CLI, storage,
transport или logger: это листовая политика, на которую опираются остальные.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

# Точный перечень известных целочисленных token-метрик. Источник — реально
# поддержанные adapter contracts: Polza Media v1 возвращает input/output/total
# (подтверждено live-пробами R0, jobs 193/194); reasoning/cached добавлены
# текущим изменением L1. Это НЕ blanket-разрешение любых имён с суффиксом
# `_tokens`: неизвестное имя не становится безопасным от одного совпадения.
INT_METRIC_KEYS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
    "cached_tokens",
)

# Известные дробные метрики: фактическая стоимость Polza Media v1 и её alias.
# Существующий JSON-контракт истории хранит их Decimal-строкой; вывод старых
# Job разрешает конечную decimal-строку только для этого явного перечня и
# сохраняет точную строковую форму без float.
DECIMAL_METRIC_KEYS: tuple[str, ...] = ("cost_rub", "cost")

KNOWN_METRIC_KEYS: tuple[str, ...] = (*INT_METRIC_KEYS, *DECIMAL_METRIC_KEYS)

# Части имён, которые не могут быть безопасными metric-именами даже при
# числовом значении. Список сознательно зеркалит `logging.SENSITIVE_KEY_PARTS`,
# но не импортирует его: политика метрик не зависит от diagnostics-модуля.
_CREDENTIAL_NAME_PARTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "authorization",
    "bearer",
    "cookie",
    "credential",
    "password",
    "secret",
    "token",
)

# Machine-key: строчное имя полей provider-ответа, пригодное для сохранения.
_MACHINE_METRIC_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")


def is_credential_like_metric_name(key: str) -> bool:
    """Имя похоже на credential-ключ — метрикой не считается никогда."""
    normalized = key.lower().replace("-", "_")
    return any(part in normalized for part in _CREDENTIAL_NAME_PARTS)


def _finite_decimal_string(value: str) -> Decimal | None:
    """Разобрать конечную decimal-строку или вернуть None.

    Допустима любая форма, которую читает `Decimal` (включая экспоненту
    legacy-записи вида `1E+3`), если значение конечно. Разбор нужен только для
    проверки конечности; наружу уходит исходная строка в точной форме, без
    float-преобразования.
    """
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def sanitize_usage_metrics(raw: Mapping[str, object]) -> dict[str, object]:
    """Отфильтровать `usage.raw` до плоских безопасных скаляров.

    Сохраняются уже разрешённые плоские безопасные числовые значения и `null`
    с machine-именем; известные int-метрики — строго `int` (bool/строка/float
    отсекаются); известные decimal-метрики — конечный `Decimal`, `int` или
    конечная decimal-строка точной формы. Известные имена проверяются раньше
    credential-фильтра: только точное совпадение с перечнем делает счётчик
    безопасным, а неизвестное имя с суффиксом `_tokens` или числом — нет.
    Отвергаются non-finite float, произвольные строки, nested
    request/response bodies, base64, headers и любые credential-подобные
    имена. Ключи `cost`/`cost_rub` — единственные имена, для которых допустима
    decimal-строка: произвольный token/credential ключ строкой не проходит.
    """
    safe: dict[str, object] = {}
    for key, value in dict(raw).items():
        if not isinstance(key, str) or _MACHINE_METRIC_KEY.fullmatch(key) is None:
            continue
        if key in INT_METRIC_KEYS:
            if value is None or type(value) is int:
                safe[key] = value
            continue
        if key in DECIMAL_METRIC_KEYS:
            if value is None or type(value) is int:
                safe[key] = value
            elif isinstance(value, Decimal) and value.is_finite():
                safe[key] = value
            elif isinstance(value, str) and _finite_decimal_string(value) is not None:
                safe[key] = value
            continue
        if is_credential_like_metric_name(key):
            continue
        if value is None or type(value) in (int, bool):
            safe[key] = value
        elif type(value) is float:
            if math.isfinite(value):
                safe[key] = value
        elif isinstance(value, Decimal) and value.is_finite():
            safe[key] = value
    return safe
