"""DSH-сабагент на Alice: компактный tool-промпт и роль «только печатать»."""
from pathlib import Path

from expert_prompt import build_expert_contract
from tools.gateway import _compact_tool_line, _inject_tool_instructions


def _tool(name: str, description: str = "tool", props=None, required=None):
    return {"type": "function", "function": {
        "name": name,
        "description": description,
        "parameters": {"type": "object",
                       "properties": props or {"command": {"type": "string"}},
                       "required": required or ["command"]},
    }}


def test_many_tools_prompt_stays_bounded():
    huge = "очень длинное описание " * 200
    tools = [_tool(f"tool_{i}", huge) for i in range(120)]
    tools.append(_tool("bash", "Run shell", {"command": {"type": "string"}},
                       ["command"]))
    out = _inject_tool_instructions("задача", tools, "auto")
    encoded = out.encode()
    assert len(encoded) < 30_000, f"tool prompt слишком большой: {len(encoded)}B"
    assert "• bash(" not in out  # это обычный route, не Expert
    assert "- bash(command)" in out
    assert "- tool_119(command)" in out
    assert "задача" in out


def test_expert_example_prefers_bash_over_first_tool():
    tools = [
        _tool("ask_user_question", "Ask", {"questions": {"type": "array"}},
              ["questions"]),
        _tool("bash", "Run shell", {"description": {"type": "string"},
                                    "command": {"type": "string"}},
              ["description", "command"]),
    ]
    contract = build_expert_contract(tools)
    assert '{"tool": "bash"' in contract
    assert '"command": "uname -a"' in contract
    # bash есть строкой в списке, пример не подменяется первым tool.
    assert "• bash(" in contract


def test_expert_prompt_states_print_only_role():
    text = Path("prompts/expert_preagreement.txt").read_text(encoding="utf-8")
    assert "ТВОЯ РОЛЬ — ТОЛЬКО ПЕЧАТАТЬ ТЕКСТ" in text
    assert "не проверяешь, есть ли инструмент" in text
    assert "обёртка реально исполняет JSON" in text


def test_compact_tool_line_marks_optional_args():
    tool = {"type": "function", "function": {
        "name": "search", "description": "Search",
        "parameters": {"type": "object",
                       "properties": {"query": {"type": "string"}}},
    }}
    line = _compact_tool_line(tool)
    assert "search(query?)" in line


def test_compact_prompt_explains_required_vs_optional():
    tools = [_tool("bash", "Run shell", {"command": {"type": "string"}},
                   ["command"])]
    out = _inject_tool_instructions("задача", tools, "auto")
    assert "ключи без '?' обязательны" in out
    assert "- bash(command)" in out
    assert "bash(command?)" not in out
    assert "description" in out
