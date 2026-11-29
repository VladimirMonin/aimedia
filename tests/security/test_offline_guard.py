"""Сетевая изоляция тестового контура, включая дочерние Python-процессы.

In-process guard проверяется напрямую, а распространение политики на потомков —
реальным subprocess-запуском: ребёнок получает окружение через
`offline_policy.child_process_env()` и той же политикой обязан отказать во внешнем
подключении. Loopback разрешён, поэтому отдельный тест поднимает реальный
локальный HTTP-сервер и доказывает, что эмулятор provider не сломан.

Унаследованный proxy env закрыт отдельным регрессом: собственный loopback relay
считает обращения и никогда ничего не пересылает, а guarded-ребёнок обязан
заблокировать внешнюю цель (`audit-target.invalid`) до любого обращения к relay.

Честная граница: покрыты Python-процессы, запущенные этим же интерпретатором и
унаследовавшие `PYTHONPATH`. Произвольный внешний бинарник (`curl`, `git`) guard не
перехватывает — для него нужна изоляция уровня ОС.
"""

from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from offline_policy import child_process_env, scrub_proxy_env

TIMEOUT_SECONDS = 60

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_python(
    code: str, *, cwd: Path, environ: Mapping[str, object] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(cwd),
        env=child_process_env(environ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        timeout=TIMEOUT_SECONDS,
    )


def _load_conftest_fresh() -> object:
    """Импортировать `tests/conftest.py` заново, как при старте pytest."""
    spec = importlib.util.spec_from_file_location(
        "conftest_proxy_probe", REPO_ROOT / "tests" / "conftest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["conftest_proxy_probe"] = module
    spec.loader.exec_module(module)
    return module


def test_external_connect_is_blocked() -> None:
    """Неожиданное внешнее подключение завершает тест ошибкой.

    Loopback разрешён, поэтому настоящий connect до 127.0.0.1:1 не падает по
    нашему guard, а даёт обычную сетевую ошибку. Внешний адрес должен быть
    заблокирован до попытки соединения.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="запрещено"):
            sock.connect(("93.184.216.34", 80))
    finally:
        sock.close()


def test_external_connect_ex_is_blocked() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="запрещено"):
            sock.connect_ex(("93.184.216.34", 80))
    finally:
        sock.close()


def test_external_dns_is_blocked() -> None:
    with pytest.raises(RuntimeError, match="запрещён"):
        socket.getaddrinfo("example.com", 443)


def test_loopback_dns_allowed() -> None:
    infos = socket.getaddrinfo("127.0.0.1", 80)
    assert infos


def test_child_process_installs_socket_guard(tmp_path: Path) -> None:
    """Python-ребёнок стартует уже с активным guard, не только pytest-процесс."""
    code = (
        "from offline_policy import socket_guard_installed\n"
        "print('GUARD', socket_guard_installed())\n"
    )
    result = _run_python(code, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "GUARD True" in result.stdout


def test_child_process_external_socket_connect_fails(tmp_path: Path) -> None:
    """Дочерний тест не может подключиться к внешнему адресу."""
    code = (
        "import socket\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.connect(('93.184.216.34', 80))\n"
        "print('CONNECTED')\n"
    )
    result = _run_python(code, cwd=tmp_path)
    assert result.returncode != 0
    assert "ExternalNetworkBlocked" in result.stderr
    assert "CONNECTED" not in result.stdout


def test_child_process_external_dns_fails(tmp_path: Path) -> None:
    code = "import socket\nsocket.getaddrinfo('example.com', 443)\nprint('RESOLVED')\n"
    result = _run_python(code, cwd=tmp_path)
    assert result.returncode != 0
    assert "ExternalNetworkBlocked" in result.stderr
    assert "RESOLVED" not in result.stdout


def test_child_process_real_http_client_fails(tmp_path: Path) -> None:
    """Реальный HTTP-клиент из stdlib в ребёнке не выходит во внешнюю сеть."""
    code = (
        "import urllib.request\n"
        "urllib.request.urlopen('http://example.com/', timeout=10)\n"
        "print('FETCHED')\n"
    )
    result = _run_python(code, cwd=tmp_path)
    assert result.returncode != 0
    assert "FETCHED" not in result.stdout
    assert "ExternalNetworkBlocked" in result.stderr


class _LoopbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - имя задано базовым классом
        body = b"loopback-emulator-ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - сигнатура базового класса
        return


def test_child_process_can_reach_loopback_emulator(tmp_path: Path) -> None:
    """Guard не ломает loopback: ребёнок читает локальный HTTP-эмулятор."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        code = (
            "import urllib.request\n"
            "from offline_policy import socket_guard_installed\n"
            f"body = urllib.request.urlopen('http://127.0.0.1:{port}/', timeout=10).read()\n"
            "print('GUARD', socket_guard_installed())\n"
            "print('BODY', body.decode())\n"
        )
        result = _run_python(code, cwd=tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=TIMEOUT_SECONDS)

    assert result.returncode == 0, result.stderr
    assert "GUARD True" in result.stdout
    assert "BODY loopback-emulator-ok" in result.stdout


class _RelayHandler(BaseHTTPRequestHandler):
    """Собственный loopback relay: считает обращения и никогда не пересылает наружу.

    Тело ответа — константа; исходящих запросов handler не делает, поэтому даже
    при отказе политики тест сам не может обратиться к внешней сети.
    """

    relay_count = 0

    def do_GET(self) -> None:  # noqa: N802 - имя задано базовым классом
        type(self).relay_count += 1
        body = b"relay-hit-without-forwarding"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - сигнатура базового класса
        return


def test_child_process_inherited_proxy_cannot_reach_relay(tmp_path: Path) -> None:
    """Унаследованный proxy env не обходит guard через разрешённый loopback relay.

    Регресс инцидента: guarded-процесс с proxy env указывал на локальный relay и
    запрашивал внешнюю цель через разрешённый loopback. Synthetic proxy env ведёт
    на собственный handler этого теста; после sanitation ребёнок обращается к
    `http://audit-target.invalid/`, guard блокирует внешний hostname, а relay
    получает ноль запросов и ничего не пересылает.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RelayHandler)
    server.daemon_threads = True
    _RelayHandler.relay_count = 0
    port = server.server_address[1]
    relay_url = f"http://127.0.0.1:{port}/"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    parent = dict(os.environ)
    parent.update(
        {
            "http_proxy": relay_url,
            "HTTPS_PROXY": relay_url,
            "ALL_PROXY": relay_url,
            "NO_PROXY": "excluded.invalid",
        }
    )
    try:
        code = (
            "import urllib.request\n"
            "urllib.request.urlopen('http://audit-target.invalid/', timeout=10)\n"
            "print('FETCHED')\n"
        )
        result = _run_python(code, cwd=tmp_path, environ=parent)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=TIMEOUT_SECONDS)

    assert result.returncode != 0
    assert "ExternalNetworkBlocked" in result.stderr
    assert "FETCHED" not in result.stdout
    assert _RelayHandler.relay_count == 0


def test_scrub_proxy_env_removes_case_variants_and_returns_names_only() -> None:
    """Proxy-переменные удаляются по имени ключа во всех вариантах регистра.

    URL, userinfo и credentials значений не читаются и не возвращаются:
    результат содержит только имена удалённых переменных, а безопасные
    config/data settings остаются на месте.
    """
    environ: dict[str, object] = {
        "HTTP_PROXY": "http://user:secret@127.0.0.1:9/never-read",
        "https_proxy": "http://user:secret@127.0.0.1:9/never-read",
        "All_Proxy": "http://user:secret@127.0.0.1:9/never-read",
        "nO_pRoXy": "excluded.invalid",
        "AIMEDIA_CONFIG": "settings.toml",
    }
    removed = scrub_proxy_env(environ)
    assert sorted(removed) == sorted(["HTTP_PROXY", "https_proxy", "All_Proxy", "nO_pRoXy"])
    assert all("secret" not in name for name in removed)
    assert environ == {"AIMEDIA_CONFIG": "settings.toml"}


def test_conftest_scrubs_proxy_env_before_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Импорт `conftest` удаляет proxy-переменные до collection.

    Это тот же момент, в который pytest подключает conftest: наследованный proxy
    не доживает ни до импорта тестовых модулей, ни до запуска проверок.
    """
    monkeypatch.setenv("HTTP_PROXY", "http://proxy-canary.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy-canary.invalid:3128")

    _load_conftest_fresh()

    assert "HTTP_PROXY" not in os.environ
    assert "https_proxy" not in os.environ


def test_child_process_env_does_not_mutate_parent() -> None:
    """`child_process_env` возвращает копию: запрещённые имена удалены, parent неизменён.

    Synthetic parent mapping содержит proxy и ключи обоих провайдеров: в child они
    обязаны отсутствовать, а переданная mapping — остаться без изменений.
    """
    parent = {
        "POLZA_API_KEY": "sk-canary-parent-scope",
        "OPENROUTER_API_KEY": "sk-or-canary-parent-scope",
        "http_proxy": "http://127.0.0.1:9/never-read",
        "HTTPS_PROXY": "http://127.0.0.1:9/never-read",
        "NO_PROXY": "excluded.invalid",
    }
    before = dict(parent)
    env = child_process_env(parent)
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(
        Path(__file__).resolve().parent.parent / "offline"
    )
    for name in (
        "POLZA_API_KEY",
        "OPENROUTER_API_KEY",
        "http_proxy",
        "HTTPS_PROXY",
        "NO_PROXY",
    ):
        assert name not in env
    assert parent == before
