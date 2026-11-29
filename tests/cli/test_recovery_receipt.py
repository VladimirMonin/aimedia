"""Card C1 CLI: public receipt envelope, saved-stdout reconcile, SIGINT carrier.

Real argv, real SQLite and real serialization; only the HTTP transport and the
repository save fault point are injected. The subprocess case must deliver a
real SIGINT after the possible ref/billing commit.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from download_backend import PUBLIC_IPV4, FakeResolver, RecordingBackend, raw_http_response
from offline_policy import child_process_env
from PIL import Image
from typer.testing import CliRunner

import aimedia.bootstrap as bootstrap
from aimedia.cli.app import app
from aimedia.domain.state import JobStatus
from aimedia.storage.repository import PeeweeJobRepository

MODEL = "qwen-image-2-1"
CANARY = "recovery_cli_canary_secret_value"
RAW_TEXT = "raw provider text " + CANARY
SIGNED_URL = "https://s3.polza.ai/receipt_result.png?sig=" + CANARY
REMOTE_ID = "aig_receipt_1"


def png_bytes() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(out, format="PNG")
    return out.getvalue()


def completed_payload(remote: str = REMOTE_ID) -> dict[str, object]:
    return {
        "id": remote,
        "object": "media.generation",
        "status": "completed",
        "data": [{"url": SIGNED_URL}],
        "usage": {"cost": "3.000", "cost_rub": "3.000", "images": 1, "output_units": 1},
        "provider_text": RAW_TEXT,
    }


class ReceiptPolza:
    """Offline Polza double: sync-completed POST and completed GETs."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.method)
        assert str(request.url).startswith("https://polza.ai/api/v1/media")
        if request.method == "POST":
            return httpx.Response(200, json=completed_payload())
        return httpx.Response(200, json=completed_payload())


@pytest.fixture
def receipt_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", CANARY)
    monkeypatch.setenv("AIMEDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIMEDIA_CONFIG", str(tmp_path / "missing-settings.toml"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    server = ReceiptPolza()
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(server.handle), **kwargs),
    )
    original_downloader = bootstrap.PolzaArtifactDownloader

    def downloader(**kwargs):
        backend = RecordingBackend(
            [raw_http_response(body=png_bytes(), headers=[(b"connection", b"close")])]
        )
        return original_downloader(
            **kwargs, resolver=FakeResolver(default=[PUBLIC_IPV4]), direct_backend=backend
        )

    monkeypatch.setattr(bootstrap, "PolzaArtifactDownloader", downloader)
    return CliRunner(), server, monkeypatch


def ref_save_fault(monkeypatch) -> dict[str, object]:
    """Inject a fault at the real save that first carries the remote ref."""
    state: dict[str, object] = {"armed": True, "commit": False}
    real_save = PeeweeJobRepository.save

    def failing_save(self, job, **kwargs):
        if state["armed"] and job.remote_ref is not None and job.status is not JobStatus.CREATED:
            state["armed"] = False  # type: ignore[assignment]
            if state["commit"]:
                real_save(self, job, **kwargs)
            raise RuntimeError("history fault canary")
        return real_save(self, job, **kwargs)

    monkeypatch.setattr(PeeweeJobRepository, "save", failing_save)
    return state


def generate_argv(*, as_json: bool) -> list[str]:
    argv = ["image", "generate", "--model", MODEL, "--allow-experimental", "--prompt", "robot"]
    return (["--json", *argv] if as_json else argv) + ["--poll-interval", "0.01"]


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize("commit", [False, True])
def test_history_failure_keeps_receipt_in_public_envelope(tmp_path, receipt_cli, as_json, commit):
    runner, server, monkeypatch = receipt_cli
    state = ref_save_fault(monkeypatch)
    state["commit"] = commit
    response = runner.invoke(app, generate_argv(as_json=as_json))
    if commit:
        # The transaction committed and only the acknowledgement was lost: the
        # exact known-ID match is recognized; no second POST, no receipt.
        assert response.exit_code == 0, (response.stdout, response.stderr)
        if as_json:
            payload = json.loads(response.stdout)
            assert payload["ok"] and payload["data"]["job"]["status"] == "completed"
        assert server.calls.count("POST") == 1
        assert CANARY not in response.stdout + response.stderr
        return
    assert response.exit_code == 8, (response.stdout, response.stderr)
    payload = json.loads(response.stdout)
    assert not payload["ok"]
    error = payload["error"]
    assert error["code"] == "DATABASE_ERROR"
    details = error["details"]
    unconfirmed = details["unconfirmed_execution"]
    assert unconfirmed["history_confirmed"] is False
    assert unconfirmed["status"] == "submitted"
    assert unconfirmed["provider_id"] == "polza" and unconfirmed["model_id"] == MODEL
    assert unconfirmed["remote_ref"]["remote_job_id"] == REMOTE_ID
    assert unconfirmed["cost"] == {"amount": "3.000", "currency": "RUB"}
    assert unconfirmed["usage"]["raw"]["cost_rub"] == "3.000"
    receipt = details["recovery_receipt"]
    assert receipt["version"] == 1 and receipt["job_id"] == unconfirmed["job_id"]
    assert receipt["remote_ref"]["remote_job_id"] == REMOTE_ID
    assert len(receipt["request_sha256"]) == 64
    # Forbidden canary secret, signed URL and raw provider text never appear;
    # the permitted remote ID and observed cost remain.
    assert CANARY not in response.stdout + response.stderr
    assert SIGNED_URL not in response.stdout and RAW_TEXT not in response.stdout
    if not as_json:
        # Documented human-contract exception: explanation in stderr, the full
        # envelope in stdout, ready to save and pass to --receipt.
        assert "reconcile" in response.stderr and "submit" in response.stderr
    # SQLite keeps CREATED without the ref; nothing was resubmitted.
    with open_database(tmp_path / "data") as manager:
        stored = PeeweeJobRepository(manager).list_recent()[0]
        assert stored.status is JobStatus.CREATED and stored.remote_ref is None
    assert server.calls.count("POST") == 1


