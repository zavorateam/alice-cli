"""CLI-мосты используют единый tool_contract (без дублирующих промптов)."""

from types import SimpleNamespace

from tool_contract import TOOL_CONTRACT_VERSION


class _FakeTool:
    def __init__(self, name, description, arg_schema=None):
        self.name = name
        self.description = description
        self.arg_schema = arg_schema or {
            "type": "object",
            "properties": {"cmd": {"type": "string"}},
            "required": ["cmd"],
        }


def _registry():
    tools = {
        "shell": _FakeTool("shell", "Выполнить shell-команду."),
        "write_file": _FakeTool(
            "write_file",
            "Сохранить текст в файл.",
            {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        ),
    }
    return SimpleNamespace(
        tools=tools,
        describe_for_prompt=lambda: "- shell(cmd:str): Выполнить shell-команду.",
        register=lambda tool: tools.__setitem__(tool.name, tool),
    )


def test_local_tool_bridge_prompt_is_canonical_contract():
    from tool_bridge import LocalToolBridge

    bridge = LocalToolBridge(manager=None, tools=_registry())
    prompt = bridge._build_prompt("сколько места на диске?")
    assert f"v{TOOL_CONTRACT_VERSION}" in prompt
    assert "<tool_call>" in prompt
    assert "shell" in prompt and "write_file" in prompt
    # Алисины родные возможности не отключаем.
    assert "Python" in prompt and "графики" in prompt
    assert "[КОНЕЦ СИСТЕМЫ]" in prompt
    assert prompt.rstrip().endswith("сколько места на диске?")


def test_expert_bridge_contract_keeps_native_and_local_tools():
    from expert_bridge import ExpertBridge

    bridge = ExpertBridge(manager=None, tools=_registry())
    contract = bridge._build_contract()
    # Пользовательский формат: raw JSON, не <tool_call>.
    assert '<tool_call>' not in contract
    assert '{"tool": "shell", "args": {"cmd": "uname -a"}}' in contract
    assert "Python" in contract and "песочниц" in contract
    assert "shell" in contract and "write_file" in contract
    assert "Ответь одним словом: Ок." in contract


def test_expert_bridge_canonical_parser_marker_and_shell_normalization():
    from expert_bridge import ExpertBridge

    bridge = ExpertBridge(manager=None, tools=_registry())
    calls = bridge._parse_calls(
        '<tool_call>{"tool": "shell", "args": {"command": "date"}}</tool_call>'
    )
    assert calls == [{"tool": "shell", "args": {"cmd": "date"}}]


def test_expert_bridge_unknown_tool_is_not_a_call():
    from expert_bridge import ExpertBridge

    bridge = ExpertBridge(manager=None, tools=_registry())
    assert bridge._parse_calls('{"tool": "rm_rf", "args": {"path": "/"}}') == []


def test_expert_bridge_legacy_heuristics_are_opt_in(monkeypatch):
    from expert_bridge import ExpertBridge

    bridge = ExpertBridge(manager=None, tools=_registry())
    # По умолчанию «$ rm -rf /» НЕ становится shell-вызовом.
    assert bridge._parse_calls("$ rm -rf /") == []

    bridge.allow_legacy_heuristics = True
    legacy = bridge._parse_calls("$ uname -a")
    assert legacy == [{"tool": "shell", "args": {"cmd": "uname -a"}}]


def test_expert_bridge_label_before_call():
    from expert_bridge import ExpertBridge

    bridge = ExpertBridge(manager=None, tools=_registry())
    label, calls = bridge._extract_label_and_calls(
        "Проверю систему.\n<tool_call>{\"tool\": \"shell\", \"args\": {\"cmd\": \"uname -a\"}}</tool_call>"
    )
    assert label == "Проверю систему."
    assert calls[0]["tool"] == "shell"

def test_local_tool_bridge_uses_canonical_parser_and_allowlist():
    from tool_bridge import LocalToolBridge

    bridge = LocalToolBridge(manager=None, tools=_registry())
    calls = bridge._parse_calls(
        '<tool_call>{"tool": "shell", "args": {"command": "date"}}</tool_call>'
    )
    assert calls == [{"tool": "shell", "args": {"cmd": "date"}}]
    # Имя вне реестра инструментов вызовом не считается.
    assert bridge._parse_calls('{"tool": "rm_rf", "args": {"path": "/"}}') == []
    # Fenced/обрезанный JSON восстанавливается тем же парсером, что в gateway.
    assert bridge._parse_calls(
        '```\n<tool_call>\n{"tool": "shell", "args": {"command": "date"}\n</tool_call>\n```'
    ) == [{"tool": "shell", "args": {"cmd": "date"}}]
