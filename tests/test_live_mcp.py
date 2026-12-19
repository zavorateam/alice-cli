"""LIVE: настоящий MCP stdio-сервер (alice_server.py без --http) -> Алиса.

Спавним РЕАЛЬНЫЙ ``alice_server.py`` с stdin/stdout-pipe и говорим по JSON-RPC:
initialize -> notifications/initialized -> tools/call alice_ask_pro.
Плюс контракт без сети: неизвестный инструмент -> isError=true.

Запуск:
    ALICE_LIVE=1 .venv/bin/python -m pytest tests/test_live_mcp.py -q

Без ALICE_LIVE=1 тесты SKIPируются с явной причиной (skip != pass).
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.live_support import require_live

ROOT = Path(__file__).resolve().parent.parent

# Живая Алиса бывает медленной/деградированной: таймаут щедрый (задание: 180s).
LIVE_CALL_TIMEOUT_S = 180.0
CONTROL_TIMEOUT_S = 120.0

pytestmark = pytest.mark.live


# ---------------------------------------------------------------- helpers

class McpClient:
    """Минимальный JSON-RPC клиент над stdin/stdout реального subprocess."""

    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._next_id = 0

    def send(self, method: str, params=None) -> int:
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        return self._next_id

    def notify(self, method: str, params=None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def read_response(self, timeout: float) -> dict:
        assert self.proc.stdout is not None
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise AssertionError(
                f"no MCP response in {timeout}s; stderr={_tail_stderr(self.proc)!r}"
            )
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(
                f"EOF from MCP server; stderr={_tail_stderr(self.proc)!r}"
            )
        return json.loads(line)

    def request(self, method: str, params=None, timeout: float = CONTROL_TIMEOUT_S) -> dict:
        self.send(method, params)
        return self.read_response(timeout)


def _tail_stderr(proc: subprocess.Popen) -> str:
    """Хвост stderr без блокировки (best-effort для сообщений об ошибке)."""
    try:
        if proc.stderr is None:
            return ""
        import fcntl
        fd = proc.stderr.fileno()
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        try:
            if select.select([proc.stderr], [], [], 0.2)[0]:
                return (proc.stderr.read(4000) or "")[-1500:]
        finally:
            fcntl.fcntl(fd, fcntl.F_SETFL, flags)
    except (OSError, ValueError):
        pass
    return ""


def _terminate(proc: subprocess.Popen) -> None:
    """Закрыть stdin -> дождаться -> kill. Никогда не оставляем процесс жить."""
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=15.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=5.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


@pytest.fixture
def live_mcp_proc():
    """РЕАЛЬНЫЙ alice_server.py в MCP stdio-режиме (без --http).

    Credentials ищутся относительно cwd (token.txt, .alice_cookies),
    поэтому cwd=ROOT. В finally stdin закрывается и процесс гарантированно
    завершается.
    """
    require_live()

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("PYTHONPATH", str(ROOT))

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py")],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        yield proc
    finally:
        _terminate(proc)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


def _mcp_handshake(client: McpClient) -> dict:
    init_resp = client.request(
        "initialize",
        {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "live-test", "version": "0.1"},
        },
    )
    assert "result" in init_resp, f"initialize failed: {init_resp!r}"
    client.notify("notifications/initialized")
    return init_resp


# ---------------------------------------------------------------- tests

def test_live_tools_call_alice_ask_pro_returns_nonempty_text(live_mcp_proc):
    client = McpClient(live_mcp_proc)
    _mcp_handshake(client)

    started = time.time()
    resp = client.request(
        "tools/call",
        {
            "name": "alice_ask_pro",
            "arguments": {"message": "Скажи ровно одно слово: привет"},
        },
        timeout=LIVE_CALL_TIMEOUT_S,
    )
    elapsed = time.time() - started

    assert "result" in resp, (
        f"tools/call returned JSON-RPC error after {elapsed:.1f}s: {resp!r}"
    )
    result = resp["result"]
    assert result.get("isError") is not True, (
        f"tools/call isError after {elapsed:.1f}s: "
        f"{json.dumps(result, ensure_ascii=False)[:800]}"
    )

    content = result.get("content")
    assert isinstance(content, list) and content, f"empty content: {result!r}"[:800]
    text = content[0].get("text")
    assert isinstance(text, str) and text.strip(), \
        f"empty text content: {json.dumps(result, ensure_ascii=False)[:800]}"

    # Текст — JSON-объект с полем "text" (ответ Алисы) в этом сервере.
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        assert (parsed.get("text") or "").strip(), \
            f"parsed response has empty text: {parsed!r}"[:800]


def test_live_tools_call_unknown_tool_returns_is_error(live_mcp_proc):
    """Контракт без сети: неизвестный инструмент -> isError=true, не crash."""
    client = McpClient(live_mcp_proc)
    _mcp_handshake(client)

    resp = client.request(
        "tools/call",
        {"name": "alice_ask_definitely_no_such_tool", "arguments": {"message": "hi"}},
        timeout=CONTROL_TIMEOUT_S,
    )
    assert "result" in resp, f"unknown tool gave JSON-RPC error: {resp!r}"
    result = resp["result"]
    assert result.get("isError") is True, (
        f"unknown tool must return isError=true: "
        f"{json.dumps(result, ensure_ascii=False)[:500]}"
    )
    content = result.get("content")
    assert isinstance(content, list) and content, f"empty content: {result!r}"[:500]
    text = content[0].get("text", "")
    assert text.strip(), f"empty error text: {result!r}"[:500]
