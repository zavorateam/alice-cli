"""Короткая обёртка Expert, stderr/exit_code и raw-JSON парсер."""
import asyncio

import pytest

from expert_prompt import format_tool_observation
from local_tools import LocalToolRegistry, ShellTool, ToolResult


def test_short_observation_success_metadata():
    out = format_tool_observation(
        "shell", "Linux box\n16", exit_code=0, stderr="",
    )
    assert out == ("shell вернул:\n\nLinux box\n16\nexit_code: 0\n"
                   "stderr: (пусто)")


def test_short_observation_suppressed_stderr():
    out = format_tool_observation(
        "shell", "", exit_code=2, stderr="", stderr_suppressed=True,
    )
    assert "exit_code: 2" in out
    assert "stderr: (подавлен командой 2>/dev/null)" in out


def test_short_observation_error_only_keeps_reason():
    out = format_tool_observation(
        "shell", "", error="Команда 'rm' заблокирована",
    )
    assert "error: Команда 'rm' заблокирована" in out
    assert "(пусто)" not in out


def test_shell_blocklist_error_reaches_observation():
    async def run():
        result = await ShellTool(blocklist=["rm"]).execute(
            {"cmd": "rm -rf /tmp/nope"}
        )
        assert isinstance(result, ToolResult)
        assert not result.success and result.error
        return format_tool_observation(
            "shell", result.stdout, exit_code=result.exit_code,
            stderr=result.stderr, error=result.error,
        )

    out = asyncio.run(run())
    assert "заблокирована" in out


def test_suppressed_detection_ignores_quoted_literal():
    async def run():
        result = await ShellTool(cwd="/tmp", strict=False).execute(
            {"cmd": "echo '2>/dev/null'"}
        )
        return result

    result = asyncio.run(run())
    assert result.stderr_suppressed is False


def test_suppressed_detection_real_redirect():
    async def run():
        result = await ShellTool(cwd="/tmp", strict=False).execute(
            {"cmd": "ls /definitely_missing_abc 2>/dev/null"}
        )
        return result

    result = asyncio.run(run())
    assert result.exit_code != 0
    assert result.stderr_suppressed is True


def test_parse_multiple_bare_json_calls():
    from tool_contract import parse_tool_calls

    text = ('{"tool": "shell", "args": {"cmd": "a"}}\n'
            '{"tool": "shell", "args": {"cmd": "b"}}')
    calls = parse_tool_calls(text, [{"name": "shell"}])
    assert [c["arguments"]["cmd"] for c in calls] == ["a", "b"]


def test_expert_bridge_parse_multiple_bare_json_calls():
    from expert_bridge import ExpertBridge

    reg = LocalToolRegistry()
    reg.register(ShellTool(cwd="/tmp"))
    bridge = ExpertBridge(manager=None, tools=reg)
    text = ('{"tool": "shell", "args": {"cmd": "a"}}\n'
            '{"tool": "shell", "args": {"cmd": "b"}}')
    calls = bridge._parse_calls(text)
    assert [c["args"]["cmd"] for c in calls] == ["a", "b"]
