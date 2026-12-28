"""Security: approval prompt показывает args с маскировкой, /exec идёт через
approval, approve_callback=None больше не auto-approve (audit H1/H2/H3).
"""
import asyncio
import json
from types import SimpleNamespace

from local_tools import LocalToolRegistry, ToolResult

APPROVAL_UNAVAILABLE_MARKER = 'denied="approval_unavailable"'


# ---------- H1: render prompt ----------

def test_render_tool_approval_shows_name_and_args():
    from alice_cli import render_tool_approval

    text = render_tool_approval("shell", {"cmd": "cat /etc/passwd"})
    assert "Разрешить shell?" in text
    assert "cat /etc/passwd" in text


def test_render_tool_approval_masks_secret_keys():
    from alice_cli import render_tool_approval

    text = render_tool_approval("download_attachment", {
        "url": "https://example.org/f",
        "token": "y0_SUPERSECRET",
        "cookie": "Session_id=SUPERSECRET",
        "nested": {"password": "hunter2", "safe": "visible"},
    })
    assert "y0_SUPERSECRET" not in text
    assert "Session_id=SUPERSECRET" not in text
    assert "hunter2" not in text
    assert "***" in text
    assert "visible" in text
    assert "https://example.org/f" in text


def test_mask_secret_args_is_recursive():
    from alice_cli import mask_secret_args

    masked = mask_secret_args({
        "api_key": "k",
        "items": [{"authorization": "Bearer abc"}, {"path": "/tmp/x"}],
    })
    assert masked["api_key"] == "***"
    assert masked["items"][0]["authorization"] == "***"
    assert masked["items"][1]["path"] == "/tmp/x"


def test_render_tool_approval_truncates_long_args():
    from alice_cli import APPROVAL_ARGS_MAX_CHARS, render_tool_approval

    text = render_tool_approval("shell", {"cmd": "x" * 5000})
    assert len(text) < APPROVAL_ARGS_MAX_CHARS + 200
    assert "…" in text


def test_render_tool_approval_lists_meeseeks_batch_tasks():
    from alice_cli import render_tool_approval

    text = render_tool_approval("meeseeks_batch", {
        "tasks": ["проверь диск", "посчитай файлы"],
        "agent_id": "pro",
    })
    assert "проверь диск" in text
    assert "посчитай файлы" in text


def test_shell_blocklist_detects_newline_separated_commands():
    from local_tools import ShellTool

    assert ShellTool._extract_command_heads("echo safe\nrm -rf /tmp/x") == ["echo", "rm"]


def test_shell_blocklist_preserves_multiline_quoted_arguments():
    from local_tools import ShellTool

    command = 'printf "%s" "first line\nrm -rf /tmp/x\nlast line"'
    assert ShellTool._extract_command_heads(command) == ["printf"]


def test_shell_blocklist_ignores_here_document_body():
    from local_tools import ShellTool

    command = "cat <<'PAYLOAD'\nrm -rf /tmp/x\nPAYLOAD\nprintf done"
    assert ShellTool._extract_command_heads(command) == ["cat", "printf"]


def test_shell_blocklist_handles_tab_stripping_here_document():
    from local_tools import ShellTool

    command = "cat <<-PAYLOAD\n\trm -rf /tmp/x\n\tPAYLOAD\necho done"
    assert ShellTool._extract_command_heads(command) == ["cat", "echo"]


def test_shell_blocklist_handles_crlf_here_document_and_scans_following_commands():
    from local_tools import ShellTool

    command = "cat <<'PAYLOAD'\r\nrm -rf /tmp/x\r\nPAYLOAD\r\necho safe\r\nrm -rf /tmp/y"
    assert ShellTool._extract_command_heads(command) == ["cat", "echo", "rm"]


def test_shell_blocklist_does_not_split_escaped_newline():
    from local_tools import ShellTool

    command = "echo safe \\\nrm -rf /tmp/x"
    assert ShellTool._extract_command_heads(command) == ["echo"]


def test_shell_blocklist_denies_before_spawning_for_multiline_command(monkeypatch):
    from local_tools import ShellTool

    calls = []

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("blocked command must not start a subprocess")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
    tool = ShellTool(strict=False, blocklist=["rm"])
    result = asyncio.run(tool.execute({"cmd": "echo safe\nrm -rf /tmp/x"}))

    assert result.success is False
    assert "заблокирована" in (result.error or "")
    assert calls == []


# ---------- H2: /exec через approval ----------

class _ToolsRecorder:
    def __init__(self):
        self.tools = {"shell": object()}
        self.calls = []

    async def execute(self, name, args):
        self.calls.append((name, args))
        return ToolResult(True, "executed")


