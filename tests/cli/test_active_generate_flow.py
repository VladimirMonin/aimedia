"""W3/T2: полный generate flow всех 12 active-записей без `--allow-experimental`.

Каждая запись каталога проходит resolve/validate ДО платного POST: запрос даёт
ровно один POST и completed Job, а заведомо недопустимый control отклоняется
локально без единого POST. Никаких live-вызовов: HTTP и download — управляемые
offline doubles (`download_backend`), сеть закрыта guard-политикой.
"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from download_backend import PUBLIC_IPV4, FakeResolver, RecordingBackend, raw_http_response
from PIL import Image
from typer.testing import CliRunner

import aimedia.bootstrap as bootstrap
from aimedia.cli.app import app
from aimedia.registry.builtin import load_builtin_registry

CANARY = "active_flow_canary_" + "secret_not_a_real_key"

CATALOG = tuple(
    (record.model_id, record.providers["polza"].remote_model_id)
    for record in load_builtin_registry()
)


def png_bytes() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(out, format="PNG")
    return out.getvalue()


def completed_payload(remote: str = "aig_active_1") -> dict[str, object]:
    return {
        "id": remote,
        "object": "media.generation",
        "status": "completed",
        "data": [{"url": "https://s3.polza.ai/active_result.png"}],
        "usage": {"cost": "3.000", "cost_rub": "3.000", "images": 1, "output_units": 1},
    }


class CompletedPolza:
    """Offline Polza double: sync-completed POST/GET, запись всех POST-payload."""

    def __init__(self) -> None:
        self.posts: list[dict[str, object]] = []
        self.remote_model_id = ""

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith("https://polza.ai/api/v1/media")
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["model"] == self.remote_model_id
            self.posts.append(payload)
        return httpx.Response(200, json=completed_payload())


@pytest.fixture
def active_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", CANARY)
    monkeypatch.setenv("AIMEDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIMEDIA_CONFIG", str(tmp_path / "missing-settings.toml"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    server = CompletedPolza()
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
    return CliRunner(), server, tmp_path


def test_catalog_has_twelve_active_records() -> None:
    assert len(CATALOG) == 12


@pytest.mark.parametrize(("model_id", "remote_model_id"), CATALOG)
def test_active_model_generates_without_allow_experimental(active_cli, model_id, remote_model_id):
    runner, server, tmp_path = active_cli
    server.remote_model_id = remote_model_id
    argv = [
        "--config",
        str(tmp_path / "missing-settings.toml"),
        "--data-dir",
        str(tmp_path / "data"),
        "--json",
        "image",
        "generate",
        "--model",
        model_id,
        "--prompt",
        "robot",
        "--poll-interval",
        "0.01",
    ]
    assert "--allow-experimental" not in argv

    result = runner.invoke(app, argv)

    assert result.exit_code == 0, (model_id, result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["data"]["job"]["status"] == "completed"
    # Resolve/validate прошли ДО POST: ровно один платный submit на модель.
    assert len(server.posts) == 1
    assert CANARY not in result.stdout + result.stderr


def test_invalid_control_is_rejected_before_any_post(active_cli):
    """Недопустимое значение control отклоняется локально: ни одного POST."""
    runner, server, tmp_path = active_cli
    argv = [
        "--config",
        str(tmp_path / "missing-settings.toml"),
        "--data-dir",
        str(tmp_path / "data"),
        "--json",
        "image",
        "generate",
        "--model",
        "qwen-image-2-1",
        "--prompt",
        "robot",
        "--resolution",
        "9K",
    ]

    result = runner.invoke(app, argv)

    assert result.exit_code == 3, (result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_PARAMETER_VALUE"
    assert server.posts == []