def open_database(path: Path):
    from aimedia.storage.database import DatabaseManager

    return DatabaseManager(path / "database.sqlite3")


def test_reconcile_reads_saved_stdout_without_jq(tmp_path, receipt_cli):
    runner, server, monkeypatch = receipt_cli
    state = ref_save_fault(monkeypatch)
    response = runner.invoke(app, generate_argv(as_json=True))
    assert response.exit_code == 8, (response.stdout, response.stderr)
    payload = json.loads(response.stdout)
    receipt = payload["error"]["details"]["recovery_receipt"]
    job_id = receipt["job_id"]
    unconfirmed = payload["error"]["details"]["unconfirmed_execution"]
    assert unconfirmed["remote_ref"]["remote_job_id"] == REMOTE_ID
    assert unconfirmed["cost"] == {"amount": "3.000", "currency": "RUB"}

    saved = tmp_path / "failed.json"
    saved.write_text(response.stdout, encoding="utf-8")

    # A missing Job is not created from a receipt.
    missing = runner.invoke(app, ["jobs", "reconcile", "9999", "--receipt", str(saved), "--json"])
    assert missing.exit_code == 3
    assert json.loads(missing.stdout)["error"]["code"] == "INVALID_PARAMETER_VALUE"

    # The saved stdout attaches only after the documented GET.
    attached = runner.invoke(
        app, ["jobs", "reconcile", str(job_id), f"--receipt={saved}", "--json"]
    )
    assert attached.exit_code == 0, (attached.stdout, attached.stderr)
    outcome = json.loads(attached.stdout)["data"]
    assert outcome["reconciliation"] == "attached"
    assert outcome["observed_remote_state"] == "completed"
    assert outcome["job"]["status"] == "submitted"
    assert outcome["job"]["remote_ref"]["remote_job_id"] == REMOTE_ID
    assert outcome["job"]["cost"] is None  # the receipt imports no cost
    assert server.calls == ["POST", "GET"]

    # The same ref is already attached: local no-op without network or writes.
    repeat = runner.invoke(
        app, ["--json", "jobs", "reconcile", str(job_id), "--receipt", str(saved)]
    )
    assert repeat.exit_code == 0, (repeat.stdout, repeat.stderr)
    again = json.loads(repeat.stdout)["data"]
    assert again["reconciliation"] == "already_attached"
    assert again["observed_remote_state"] is None
    assert server.calls == ["POST", "GET"]

    # Bare receipt, human text, multiple documents, wrong version, an extra
    # receipt field and an oversized file are all rejected without HTTP.
    variants: list[tuple[Path, str]] = [
        ("bare.json", json.dumps(receipt)),
        ("text.json", "human explanation, not a JSON document"),
        ("double.json", response.stdout + "\n" + response.stdout),
        ("oversize.json", "x" * (1024 * 1024 + 1)),
    ]
    tampered = json.loads(response.stdout)
    receipt_body = tampered["error"]["details"]["recovery_receipt"]
    receipt_body["version"] = 2
    variants.append(("version.json", json.dumps(tampered)))
    receipt_body["version"] = 1
    receipt_body["imported_cost"] = "9.999"
    variants.append(("extra.json", json.dumps(tampered)))
    for name, content in variants:
        invalid = tmp_path / name
        invalid.write_text(content, encoding="utf-8")
        rejected = runner.invoke(
            app, ["jobs", "reconcile", str(job_id), "--receipt", str(invalid), "--json"]
        )
        assert rejected.exit_code == 3, (name, rejected.stdout, rejected.stderr)
        assert json.loads(rejected.stdout)["error"]["code"] == "INVALID_RECOVERY_RECEIPT"
        assert "canary" not in rejected.stdout
    assert server.calls == ["POST", "GET"]

    # A receipt of another attempt cannot rewrite this one.
    conflicting = json.loads(response.stdout)
    conflicting["error"]["details"]["recovery_receipt"]["job_id"] = job_id + 1
    conflict_file = tmp_path / "conflict.json"
    conflict_file.write_text(json.dumps(conflicting), encoding="utf-8")
    conflict = runner.invoke(
        app, ["jobs", "reconcile", str(job_id), "--receipt", str(conflict_file), "--json"]
    )
    assert conflict.exit_code == 3
    assert json.loads(conflict.stdout)["error"]["code"] == "RECOVERY_CONFLICT"
    assert server.calls == ["POST", "GET"]

    # After a successful reconcile a separate sync gets the authoritative
    # remote result, cost and files; no second POST happens.
    synced = runner.invoke(app, ["jobs", "sync", str(job_id), "--json"])
    assert synced.exit_code == 0, (synced.stdout, synced.stderr)
    finished = json.loads(synced.stdout)["data"][0]
    assert finished["status"] == "completed"
    assert finished["cost"] == {"amount": "3.000", "currency": "RUB"}
    artifact = (
        Path(os.environ["AIMEDIA_DATA_DIR"]) / finished["result"]["artifacts"][0]["local_path"]
    )
    assert artifact.read_bytes() == png_bytes()
    assert server.calls == ["POST", "GET", "GET", "GET"]
    assert CANARY not in response.stdout + response.stderr
    assert CANARY not in attached.stdout + synced.stdout

    # The full stdout of the same human-mode history failure is accepted too.
    state["armed"] = True
    human = runner.invoke(app, generate_argv(as_json=False))
    assert human.exit_code == 8, (human.stdout, human.stderr)
    assert "reconcile" in human.stderr
    human_file = tmp_path / "human_failed.json"
    human_file.write_text(human.stdout, encoding="utf-8")
    human_receipt = json.loads(human.stdout)["error"]["details"]["recovery_receipt"]
    human_attached = runner.invoke(
        app,
        ["jobs", "reconcile", str(human_receipt["job_id"]), "--receipt", str(human_file), "--json"],
    )
    assert human_attached.exit_code == 0, (human_attached.stdout, human_attached.stderr)
    assert json.loads(human_attached.stdout)["data"]["reconciliation"] == "attached"
    assert CANARY not in human.stdout + human.stderr + human_attached.stdout


