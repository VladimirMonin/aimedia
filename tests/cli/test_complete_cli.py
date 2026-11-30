"""Public CLI through real Polza mapper/gateway/downloader, SQLite and files."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from download_backend import PUBLIC_IPV4, FakeResolver, RecordingBackend, raw_http_response
from offline_policy import child_process_env
from PIL import Image
from typer.testing import CliRunner

import aimedia.bootstrap as bootstrap
from aimedia.cli.app import app
from aimedia.domain.costs import Usage
from aimedia.domain.inputs import CompiledPrompt
from aimedia.domain.job import Job
from aimedia.domain.refs import ModelRef, ProviderRef
from aimedia.domain.requests import ImageGenerationRequest, JobKind
from aimedia.registry import load_builtin_registry, parse_model_record
from aimedia.storage.database import DatabaseManager
from aimedia.storage.ownership import claim_job
from aimedia.storage.repository import PeeweeJobRepository

MODEL = "qwen-image-2-1"
CANARY = "complete_cli_canary_" + "secret_not_a_real_key"


def png_bytes() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(out, format="PNG")
    return out.getvalue()


class OfflinePolza:
    def __init__(self):
        self.calls = []
        self.next_id = 0
        self.mode = "complete"
        self.peak = 0
        self.active = 0
        self.barrier = None
        self.gets = {}
        self.output_count = 1
        self.fail_second_download = False
        self.expected_model = "qwen/image-2.1"
        self.requested_count = 1
        self.expected_resolution = "1K"
        self.expected_ratio = "auto"
        self.expected_references = []
        self.billed_cost = "3.000"
        self.before_get = None
        self.before_download = None
        self.expected_quality = None
        self.expected_background = None
        self.usage_extras = {}

    async def handle(self, request):
        self.calls.append((request.method, str(request.url)))
        assert str(request.url).startswith("https://polza.ai/api/v1/media")
        assert request.headers["authorization"] == f"Bearer {CANARY}"
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["model"] == self.expected_model
            if self.expected_model in {
                "openai/gpt-5.4-image-2",
                "openai/gpt-image-2.5-sunburst",
                "openai/gpt-image-2.5-flare",
            }:
                expected_input = {
                    "prompt": "robot",
                    "image_resolution": self.expected_resolution,
                    "aspect_ratio": self.expected_ratio,
                    "max_images": self.requested_count,
                }
                if self.expected_references:
                    expected_input["images"] = [
                        {
                            "type": "base64",
                            "data": f"data:{mime};base64,{base64.b64encode(content).decode()}",
                        }
                        for mime, content in self.expected_references
                    ]
                assert payload["input"] == expected_input
                assert payload["provider"] == {
                    "only": ["mie"],
                    "allow_fallbacks": False,
                    "max_price": {"image": 11},
                }
                assert payload["async"] is True
            elif self.expected_model in {
                "openai/gpt-image-2.6-sunburst",
                "openai/gpt-image-2.6-flare",
            }:
                # R0-проба 29.11.2026: pin openai без price filter, async, n=1.
                expected_input = {"prompt": "robot", "max_images": 1}
                if self.expected_quality:
                    expected_input["quality"] = self.expected_quality
                if self.expected_background:
                    expected_input["background"] = self.expected_background
                assert payload["input"] == expected_input
                assert payload["provider"] == {"only": ["openai"], "allow_fallbacks": False}
                assert "max_price" not in payload["provider"]
                assert payload["async"] is True
            else:
                assert "max_images" not in payload["input"]
            assert "n" not in payload["input"]
            self.next_id += 1
            remote = f"aig_{self.next_id}"
            if self.mode == "uncertain":
                raise httpx.ReadError(CANARY, request=request)
            if self.mode == "batch" and "reject" in payload["input"]["prompt"]:
                return httpx.Response(400, json={"error": CANARY})
            if self.mode in {"batch", "running", "retry-get", "interrupt", "count"}:
                self.active += 1
                self.peak = max(self.active, self.peak)
                if self.barrier is None:
                    self.barrier = asyncio.Event()
                if self.active == 2:
                    self.barrier.set()
                return httpx.Response(
                    200, json={"id": remote, "object": "media.generation", "status": "pending"}
                )
        else:
            if self.before_get is not None:
                self.before_get()
            remote = request.url.path.rsplit("/", 1)[-1]
            if self.mode == "batch":
                await asyncio.wait_for(self.barrier.wait(), 2)
            if self.mode == "interrupt":
                raise asyncio.CancelledError()
            if self.mode == "unauthorized":
                return httpx.Response(
                    401,
                    json={
                        "error": {
                            "code": "api_key_revoked",
                            "message": CANARY,
                            "trace_id": CANARY,
                            "metadata": {"reason": "noProvidersForModel", "raw": CANARY},
                        }
                    },
                )
            if self.mode == "remote-failed":
                return httpx.Response(
                    200, json={"id": remote, "object": "media.generation", "status": "failed"}
                )
            if self.mode == "retry-get" and not self.gets.get(remote):
                self.gets[remote] = 1
                return httpx.Response(503, json={"error": CANARY})
            if self.mode == "running":
                return httpx.Response(
                    200, json={"id": remote, "object": "media.generation", "status": "processing"}
                )
            self.gets[remote] = self.gets.get(remote, 0) + 1
            if self.gets[remote] == 2 and self.active:
                self.active -= 1
        return httpx.Response(
            200,
            json={
                "id": remote,
                "object": "media.generation",
                "status": "completed",
                "data": [
                    {"url": f"https://s3.polza.ai/{remote}_{i}.png?sig={CANARY}"}
                    for i in range(self.output_count)
                ],
                "usage": {
                    "cost": self.billed_cost,
                    "cost_rub": self.billed_cost,
                    "images": self.output_count,
                    "output_units": self.output_count,
                    **self.usage_extras,
                },
                "provider_text": CANARY,
            },
        )


@pytest.fixture
def offline_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", CANARY)
    monkeypatch.setenv("AIMEDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIMEDIA_CONFIG", str(tmp_path / "missing-settings.toml"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    server = OfflinePolza()
    original_client = httpx.AsyncClient
    original_downloader = bootstrap.PolzaArtifactDownloader
    backends = []
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(server.handle), **kwargs),
    )

    def downloader(**kwargs):
        fail_second = server.fail_second_download
        server.fail_second_download = False

        class SequencedBackend(RecordingBackend):
            async def connect_tcp(self, *args, **options):
                if server.before_download is not None:
                    server.before_download()
                if fail_second and len(self.connects) == 1:
                    failed = RecordingBackend(
                        [
                            raw_http_response(
                                status=503,
                                body=CANARY.encode(),
                                headers=[(b"connection", b"close")],
                            )
                        ]
                    )
                    stream = await failed.connect_tcp(*args, **options)
                    self.connects.extend(failed.connects)
                    self.streams.extend(failed.streams)
                    return stream
                return await super().connect_tcp(*args, **options)

        backend = SequencedBackend(
            [raw_http_response(body=png_bytes(), headers=[(b"connection", b"close")])]
        )
        backends.append(backend)
        return original_downloader(
            **kwargs, resolver=FakeResolver(default=[PUBLIC_IPV4]), direct_backend=backend
        )

    monkeypatch.setattr(bootstrap, "PolzaArtifactDownloader", downloader)
    return CliRunner(), server, backends


def invoke(runner, argv, code=0, capture=None):
    response = runner.invoke(app, [*argv, "--json"])
    assert response.exit_code == code, (response.stdout, response.stderr, response.exception)
    if capture is not None:
        capture.append(response.stderr)
    payload = json.loads(response.stdout)
    assert "\x1b[" not in response.stdout
    assert CANARY not in response.stdout + response.stderr
    return payload


def subprocess_cli(tmp_path, args):
    env = child_process_env()
    env.update(
        AIMEDIA_DATA_DIR=str(tmp_path / "data"),
        PYTHONIOENCODING="utf-8",
        AIMEDIA_CONFIG=str(tmp_path / "missing-settings.toml"),
    )
    completed = subprocess.run(
        [sys.executable, "-m", "aimedia", *args, "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert CANARY not in completed.stdout + completed.stderr
    return json.loads(completed.stdout)["data"]


def test_generate_restart_show_search_costs_copies_retry_and_clean_billing(tmp_path, offline_cli):
    runner, server, backends = offline_cli
    a, c, ref = (tmp_path / name for name in ["a.md", "c.md", "ref.png"])
    a.write_text("laboratory", encoding="utf-8")
    c.write_text("robot", encoding="utf-8")
    ref.write_bytes(png_bytes())
    generated = invoke(
        runner,
        [
            "--json",
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt-file",
            str(a),
            "--prompt",
            "blue",
            "--prompt-file",
            str(c),
            "--image",
            str(ref),
            "--format",
            "webp",
            "--keep-original",
            "--name",
            "character",
        ],
    )["data"]["job"]
    assert generated["compiled_prompt"]["text"] == "laboratory\n\nblue\n\nrobot"
    assert generated["status"] == "completed"
    assert generated["remote_ref"]["operation"] == "media"
    assert generated["cost"] == {"amount": "3.000", "currency": "RUB"}
    assert len(generated["result"]["artifacts"]) == 2
    for backend in backends:
        assert backend.connects and all(
            CANARY.encode() not in s.request_bytes.split(b"\r\n\r\n")[0].split(b"?sig=")[0]
            for s in backend.streams
        )
        assert all(b"authorization:" not in s.request_bytes.lower() for s in backend.streams)
    a.unlink()
    c.unlink()
    ref.unlink()
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(generated["id"])])
    copied = Path(shown["managed_inputs"][0]["path"])
    assert copied.read_bytes() == png_bytes()
    assert hashlib.sha256(copied.read_bytes()).hexdigest() == shown["inputs"][0]["sha256"]
    assert all(Path(file["path"]).exists() for file in shown["artifact_files"])
    assert (
        subprocess_cli(tmp_path, ["jobs", "search", "laboratory robot"])[0]["id"] == generated["id"]
    )
    costs = subprocess_cli(tmp_path, ["jobs", "costs", "--today"])
    assert costs["totals"][0]["amount"] == "3.000"
    retried = invoke(runner, ["jobs", "retry", str(generated["id"]), "--allow-experimental"])[
        "data"
    ]["job"]
    assert retried["id"] != generated["id"]
    assert retried["relation"] == {"parent_job_id": generated["id"], "type": "retry_of"}
    assert retried["inputs"][0]["managed_path"] != generated["inputs"][0]["managed_path"]
    assert (
        subprocess_cli(tmp_path, ["jobs", "show", str(generated["id"])])["cost"]
        == generated["cost"]
    )
    assert sum(method == "POST" for method, _ in server.calls) == 2
    before = list((tmp_path / "data" / "outputs").rglob("*"))
    invoke(runner, ["jobs", "sync", str(generated["id"])])
    invoke(runner, ["jobs", "sync", str(generated["id"])])
    assert before == list((tmp_path / "data" / "outputs").rglob("*"))
    assert sum(method == "POST" for method, _ in server.calls) == 2
    assert CANARY.encode() not in (tmp_path / "data" / "database.sqlite3").read_bytes()


@pytest.mark.parametrize(
    "option,value,code",
    [
        ("--resolution", "4K", 3),
        ("--seed", "4", 3),
        ("--max-images", "2", 3),
        ("--name", "../escape", 3),
        ("--out", "missing-output", 7),
    ],
)
def test_semantic_and_output_errors_are_failed_jobs_without_post(
    tmp_path, offline_cli, option, value, code
):
    runner, server, _ = offline_cli
    failed = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            option,
            value,
        ],
        code,
    )
    assert not failed["ok"] and failed["data"]["job"]["status"] == "failed"
    assert not server.calls


def test_no_key_and_unknown_submit_are_not_automatically_retried(
    tmp_path, offline_cli, monkeypatch
):
    runner, server, _ = offline_cli
    monkeypatch.delenv("POLZA_API_KEY")
    invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--allow-experimental", "--prompt", "robot"],
        4,
    )
    assert not server.calls
    monkeypatch.setenv("POLZA_API_KEY", CANARY)
    server.mode = "uncertain"
    failed = invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--allow-experimental", "--prompt", "robot"],
        4,
    )["data"]["job"]
    assert failed["error"]["code"] == "SUBMIT_UNCERTAIN"
    assert failed["remote_ref"] is None
    invoke(runner, ["jobs", "sync", str(failed["id"])], 3)
    assert len(server.calls) == 1


def test_batch_five_jobs_overlap_bounded_whole_flows_and_expected_failure(
    tmp_path, offline_cli, monkeypatch
):
    runner, server, _ = offline_cli
    server.mode = "batch"
    owned = peak = 0
    original_claim = bootstrap.claim_job

    @contextmanager
    def measured_claim(root, job_id):
        nonlocal owned, peak
        with original_claim(root, job_id):
            owned += 1
            peak = max(owned, peak)
            try:
                yield
            finally:
                owned -= 1

    monkeypatch.setattr(bootstrap, "claim_job", measured_claim)
    paths = []
    for i in range(5):
        path = tmp_path / f"prompt_{i}.md"
        path.write_text("reject" if i == 3 else f"robot {i}", encoding="utf-8")
        paths.append(str(path))
    payload = invoke(
        runner,
        [
            "image",
            "batch",
            *paths,
            "--model",
            MODEL,
            "--allow-experimental",
            "--concurrency",
            "2",
            "--poll-interval",
            "0.01",
        ],
        9,
    )
    assert payload["data"]["completed"] == 4 and payload["data"]["failed"] == 1
    assert peak == server.peak == 2 and owned == 0
    assert sum(method == "POST" for method, _ in server.calls) == 5
    assert len(list((tmp_path / "data" / "outputs").rglob("*.png"))) == 4


@pytest.mark.parametrize(
    "args,code",
    [
        (["version"], 0),
        (["models", "list"], 0),
        (["providers", "list"], 0),
        (["help"], 0),
        (["help", "image.generate"], 0),
        (["config", "show"], 0),
        (["jobs", "recent"], 0),
        (["jobs", "costs", "--month"], 0),
        (["no-such-command"], 2),
        (["image", "generate", "--wat", "secret"], 2),
        (["jobs", "show", "not-an-int"], 2),
        (["jobs", "costs", "--today", "--month"], 2),
        (["--provider", "polza", "models", "list", "--provider", "wrong"], 2),
    ],
)
def test_whole_stdout_json_for_local_and_argv_errors(tmp_path, offline_cli, args, code):
    runner, server, _ = offline_cli
    payload = invoke(runner, args, code)
    assert payload["ok"] == (code == 0)
    assert not server.calls


def test_source_error_no_job_and_help_raw_json_equivalence(tmp_path, offline_cli):
    runner, server, _ = offline_cli
    invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--prompt-file", str(tmp_path / "absent.md")],
        7,
    )
    assert not (tmp_path / "data" / "database.sqlite3").exists()
    for topic in invoke(runner, ["help"])["data"]:
        raw = runner.invoke(app, ["help", topic["topic"], "--raw"])
        assert raw.exit_code == 0
        resolved = invoke(runner, ["help", topic["topic"]])["data"]
        assert raw.stdout == resolved["markdown"]
        assert "{{" not in raw.stdout and not raw.stdout.startswith("---")
    assert not server.calls


def test_timeout_restart_sync_running_keeps_failed_then_completed_is_idempotent(
    tmp_path, offline_cli
):
    runner, server, _ = offline_cli
    server.mode = "running"
    generate_log = []
    job = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
            "--wait-timeout",
            "0.025",
        ],
        6,
        capture=generate_log,
    )["data"]["job"]
    assert job["remote_ref"] and job["error"]["code"] == "JOB_TIMEOUT"

    def events(text):
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    # диагностика различает local wait timeout и recovery, связь с тем же Job видна
    timeout_events = [
        item for item in events(generate_log[0]) if item["event"] == "local_wait_timeout"
    ]
    assert timeout_events and timeout_events[-1]["job_id"] == str(job["id"])
    assert timeout_events[-1]["details"] == {
        "stage": "wait",
        "code": "JOB_TIMEOUT",
        "wait_timeout_ms": 25,
    }
    finished = [item for item in events(generate_log[0]) if item["event"] == "command_finished"]
    assert finished and finished[-1]["details"]["exit_code"] == 6
    assert finished[-1]["command"].endswith("image generate")

    observation_log = []
    observation = invoke(runner, ["jobs", "sync", str(job["id"])], capture=observation_log)
    assert observation["ok"] and "error" not in observation
    observed = observation["data"][0]
    assert observed["status"] == "failed" and observed["error"] == job["error"]
    recovery = [
        item for item in events(observation_log[0]) if item["event"].startswith("recovery_")
    ]
    assert [item["event"] for item in recovery] == ["recovery_started", "recovery_failed"]
    assert all(item["job_id"] == str(job["id"]) for item in recovery)
    assert recovery[0]["details"]["previous_code"] == "JOB_TIMEOUT"
    assert recovery[1]["details"]["reason"] == "still_running"

    refused_log = []
    server.mode = "unauthorized"
    invoke(runner, ["jobs", "sync", str(job["id"])], 4, capture=refused_log)
    refused = [item for item in events(refused_log[0]) if item["event"].startswith("recovery_")]
    assert [item["event"] for item in refused] == ["recovery_started", "recovery_failed"]
    assert all(item["job_id"] == str(job["id"]) for item in refused)
    assert refused[1]["details"]["reason"] == "attempt_failed"
    assert refused[1]["details"]["code"] == "PROVIDER_AUTHENTICATION"

    recovery_log = []
    server.mode = "complete"
    recovered = invoke(runner, ["jobs", "sync", str(job["id"])], capture=recovery_log)["data"][0]
    assert recovered["status"] == "completed"
    assert recovered["recovery"]["previous_error"] == job["error"]
    completed = [item for item in events(recovery_log[0]) if item["event"].startswith("recovery_")]
    assert [item["event"] for item in completed] == ["recovery_started", "recovery_completed"]
    assert all(item["job_id"] == str(job["id"]) for item in completed)
    # подтверждённые cost/usage не теряются после отказов попыток восстановления
    assert recovered["cost"] == {"amount": "3.000", "currency": "RUB"}
    assert recovered["usage"] is not None

    before = list(server.calls)
    final_log = []
    final_sync = invoke(runner, ["jobs", "sync", str(job["id"])], capture=final_log)
    assert final_sync["data"][0] == recovered
    assert server.calls == before
    assert sum(method == "POST" for method, _ in server.calls) == 1
    assert not [item for item in events(final_log[0]) if item["event"].startswith("recovery_")]
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        assert PeeweeJobRepository(manager).get(job["id"]).cost.amount == 3


def test_batch_two_overlapping_jobs_keep_separate_correlation(tmp_path, offline_cli):
    """Batch (L2): два перекрывающихся Job не наследуют идентификатор соседа.

    Один Job завершается успешно, второй — контролируемым отказом скачивания;
    Job IDs в диагностике не смешаны, per-job статусы согласованы с историей,
    общий terminal корректен.
    """
    runner, server, _ = offline_cli
    server.mode = "batch"
    server.fail_second_download = True
    first, second = tmp_path / "first.md", tmp_path / "second.md"
    first.write_text("robot one", encoding="utf-8")
    second.write_text("robot two", encoding="utf-8")
    captured = []
    payload = invoke(
        runner,
        [
            "image",
            "batch",
            str(first),
            str(second),
            "--model",
            MODEL,
            "--allow-experimental",
            "--concurrency",
            "2",
            "--poll-interval",
            "0.01",
        ],
        9,
        capture=captured,
    )
    assert payload["data"]["completed"] == 1 and payload["data"]["failed"] == 1
    assert server.peak == 2  # оба Job реально перекрывались во времени
    jobs = payload["data"]["jobs"]
    done = next(job for job in jobs if job["status"] == "completed")
    lost = next(job for job in jobs if job["status"] == "failed")
    assert done["id"] != lost["id"]
    assert lost["error"]["code"] == "ARTIFACT_DOWNLOAD_FAILED"

    def records(text):
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    all_records = records(captured[0]) + records(
        (tmp_path / "data" / "logs" / "aimedia.log").read_text(encoding="utf-8")
    )
    ids = {str(done["id"]), str(lost["id"])}
    # ни одна запись не несёт чужого или выдуманного идентификатора
    assert {item.get("job_id") for item in all_records if item.get("job_id") is not None} <= ids
    scoped = [item for item in all_records if item.get("job_id") in ids]
    assert scoped
    for item in scoped:
        is_done = item["job_id"] == str(done["id"])
        if item["event"] == "job_state_changed":
            current = item["details"]["current_status"]
            if current == "completed":
                assert is_done
            if current == "failed":
                assert not is_done
        if item["event"] in {"job_completed", "artifact_saved"}:
            assert is_done
    done_names = {item["event"] for item in scoped if item["job_id"] == str(done["id"])}
    lost_names = {item["event"] for item in scoped if item["job_id"] == str(lost["id"])}
    # индивидуальные terminal/status согласованы с историей
    assert "job_completed" in done_names and "job_completed" not in lost_names
    assert {"usage_recorded", "cost_recorded"} <= done_names
    assert {"usage_recorded", "cost_recorded"} <= lost_names  # billing до download сохранён
    finished = [item for item in all_records if item["event"] == "command_finished"]
    assert finished and finished[-1]["details"]["exit_code"] == 9
    assert finished[-1]["command"].endswith("image batch")
    shown_done = subprocess_cli(tmp_path, ["jobs", "show", str(done["id"])])
    shown_lost = subprocess_cli(tmp_path, ["jobs", "show", str(lost["id"])])
    assert shown_done["status"] == "completed" and shown_done["cost"] is not None
    assert shown_lost["status"] == "failed"
    assert shown_lost["error"]["code"] == "ARTIFACT_DOWNLOAD_FAILED"
    assert shown_lost["cost"] is not None


@pytest.mark.parametrize("mode,exit_code", [("retry-get", 0), ("interrupt", 130)])
def test_safe_get_retry_and_local_interrupt_never_repeat_submit(
    tmp_path, offline_cli, mode, exit_code
):
    runner, server, _ = offline_cli
    server.mode = mode
    payload = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
        ],
        exit_code,
    )
    assert sum(method == "POST" for method, _ in server.calls) == 1
    assert all(method in {"POST", "GET"} for method, _ in server.calls)
    if mode == "interrupt":
        shown = subprocess_cli(tmp_path, ["jobs", "recent"])[0]
        assert shown["remote_ref"]["remote_job_id"] == "aig_1"
        assert shown["error"]["code"] == "JOB_WAIT_INTERRUPTED"
        server.mode = "complete"
        recovered = invoke(runner, ["jobs", "sync", str(shown["id"])])["data"][0]
        assert recovered["status"] == "completed"
        assert sum(method == "POST" for method, _ in server.calls) == 1
    else:
        assert payload["data"]["job"]["status"] == "completed"
        assert sum(method == "GET" for method, _ in server.calls) == 3


SYNTHETIC_EXPERIMENTAL_YAML = """\
schema_version: 1
id: synthetic-experimental
name: Synthetic Experimental
family: image
status: experimental
inputs:
  prompt:
    required: true