class _SessionManager:
    active_dialog_id = "dialog-0"


def _session(tools, yolo=False):
    from alice_cli import AliceCliSession

    return AliceCliSession(manager=_SessionManager(), tools=tools, yolo=yolo)


def test_exec_denied_does_not_execute(capsys):
    session = _session(_ToolsRecorder())
    approved_calls = []

    async def deny(name, args):
        approved_calls.append((name, args))
        return False

    session._approve_tool = deny
    asyncio.run(session._cmd_exec("rm -rf /tmp/x"))

    assert session.tools.calls == []
    assert approved_calls == [("shell", {"cmd": "rm -rf /tmp/x"})]
    out = capsys.readouterr().out
    assert "отклонён" in out


def test_exec_approved_executes():
    session = _session(_ToolsRecorder())

    async def approve(name, args):
        return True

    session._approve_tool = approve
    asyncio.run(session._cmd_exec("echo hi"))

    assert session.tools.calls == [("shell", {"cmd": "echo hi"})]


def test_exec_yolo_skips_approval():
    session = _session(_ToolsRecorder(), yolo=True)

    async def boom(name, args):
        raise AssertionError("в yolo approval prompt не должен вызываться")

    session._approve_tool = boom
    asyncio.run(session._cmd_exec("echo hi"))

    assert session.tools.calls == [("shell", {"cmd": "echo hi"})]


def test_approve_tool_eof_means_deny(monkeypatch):
    from alice_cli import AliceCliSession

    monkeypatch.setattr("builtins.input", lambda *_a, **_kw: (_ for _ in ()).throw(EOFError()))

    session = AliceCliSession(manager=_SessionManager(), yolo=False)
    result = asyncio.run(session._approve_tool("shell", {"cmd": "id"}))
    assert result is False


def test_approve_tool_prompt_shows_masked_secret(monkeypatch):
    from alice_cli import AliceCliSession

    prompts = []

    def fake_input(prompt):
        prompts.append(prompt)
        return "n"

    monkeypatch.setattr("builtins.input", fake_input)
    session = AliceCliSession(manager=_SessionManager(), yolo=False)
    asyncio.run(session._approve_tool("download_attachment", {
        "url": "https://example.org/f",
        "token": "y0_SECRET_VALUE",
    }))
    prompt = prompts[0]
    assert "download_attachment" in prompt
    assert "y0_SECRET_VALUE" not in prompt
    assert "***" in prompt


# ---------- H3: bridge fail-closed ----------

class _RecordingTool:
    def __init__(self, name):
        self.name = name
        self.description = f"test {name}"
        self.arg_schema = {"type": "object", "properties": {}}
        self.calls = []

    async def execute(self, args):
        self.calls.append(args)
        return ToolResult(True, "executed")