RECEIPT_SIGINT_LAUNCHER = r"""
import asyncio, json, os, signal
from pathlib import Path
import httpx
import aimedia.bootstrap as bootstrap
from download_backend import FakeResolver, RecordingBackend, raw_http_response, PUBLIC_IPV4
from image_fixtures import png_bytes
os.environ['POLZA_API_KEY'] = 'sigint_receipt_canary_synthetic_secret'
root = Path(os.environ['AIMEDIA_DATA_DIR']).parent
interrupt = os.environ.get('AIMEDIA_OFFLINE_TEST_MODE') == 'interrupt-save'
real_save = bootstrap.PeeweeJobRepository.save
failed_writes = {'count': 0}
def failing_save(self, job, **kwargs):
    if interrupt and str(job.status) == 'failed' and job.remote_ref is not None:
        failed_writes['count'] += 1
        (root / 'failed_write.json').write_text(json.dumps(
            {'count': failed_writes['count']}))
        # The failure write loses its acknowledgement without committing.
        raise RuntimeError('lost failure acknowledgement canary')
    return real_save(self, job, **kwargs)
bootstrap.PeeweeJobRepository.save = failing_save
client_class = httpx.AsyncClient
downloader_class = bootstrap.PolzaArtifactDownloader
async def handler(request):
    assert request.method in {'POST', 'GET'}
    assert str(request.url).startswith('https://polza.ai/api/v1/media')
    with (root / 'methods.txt').open('a', encoding='utf-8') as log:
        log.write(request.method + '\n')
    return httpx.Response(200, json={'id': 'aig_interrupt_1',
        'object': 'media.generation', 'status': 'completed',
        'data': [{'url': 'https://s3.polza.ai/interrupt_result.png'}],
        'usage': {'cost': '3.000', 'cost_rub': '3.000'}})
bootstrap.httpx.AsyncClient = lambda **kwargs: client_class(
    transport=httpx.MockTransport(handler), **kwargs)
class BarrierInterruptDownloader(downloader_class):
    async def fetch(self, artifact):
        if interrupt:
            # Ref and billing are already committed above; hold at this
            # controlled barrier and deliver a real SIGINT.
            (root / 'ready').write_text('ready')
            for _ in range(1000):
                if (root / 'release').exists():
                    break
                await asyncio.sleep(0.01)
            else:
                raise TimeoutError('controlled barrier timed out')
            signal.raise_signal(signal.SIGINT)
            await asyncio.Event().wait()
        return await super().fetch(artifact)
def downloader(**kwargs):
    backend = RecordingBackend([raw_http_response(body=png_bytes(),
        headers=[(b'connection', b'close')])])
    return BarrierInterruptDownloader(**kwargs,
        resolver=FakeResolver(default=[PUBLIC_IPV4]), direct_backend=backend)
bootstrap.PolzaArtifactDownloader = downloader
from aimedia.cli.app import main
main()
"""


