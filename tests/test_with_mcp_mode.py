"""Режим ``--with-mcp``: MCP stdio и HTTP gateway в одном процессе.

Для DSH важно, что gateway поднимается вместе с MCP-процессом, который DSH
запускает сам: отдельный systemd-юнит этому требованию не отвечает.

Тесты:
  - парсер принимает --with-mcp (и комбинацию с --http);
  - --with-mcp без --http поднимает и stdio MCP, и HTTP gateway на --port;
  - --http --with-mcp поднимает и HTTP gateway, и stdio MCP;
  - без --with-mcp поведение не меняется (регрессия).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Подпроцессы alice_server.py -> это e2e-слой (см. pytest.ini / CI).
pytestmark = pytest.mark.e2e

# Без кредов сервер стартует в динамическом MCP-режиме — это и проверяем,
# поэтому окружение должно быть чистым (как в CI).
_AUTH_ENV = ("ALICE_TOKEN", "YANDEX_TOKEN", "ALICE_COOKIES", "ALICE_API_KEY")


def _clean_env(tmp_path):
    env = os.environ.copy()
    for k in _AUTH_ENV:
        env.pop(k, None)
    env["HOME"] = str(tmp_path)
    env["PYTHONPATH"] = str(ROOT)
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_args(argv):
    """Перехватить argparse-парсер alice_server.main без запуска сервера."""
    from alice_server import main

    captured = {}

    def fake_asyncio_run(coro):
        # main() вызывает asyncio.run(main_async(args)); подменяем, чтобы
        # не поднимать сервер. Достаём args из корутина.
        captured["args"] = coro.cr_frame.f_locals.get("args") if hasattr(coro, "cr_frame") else None
        coro.close()

    import asyncio

    orig = asyncio.run
    argv_backup = sys.argv
    try:
        sys.argv = ["alice_server.py", *argv]
        asyncio.run = fake_asyncio_run
        main()
    finally:
        asyncio.run = orig
        sys.argv = argv_backup
    return captured.get("args")


def test_parser_accepts_with_mcp():
    args = _parse_args(["--with-mcp"])
    assert args is not None
    assert args.with_mcp is True
    assert args.http is False


def test_parser_accepts_http_with_mcp():
    args = _parse_args(["--http", "--with-mcp", "--port", "8111"])
    assert args.http is True
    assert args.with_mcp is True
    assert args.port == 8111


def test_parser_default_is_no_with_mcp():
    args = _parse_args([])
    assert args.with_mcp is False


def test_with_mcp_starts_mcp_and_http_gateway(tmp_path):
    """--with-mcp: stdio MCP отвечает, и HTTP gateway слушает тот же процесс."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py"),
         "--with-mcp", "--port", str(port)],
        cwd=str(tmp_path), env=_clean_env(tmp_path), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    try:
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}},
        }) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        resp = json.loads(line)
        assert resp["result"]["serverInfo"]["name"] == "yandex-alice-server"

        # HTTP gateway должен подняться в этом же процессе.
        ready = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/v1/models", timeout=2
                ) as r:
                    if r.status == 200:
                        body = json.loads(r.read())
                        assert body["object"] == "list"
                        ready = True
                        break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                time.sleep(0.5)
        assert ready, "HTTP gateway не поднялся в режиме --with-mcp"
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_http_with_mcp_without_credentials_fails_cleanly(tmp_path):
    """--http --with-mcp без кредов: это HTTP-режим, он обязан упасть, а не стартовать."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py"),
         "--http", "--with-mcp", "--port", str(port)],
        cwd=str(tmp_path), env=_clean_env(tmp_path), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    try:
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode != 0
    stderr = proc.stderr.read() if proc.stderr else ""
    assert "Учетные данные не найдены" in stderr or "credentials" in stderr.lower()


@pytest.mark.live
def test_http_with_mcp_starts_both_layers():
    """--http --with-mcp с кредами: HTTP gateway и MCP stdio одновременно.

    Требует credentials (как и --http); без них skip с явной причиной.
    """
    from tests.live_support import require_credentials, require_live

    require_live()
    require_credentials()
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py"),
         "--http", "--with-mcp", "--port", str(port)],
        cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    try:
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}},
        }) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert json.loads(line)["result"]["serverInfo"]["name"] == "yandex-alice-server"

        ready = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/v1/models", timeout=2
                ) as r:
                    if r.status == 200:
                        ready = True
                        break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                time.sleep(0.5)
        assert ready, "HTTP gateway не поднялся в режиме --http --with-mcp"
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_port_busy_keeps_mcp_alive_and_warns(tmp_path):
    """Занятый порт в режиме --with-mcp: MCP продолжает работать, gateway — нет.

    Раньше процесс падал целиком, и рестарт DSH (старый процесс ещё держит
    порт) ломал MCP-инструмент с "Request timed out" на initialize.
    Теперь: initialize отвечает, в stderr — предупреждение про gateway.
    """
    port = _free_port()
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", port))
    holder.listen(1)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py"),
         "--with-mcp", "--port", str(port)],
        cwd=str(tmp_path), env=_clean_env(tmp_path), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
    )
    try:
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}},
        }) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        resp = json.loads(line)
        assert resp["result"]["serverInfo"]["name"] == "yandex-alice-server"
        assert proc.poll() is None, "MCP-процесс умер из-за занятого порта"
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        holder.close()

    stderr = proc.stderr.read() if proc.stderr else ""
    assert "HTTP gateway не поднялся" in stderr or "bind занят" in stderr, stderr[-500:]
