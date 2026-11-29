"""Небольшие чистые публичные проекции DTO для CLI и bootstrap.

Единый presentation owner публичного Job (карточка L1): документ строится из
валидированного `Job`, его usage — из `Usage`. Разрешённые числовые поля
получают явную типизированную проекцию через `usage_metrics`; произвольные
ветви request/metadata/error проходят прежнюю консервативную
credential/URL-редакцию `logging.redact`. Модуль без сети, БД и логирования;
bootstrap не импортирует CLI, а чтение/запись истории остаются в
storage/application.
"""

from __future__ import annotations

from typing import cast

from aimedia.domain.costs import Usage
from aimedia.domain.errors import JobError
from aimedia.domain.job import Job
from aimedia.logging import redact
from aimedia.usage_metrics import sanitize_usage_metrics


class PublicDocument(dict[str, object]):
    """Маркер уже спроецированного публичного документа.

    `cli.runtime.emit` не применяет к этому документу повторную blanket-редакцию:
    числовые поля уже прошли типизированную проекцию, а произвольные ветви —
    консервативную редакцию. Это не разрешение для произвольного словаря:
    документ создают только функции этого модуля.
    """


def public_usage_view(usage: Usage | None) -> dict[str, object] | None:
    """Типизированная проекция `Usage`: int|None счётчики и отфильтрованный raw.

    `0`, `null` и отсутствующее optional-поле не подменяют друг друга; raw
    проходит ту же политику `usage_metrics`, что и persistence, поэтому вывод
    старых Job согласованию с записью новых.
    """
    if usage is None:
        return None
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "input_units": usage.input_units,
        "output_units": usage.output_units,
        "duration_seconds": usage.duration_seconds,
        "characters": usage.characters,
        "raw": sanitize_usage_metrics(usage.raw),
    }


def public_error_view(error: JobError) -> dict[str, object]:
    """Консервативная credential/URL-редакция ветви error."""
    return dict(redact(error.model_dump(mode="json")))


def public_job_view(job: Job) -> PublicDocument:
    """Публичный Job из валидированной модели: проекция чисел, редакция ветвей.

    Ключи `usage` и `error` проецируются явно; `result` получает ту же
    обработку для вложенного usage; остальные ветви (request, prompt_sources,
    artifacts, metadata) проходят консервативную редакцию, как раньше.
    """
    payload: dict[str, object] = job.model_dump(mode="json")
    payload["usage"] = public_usage_view(job.usage)
    if job.error is not None:
        payload["error"] = public_error_view(job.error)
    result = job.result
    if result is None:
        payload["result"] = redact(payload["result"])
    else:
        result_payload = dict(cast(dict[str, object], payload["result"]))
        result_payload["usage"] = public_usage_view(result.usage)
        for key, value in list(result_payload.items()):
            if key != "usage":
                result_payload[key] = redact(value)
        payload["result"] = result_payload
    for key, value in list(payload.items()):
        if key not in ("usage", "error", "result"):
            payload[key] = redact(value)
    return PublicDocument(payload)
