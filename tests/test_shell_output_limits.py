"""Bounded ShellTool pipe capture and process-tree cleanup regressions."""
import asyncio
import os
import shlex
import sys
import time
from pathlib import Path

import pytest

from local_tools import MAX_OUTPUT_BYTES, ShellTool


class _ChunkStream:
    def __init__(self, payload: bytes, chunk_size: int = 4096):
        self.payload = payload
        self.chunk_size = chunk_size
        self.offset = 0

    async def read(self, _size: int) -> bytes:
        await asyncio.sleep(0)
        if self.offset >= len(self.payload):
            return b""
        end = min(self.offset + self.chunk_size, len(self.payload))
        chunk = self.payload[self.offset:end]
        self.offset = end
        return chunk


class _PipeProcess:
    pid = 0  # Disable OS signaling for deterministic stream-reader tests.
    returncode = 0

    def __init__(self, stdout: bytes, stderr: bytes):
        self.stdout = _ChunkStream(stdout)
        self.stderr = _ChunkStream(stderr)

    async def wait(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


def _run_fake_shell(monkeypatch, stdout: bytes, stderr: bytes):
    process = _PipeProcess(stdout, stderr)

    async def create_process(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    result = asyncio.run(
        ShellTool(strict=True, allowed=["echo"]).execute({"cmd": "echo bounded"})
    )
    return result


def test_shell_output_cap_bounds_large_stdout(monkeypatch):
    payload = b"o" * (2 * 1024 * 1024)
    result = _run_fake_shell(monkeypatch, payload, b"")

    assert result.success
    assert len((result.stdout or "").encode()) == MAX_OUTPUT_BYTES
    assert len((result.stdout or "").encode()) + len((result.stderr or "").encode()) <= MAX_OUTPUT_BYTES
    assert f"captured {MAX_OUTPUT_BYTES} of {len(payload)} bytes" in result.output
    assert "stdout=2097152 bytes, stderr=0 bytes" in result.output


def test_shell_output_cap_bounds_large_stderr(monkeypatch):
    payload = b"e" * (2 * 1024 * 1024)
    result = _run_fake_shell(monkeypatch, b"", payload)

    assert result.success
    assert len((result.stdout or "").encode()) + len((result.stderr or "").encode()) <= MAX_OUTPUT_BYTES
    assert len((result.stderr or "").encode()) == MAX_OUTPUT_BYTES
    assert f"captured {MAX_OUTPUT_BYTES} of {len(payload)} bytes" in result.output
    assert "stdout=0 bytes, stderr=2097152 bytes" in result.output


def test_shell_output_cap_is_shared_by_concurrent_stdout_and_stderr(monkeypatch):
    stdout = b"o" * (2 * 1024 * 1024)
    stderr = b"e" * (2 * 1024 * 1024)
    result = _run_fake_shell(monkeypatch, stdout, stderr)

    captured = len((result.stdout or "").encode()) + len((result.stderr or "").encode())
    assert result.success
    assert captured == MAX_OUTPUT_BYTES
    assert "captured 8192 of 4194304 bytes" in result.output
    assert "stdout=2097152 bytes, stderr=2097152 bytes" in result.output


def _grandchild_holding_pipes_command(pid_file: Path) -> str:
    child_code = (
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
    )
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(child_code)}"


def _assert_pid_not_executing(pid: int):
    stat_path = Path(f"/proc/{pid}/stat")
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            stat = stat_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        state = stat[stat.rfind(")") + 2:].split()[0]
        if state in {"Z", "X"}:
            return
        time.sleep(0.02)
    raise AssertionError(f"grandchild {pid} still executing after SIGKILL in state {state}")


@pytest.mark.skipif(
    os.name != "posix" or not Path("/proc").is_dir(),
    reason="requires POSIX process groups and Linux /proc process-state inspection",
)
def test_shell_timeout_kills_grandchild_holding_pipe_handles_after_leader_exit(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    tool = ShellTool(strict=False, timeout=0.5, cwd=str(tmp_path))
    result = asyncio.run(tool.execute({"cmd": _grandchild_holding_pipes_command(pid_file)}))

    assert not result.success
    assert "Таймаут" in (result.error or "")
    assert pid_file.exists(), "shell child did not spawn its grandchild"
    _assert_pid_not_executing(int(pid_file.read_text()))


@pytest.mark.skipif(
    os.name != "posix" or not Path("/proc").is_dir(),
    reason="requires POSIX process groups and Linux /proc process-state inspection",
)
def test_shell_cancellation_kills_grandchild_holding_pipe_handles_after_leader_exit(
    tmp_path, monkeypatch,
):
    pid_file = tmp_path / "grandchild.pid"
    tool = ShellTool(strict=False, timeout=10.0, cwd=str(tmp_path))
    create_subprocess_shell = asyncio.create_subprocess_shell
    spawned = {}

    async def capture_process(*args, **kwargs):
        process = await create_subprocess_shell(*args, **kwargs)
        spawned["process"] = process
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_shell", capture_process)

    async def run_and_cancel():
        task = asyncio.create_task(
            tool.execute({"cmd": _grandchild_holding_pipes_command(pid_file)})
        )
        for _ in range(300):
            if pid_file.exists():
                break
            await asyncio.sleep(0.01)
        assert pid_file.exists(), "shell child did not spawn its grandchild"
        grandchild_pid = int(pid_file.read_text())
        # Wait until the shell leader exits while its grandchild still holds pipes.
        for _ in range(100):
            if spawned["process"].returncode is not None:
                break
            await asyncio.sleep(0.01)
        assert spawned["process"].returncode is not None, "shell leader did not exit"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return grandchild_pid

    grandchild_pid = asyncio.run(run_and_cancel())
    _assert_pid_not_executing(grandchild_pid)
