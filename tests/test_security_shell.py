"""Security: shell не наследует секреты окружения и убивает process group.

Audit: H5 (env leak), H6-adjacent / UNKNOWN-5 (grandchildren после таймаута).
Без живых вызовов Алисы: подпроцессы подменяются фейками.
"""
import asyncio
import os
import signal

import pytest

from local_tools import McpStdioClient, ShellTool, sanitize_shell_env


class _FakeProc:
    returncode = 0
    pid = 424242

    async def communicate(self):
        return b"ok", b""

    async def wait(self):
        return 0

    def kill(self):  # pragma: no cover - fallback, не должен вызываться
        raise AssertionError("proc.kill() не должен вызываться при рабочем killpg")


def test_sanitize_shell_env_drops_secrets_keeps_basics():
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/Users/x",
        "LANG": "ru_RU.UTF-8",
        "ALICE_TOKEN": "y0_very_secret",
        "YANDEX_TOKEN": "yandex-secret",
        "AWS_ACCESS_KEY_ID": "AKIA...",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "GITHUB_TOKEN": "ghp_...",
        "MY_COOKIE": "Session_id=secret",
        "SERVICE_SECRET": "secret",
        "ALICE_API_KEY": "key",
        "DSH_SESSION_KEY": "dsh-secret",
        "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
    }
    cleaned = sanitize_shell_env(env)
    assert cleaned == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/Users/x",
        "LANG": "ru_RU.UTF-8",
    }


def test_shell_tool_passes_sanitized_env_to_subprocess(monkeypatch):
    captured = {}

    async def fake_shell(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    monkeypatch.setenv("ALICE_TOKEN", "y0_leak")
    monkeypatch.setenv("YANDEX_TOKEN", "yandex-leak")
    monkeypatch.setenv("SECRET_COOKIE", "cookie-leak")

    res = asyncio.run(ShellTool(strict=False).execute({"cmd": "echo hi"}))

    assert res.success, res.error
    assert captured["cmd"] == "echo hi"
    env = captured["env"]
    assert "ALICE_TOKEN" not in env
    assert "YANDEX_TOKEN" not in env
    assert "SECRET_COOKIE" not in env
    assert env.get("PATH")  # обычные команды продолжают работать
    if os.name != "nt":
        assert captured["start_new_session"] is True


def test_strict_shell_exec_is_also_sanitized(monkeypatch):
    captured = {}

    async def fake_exec(*argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv("ALICE_TOKEN", "y0_leak")

    res = asyncio.run(ShellTool(strict=True, allowed=["echo"]).execute({"cmd": "echo hi"}))

    assert res.success, res.error
    assert captured["argv"] == ("echo", "hi")
    assert "ALICE_TOKEN" not in captured["env"]
    assert captured["env"].get("PATH")


def test_kill_process_group_uses_killpg(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))

    ShellTool._kill_process_group(_FakeProc())

    assert calls == [(424242, signal.SIGKILL)]


@pytest.mark.e2e
@pytest.mark.skipif(os.name == "nt", reason="shell timeout test uses POSIX shell syntax")
def test_shell_timeout_returns_promptly():
    """Таймаут не должен зависать: killpg + wait завершаются быстро."""
    loop = asyncio.new_event_loop()
    try:
        tool = ShellTool(strict=False, timeout=0.2, cwd="/tmp")
        res = loop.run_until_complete(
            asyncio.wait_for(tool.execute({"cmd": "sleep 5 & wait"}), timeout=10)
        )
    finally:
        loop.close()

    assert not res.success
    assert "Таймаут" in (res.error or "")

def test_mcp_stdio_client_does_not_inherit_secret_env(monkeypatch):
    monkeypatch.setenv("ALICE_TOKEN", "y0_leak")
    monkeypatch.setenv("ALICE_API_KEY", "gateway-key")
    monkeypatch.setenv("YANDEX_TOKEN", "yandex-leak")
    client = McpStdioClient("test", ["true"], env={"EXPLICIT": "1"})
    assert "ALICE_TOKEN" not in client.env
    assert "ALICE_API_KEY" not in client.env
    assert "YANDEX_TOKEN" not in client.env
    assert client.env["EXPLICIT"] == "1"


def test_sanitize_shell_env_drops_pass_auth_session():
    """`*_PASS`, `*_AUTH`, `*_SESSION*` — такие же секреты, как `*_TOKEN`.

    Раньше список маркеров их пропускал, и `DB_PASS`/`MY_AUTH`/`SESSION_ID`
    уходили в дочерний процесс.
    """
    from local_tools import sanitize_shell_env

    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/user",
        "LANG": "C.UTF-8",
        "DB_PASS": "secret",
        "MYSQL_PASSWD": "secret",
        "MY_AUTH": "secret",
        "AUTH_HEADER": "secret",
        "SESSION_ID": "secret",
        "SESSION_TOKEN": "secret",
        "BEARER": "secret",
        "JWT_KEY": "secret",
    }
    cleaned = sanitize_shell_env(env)

    assert "PATH" in cleaned and "HOME" in cleaned and "LANG" in cleaned
    for leaked in ("DB_PASS", "MYSQL_PASSWD", "MY_AUTH", "AUTH_HEADER",
                   "SESSION_ID", "SESSION_TOKEN", "BEARER", "JWT_KEY"):
        assert leaked not in cleaned, f"{leaked} утёк в дочерний процесс"


@pytest.mark.parametrize("separator", ["\n", "\r\n"])
def test_blocklist_rejects_commands_after_newline_before_spawn(separator, monkeypatch):
    """Перевод строки — разделитель команд в shell и не должен обходить denylist."""
    tool = ShellTool(strict=False, blocklist=["rm"])
    spawned = False

    async def forbidden_spawn(*args, **kwargs):
        nonlocal spawned
        spawned = True
        raise AssertionError("blocked command reached subprocess creation")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden_spawn)

    result = asyncio.run(
        tool.execute({"cmd": f"echo harmless{separator}rm -rf /tmp/target"})
    )

    assert not result.success
    assert "rm" in (result.error or "")
    assert spawned is False
