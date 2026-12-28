"""Local MCP stdio client startup, version negotiation and child cleanup."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from local_tools import (
    MCP_STDIO_MAX_LINE_BYTES, LocalToolRegistry, McpStdioClient,
)


class _FakePipe:
    def __init__(self):
        self.closed = False

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None

    async def readline(self):
        return b""


class _FakeProcess:
    def __init__(self):
        # Zero deliberately disables real process-group signaling in unit tests.
        self.pid = 0
        self.stdin = _FakePipe()
        self.stdout = _FakePipe()
        self.stderr = _FakePipe()
        self.returncode = None
        self.wait_calls = 0
        self.terminate_calls = 0
        self.kill_calls = 0

    async def wait(self):
        self.wait_calls += 1
        if self.wait_calls == 1:
            raise asyncio.TimeoutError
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1
        self.returncode = -15

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9


def _install_fake_process(monkeypatch):
    process = _FakeProcess()

    async def create_process(*_args, **kwargs):
        process.spawn_kwargs = kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    return process


def test_start_rejects_protocol_version_mismatch_and_cleans_up_idempotently(monkeypatch):
    process = _install_fake_process(monkeypatch)
    client = McpStdioClient("bad", ["fake-mcp"])

    async def wrong_version(_method, _params):
        return {"protocolVersion": "2025-03-26"}

    monkeypatch.setattr(client, "_request", wrong_version)

    async def run():
        with pytest.raises(RuntimeError, match="unsupported protocol version"):
            await client.start()
        await client.close()

    asyncio.run(run())

    assert process.stdin.closed is True
    assert process.terminate_calls == 1
    assert process.kill_calls == 0
    assert process.returncode == -15
    if os.name == "posix":
        assert process.spawn_kwargs["start_new_session"] is True
    else:
        assert "start_new_session" not in process.spawn_kwargs
    assert client._tasks == []
    assert client._pending == {}


def test_start_accepts_matching_protocol_and_loads_tools(monkeypatch):
    process = _install_fake_process(monkeypatch)
    client = McpStdioClient("ok", ["fake-mcp"])
    notifications = []
    requests = []

    async def request(method, params):
        requests.append((method, params))
        if method == "initialize":
            return {"protocolVersion": "2024-11-05"}
        if method == "tools/list":
            return {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]}
        raise AssertionError(method)

    async def notify(method, params):
        notifications.append((method, params))

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "_notify", notify)

    async def run():
        await client.start()
        await client.close()

    asyncio.run(run())

    assert client.tools == [{"name": "lookup", "inputSchema": {"type": "object"}}]
    assert notifications == [("notifications/initialized", {})]
    assert requests[0] == ("initialize", {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "alice-tools-bridge", "version": "1.2.0"},
    })
    assert process.spawn_kwargs["limit"] == MCP_STDIO_MAX_LINE_BYTES


def test_registry_does_not_retain_client_when_start_fails(monkeypatch):
    registry = LocalToolRegistry()

    async def failed_start(_self):
        raise RuntimeError("handshake failed")

    monkeypatch.setattr(McpStdioClient, "start", failed_start)

    async def run():
        with pytest.raises(RuntimeError, match="handshake failed"):
            await registry.add_mcp_server("broken", ["fake-mcp"])

    asyncio.run(run())
    assert registry._clients == []


def test_reader_ignores_malformed_and_unmatched_response_ids_then_accepts_valid_ids():
    async def run():
        reader = asyncio.StreamReader()

        class _Process:
            stdout = reader

        client = McpStdioClient("reader", ["fake-mcp"])
        client.proc = _Process()
        loop = asyncio.get_running_loop()
        int_future = loop.create_future()
        string_future = loop.create_future()
        client._pending = {1: int_future, "request-two": string_future}
        task = asyncio.create_task(client._reader_loop())

        responses = [
            {"jsonrpc": "2.0", "id": [], "result": "unhashable-list"},
            {"jsonrpc": "2.0", "id": {}, "result": "unhashable-object"},
            {"jsonrpc": "2.0", "id": True, "result": "bool-must-not-match-1"},
            {"jsonrpc": "2.0", "id": 1.0, "result": "float-must-not-match-1"},
            {"jsonrpc": "1.0", "id": 1, "result": "wrong-version"},
            {"jsonrpc": "2.0", "result": "missing-id"},
            {"jsonrpc": "2.0", "id": 1, "method": "not-a-response", "result": "request-envelope"},
            {"jsonrpc": "2.0", "id": 1, "result": "both-result-and-error", "error": {}},
            {"jsonrpc": "2.0", "id": 1, "error": {"code": 1.0, "message": "non-integer code"}},
            {"jsonrpc": "2.0", "id": 999, "result": "unmatched"},
            {"jsonrpc": "2.0", "id": 1, "result": {"ok": "integer"}},
            {"jsonrpc": "2.0", "id": "request-two", "result": {"ok": "string"}},
        ]
        reader.feed_data(b"".join(json.dumps(item).encode() + b"\n" for item in responses))
        assert await asyncio.wait_for(int_future, timeout=1) == {"ok": "integer"}
        assert await asyncio.wait_for(string_future, timeout=1) == {"ok": "string"}
        assert task.done() is False

        reader.feed_eof()
        await task

    asyncio.run(run())


@pytest.mark.skipif(
    os.name != "posix" or not os.path.isdir("/proc"),
    reason="requires POSIX process groups and Linux /proc process-state inspection",
)
def test_close_terminates_grandchild_after_mcp_leader_exits(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    alive_file = tmp_path / "grandchild.alive"

    grandchild_code = r"""
import os
import pathlib
import signal
import sys
import time

pid_file, alive_file = sys.argv[1:]
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path(pid_file).write_text(str(os.getpid()))
time.sleep(30)
pathlib.Path(alive_file).write_text("still executing")
"""
    server_code = r"""
import json
import subprocess
import sys

grandchild_code, pid_file, alive_file = sys.argv[1:]
subprocess.Popen([
    sys.executable, "-c", grandchild_code,
    pid_file, alive_file,
])
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05"}
    elif method == "tools/list":
        result = {"tools": []}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""
    client = McpStdioClient(
        "process-tree",
        [
            sys.executable, "-u", "-c", server_code,
            grandchild_code, str(pid_file), str(alive_file),
        ],
    )

    async def run():
        await client.start()
        # The grandchild publishes its PID before the MCP handshake can finish.
        for _ in range(100):
            if pid_file.exists():
                break
            await asyncio.sleep(0.01)
        assert pid_file.exists(), "fake MCP server did not start its grandchild"
        grandchild_pid = int(pid_file.read_text())
        assert grandchild_pid > 1
        await client.close()
        assert client.proc is not None and client.proc.returncode is not None
        return grandchild_pid

    grandchild_pid = asyncio.run(run())

    assert not alive_file.exists()
    # A terminated orphan can briefly remain as a zombie until init reaps it;
    # that is not an executing process and must not be mistaken for a leak.
    stat_path = f"/proc/{grandchild_pid}/stat"
    if os.path.exists(stat_path):
        stat = Path(stat_path).read_text(encoding="utf-8")
        state = stat[stat.rfind(")") + 2:].split()[0]
        assert state in {"Z", "X"}, f"grandchild still executing in state {state}"