outputs:
  images:
    min: 1
    max: 1
providers:
  polza:
    remote_model_id: synthetic/experimental-model
"""


def test_experimental_model_gate_requires_flag_and_config_no_clobber(
    tmp_path, offline_cli, monkeypatch
):
    """Гейт живёт на синтетической experimental-модели: встроенные записи уже active.

    Без флага — отказ до HTTP с INVALID_PARAMETER_VALUE; с флагом гейт пройден
    и отказывает уже проверка ключа; встроенная active-модель без флага также
    доходит только до проверки ключа. Ни одна ветка не создаёт вызова к серверу.
    """
    runner, server, _ = offline_cli
    monkeypatch.setattr(
        bootstrap,
        "load_builtin_registry",
        lambda: (*load_builtin_registry(), parse_model_record(SYNTHETIC_EXPERIMENTAL_YAML)),
    )
    rejected = invoke(
        runner, ["image", "generate", "--model", "synthetic-experimental", "--prompt", "robot"], 3
    )
    assert rejected["data"]["job"]["status"] == "failed" and not server.calls
    assert rejected["data"]["job"]["error"]["code"] == "INVALID_PARAMETER_VALUE"
    monkeypatch.delenv("POLZA_API_KEY", raising=False)
    passed_gate = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            "synthetic-experimental",
            "--allow-experimental",
            "--prompt",
            "robot",
        ],
        4,
    )["data"]["job"]
    assert passed_gate["error"]["code"] == "PROVIDER_AUTHENTICATION" and not server.calls
    active_without_flag = invoke(
        runner, ["image", "generate", "--model", MODEL, "--prompt", "robot"], 4
    )["data"]["job"]
    assert active_without_flag["error"]["code"] == "PROVIDER_AUTHENTICATION" and not server.calls
    path = tmp_path / "settings.toml"
    invoke(runner, ["config", "init", "--file", str(path)])
    original = path.read_bytes()
    invoke(runner, ["config", "init", "--file", str(path)], 7)
    assert path.read_bytes() == original and CANARY.encode() not in original
    assert invoke(runner, ["--config", str(path), "config", "validate"])["ok"]


def test_sync_reuses_real_persisted_partial_files_without_duplicate_cost_or_output(
    tmp_path, offline_cli
):
    runner, server, _ = offline_cli
    server.output_count = 2
    server.fail_second_download = True
    failed = invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--allow-experimental", "--prompt", "robot"],
        7,
    )["data"]["job"]
    assert len(failed["result"]["artifacts"]) == 1
    first = failed["result"]["artifacts"][0]
    assert len(list((tmp_path / "data" / "outputs").rglob("*.png"))) == 1
    completed = invoke(runner, ["jobs", "sync", str(failed["id"])])["data"][0]
    assert completed["status"] == "completed"
    assert completed["result"]["artifacts"][0] == first
    assert len(completed["result"]["artifacts"]) == 2
    assert len(list((tmp_path / "data" / "outputs").rglob("*.png"))) == 2
    before = list(server.calls)
    assert invoke(runner, ["jobs", "sync", str(failed["id"])])["data"][0] == completed
    assert before == server.calls
    assert completed["cost"] == failed["cost"]
    assert subprocess_cli(tmp_path, ["jobs", "costs"])["totals"][0]["amount"] == "3.000"
    assert sum(method == "POST" for method, _ in server.calls) == 1


def test_sync_reports_artifact_integrity_failure(tmp_path, offline_cli, monkeypatch):
    from aimedia.domain.artifacts import ArtifactRole

    runner, server, _ = offline_cli
    # Точка final conversion failure (C3): ORIGINAL публикуется, FINAL не создаётся.
    original_save = bootstrap.PillowArtifactStorage.save
    fail = True

    def failing_final_save(*args, **kwargs):
        if fail and kwargs.get("role") is ArtifactRole.FINAL:
            raise OSError(CANARY)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(bootstrap.PillowArtifactStorage, "save", failing_final_save)
    failed = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--keep-original",
        ],
        7,
    )["data"]["job"]
    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "IMAGE_FINALIZATION_FAILED"
    assert [artifact["role"] for artifact in failed["result"]["artifacts"]] == ["original"]
    fail = False
    original_path = tmp_path / "data" / failed["result"]["artifacts"][0]["local_path"]
    assert original_path.is_file()
    original_path.unlink()
    failed_sync = invoke(runner, ["jobs", "sync", str(failed["id"])], 7)
    assert not failed_sync["ok"]
    assert failed_sync["error"]["code"] == "ARTIFACT_INTEGRITY_FAILED"
    assert failed_sync["error"]["details"]["reason"] == "missing"
    # C5: исход каждой попытки виден отдельно от первого failure envelope.
    assert failed_sync["error"]["details"]["attempts"] == [
        {
            "job_id": failed["id"],
            "error": failed_sync["error"] | {"details": {"reason": "missing"}},
        }
    ]
    observed = failed_sync["data"][0]
    # Current integrity failure не подменяет прежний FAILED error и подтверждённые факты.
    assert observed["status"] == "failed"
    assert observed["error"] == failed["error"]
    assert observed["cost"] == failed["cost"]
    assert observed["remote_ref"] == failed["remote_ref"]
    # Один POST, никаких новых файлов и повторной генерации.
    assert sum(method == "POST" for method, _ in server.calls) == 1
    assert not list((tmp_path / "data" / "outputs").rglob("*.png"))
    assert subprocess_cli(tmp_path, ["jobs", "show", str(failed["id"])])["error"] == failed["error"]


@pytest.mark.parametrize("previous_status", ["submitted", "failed"])
@pytest.mark.parametrize(
    "mode,code,error_code",
    [
        ("unauthorized", 4, "PROVIDER_AUTHENTICATION"),
        ("remote-failed", 5, "REMOTE_GENERATION_FAILED"),
        ("local-failed", 7, "IMAGE_FINALIZATION_FAILED"),
    ],
)
def test_sync_reports_current_failure_not_previous_job_error(
    tmp_path, offline_cli, monkeypatch, previous_status, mode, code, error_code
):
    from aimedia.domain.job import Job

    runner, server, _ = offline_cli
    server.mode = "interrupt"
    invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--allow-experimental", "--prompt", "robot"],
        130,
    )
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        repository = PeeweeJobRepository(manager)
        original = repository.list_recent()[0]
        if previous_status == "submitted":
            original = repository.save(
                Job.model_validate(
                    {
                        **original.model_dump(),
                        "status": "submitted",
                        "error": None,
                        "completed_at": None,
                    }
                )
            )
    server.mode = mode if mode != "local-failed" else "complete"
    if mode == "local-failed":

        def fail_save(*args, **kwargs):
            raise OSError(CANARY)

        monkeypatch.setattr(bootstrap.PillowArtifactStorage, "save", fail_save)
    failed = invoke(runner, ["jobs", "sync", str(original.id)], code)
    assert not failed["ok"] and failed["error"]["code"] == error_code
    if mode == "unauthorized":
        assert failed["error"]["provider_code"] == "api_key_revoked"
        assert failed["error"]["details"]["http_status"] == 401
        assert failed["error"]["details"]["reason"] == "noProvidersForModel"
        # C5: исход попытки — тот же текущий error без вложенного списка attempts.
        [attempt] = failed["error"]["details"]["attempts"]
        assert attempt["job_id"] == original.id
        assert attempt["error"] == {
            **failed["error"],
            "details": {"http_status": 401, "reason": "noProvidersForModel"},
        }
    observed = failed["data"][0]
    assert observed["status"] == "failed"
    assert observed["remote_ref"] == original.remote_ref.model_dump(mode="json")
    if previous_status == "failed":
        assert observed["error"] == original.error.model_dump(mode="json")
        assert failed["error"]["code"] != observed["error"]["code"]
    else:
        assert observed["error"]["code"] == error_code
    assert sum(method == "POST" for method, _ in server.calls) == 1
    assert all(method in {"POST", "GET"} for method, _ in server.calls)
    assert (
        subprocess_cli(tmp_path, ["jobs", "show", str(original.id)])["error"] == observed["error"]
    )


def test_retry_preserves_out_name_and_original_without_clobber(tmp_path, offline_cli):
    """C4: retry наследует out/name/keep-original; занятое имя получает suffix."""
    runner, server, _ = offline_cli
    out_dir = tmp_path / "shots"
    out_dir.mkdir()
    args = [
        "image",
        "generate",
        "--model",
        MODEL,
        "--allow-experimental",
        "--prompt",
        "robot",
        "--format",
        "webp",
        "--keep-original",
        "--name",
        "character",
        "--out",
        str(out_dir),
    ]
    original = invoke(runner, args)["data"]["job"]
    assert original["status"] == "completed"
    first = {path.name: path.read_bytes() for path in out_dir.iterdir()}
    assert set(first) == {"character.webp", "character_original.png"}
    retried = invoke(runner, ["jobs", "retry", str(original["id"]), "--allow-experimental"])[
        "data"
    ]["job"]
    assert retried["id"] != original["id"]
    assert retried["relation"] == {"parent_job_id": original["id"], "type": "retry_of"}
    assert retried["result"]["metadata"]["output"] == {
        "directory": str(out_dir),
        "base_name": "character",
        "keep_original": True,
    }
    assert [artifact["role"] for artifact in retried["result"]["artifacts"]] == [
        "original",
        "final",
    ]
    # Занятое имя не перезаписывается: no-clobber suffix, исходные bytes не тронуты.
    after = {path.name: path.read_bytes() for path in out_dir.iterdir()}
    assert set(after) == {
        "character.webp",
        "character_original.png",
        "character_002.webp",
        "character_original_002.png",
    }
    assert after["character.webp"] == first["character.webp"]
    assert after["character_original.png"] == first["character_original.png"]
    # Исходный Job финансово и содержательно неизменён.
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(original["id"])])
    assert shown["cost"] == original["cost"]
    assert shown["result"]["artifacts"] == original["result"]["artifacts"]
    assert sum(method == "POST" for method, _ in server.calls) == 2


def test_retry_missing_original_output_dir_never_posts(tmp_path, offline_cli):
    """C4: исчезнувший explicit out — FAILED нового Job до POST, без managed fallback."""
    runner, server, _ = offline_cli
    out_dir = tmp_path / "gone"
    out_dir.mkdir()
    original = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--name",
            "character",
            "--out",
            str(out_dir),
        ],
    )["data"]["job"]
    for path in out_dir.iterdir():
        path.unlink()
    out_dir.rmdir()
    posts = sum(method == "POST" for method, _ in server.calls)
    failed = invoke(runner, ["jobs", "retry", str(original["id"]), "--allow-experimental"], 7)[
        "data"
    ]["job"]
    assert failed["id"] != original["id"]
    assert failed["relation"] == {"parent_job_id": original["id"], "type": "retry_of"}
    assert failed["status"] == "failed" and failed["error"] is not None
    # Ни одного POST и никакого скрытого переключения на managed output.
    assert sum(method == "POST" for method, _ in server.calls) == posts
    assert not list((tmp_path / "data" / "outputs").rglob("*"))
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(original["id"])])
    assert shown["status"] == "completed" and shown["cost"] == original["cost"]


def test_sync_all_reports_busy_and_completed_outcomes(tmp_path, offline_cli):
    """C5: занятость одного Job не прерывает sync-all; busy — JOB_OWNED, не FAILED."""
    runner, server, _ = offline_cli
    server.mode = "running"
    ready = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
            "--wait-timeout",
            "0.025",
        ],
        6,
    )["data"]["job"]
    busy = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
            "--wait-timeout",
            "0.025",
        ],
        6,
    )["data"]["job"]
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        repository = PeeweeJobRepository(manager)
        busy_submitted = repository.save(
            Job.model_validate(
                {
                    **repository.get(busy["id"]).model_dump(),
                    "status": "submitted",
                    "error": None,
                    "completed_at": None,
                }
            )
        )
    server.mode = "complete"
    posts = sum(method == "POST" for method, _ in server.calls)
    with claim_job(tmp_path / "data", busy["id"]):
        payload = invoke(runner, ["jobs", "sync", "--all"], 8)
    assert payload["ok"] is False
    error = payload["error"]
    # Обычная занятость — не database corruption: отдельный code и своё сообщение.
    assert error["code"] == "JOB_OWNED"
    assert error["retryable"] is True
    assert error["message"] == "Job уже исполняется другим локальным процессом"
    attempts = error["details"]["attempts"]
    assert [entry["job_id"] for entry in attempts] == [busy["id"], ready["id"]]
    assert attempts[0]["error"]["code"] == "JOB_OWNED"
    assert attempts[1]["error"] is None
    busy_view, ready_view = payload["data"]
    # Занятый Job получает текущий JOB_OWNED без изменения записи и без FAILED.
    assert busy_view["id"] == busy["id"]
    assert busy_view["status"] == "submitted" and busy_view["error"] is None
    assert ready_view["id"] == ready["id"] and ready_view["status"] == "completed"
    assert sum(method == "POST" for method, _ in server.calls) == posts
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        assert PeeweeJobRepository(manager).get(busy["id"]) == busy_submitted


def test_sync_all_isolation_preserves_current_errors(tmp_path, offline_cli, monkeypatch):
    """C5: исходы изолированы; текущая ошибка попытки не подменяется прежним Job.error."""
    from aimedia.domain.artifacts import ArtifactRole

    runner, server, _ = offline_cli
    generate = ["image", "generate", "--model", MODEL, "--allow-experimental", "--prompt", "robot"]
    timed = [*generate, "--poll-interval", "0.01", "--wait-timeout", "0.025"]
    server.mode = "running"
    ok = invoke(runner, timed, 6)["data"]["job"]
    original_save = bootstrap.PillowArtifactStorage.save
    fail = True

    def failing_final_save(*args, **kwargs):
        if fail and kwargs.get("role") is ArtifactRole.FINAL:
            raise OSError(CANARY)
        return original_save(*args, **kwargs)

    monkeypatch.setattr(bootstrap.PillowArtifactStorage, "save", failing_final_save)
    server.mode = "complete"
    bad = invoke(runner, [*generate, "--keep-original"], 7)["data"]["job"]
    fail = False
    bad_error = bad["error"]
    (tmp_path / "data" / bad["result"]["artifacts"][0]["local_path"]).unlink()
    server.mode = "running"
    guard = invoke(runner, timed, 6)["data"]["job"]
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        repository = PeeweeJobRepository(manager)
        repository.save(
            Job.model_validate(
                {**repository.get(guard["id"]).model_dump(), "remote_model_id": None}
            )
        )
    server.mode = "complete"
    posts = sum(method == "POST" for method, _ in server.calls)
    payload = invoke(runner, ["jobs", "sync", "--all"], 3)
    assert payload["ok"] is False
    error = payload["error"]
    # Первый failure в стабильном порядке выбора (id desc) + исходы каждой попытки.
    assert error["code"] == "INVALID_PARAMETER_VALUE"
    attempts = error["details"]["attempts"]
    assert [entry["job_id"] for entry in attempts] == [guard["id"], bad["id"], ok["id"]]
    assert attempts[0]["error"]["code"] == "INVALID_PARAMETER_VALUE"
    assert attempts[1]["error"]["code"] == "ARTIFACT_INTEGRITY_FAILED"
    assert attempts[1]["error"]["details"] == {"reason": "missing"}
    assert attempts[2]["error"] is None
    guard_view, bad_view, ok_view = payload["data"]
    assert guard_view["error"] == guard["error"]
    assert bad_view["error"] == bad_error
    assert ok_view["status"] == "completed"
    assert ok_view["recovery"]["previous_error"] == ok["error"]
    assert sum(method == "POST" for method, _ in server.calls) == posts


@pytest.mark.parametrize(
    "argv",
    [
        ["jobs", "reconcile", "1", "--receipt", "RECEIPT", "--json"],
        ["jobs", "reconcile", "1", "--receipt=RECEIPT", "--json"],
        ["--json", "jobs", "reconcile", "1", "--receipt", "RECEIPT"],
        ["jobs", "reconcile", "1", "--json", "--receipt"],
    ],
)
def test_reconcile_receipt_option_forms_are_safe_argv_errors_without_http(
    tmp_path, offline_cli, argv
):
    # Related C1 regression: --receipt joins VALUE_OPTIONS, so both forms and
    # the global-flag permutation stay on the safe argv boundary.
    runner, server, _ = offline_cli
    missing = str(tmp_path / "absent-receipt.json")
    argv = [token.replace("RECEIPT", missing) for token in argv]
    expected = 2 if argv[-1] == "--receipt" else 3
    response = runner.invoke(app, argv)
    assert response.exit_code == expected, (response.stdout, response.stderr)
    payload = json.loads(response.stdout)
    assert not payload["ok"]
    assert payload["error"]["code"] in {"INVALID_ARGUMENT", "INVALID_RECOVERY_RECEIPT"}
    assert not server.calls


@pytest.mark.parametrize("command", ["generate", "batch"])
def test_invalid_format_is_json_syntax_error_before_source_reading_or_job(
    tmp_path, offline_cli, command
):
    runner, server, _ = offline_cli
    args = ["image", command]
    if command == "batch":
        args.append(str(tmp_path / "not-read.md"))
    else:
        args += ["--prompt-file", str(tmp_path / "not-read.md")]
    payload = invoke(runner, [*args, "--model", MODEL, "--format", "invalid_canary"], 2)
    assert not payload["ok"] and payload["error"]["code"] == "INVALID_ARGUMENT"
    assert not (tmp_path / "data" / "database.sqlite3").exists()
    assert not server.calls


def test_valid_jpg_parser_alias_creates_real_jpeg_artifact(tmp_path, offline_cli):
    runner, server, _ = offline_cli
    job = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--format",
            "jpg",
        ],
    )["data"]["job"]
    assert job["request"]["final_format"] == "jpeg"
    artifact = job["result"]["artifacts"][0]
    assert artifact["mime_type"] == "image/jpeg"
    with Image.open(tmp_path / "data" / artifact["local_path"]) as image:
        assert image.format == "JPEG"
    assert sum(method == "POST" for method, _ in server.calls) == 1


MIE_MODEL = "gpt-5-4-image-2-mie"
MIE_REMOTE = "openai/gpt-5.4-image-2"


def configure_mie(server, count):
    server.expected_model = MIE_REMOTE
    server.requested_count = count
    server.output_count = count
    server.billed_cost = f"{count * 4}.000"
    server.mode = "count"


def mie_args(count):
    return [
        "image",
        "generate",
        "--model",
        MIE_MODEL,
        "--allow-experimental",
        "--prompt",
        "robot",
        "--max-images",
        str(count),
        "--poll-interval",
        "0.01",
    ]


@pytest.mark.parametrize("count", [1])
@pytest.mark.parametrize("keep_original", [False, True])
def test_mie_single_one_post_durable_ref_billing_before_verified_files(
    tmp_path, offline_cli, count, keep_original
):
    runner, server, backends = offline_cli
    configure_mie(server, count)
    database = tmp_path / "data" / "database.sqlite3"

    def durable_ref():
        with DatabaseManager(database) as manager:
            job = PeeweeJobRepository(manager).list_recent()[0]
            assert job.remote_ref.remote_job_id == "aig_1"
            assert job.remote_ref.operation.value == "media"
            assert job.remote_model_id == MIE_REMOTE
            assert job.submitted_at is not None

    def billed_before_download():
        durable_ref()
        with DatabaseManager(database) as manager:
            job = PeeweeJobRepository(manager).list_recent()[0]
            assert str(job.cost.amount) == server.billed_cost
            assert job.status.value != "completed"

    server.before_get = durable_ref
    server.before_download = billed_before_download
    args = [*mie_args(count), "--format", "webp", "--name", "robot"]
    if keep_original:
        args += ["--keep-original"]
    generated = invoke(runner, args)["data"]["job"]
    assert generated["status"] == "completed"
    assert generated["request"]["max_images"] == count
    artifacts = generated["result"]["artifacts"]
    assert len([a for a in artifacts if a["role"] == "final"]) == count
    assert len(artifacts) == count * (2 if keep_original else 1)
    for artifact in artifacts:
        path = tmp_path / "data" / artifact["local_path"]
        content = path.read_bytes()
        assert hashlib.sha256(content).hexdigest() == artifact["sha256"]
        assert len(content) == artifact["size_bytes"]
        with Image.open(path) as image:
            image.load()
            assert image.format == ("PNG" if artifact["role"] == "original" else "WEBP")
    assert len(backends[0].connects) == count
    assert sum(method == "POST" for method, _ in server.calls) == 1
    assert sum(method == "GET" for method, _ in server.calls) == 2
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(generated["id"])])
    assert {key: shown[key] for key in generated} == generated
    assert all(item["exists"] for item in shown["artifact_files"])
    assert subprocess_cli(tmp_path, ["jobs", "costs"])["totals"][0]["amount"] == server.billed_cost


def seed_historical_mie_job(tmp_path, offline_cli, count):
    """Disposable historical count snapshot, never a new builtin count>1 submit.

    The composed CLI first establishes a durable ref with today's single output
    request. Only the fixture's SQLite snapshot represents an old multi-output
    request; all following public sync calls must be GET-only.
    """
    from aimedia.domain.job import Job

    runner, server, _ = offline_cli
    configure_mie(server, 1)
    server.mode = "interrupt"
    invoke(runner, mie_args(1), 130)
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        repository = PeeweeJobRepository(manager)
        job = repository.list_recent()[0]
        assert job.remote_ref is not None and job.cost is None
        data = job.model_dump()
        data["request"]["max_images"] = count
        data.update(status="submitted", error=None, completed_at=None)
        historical = repository.save(Job.model_validate(data))
    server.mode = "count"
    server.output_count = count
    server.billed_cost = f"{count * 4}.000"
    return historical.id


@pytest.mark.parametrize("count,returned", [(2, 1), (4, 2)])
def test_historical_mie_short_result_keeps_billing_ref_reopen_then_get_only_recovery(
    tmp_path, offline_cli, count, returned
):
    runner, server, backends = offline_cli
    historical_id = seed_historical_mie_job(tmp_path, offline_cli, count)
    server.output_count = returned
    failed = invoke(runner, ["jobs", "sync", str(historical_id)], 4)["data"][0]
    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "PROVIDER_INCOMPLETE_RESULT"
    assert failed["error"]["retryable"] is True
    assert failed["cost"]["amount"] == server.billed_cost
    assert failed["remote_ref"]["remote_job_id"] == "aig_1"
    assert not any(backend.connects for backend in backends)
    assert not list((tmp_path / "data" / "outputs").rglob("*.png"))
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(failed["id"])])
    assert {key: shown[key] for key in failed} == failed
    before = list(server.calls)
    invoke(runner, ["jobs", "sync", str(failed["id"])], 4)
    assert all(method == "GET" for method, _ in server.calls[len(before) :])
    server.output_count = count
    completed = invoke(runner, ["jobs", "sync", str(failed["id"])])["data"][0]
    assert completed["status"] == "completed"
    assert len(completed["result"]["artifacts"]) == count
    assert completed["recovery"]["previous_error"] == failed["error"]
    assert completed["cost"] == failed["cost"]
    assert sum(method == "POST" for method, _ in server.calls) == 1
    assert subprocess_cli(tmp_path, ["jobs", "costs"])["totals"][0]["amount"] == server.billed_cost


def test_historical_mie_second_download_failure_reuses_partial_without_post(tmp_path, offline_cli):
    runner, server, _ = offline_cli
    historical_id = seed_historical_mie_job(tmp_path, offline_cli, 2)
    server.fail_second_download = True
    failed = invoke(runner, ["jobs", "sync", str(historical_id)], 7)["data"][0]
    assert failed["status"] == "failed"
    first = failed["result"]["artifacts"][0]
    completed = invoke(runner, ["jobs", "sync", str(failed["id"])])["data"][0]
    assert completed["status"] == "completed"
    assert completed["result"]["artifacts"][0] == first
    assert len(list((tmp_path / "data" / "outputs").rglob("*.png"))) == 2
    assert completed["cost"] == failed["cost"]
    assert sum(method == "POST" for method, _ in server.calls) == 1


@pytest.mark.parametrize(
    "model,count",
    [(MIE_MODEL, 2), (MIE_MODEL, 5), (MODEL, 2), ("gemini-3-1-flash-image-preview", 2)],
)
def test_count_rejection_before_http(tmp_path, offline_cli, model, count):
    runner, server, backends = offline_cli
    args = mie_args(count)
    args[args.index(MIE_MODEL)] = model
    job = invoke(runner, args, 3)["data"]["job"]
    assert job["status"] == "failed" and not job["remote_ref"]
    assert not server.calls and not backends[0].connects


def test_mie_packaged_views_help_and_missing_key(tmp_path, offline_cli, monkeypatch):
    runner, server, _ = offline_cli
    model = invoke(runner, ["models", "show", MIE_MODEL])["data"]
    assert model["remote_model_id"] == MIE_REMOTE
    assert model["status"] == "active"
    assert model["parameters"]["max_images"]["default"] == 1
    assert model["parameters"]["resolution"]["values"] == ["1K", "2K", "4K"]
    assert model["parameters"]["max_images"]["max"] == 1
    assert model["inputs"]["images"]["max"] == 16
    assert model["pricing"]["by_resolution"] == {"1K": "4", "2K": "7", "4K": "11"}
    assert model["pricing"]["unit_parameter"] is None
    assert "NOT_LIVE_VERIFIED" in model["provenance"]["source"]
    help_view = invoke(runner, ["help", "models.capabilities"])["data"]["markdown"]
    assert MIE_REMOTE in help_view and "input.max_images" in help_view
    monkeypatch.delenv("POLZA_API_KEY", raising=False)
    job = invoke(runner, mie_args(1), 4)["data"]["job"]
    assert job["request"]["max_images"] == 1
    assert job["error"]["code"] == "PROVIDER_AUTHENTICATION"
    assert not server.calls


@pytest.mark.parametrize(
    "extra",
    [
        ["--resolution", "2K"],
        ["--resolution", "4K"],
        ["--resolution", "4K", "--aspect-ratio", "1:1"],
        ["--resolution", "8K"],
        ["--aspect-ratio", "2:3"],
        ["--quality", "high"],
        ["--seed", "1"],
    ],
)
def test_mie_invalid_pairs_and_undeclared_settings_rejected_before_http(
    tmp_path, offline_cli, extra
):
    runner, server, _ = offline_cli
    job = invoke(runner, [*mie_args(1), *extra], 3)["data"]["job"]
    assert job["status"] == "failed" and job["cost"] is None
    assert not server.calls


def test_mie_zero_images_is_malformed_submit_not_known_billing_or_resubmit(tmp_path, offline_cli):
    runner, server, backends = offline_cli
    configure_mie(server, 1)
    server.mode = "complete"
    server.output_count = 0
    job = invoke(runner, mie_args(1), 4)["data"]["job"]
    assert job["error"]["code"] == "SUBMIT_UNCERTAIN"
    assert job["error"]["retryable"] is None
    assert job["remote_ref"] is None and job["cost"] is None
    assert not backends[0].connects
    invoke(runner, ["jobs", "sync", str(job["id"])], 3)
    assert sum(method == "POST" for method, _ in server.calls) == 1


def test_historical_mie_malformed_zero_get_preserves_previously_confirmed_ref_cost(
    tmp_path, offline_cli
):
    runner, server, _ = offline_cli
    historical_id = seed_historical_mie_job(tmp_path, offline_cli, 2)
    server.output_count = 1
    failed = invoke(runner, ["jobs", "sync", str(historical_id)], 4)["data"][0]
    server.output_count = 0
    server.billed_cost = "0"
    malformed = invoke(runner, ["jobs", "sync", str(failed["id"])], 4)
    assert malformed["error"]["code"] == "PROVIDER_INVALID_RESPONSE"
    observed = malformed["data"][0]
    assert observed["remote_ref"] == failed["remote_ref"]
    assert observed["cost"] == failed["cost"]
    assert observed["status"] == "failed"
    assert not observed["result"]["artifacts"]
    assert sum(method == "POST" for method, _ in server.calls) == 1


@pytest.mark.parametrize(
    "status,provider_code,reason",
    [
        (400, "BAD_REQUEST", "noProvidersForModel"),
        (401, "api_key_revoked", "noProvidersForModel"),
        (408, "REQUEST_TIMEOUT", "noProvidersForModel"),
        (503, "SERVICE_UNAVAILABLE", "noProvidersForModel"),
        (400, CANARY, CANARY),
        (400, "BAD_REQUEST_" + CANARY, "noProvidersForModel_" + CANARY),
        (400, {}, []),
    ],
)
def test_http_diagnostics_current_generate_error_db_and_restart_show(
    tmp_path, offline_cli, monkeypatch, caplog, status, provider_code, reason
):
    runner, server, _ = offline_cli
    caplog.set_level("DEBUG")
    configure_mie(server, 1)
    calls = []

    def reject(request):
        calls.append(request.method)
        assert json.loads(request.content)["input"]["max_images"] == 1
        return httpx.Response(
            status,
            json={
                "error": {
                    "code": provider_code,
                    "message": CANARY,
                    "trace_id": CANARY,
                    "details": {"raw": CANARY, "headers": CANARY, "url": CANARY},
                    "metadata": {"reason": reason, "raw": CANARY, "provider_name": CANARY},
                },
                "trace_id": CANARY,
            },
            headers={"X-Provider-Raw": CANARY},
        )

    monkeypatch.setattr(server, "handle", reject)
    payload = invoke(runner, mie_args(1), 4)
    error = payload["error"]
    job = payload["data"]["job"]
    assert job["status"] == "failed" and job["error"] == error
    known_code = (
        provider_code
        if isinstance(provider_code, str)
        and provider_code
        in {"BAD_REQUEST", "api_key_revoked", "REQUEST_TIMEOUT", "SERVICE_UNAVAILABLE"}
        else None
    )
    assert error["provider_code"] == known_code
    assert error["details"] == {
        "http_status": status,
        **({"reason": reason} if reason == "noProvidersForModel" else {}),
    }
    assert error["code"] == (
        "SUBMIT_UNCERTAIN"
        if status in {408, 503}
        else "PROVIDER_AUTHENTICATION"
        if status == 401
        else "PROVIDER_HTTP_ERROR"
    )
    if status in {408, 503}:
        assert error["retryable"] is None
    assert job["remote_ref"] is None and job["cost"] is None
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(job["id"])])
    assert shown["error"] == error
    assert calls == ["POST"] and not server.calls
    assert CANARY not in caplog.text
    for file in (tmp_path / "data").glob("*.sqlite3*"):
        assert CANARY.encode() not in file.read_bytes()


def test_historical_short_base_result_cost_four_and_legacy_qualifier_snapshot_survive_get_only_sync(
    tmp_path, offline_cli
):
    from aimedia.domain.job import Job

    runner, server, _ = offline_cli
    historical_id = seed_historical_mie_job(tmp_path, offline_cli, 2)
    server.output_count = 1
    server.billed_cost = "4.000"
    failed = invoke(runner, ["jobs", "sync", str(historical_id)], 4)["data"][0]
    assert failed["error"]["code"] == "PROVIDER_INCOMPLETE_RESULT"
    assert failed["cost"] == {"amount": "4.000", "currency": "RUB"}
    assert failed["remote_ref"] and failed["usage"]["output_units"] == 1
    # Disposable historical fixture: updating Registry never migrates old bindings.
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        repository = PeeweeJobRepository(manager)
        stored = repository.get(failed["id"])
        legacy = repository.save(
            Job.model_validate(
                {
                    **stored.model_dump(),
                    "remote_model_id": "openai/gpt-5.4-image-2@mie",
                }
            )
        )
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(legacy.id)])
    for field in ("remote_model_id", "remote_ref", "request", "cost", "error"):
        assert shown[field] == legacy.model_dump(mode="json")[field]
    with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
        assert PeeweeJobRepository(manager).get(legacy.id) == legacy
    server.output_count = 2
    recovered = invoke(runner, ["jobs", "sync", str(legacy.id)])["data"][0]
    assert recovered["status"] == "completed"
    assert recovered["remote_model_id"] == "openai/gpt-5.4-image-2@mie"
    assert recovered["remote_ref"] == failed["remote_ref"]
    assert recovered["cost"] == failed["cost"]
    assert recovered["recovery"]["previous_error"] == failed["error"]
    assert sum(method == "POST" for method, _ in server.calls) == 1


MIE_VALID_PAIRS = [
    (resolution, ratio)
    for resolution in ("1K", "2K", "4K")
    for ratio in ("auto", "1:1", "9:16", "16:9", "4:3", "3:4")
    if not (ratio == "auto" and resolution != "1K") and not (ratio == "1:1" and resolution == "4K")
]


@pytest.mark.parametrize("resolution,ratio", MIE_VALID_PAIRS)
def test_mie_single_cli_all_documented_pairs_one_post_price11(
    tmp_path, offline_cli, resolution, ratio
):
    runner, server, _ = offline_cli
    configure_mie(server, 1)
    server.expected_resolution = resolution
    server.expected_ratio = ratio
    server.billed_cost = {"1K": "4.000", "2K": "7.000", "4K": "11.000"}[resolution]
    job = invoke(runner, [*mie_args(1), "--resolution", resolution, "--aspect-ratio", ratio])[
        "data"
    ]["job"]
    assert job["status"] == "completed" and job["remote_model_id"] == MIE_REMOTE
    assert job["cost"]["amount"] == server.billed_cost
    assert job["request"]["resolution"] == resolution
    assert job["request"]["aspect_ratio"] == ratio
    assert len(job["result"]["artifacts"]) == 1
    assert sum(method == "POST" for method, _ in server.calls) == 1


@pytest.mark.parametrize("final_format", ["png", "jpeg", "webp"])
def test_mie_single_multi_input_png_jpeg_2k_16_9_archives_deleted_sources_and_reopens_fts(
    tmp_path, offline_cli, final_format
):
    runner, server, _ = offline_cli
    configure_mie(server, 1)
    server.expected_resolution = "2K"
    server.expected_ratio = "16:9"
    server.billed_cost = "7.000"
    jpeg = io.BytesIO()
    Image.new("RGB", (4, 3), "blue").save(jpeg, format="JPEG")
    contents = [png_bytes(), jpeg.getvalue()]
    paths = [tmp_path / "geometryguide.png", tmp_path / "paletteguide.jpeg"]
    for path, content in zip(paths, contents, strict=True):
        path.write_bytes(content)
    server.expected_references = [("image/png", contents[0]), ("image/jpeg", contents[1])]
    deleted = False

    def verify_archives_then_delete_sources():
        nonlocal deleted
        with DatabaseManager(tmp_path / "data" / "database.sqlite3") as manager:
            stored = PeeweeJobRepository(manager).list_recent()[0]
            assert stored.remote_ref is not None and len(stored.inputs) == 2
            for ref, content in zip(stored.inputs, contents, strict=True):
                copy = tmp_path / "data" / ref.managed_path
                assert copy.read_bytes() == content
                assert ref.sha256 == hashlib.sha256(content).hexdigest()
        if not deleted:
            for path in paths:
                path.unlink()
            deleted = True

    server.before_get = verify_archives_then_delete_sources
    job = invoke(
        runner,
        [
            *mie_args(1),
            "--resolution",
            "2K",
            "--aspect-ratio",
            "16:9",
            "--image",
            str(paths[0]),
            "--image",
            str(paths[1]),
            "--format",
            final_format,
        ],
    )["data"]["job"]
    assert job["status"] == "completed" and deleted and not any(p.exists() for p in paths)
    assert job["cost"] == {"amount": "7.000", "currency": "RUB"}
    assert job["usage"]["output_units"] == 1 and len(job["result"]["artifacts"]) == 1
    artifact = job["result"]["artifacts"][0]
    with Image.open(tmp_path / "data" / artifact["local_path"]) as image:
        image.load()
        assert image.format == final_format.upper()
    shown = subprocess_cli(tmp_path, ["jobs", "show", str(job["id"])])
    assert shown["inputs"] == job["inputs"] and shown["cost"] == job["cost"]
    assert len(shown["managed_inputs"]) == 2
    for item, content in zip(shown["managed_inputs"], contents, strict=True):
        with Image.open(item["path"]) as image:
            image.load()
        assert Path(item["path"]).read_bytes() == content
    found = subprocess_cli(tmp_path, ["jobs", "search", "geometryguide"])
    assert [item["id"] for item in found] == [job["id"]]
    assert subprocess_cli(tmp_path, ["jobs", "costs"])["totals"][0]["amount"] == "7.000"
    assert sum(method == "POST" for method, _ in server.calls) == 1


def test_mie_seventeen_references_and_unknown_argv_are_pre_http(tmp_path, offline_cli):
    runner, server, _ = offline_cli
    args = mie_args(1)
    for i in range(17):
        path = tmp_path / f"ref{i}.png"
        path.write_bytes(png_bytes())
        args += ["--image", str(path)]
    failed = invoke(runner, args, 3)["data"]["job"]
    assert failed["error"]["code"] == "TOO_MANY_REFERENCE_IMAGES"
    assert failed["cost"] is None and failed["remote_ref"] is None
    invoke(runner, [*mie_args(1), "--async"], 2)
    assert not server.calls


@pytest.mark.parametrize(
    "alias,suffix", [("sunburst", "sunburst"), ("flare", "flare"), ("flair", "flare")]
)
def test_gpt25_alias_views_help_and_generation(offline_cli, alias, suffix):
    runner, server, _ = offline_cli
    model = f"gpt-image-2-5-{suffix}"
    remote = f"openai/gpt-image-2.5-{suffix}"
    listed = invoke(runner, ["models", "list"])["data"]
    assert model in {item["id"] for item in listed}
    view = invoke(runner, ["models", "show", alias])["data"]
    assert view["remote_model_id"] == remote
    assert view["status"] == "active"
    assert view["inputs"]["prompt"]["max_chars"] == 20000
    assert view["inputs"]["images"]["max"] == 16
    assert view["pricing"]["by_resolution"] == {"1K": "4", "2K": "7", "4K": "11"}
    assert "27:16" in view["parameters"]["aspect_ratio"]["values"]
    assert remote in invoke(runner, ["help", "models.capabilities"])["data"]["markdown"]
    configure_mie(server, 1)
    server.expected_model = remote
    server.expected_resolution = "2K"
    server.expected_ratio = "27:16"
    server.billed_cost = "7.000"
    args = mie_args(1)
    args[args.index(MIE_MODEL)] = alias
    job = invoke(runner, [*args, "--resolution", "2K", "--aspect-ratio", "27:16"])["data"]["job"]
    assert job["status"] == "completed" and job["remote_model_id"] == remote
    assert job["cost"] == {"amount": "7.000", "currency": "RUB"}
    assert len(job["result"]["artifacts"]) == 1
    assert sum(method == "POST" for method, _ in server.calls) == 1


GPT26_MODELS = [
    ("gpt-image-2-6-sunburst", "openai/gpt-image-2.6-sunburst", "sunburst-2-6"),
    ("gpt-image-2-6-flare", "openai/gpt-image-2.6-flare", "flare-2-6"),
]


@pytest.mark.parametrize("model,remote,alias", GPT26_MODELS)
def test_gpt26_openai_route_controls_and_usage_ints_in_history(
    tmp_path, offline_cli, model, remote, alias
):
    """R0-маршрут 2.6: pin openai, явные quality/background, счётчики usage как int."""
    runner, server, _ = offline_cli
    listed = invoke(runner, ["models", "list"])["data"]
    assert model in {item["id"] for item in listed}
    view = invoke(runner, ["models", "show", alias])["data"]
    assert view["remote_model_id"] == remote
    assert view["status"] == "active"
    assert view["inputs"]["prompt"]["max_chars"] is None
    assert view["pricing"]["by_resolution"] == {}
    assert view["pricing"]["per_million"]["prompt_per_million"] == "591.84000000"
    assert remote in invoke(runner, ["help", "models.capabilities"])["data"]["markdown"]

    server.expected_model = remote
    server.expected_quality = "low"
    server.expected_background = "opaque"
    server.billed_cost = "2.35652227"
    server.usage_extras = {"input_tokens": 25, "output_tokens": 664, "total_tokens": 689}
    job = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            alias,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--quality",
            "low",
            "--background=opaque",
            "--poll-interval",
            "0.01",
        ],
    )["data"]["job"]
    assert job["status"] == "completed" and job["remote_model_id"] == remote
    assert job["cost"] == {"amount": "2.35652227", "currency": "RUB"}
    usage = job["usage"]
    assert type(usage["input_tokens"]) is int and usage["input_tokens"] == 25
    assert type(usage["output_tokens"]) is int and usage["output_tokens"] == 664
    assert type(usage["total_tokens"]) is int and usage["total_tokens"] == 689
    assert type(usage["raw"]["input_tokens"]) is int
    shown = invoke(runner, ["jobs", "show", str(job["id"])])["data"]
    assert type(shown["usage"]["input_tokens"]) is int
    assert shown["usage"]["input_tokens"] == 25
    assert sum(method == "POST" for method, _ in server.calls) == 1


@pytest.mark.parametrize("model,remote,alias", GPT26_MODELS)
def test_gpt26_without_controls_omits_quality_and_background(
    tmp_path, offline_cli, model, remote, alias
):
    """None = не выбран: поля не отправляются, server default не перезаписывается."""
    runner, server, _ = offline_cli
    server.expected_model = remote
    server.billed_cost = "2.35652227"
    job = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            model,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
        ],
    )["data"]["job"]
    assert job["status"] == "completed"
    assert job["request"]["background"] is None and job["request"]["quality"] is None
    assert sum(method == "POST" for method, _ in server.calls) == 1


@pytest.mark.parametrize("model,remote,alias", GPT26_MODELS)
@pytest.mark.parametrize("option", ["--quality", "--background"])
def test_gpt26_unsupported_control_values_rejected_before_http(
    tmp_path, offline_cli, model, remote, alias, option
):
    runner, server, _ = offline_cli
    server.expected_model = remote
    job = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            alias,
            "--allow-experimental",
            "--prompt",
            "robot",
            option,
            "ultra",
            "--poll-interval",
            "0.01",
        ],
        3,
    )["data"]["job"]
    assert job["status"] == "failed" and job["cost"] is None
    assert not server.calls


def test_gpt25_background_rejected_before_http(tmp_path, offline_cli):
    """MIE-модели background не заявляют: локальный отказ, не тихое игнорирование."""
    runner, server, _ = offline_cli
    server.expected_model = "openai/gpt-image-2.5-sunburst"
    job = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            "gpt-image-2-5-sunburst",
            "--allow-experimental",
            "--prompt",
            "robot",
            "--background",
            "opaque",
            "--poll-interval",
            "0.01",
        ],
        3,
    )["data"]["job"]
    assert job["status"] == "failed" and job["cost"] is None
    assert not server.calls


# --- Карточка L1: типобезопасная публичная проекция и сохранение usage ---


def test_usage_counters_reasoning_and_credentials_in_show_recent_search(tmp_path, offline_cli):
    """Real generate → restart → show/recent/search: счётчики числами, secret нет.

    input=17, output=0 (известный ноль), total неизвестен, reasoning=7; рядом
    синтетические credentials в том же usage-объекте ответа. POST ровно один.
    """
    runner, server, _ = offline_cli
    server.usage_extras = {
        "input_tokens": 17,
        "output_tokens": 0,
        "reasoning_tokens": 7,
        "cached_tokens": 2,
        "api_token": CANARY,
        "access_token": CANARY,
    }
    generated = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
        ],
    )["data"]["job"]
    usage = generated["usage"]
    assert type(usage["input_tokens"]) is int and usage["input_tokens"] == 17
    assert type(usage["output_tokens"]) is int and usage["output_tokens"] == 0
    assert usage["total_tokens"] is None
    assert type(usage["raw"]["reasoning_tokens"]) is int and usage["raw"]["reasoning_tokens"] == 7
    assert type(usage["raw"]["cached_tokens"]) is int and usage["raw"]["cached_tokens"] == 2
    assert "api_token" not in usage["raw"] and "access_token" not in usage["raw"]
    assert "[REDACTED]" not in json.dumps(usage)
    assert sum(method == "POST" for method, _ in server.calls) == 1

    shown = subprocess_cli(tmp_path, ["jobs", "show", str(generated["id"])])
    assert type(shown["usage"]["input_tokens"]) is int and shown["usage"]["input_tokens"] == 17
    assert type(shown["usage"]["output_tokens"]) is int and shown["usage"]["output_tokens"] == 0
    assert shown["usage"]["total_tokens"] is None
    assert shown["usage"]["raw"]["reasoning_tokens"] == 7
    assert "api_token" not in shown["usage"]["raw"]

    recent = subprocess_cli(tmp_path, ["jobs", "recent"])[0]
    assert type(recent["usage"]["input_tokens"]) is int
    assert recent["usage"]["raw"]["reasoning_tokens"] == 7

    found = subprocess_cli(tmp_path, ["jobs", "search", "robot"])[0]
    assert type(found["usage"]["output_tokens"]) is int and found["usage"]["output_tokens"] == 0
    assert found["usage"]["total_tokens"] is None
    assert CANARY.encode() not in (tmp_path / "data" / "database.sqlite3").read_bytes()


def test_batch_retry_and_sync_paths_keep_typed_usage_numbers(tmp_path, offline_cli):
    """Ни один путь выдачи Job не возвращает [REDACTED] вместо типизированного числа.

    Два различимых Job (generate и batch), затем retry как новый Job и sync
    завершённого Job без POST.
    """
    runner, server, _ = offline_cli
    server.usage_extras = {
        "input_tokens": 17,
        "output_tokens": 3,
        "total_tokens": 20,
        "reasoning_tokens": 7,
    }
    first = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--allow-experimental",
            "--prompt",
            "robot",
            "--poll-interval",
            "0.01",
        ],
    )["data"]["job"]

    batch_file = tmp_path / "b.md"
    batch_file.write_text("robot", encoding="utf-8")
    batched = invoke(
        runner,
        [
            "image",
            "batch",
            "--model",
            MODEL,
            "--allow-experimental",
            str(batch_file),
            "--poll-interval",
            "0.01",
        ],
    )["data"]
    assert batched["failed"] == 0 and batched["total"] == 1
    for job in (first, *batched["jobs"]):
        assert type(job["usage"]["input_tokens"]) is int and job["usage"]["input_tokens"] == 17
        assert type(job["usage"]["raw"]["reasoning_tokens"]) is int
        assert "[REDACTED]" not in json.dumps(job["usage"])
    assert batched["jobs"][0]["id"] != first["id"]

    retried = invoke(runner, ["jobs", "retry", str(first["id"]), "--allow-experimental"])["data"][
        "job"
    ]
    assert retried["id"] != first["id"]
    assert type(retried["usage"]["input_tokens"]) is int and retried["usage"]["input_tokens"] == 17
    assert "[REDACTED]" not in json.dumps(retried["usage"])

    posts_before = sum(method == "POST" for method, _ in server.calls)
    synced = invoke(runner, ["jobs", "sync", str(first["id"])])["data"]
    assert type(synced[0]["usage"]["input_tokens"]) is int
    assert type(synced[0]["usage"]["raw"]["reasoning_tokens"]) is int
    assert "[REDACTED]" not in json.dumps(synced[0]["usage"])
    assert sum(method == "POST" for method, _ in server.calls) == posts_before


def test_legacy_decimal_metric_round_trip_and_neighbor_credential(tmp_path, offline_cli):
    """Legacy decimal-строка метрики выходит точной формой; соседний secret — нет.

    Узкий consumer regression: готовый Job вставлен в SQLite вручную, затем
    прочитан публичной проекцией через другой процесс (`jobs show`).
    """
    legacy_canary = "legacy_usage_canary_not_a_real_key"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    manager = DatabaseManager(data_dir / "database.sqlite3")
    manager.open()
    try:
        repository = PeeweeJobRepository(manager)
        saved = repository.save(
            Job(
                kind=JobKind.IMAGE_GENERATE,
                provider=ProviderRef(id="polza"),
                model=ModelRef(id="synthetic-image"),
                request=ImageGenerationRequest(
                    provider=ProviderRef(id="polza"),
                    model=ModelRef(id="synthetic-image"),
                    prompt=CompiledPrompt(text="robot", source_count=1),
                    images=[],
                ),
                created_at=datetime.now(UTC),
                usage=Usage(
                    input_tokens=17,
                    output_tokens=0,
                    raw={
                        "cost_rub": "2.35299542",
                        "cost": "2.35299542",
                        "api_token": legacy_canary,
                    },
                ),
            )
        )
        legacy_id = saved.id
        assert legacy_id is not None
    finally:
        manager.close()

    shown = subprocess_cli(tmp_path, ["jobs", "show", str(legacy_id)])
    raw = shown["usage"]["raw"]
    # Точная строковая форма без float, только для перечисленных decimal-метрик.
    assert raw["cost_rub"] == "2.35299542" and type(raw["cost_rub"]) is str
    assert raw["cost"] == "2.35299542" and type(raw["cost"]) is str
    assert "api_token" not in raw
    assert legacy_canary not in json.dumps(shown)
    # Обычные token counts остаются int/null.
    assert type(shown["usage"]["input_tokens"]) is int and shown["usage"]["input_tokens"] == 17
    assert shown["usage"]["total_tokens"] is None
