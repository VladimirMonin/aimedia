"""Card C1: receipt v1 fingerprint and explicit same-ref reconciliation.

Real disposable SQLite, real application operations; only the provider lookup
double is injected. Reconcile never submits and never imports cost/usage/
artifacts from the receipt file.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fake_provider import FakeImageProvider, FakeScenario

from aimedia.application.execution import ImageServices
from aimedia.application.prompts.compile import PromptCompiler, inline_source
from aimedia.application.recovery import (
    POLZA_PROVIDER_ID,
    RecoveryReceipt,
    build_recovery_receipt,
    receipt_from_saved_stdout,
    reconcile_image,
    request_fingerprint,
)
from aimedia.application.single_image import ImageHistoryError, _updated
from aimedia.artifacts.inputs import LocalManagedInputStorage
from aimedia.artifacts.storage import PillowArtifactStorage
from aimedia.domain.errors import (
    InvalidParameterValueError,
    InvalidRecoveryReceiptError,
    JobError,
    ProviderError,
    RecoveryConflictError,
)
from aimedia.domain.inputs import CompiledPrompt
from aimedia.domain.job import Job
from aimedia.domain.refs import (
    ModelRef,
    ProviderJobState,
    ProviderRef,
    RemoteJobRef,
    RemoteOperation,
)
from aimedia.domain.requests import ImageGenerationRequest
from aimedia.domain.state import JobStatus
from aimedia.storage import PeeweeJobRepository, open_database
from aimedia.storage.ownership import claim_job

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
REF = RemoteJobRef(
    provider_id=POLZA_PROVIDER_ID, remote_job_id="aig_recovery_1", operation=RemoteOperation.MEDIA
)
CANARY = "recovery_canary_raw_provider_secret"


class LookupProvider(FakeImageProvider):
    """GET-only double with counted lookups and an optional lookup failure."""

    def __init__(
        self,
        state: ProviderJobState = ProviderJobState.COMPLETED,
        error: Exception | None = None,
    ) -> None:
        super().__init__(
            FakeScenario.PENDING,
            provider_id=POLZA_PROVIDER_ID,
            remote_job_id=REF.remote_job_id,
        )
        self.state = state
        self.error = error
        self.lookups = 0

    async def get_status(self, remote_ref: RemoteJobRef) -> ProviderJobState:
        self.lookups += 1
        self._ensure_known_ref(remote_ref)
        if self.error is not None:
            raise self.error
        return self.state


class Repository:
    """Fault at a named real save boundary; SQLite stays real."""

    def __init__(self, real: PeeweeJobRepository) -> None:
        self.real = real
        self.fail: Callable[[Job], bool] | None = None
        self.commit = False
        self.saves: list[Job] = []

    def save(self, job: Job) -> Job:
        self.saves.append(job)
        if self.fail is not None and self.fail(job):
            if self.commit:
                self.real.save(job)
            raise RuntimeError(CANARY)
        return self.real.save(job)

    def get(self, job_id: int) -> Job | None:
        return self.real.get(job_id)

    def list_recent(self, **kwargs: object) -> list[Job]:
        return self.real.list_recent(**kwargs)  # type: ignore[arg-type]


def make_request(prompt: str) -> ImageGenerationRequest:
    return ImageGenerationRequest(
        provider=ProviderRef(id=POLZA_PROVIDER_ID),
        model=ModelRef(id="synthetic-image"),
        prompt=CompiledPrompt(text=prompt, source_count=1),
        images=[],
    )


def create_created_job(repo: Repository, *, request: ImageGenerationRequest) -> Job:
    job = repo.save(
        Job(
            kind=request.kind,
            provider=request.provider,
            model=request.model,
            request=request,
            inputs=[],
            prompt_sources=list(PromptCompiler().compile([inline_source("src")]).sources),
            compiled_prompt=request.prompt,
            created_at=NOW,
            remote_model_id="synthetic/image",
        )
    )
    assert job.id is not None
    return job


def make_services(root: Path, repo: Repository, provider: LookupProvider) -> ImageServices:
    return ImageServices(
        repository=repo,
        inputs=LocalManagedInputStorage(data_root=root),
        artifacts=PillowArtifactStorage(data_root=root),
        prepare=lambda request, base_name: pytest.fail("reconcile never prepares a submit"),
        sync_gateway=lambda job: provider,
        download=lambda artifact: pytest.fail("reconcile never downloads"),
        claim=lambda job_id: claim_job(root, job_id),
    )


def open_rig(tmp_path: Path) -> tuple[Path, Repository, object]:
    root = tmp_path / "data"
    root.mkdir()
    manager = open_database(root / "database.sqlite3")
    return root, Repository(PeeweeJobRepository(manager)), manager


def test_request_fingerprint_ignores_absent_none_defaults():
    base = {
        "kind": "image.generate",
        "provider": {"id": "polza"},
        "model": {"id": "gpt-image-2-6-sunburst"},
        "prompt": {"text": "robot", "source_count": 1},
        "images": [],
    }
    old = ImageGenerationRequest.model_validate(base)  # snapshot without `background`
    fresh_default = ImageGenerationRequest.model_validate({**base, "background": None})
    explicit = ImageGenerationRequest.model_validate({**base, "background": "opaque"})

    canonical = json.dumps(
        old.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert request_fingerprint(old) == expected
    # A field that only gained a default None does not change the old hash;
    # an explicit value does (live job 193 carried background:"opaque").
    assert request_fingerprint(fresh_default) == expected
    assert request_fingerprint(old.model_copy()) == expected
    assert request_fingerprint(explicit) != expected
    assert len(request_fingerprint(old)) == 64


def test_request_fingerprint_treats_complexity_as_new_optional_field(tmp_path):
    """Согласование M1/C1: новое поле `complexity` не меняет hash старого запроса.

    Отсутствующее в старом snapshot поле и явное `None` выпадают из канона
    (`exclude_none`); явная complexity меняет fingerprint. Исторический flat
    `request_json` без поля читается с прежним hash — ветка flat == envelope
    сохранена для нового optional-поля.
    """
    base = {
        "kind": "image.generate",
        "provider": {"id": "polza"},
        "model": {"id": "gpt-image-2-6-sunburst"},
        "prompt": {"text": "robot", "source_count": 1},
        "images": [],
    }
    old = ImageGenerationRequest.model_validate(base)  # snapshot до появления `complexity`
    explicit_none = ImageGenerationRequest.model_validate({**base, "complexity": None})
    explicit = ImageGenerationRequest.model_validate({**base, "complexity": "high"})

    expected = request_fingerprint(old)
    assert request_fingerprint(explicit_none) == expected
    assert request_fingerprint(explicit) != expected

    root, repo, manager = open_rig(tmp_path)
    try:
        created = create_created_job(repo, request=old)
        envelope_hash = request_fingerprint(repo.get(created.id).request)
        legacy = json.dumps(
            old.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        assert "complexity" not in json.loads(legacy)
        manager.database.execute_sql(
            'UPDATE "jobs" SET "request_json" = ? WHERE "id" = ?', (legacy, created.id)
        )
        flat_job = repo.get(created.id)
        assert flat_job.request.complexity is None
        assert request_fingerprint(flat_job.request) == envelope_hash == expected
    finally:
        manager.close()


@pytest.mark.parametrize(
    "remote_state",
    [ProviderJobState.COMPLETED, ProviderJobState.FAILED, ProviderJobState.CANCELLED],
)
@pytest.mark.parametrize("ack", ["confirmed", "unknown"])
def test_reconcile_attaches_only_confirmed_same_job_ref(tmp_path, remote_state, ack):
    provider = LookupProvider(remote_state)
    root, repo, manager = open_rig(tmp_path)
    try:
        created = create_created_job(repo, request=make_request("recovery robot"))
        observed = _updated(created, status=JobStatus.SUBMITTED, remote_ref=REF, submitted_at=NOW)
        receipt = build_recovery_receipt(observed)
        assert receipt is not None and receipt.version == 1
        services = make_services(root, repo, provider)
        if ack == "unknown":
            repo.fail = lambda job: job.remote_ref is not None
            repo.commit = False
            with pytest.raises(ImageHistoryError) as caught:
                asyncio.run(reconcile_image(created.id, receipt, services))
            snapshot = caught.value.job
            assert snapshot.status is JobStatus.SUBMITTED and snapshot.remote_ref == REF
            assert repo.get(created.id) == created
            # One documented GET only: no blind second save and no second lookup.
            assert provider.lookups == 1 and provider.submit_count == 0
            return
        result = asyncio.run(reconcile_image(created.id, receipt, services))
        assert result.reconciliation == "attached"
        assert result.observed_remote_state == remote_state.value
        attached = repo.get(created.id)
        assert attached is not None
        assert attached.status is JobStatus.SUBMITTED
        assert attached.remote_ref == REF and attached.submitted_at == NOW
        # Nothing is imported from the receipt: cost/usage/result stay as the
        # persisted CREATED Job had them.
        assert attached.cost is None and attached.usage is None
        assert attached.result is None
        assert provider.lookups == 1 and provider.submit_count == 0
        with open_database(root / "database.sqlite3") as reopened:
            assert PeeweeJobRepository(reopened).get(created.id) == attached
    finally:
        manager.close()


def test_reconcile_same_ref_is_local_noop(tmp_path):
    provider = LookupProvider()
    root, repo, manager = open_rig(tmp_path)
    try:
        created = create_created_job(repo, request=make_request("noop robot"))
        for status in (JobStatus.SUBMITTED, JobStatus.FAILED):
            persisted = repo.save(
                _updated(
                    created,
                    status=status,
                    remote_ref=REF,
                    submitted_at=NOW,
                    completed_at=NOW if status is JobStatus.FAILED else None,
                    error=JobError(code="JOB_TIMEOUT", message="wait deadline")
                    if status is JobStatus.FAILED
                    else None,
                )
            )
            receipt = build_recovery_receipt(persisted)
            assert receipt is not None
            saves_before = len(repo.saves)
            result = asyncio.run(
                reconcile_image(persisted.id, receipt, make_services(root, repo, provider))
            )
            assert result.reconciliation == "already_attached"
            assert result.observed_remote_state is None
            assert result.job == persisted
            # No GET, no write: terminal and non-terminal Jobs keep their
            # status, error and cost untouched.
            assert provider.lookups == 0
            assert len(repo.saves) == saves_before
            assert repo.get(persisted.id) == persisted
    finally:
        manager.close()


def test_reconcile_rejects_conflicting_receipt(tmp_path):
    provider = LookupProvider()
    root, repo, manager = open_rig(tmp_path)
    try:
        created = create_created_job(repo, request=make_request("conflict robot"))
        observed = _updated(created, status=JobStatus.SUBMITTED, remote_ref=REF, submitted_at=NOW)
        receipt = build_recovery_receipt(observed)
        assert receipt is not None

        def conflict(update: dict[str, object]) -> RecoveryReceipt:
            return receipt.model_copy(update=update)

        other_ref = RemoteJobRef(
            provider_id=POLZA_PROVIDER_ID,
            remote_job_id="aig_other_attempt",
            operation=RemoteOperation.MEDIA,
        )
        cases: list[tuple[RecoveryReceipt, type[Exception]]] = [
            (conflict({"job_id": receipt.job_id + 1}), RecoveryConflictError),
            (
                conflict({"created_at": NOW + timedelta(hours=1)}),
                RecoveryConflictError,
            ),
            (conflict({"provider_id": "openrouter"}), RecoveryConflictError),
            (conflict({"model_id": "another-model"}), RecoveryConflictError),
            (conflict({"remote_model_id": "another/remote"}), RecoveryConflictError),
            (
                conflict({"request_sha256": hashlib.sha256(b"tampered request").hexdigest()}),
                RecoveryConflictError,
            ),
        ]
        for rejected, error_type in cases:
            before = repo.get(created.id)
            with pytest.raises(error_type) as caught:
                asyncio.run(
                    reconcile_image(created.id, rejected, make_services(root, repo, provider))
                )
            assert caught.value.to_job_error().code in {
                "RECOVERY_CONFLICT",
                "INVALID_RECOVERY_RECEIPT",
            }
            assert repo.get(created.id) == before
            assert provider.lookups == 0

        # A Job that already carries a different ref never adopts another one.
        attached = repo.save(
            _updated(created, status=JobStatus.SUBMITTED, remote_ref=REF, submitted_at=NOW)
        )
        with pytest.raises(RecoveryConflictError):
            asyncio.run(
                reconcile_image(
                    attached.id,
                    conflict({"remote_ref": other_ref}),
                    make_services(root, repo, provider),
                )
            )
        assert repo.get(attached.id) == attached
        assert provider.lookups == 0

        # A terminal Job without ref never adopts an arbitrary transition.
        failed = repo.save(
            _updated(
                created,
                status=JobStatus.FAILED,
                error=JobError(code="JOB_TIMEOUT", message="wait deadline"),
                completed_at=NOW,
            )
        )
        with pytest.raises(RecoveryConflictError):
            asyncio.run(reconcile_image(failed.id, receipt, make_services(root, repo, provider)))
        assert provider.lookups == 0

        # Unsupported provider fails closed before any network lookup.
        foreign = create_created_job(
            repo,
            request=ImageGenerationRequest(
                provider=ProviderRef(id="openrouter"),
                model=ModelRef(id="another-model"),
                prompt=CompiledPrompt(text="foreign robot", source_count=1),
                images=[],
            ),
        )
        foreign_receipt = build_recovery_receipt(
            _updated(foreign, status=JobStatus.SUBMITTED, remote_ref=other_ref, submitted_at=NOW)
        )
        assert foreign_receipt is not None
        with pytest.raises(InvalidRecoveryReceiptError):
            asyncio.run(
                reconcile_image(foreign.id, foreign_receipt, make_services(root, repo, provider))
            )
        assert provider.lookups == 0

        # A missing Job is not created from a receipt.
        with pytest.raises(InvalidParameterValueError):
            asyncio.run(
                reconcile_image(created.id + 1000, receipt, make_services(root, repo, provider))
            )
        assert repo.get(created.id + 1000) is None
    finally:
        manager.close()


def test_reconcile_lookup_failure_leaves_job_unchanged(tmp_path):
    error = ProviderError(
        JobError(
            code="PROVIDER_HTTP_ERROR",
            message=CANARY,
            provider_message=CANARY,
            details={"http_status": 404, "trace_id": CANARY},
        )
    )
    provider = LookupProvider(error=error)
    root, repo, manager = open_rig(tmp_path)
    try:
        created = create_created_job(repo, request=make_request("lookup robot"))
        observed = _updated(created, status=JobStatus.SUBMITTED, remote_ref=REF, submitted_at=NOW)
        receipt = build_recovery_receipt(observed)
        assert receipt is not None
        with pytest.raises(ProviderError) as caught:
            asyncio.run(reconcile_image(created.id, receipt, make_services(root, repo, provider)))
        assert caught.value.error.details["http_status"] == 404
        assert repo.get(created.id) == created
        assert provider.lookups == 1 and provider.submit_count == 0
    finally:
        manager.close()


def test_receipt_from_saved_stdout_rejects_unsupported_documents():
    request = make_request("envelope robot")
    job = Job(
        id=193,
        kind=request.kind,
        provider=request.provider,
        model=request.model,
        request=request,
        created_at=NOW,
        remote_model_id="synthetic/image",
        status=JobStatus.SUBMITTED,
        remote_ref=REF,
        submitted_at=NOW,
    )
    receipt = build_recovery_receipt(job)
    assert receipt is not None
    envelope = json.dumps(
        {
            "ok": False,
            "error": {
                "code": "DATABASE_ERROR",
                "message": "История не подтверждена",
                "details": {
                    "unconfirmed_execution": {"job_id": 1},
                    "recovery_receipt": receipt.model_dump(mode="json"),
                },
            },
        }
    )
    assert receipt_from_saved_stdout(envelope).model_dump() == receipt.model_dump()
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout(json.dumps(receipt.model_dump(mode="json")))
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout(json.dumps({"ok": True, "data": {}}))
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout("human explanation, not a JSON document")
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout(envelope + "\n" + envelope)
    tampered = json.loads(envelope)
    tampered["error"]["details"]["recovery_receipt"]["version"] = 2
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout(json.dumps(tampered))
    tampered["error"]["details"]["recovery_receipt"]["imported_cost"] = "9.999"
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout(json.dumps(tampered))
    with pytest.raises(InvalidRecoveryReceiptError):
        receipt_from_saved_stdout(
            json.dumps({"ok": False, "error": {"code": "DATABASE_ERROR", "details": {}}})
        )


def test_request_fingerprint_ignores_storage_snapshot_envelope(tmp_path):
    """Совместимость C1: flat request и конверт M1 дают один hash после чтения.

    Fingerprint считается из публичного `Job.request`, а не из SQLite
    `request_json`: envelope и отсутствие нового optional-поля не меняют hash.
    """
    root, repo, manager = open_rig(tmp_path)
    try:
        created = create_created_job(repo, request=make_request("fingerprint robot"))
        envelope_hash = request_fingerprint(repo.get(created.id).request)
        flat = json.dumps(
            repo.get(created.id).request.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        manager.database.execute_sql(
            'UPDATE "jobs" SET "request_json" = ? WHERE "id" = ?', (flat, created.id)
        )
        flat_job = repo.get(created.id)
        assert flat_job.resolved_binding is None
        assert request_fingerprint(flat_job.request) == envelope_hash
    finally:
        manager.close()


GOLDEN_CANONICAL_V1 = (
    '{"animation":true,"aspect_ratio":"16:9","background":"opaque","final_format":"gif",'
    '"images":[],"kind":"image.generate","max_images":1,'
    '"model":{"id":"gpt-image-2-6-sunburst"},"output_format":"gif",'
    '"prompt":{"source_count":1,"text":"robot"},"provider":{"id":"polza"},'
    '"provider_options":{},"quality":"high","resolution":"2K","seed":7}'
)
GOLDEN_REQUEST_SHA256 = "4f76956b4c73947e5bbe5cffdc5000b4dfca6be1ae635f462277e35d8cc6a738"


def test_request_fingerprint_freezes_canonical_v1_golden():
    """Golden fingerprint T2: канонизация v1 закреплена известным SHA-256.

    Заморожены и канонический JSON (`sort_keys`, компактные разделители,
    `exclude_none`, unicode без экранирования), и его SHA-256: любое изменение
    канонизации ломает hash старых recovery-receipt и обнаруживается здесь, а не
    расхождением `jobs reconcile` на чужой попытке.
    """
    request = ImageGenerationRequest.model_validate(
        {
            "kind": "image.generate",
            "provider": {"id": "polza"},
            "model": {"id": "gpt-image-2-6-sunburst"},
            "prompt": {"text": "robot", "source_count": 1},
            "images": [],
            "aspect_ratio": "16:9",
            "resolution": "2K",
            "quality": "high",
            "background": "opaque",
            "complexity": None,
            "final_format": "gif",
            "output_format": "gif",
            "animation": True,
            "seed": 7,
            "max_images": 1,
            "provider_options": {},
        }
    )
    canonical = json.dumps(
        request.model_dump(mode="json", exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert canonical == GOLDEN_CANONICAL_V1
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == GOLDEN_REQUEST_SHA256
    assert request_fingerprint(request) == GOLDEN_REQUEST_SHA256