def test_interruption_keeps_safe_history_snapshot(tmp_path):
    launcher = tmp_path / "interrupt_launch.py"
    launcher.write_text(RECEIPT_SIGINT_LAUNCHER, encoding="utf-8")
    env = child_process_env()
    env["PYTHONPATH"] += os.pathsep + str(Path(__file__).resolve().parents[1] / "support")
    env.update(
        AIMEDIA_DATA_DIR=str(tmp_path / "data"),
        AIMEDIA_CONFIG=str(tmp_path / "missing-settings.toml"),
        PYTHONIOENCODING="utf-8",
        AIMEDIA_OFFLINE_TEST_MODE="interrupt-save",
    )
    # Human mode: the documented exception prints the whole envelope to stdout.
    process = subprocess.Popen(
        [
            sys.executable,
            str(launcher),
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        import time

        deadline = time.monotonic() + 10
        while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
            assert process.poll() is None
            time.sleep(0.01)
        assert (tmp_path / "ready").exists()
        (tmp_path / "release").write_text("release")
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=30)
    assert process.returncode == 130, (stdout, stderr)
    payload = json.loads(stdout)
    error = payload["error"]
    assert error["code"] == "JOB_WAIT_INTERRUPTED"
    details = error["details"]
    unconfirmed = details["unconfirmed_execution"]
    assert unconfirmed["history_confirmed"] is False
    assert unconfirmed["remote_ref"]["remote_job_id"] == "aig_interrupt_1"
    assert unconfirmed["cost"] == {"amount": "3.000", "currency": "RUB"}
    assert details["recovery_receipt"]["version"] == 1
    assert details["recovery_receipt"]["remote_ref"]["remote_job_id"] == "aig_interrupt_1"
    assert "reconcile" in stderr
    # The interrupt arrived after the ref/billing commit, the failure write was
    # attempted exactly once, and no remote cancel was sent.
    assert json.loads((tmp_path / "failed_write.json").read_text()) == {"count": 1}
    assert (tmp_path / "methods.txt").read_text().splitlines() == ["POST"]
    assert "sigint_receipt_canary_synthetic_secret" not in stdout + stderr

    saved = tmp_path / "interrupted.json"
    saved.write_text(stdout, encoding="utf-8")
    read = subprocess.run(
        [sys.executable, "-m", "aimedia", "jobs", "recent", "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert read.returncode == 0, read.stderr
    job = json.loads(read.stdout)["data"][0]
    # The committed ref/billing survived; the interrupt did not invent a stale
    # failure write.
    assert job["status"] == "submitted"
    assert job["remote_ref"]["remote_job_id"] == "aig_interrupt_1"
    assert job["cost"] == {"amount": "3.000", "currency": "RUB"}
    assert job["error"] is None

    # The saved stdout reconciles the same attempt: the ref is already
    # attached, so the command is a local no-op without network or writes.
    reconciled = subprocess.run(
        [
            sys.executable,
            "-m",
            "aimedia",
            "jobs",
            "reconcile",
            str(job["id"]),
            "--receipt",
            str(saved),
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert reconciled.returncode == 0, (reconciled.stdout, reconciled.stderr)
    outcome = json.loads(reconciled.stdout)["data"]
    assert outcome["reconciliation"] == "already_attached"
    assert outcome["observed_remote_state"] is None
    assert (tmp_path / "methods.txt").read_text().splitlines() == ["POST"]

    # A separate sync completes the attempt with GETs only.
    env["AIMEDIA_OFFLINE_TEST_MODE"] = "complete"
    synced = subprocess.run(
        [sys.executable, str(launcher), "jobs", "sync", str(job["id"]), "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert synced.returncode == 0, (synced.stdout, synced.stderr)
    finished = json.loads(synced.stdout)["data"][0]
    assert finished["status"] == "completed"
    assert finished["cost"] == {"amount": "3.000", "currency": "RUB"}
    assert (tmp_path / "methods.txt").read_text().splitlines() == ["POST", "GET", "GET"]
    assert "sigint_receipt_canary_synthetic_secret" not in (
        read.stdout + reconciled.stdout + synced.stdout
    )
