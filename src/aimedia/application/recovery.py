"""Explicit reconciliation of an already observed remote ref (card C1).

The receipt is a checked address of a remote attempt, not an import permission:
no prices, usage, artifacts or statuses cross from the file into history. The
only supported lookup is the documented Polza Media GET; unsupported providers
and operations fail closed before any network call.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from aimedia.application.execution import ImageServices
from aimedia.application.single_image import _save_confirmed, _updated, safe_get
from aimedia.domain.base import DomainModel, NonEmptyStr, Sha256Hex, UtcDatetime
from aimedia.domain.errors import (
    InvalidParameterValueError,
    InvalidRecoveryReceiptError,
    RecoveryConflictError,
)
from aimedia.domain.job import Job
from aimedia.domain.refs import RemoteJobRef, RemoteOperation
from aimedia.domain.requests import AnyJobRequest
from aimedia.domain.state import JobStatus

# The only documented lookup provider for receipt v1. This is an application
# data policy over the existing Job facts, not a new provider abstraction.
POLZA_PROVIDER_ID = "polza"

# Domain RemoteJobRef accepts arbitrary strings; a receipt only carries the
# bounded ASCII identifier shape that the submit path already validated.
_SAFE_REMOTE_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def request_fingerprint(request: AnyJobRequest) -> str:
    """Canonical v1 fingerprint of the public `Job.request`.

    `exclude_none` keeps an optional field that only gained a default `None`
    invisible to the hash: an old snapshot without the field and a new snapshot
    with an explicit `None` produce the same value, while an explicit value
    changes it. The hash is computed from the request model itself, never from
    the SQLite `request_json` envelope, and is a local consistency check, not a
    cryptographic signature.
    """
    canonical = json.dumps(
        request.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RecoveryReceipt(DomainModel):
    """Recovery receipt v1: observed facts only, never an import permission."""

    version: Literal[1]
    job_id: int = Field(ge=1)
    created_at: UtcDatetime
    provider_id: NonEmptyStr
    model_id: NonEmptyStr
    remote_model_id: NonEmptyStr
    request_sha256: Sha256Hex
    remote_ref: RemoteJobRef
    submitted_at: UtcDatetime

    @model_validator(mode="after")
    def _documented_ref_shape(self) -> RecoveryReceipt:
        if self.remote_ref.operation is not RemoteOperation.MEDIA:
            raise ValueError("recovery receipt requires the documented media operation")
        if _SAFE_REMOTE_JOB_ID.fullmatch(self.remote_ref.remote_job_id) is None:
            raise ValueError("recovery receipt remote_job_id is out of bounds")
        return self


def build_recovery_receipt(job: Job) -> RecoveryReceipt | None:
    """Receipt из известного снимка, когда все поля наблюдаемы и пригодны.

    Возвращает `None`, когда ref неизвестен или его форма не ограничена: тогда
    публичное сообщение не обещает восстановление по несуществующему
    идентификатору.
    """
    ref = job.remote_ref
    if (
        job.id is None
        or job.id <= 0
        or job.submitted_at is None
        or job.remote_model_id is None
        or ref is None
        or ref.operation is None
        or _SAFE_REMOTE_JOB_ID.fullmatch(ref.remote_job_id) is None
    ):
        return None
    try:
        return RecoveryReceipt(
            version=1,
            job_id=job.id,
            created_at=job.created_at,
            provider_id=job.provider.id,
            model_id=job.model.id,
            remote_model_id=job.remote_model_id,
            request_sha256=request_fingerprint(job.request),
            remote_ref=ref,
            submitted_at=job.submitted_at,
        )
    except ValidationError:
        return None


def receipt_from_saved_stdout(document_text: str) -> RecoveryReceipt:
    """Разобрать сохранённый полный stdout JSON-envelope неуспешной команды.

    Единственный поддерживаемый вход — envelope неуспешного запуска; receipt
    извлекается из `error.details.recovery_receipt`. Bare receipt, произвольный
    human-текст и несколько JSON-документов отвергаются без раскрытия сырого
    документа и parser exception.
    """
    try:
        document: Any = json.loads(document_text)
    except ValueError:
        raise InvalidRecoveryReceiptError(
            "Файл receipt не является одним JSON-документом"
        ) from None
    if not isinstance(document, dict) or document.get("ok") is not False:
        raise InvalidRecoveryReceiptError("Файл receipt не является envelope неуспешной команды")
    error = document.get("error")
    if not isinstance(error, dict):
        raise InvalidRecoveryReceiptError("Envelope не содержит ветвь error")
    details = error.get("details")
    if not isinstance(details, dict):
        raise InvalidRecoveryReceiptError("Envelope не содержит details")
    payload = details.get("recovery_receipt")
    if not isinstance(payload, dict):
        raise InvalidRecoveryReceiptError("Envelope не содержит recovery_receipt")
    try:
        return RecoveryReceipt.model_validate(payload)
    except ValidationError:
        raise InvalidRecoveryReceiptError("Recovery receipt недействителен") from None


@dataclass(frozen=True)
class ReconciliationResult:
    """Исход явного прикрепления, не статус provider."""

    job: Job
    reconciliation: Literal["attached", "already_attached"]
    observed_remote_state: str | None = None


async def reconcile_image(
    job_id: int, receipt: RecoveryReceipt, services: ImageServices
) -> ReconciliationResult:
    """Прикрепить уже наблюдавшийся remote ref; только GET, никогда submit.

    Работает только с существующим Job и не создаёт историю из receipt. Прочие
    поля кандидата берутся только из перечитанного Job; timeout/auth/not-found
    оставляют SQLite неизменным, а неизвестное acknowledgement повторно поднимает
    `ImageHistoryError` без слепого второго save.
    """
    if type(job_id) is not int or job_id <= 0:
        raise InvalidParameterValueError("Reconcile требует положительный Job ID")
    with services.claim(job_id):
        job = services.repository.get(job_id)
        if job is None:
            raise InvalidParameterValueError("Job не найден")
        if (
            receipt.job_id != job_id
            or job.created_at != receipt.created_at
            or job.provider.id != receipt.provider_id
            or job.model.id != receipt.model_id
            or job.remote_model_id != receipt.remote_model_id
            or request_fingerprint(job.request) != receipt.request_sha256
        ):
            raise RecoveryConflictError("Receipt принадлежит другой попытке")
        if job.provider.id != POLZA_PROVIDER_ID:
            # Безопасный отказ до сети: v1 поддерживает только документированный
            # Polza lookup, без выдуманных polling endpoints других provider.
            raise InvalidRecoveryReceiptError("Неподдерживаемый provider для reconcile")
        if job.remote_ref is not None:
            if job.remote_ref == receipt.remote_ref:
                return ReconciliationResult(job, "already_attached")
            raise RecoveryConflictError("Job уже несёт другой remote ref")
        if job.status is not JobStatus.CREATED:
            raise RecoveryConflictError("Прикрепление без ref доступно только для CREATED Job")
        candidate = _updated(
            job,
            status=JobStatus.SUBMITTED,
            remote_ref=receipt.remote_ref,
            submitted_at=receipt.submitted_at,
        )
        gateway = services.sync_gateway(candidate)
        state = await safe_get(lambda: gateway.get_status(receipt.remote_ref))
        confirmed = _save_confirmed(services.repository, candidate)
        return ReconciliationResult(confirmed, "attached", state.value)
