"""CLI smoke F1-GIF: `image generate --native-format gif` → `jobs show` через transport seam.

Offline: MockTransport вместо сети Polza, downloader-seam отдаёт байты анимации.
Проверяется точный wire payload гиф-ветки, сохранение всех кадров/timing/loop и
локальные отказы до POST (`--format` с `--native-format`, gif+reference).
"""

from __future__ import annotations

import hashlib
import json
from io import BytesIO
from pathlib import Path

import httpx
from download_backend import PUBLIC_IPV4, FakeResolver, RecordingBackend, raw_http_response
from PIL import Image, ImageSequence
from typer.testing import CliRunner

import aimedia.bootstrap as bootstrap
from aimedia.cli.app import app

MODEL = "gpt-image-2-6-sunburst"
REMOTE_MODEL = "openai/gpt-image-2.6-sunburst"
CANARY = "f1gif_cli_canary_" + "secret_not_a_real_key"


def gif_bytes() -> bytes:
    """Fixture: два визуально разных кадра (red/blue) с durations 120/340 мс, loop=0."""
    frames = [Image.new("RGB", (8, 8), "red"), Image.new("RGB", (8, 8), "blue")]
    buffer = BytesIO()
    frames[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[120, 340],
        loop=0,
    )
    return buffer.getvalue()


def png_bytes() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (3, 2), "red").save(buffer, format="PNG")
    return buffer.getvalue()


class OfflinePolzaGif:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.payloads: list[dict] = []
        self.next_id = 0

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, str(request.url)))
        assert str(request.url).startswith("https://polza.ai/api/v1/media")
        assert request.headers["authorization"] == f"Bearer {CANARY}"
        if request.method == "POST":
            payload = json.loads(request.content)
            self.payloads.append(payload)
            assert payload["model"] == REMOTE_MODEL
            self.next_id += 1
            return httpx.Response(
                200,
                json={
                    "id": f"aig_{self.next_id}",
                    "object": "media.generation",
                    "status": "pending",
                },
            )
        remote = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json={
                "id": remote,
                "object": "media.generation",
                "status": "completed",
                "data": [{"url": f"https://s3.polza.ai/{remote}.gif?sig={CANARY}"}],
                "usage": {
                    "cost": "4.16168064",
                    "cost_rub": "4.16168064",
                    "images": 1,
                    "output_units": 1,
                },
            },
        )


def offline_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("POLZA_API_KEY", CANARY)
    monkeypatch.setenv("AIMEDIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIMEDIA_CONFIG", str(tmp_path / "missing-settings.toml"))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    server = OfflinePolzaGif()
    original_client = httpx.AsyncClient
    original_downloader = bootstrap.PolzaArtifactDownloader
    monkeypatch.setattr(
        bootstrap.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(server.handle), **kwargs),
    )

    def downloader(**kwargs):
        backend = RecordingBackend(
            [raw_http_response(body=gif_bytes(), headers=[(b"connection", b"close")])]
        )
        return original_downloader(
            **kwargs, resolver=FakeResolver(default=[PUBLIC_IPV4]), direct_backend=backend
        )

    monkeypatch.setattr(bootstrap, "PolzaArtifactDownloader", downloader)
    return CliRunner(), server


def invoke(runner: CliRunner, argv: list[str], code: int = 0) -> dict:
    response = runner.invoke(app, [*argv, "--json"])
    assert response.exit_code == code, (response.stdout, response.stderr, response.exception)
    payload = json.loads(response.stdout)
    assert "\x1b[" not in response.stdout
    assert CANARY not in response.stdout + response.stderr
    return payload


def test_native_gif_generate_then_show_preserves_animation(tmp_path: Path, monkeypatch) -> None:
    runner, server = offline_cli(tmp_path, monkeypatch)
    generated = invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--native-format", "gif", "--prompt", "robot"],
    )["data"]["job"]
    assert generated["status"] == "completed"
    # Точный wire payload гиф-ветки (G2/G3 29.11.2026): output_format=gif + animation=true.
    assert len(server.payloads) == 1
    sent = server.payloads[0]
    assert sent["input"] == {
        "prompt": "robot",
        "output_format": "gif",
        "animation": True,
        "max_images": 1,
    }
    assert "frame_count" not in sent["input"] and "frame_duration_ms" not in sent["input"]
    assert sent["provider"] == {"only": ["openai"], "allow_fallbacks": False}
    assert sent["async"] is True

    artifact = generated["result"]["artifacts"][0]
    assert artifact["mime_type"] == "image/gif"
    assert artifact["local_path"].endswith(".gif")
    assert artifact["metadata"]["frames"] == 2
    assert artifact["metadata"]["frame_durations_ms"] == [120, 340]
    assert artifact["metadata"]["loop"] == 0

    shown = invoke(runner, ["jobs", "show", str(generated["id"])])["data"]
    assert shown["status"] == "completed"
    saved = shown["result"]["artifacts"][0]
    assert saved["metadata"]["frames"] == 2
    assert saved["metadata"]["frame_durations_ms"] == [120, 340]
    assert saved["metadata"]["loop"] == 0
    path = Path(shown["artifact_files"][0]["path"])
    content = path.read_bytes()
    assert hashlib.sha256(content).hexdigest() == saved["sha256"]
    with Image.open(path) as image:
        loop = image.info.get("loop")
        durations = []
        pixels = []
        for frame in ImageSequence.Iterator(image):
            frame.load()
            durations.append(int(frame.info.get("duration", 0)))
            pixels.append(frame.convert("RGB").getpixel((0, 0)))
        assert image.n_frames == 2
    assert durations == [120, 340]
    assert loop == 0
    assert pixels[0] != pixels[1]


def test_explicit_format_with_native_format_refused_before_job_and_post(
    tmp_path: Path, monkeypatch
) -> None:
    runner, server = offline_cli(tmp_path, monkeypatch)
    refused = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--native-format",
            "gif",
            "--format",
            "webp",
            "--prompt",
            "robot",
        ],
        code=3,
    )
    assert refused["ok"] is False
    assert refused["error"]["code"] == "INVALID_PARAMETER_VALUE"
    assert server.calls == []
    assert invoke(runner, ["jobs", "recent"])["data"] == []


def test_native_gif_with_reference_refused_before_post(tmp_path: Path, monkeypatch) -> None:
    runner, server = offline_cli(tmp_path, monkeypatch)
    reference = tmp_path / "ref.png"
    reference.write_bytes(png_bytes())
    refused = invoke(
        runner,
        [
            "image",
            "generate",
            "--model",
            MODEL,
            "--native-format",
            "gif",
            "--prompt",
            "robot",
            "--image",
            str(reference),
        ],
        code=3,
    )
    assert refused["ok"] is False
    assert refused["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    # Локальный отказ до POST: сервер не вызывался ни разу.
    assert server.calls == []


def test_unknown_native_format_value_is_argv_error(tmp_path: Path, monkeypatch) -> None:
    runner, server = offline_cli(tmp_path, monkeypatch)
    # `--native-format` — публичный control с единственным принятым значением gif.
    help_response = runner.invoke(app, ["image", "generate", "--help"])
    assert "--native-format" in help_response.stdout
    invoke(
        runner,
        ["image", "generate", "--model", MODEL, "--native-format", "svg", "--prompt", "robot"],
        code=2,
    )
    assert server.calls == []