class _ScriptManager:
    """Отвечает заготовленными репликами, запоминает промпты."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    async def send_message(self, text=None, **kwargs):
        self.prompts.append(text)
        reply = self.replies.pop(0) if self.replies else ""
        yield SimpleNamespace(
            text=reply, dialog_id="d1", request_id="r1", error=None,
            thinking_logs=[], thinking_steps=[], sources=[], widgets=[],
            suggestions=[],
        )


def _collect_turns(bridge):
    async def run():
        return [turn async for turn in bridge.send_with_tools("задача", dialog_id="d1")]

    return asyncio.run(run())


def _shell_call(cmd="id"):
    return f'<tool_call>{{"tool": "shell", "args": {{"cmd": "{cmd}"}}}}</tool_call>'


def test_bridge_denies_dangerous_tool_without_approval_channel():
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    shell = _RecordingTool("shell")
    registry.register(shell)
    manager = _ScriptManager([_shell_call(), "готово"])

    bridge = LocalToolBridge(manager, registry, approve_callback=None, max_iterations=2)
    _collect_turns(bridge)

    assert shell.calls == []
    assert any(APPROVAL_UNAVAILABLE_MARKER in (p or "") for p in manager.prompts)


def test_bridge_allows_read_tools_without_approval_channel():
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    reader = _RecordingTool("read_file")
    registry.register(reader)
    manager = _ScriptManager([
        '<tool_call>{"tool": "read_file", "args": {"path": "/tmp/x"}}</tool_call>',
    ])

    bridge = LocalToolBridge(manager, registry, approve_callback=None, max_iterations=1)
    _collect_turns(bridge)

    assert reader.calls == [{"path": "/tmp/x"}]
    assert bridge.allow_without_approval is False


def test_bridge_allows_list_dir_without_approval_channel():
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    lister = _RecordingTool("list_dir")
    registry.register(lister)
    manager = _ScriptManager([
        '<tool_call>{"tool": "list_dir", "args": {"path": "/tmp"}}</tool_call>',
    ])

    bridge = LocalToolBridge(manager, registry, approve_callback=None, max_iterations=1)
    _collect_turns(bridge)

    assert lister.calls == [{"path": "/tmp"}]


def test_bridge_denies_attach_and_download_without_channel():
    """attach_file/download_attachment тоже опасные: без канала — отказ."""
    from tool_bridge import LocalToolBridge

    for tool_name, args_json in (
        ("attach_file", '{"path": "/tmp/f.png"}'),
        ("download_attachment", '{"url": "https://example.org/f"}'),
        ("write_file", '{"path": "/tmp/x", "content": "y"}'),
    ):
        registry = LocalToolRegistry()
        tool = _RecordingTool(tool_name)
        registry.register(tool)
        manager = _ScriptManager([
            f'<tool_call>{{"tool": "{tool_name}", "args": {args_json}}}</tool_call>',
            "готово",
        ])
        bridge = LocalToolBridge(manager, registry, approve_callback=None, max_iterations=2)
        _collect_turns(bridge)
        assert tool.calls == [], tool_name


def test_bridge_allow_without_approval_enables_dangerous_tools():
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    shell = _RecordingTool("shell")
    registry.register(shell)
    manager = _ScriptManager([_shell_call()])

    bridge = LocalToolBridge(
        manager, registry, approve_callback=None,
        allow_without_approval=True, max_iterations=1,
    )
    _collect_turns(bridge)

    assert shell.calls == [{"cmd": "id"}]


def test_bridge_approval_denied_does_not_execute():
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    shell = _RecordingTool("shell")
    registry.register(shell)
    manager = _ScriptManager([_shell_call(), "готово"])

    async def deny(name, args):
        return False

    bridge = LocalToolBridge(manager, registry, approve_callback=deny, max_iterations=2)
    _collect_turns(bridge)

    assert shell.calls == []
    assert any('denied="true"' in (p or "") for p in manager.prompts)


def test_bridge_approval_approved_executes():
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    shell = _RecordingTool("shell")
    registry.register(shell)
    manager = _ScriptManager([_shell_call()])
    seen = []

    async def approve(name, args):
        seen.append((name, args))
        return True

    bridge = LocalToolBridge(manager, registry, approve_callback=approve, max_iterations=1)
    _collect_turns(bridge)

    assert shell.calls == [{"cmd": "id"}]
    assert seen == [("shell", {"cmd": "id"})]


def test_alice_cli_builders_pass_allow_without_approval_from_yolo():
    """alice_cli.py: yolo → allow_without_approval=True, иначе False."""
    import alice_cli

    class _CfgTools:
        tools = {}

    session = SimpleNamespace(yolo=True, _approve_tool=None)
    session.yolo = False
    session._approve_tool = lambda name, args: True
    # _build_bridge использует LocalToolBridge напрямую.
    bridge = alice_cli._build_bridge(None, _CfgTools(), "pro", session, False)
    assert bridge.allow_without_approval is False

    session.yolo = True
    bridge = alice_cli._build_bridge(None, _CfgTools(), "pro", session, False)
    assert bridge.allow_without_approval is True
    assert bridge.approve_callback is None


def test_alice_cli_expert_builder_passes_allow_without_approval():
    import alice_cli

    class _Approve:
        def __call__(self, name, args):
            return True

    registry = LocalToolRegistry()
    yolo_session = SimpleNamespace(yolo=True, _approve_tool=None)
    expert = alice_cli._build_expert_bridge(None, registry, yolo_session, False)
    assert expert is not None
    assert expert.allow_without_approval is True
    assert expert.approve_callback is None

    registry = LocalToolRegistry()
    safe_session = SimpleNamespace(yolo=False, _approve_tool=_Approve())
    expert = alice_cli._build_expert_bridge(None, registry, safe_session, False)
    assert expert is not None
    assert expert.allow_without_approval is False
    assert expert.approve_callback is not None

def test_bridge_denies_unlisted_mutating_tool_without_approval():
    """Fail-closed для НЕ перечисленных инструментов (например MCP-proxy fetch)."""
    from tool_bridge import LocalToolBridge

    registry = LocalToolRegistry()
    fetch = _RecordingTool("mcp__fetch__fetch")
    registry.register(fetch)
    manager = _ScriptManager([
        '<tool_call>{"tool": "mcp__fetch__fetch", "args": {"url": "https://example.org"}}</tool_call>',
        "готово",
    ])
    bridge = LocalToolBridge(manager, registry, approve_callback=None, max_iterations=2)
    _collect_turns(bridge)
    assert fetch.calls == []
