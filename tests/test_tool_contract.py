"""Единый tool-контракт: парсинг, сборка промпта, безопасность форматов."""

import json

from tool_contract import (
    TOOL_CONTRACT_VERSION,
    build_contract,
    format_tool_result,
    normalize_tools,
    parse_tool_calls,
)


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Выполнить shell-команду в среде вызывающей стороны.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
    {
        "name": "write_file",
        "description": "Сохранить текст в файл пользователя.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
]


def test_normalize_openai_and_flat_tools():
    norm = normalize_tools(TOOLS)
    assert [t["name"] for t in norm] == ["bash", "write_file"]
    assert norm[0]["schema"]["required"] == ["command"]
    assert norm[1]["schema"]["properties"]["path"]["type"] == "string"


def test_contract_keeps_native_capabilities_and_identity():
    text = build_contract(TOOLS, caller="DSH")
    assert f"v{TOOL_CONTRACT_VERSION}" in text
    # Мы расширяем Алису, а не отключаем её родные возможности.
    assert "Python" in text and "графики" in text
    assert "остаются доступны" in text
    assert "DSH" in text
    assert "bash" in text and "write_file" in text
    assert "<tool_call>" in text
    assert "```json-блоков" in text


def test_parse_marker_call():
    calls = parse_tool_calls(
        'Сейчас проверю.\n<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>',
        TOOLS,
    )
    assert calls == [{"id": None, "name": "bash", "arguments": {"command": "date"}}]


def test_parse_bare_json_call_only_for_known_tool():
    known = parse_tool_calls('{"tool": "bash", "args": {"command": "uname -a"}}', TOOLS)
    assert known and known[0]["name"] == "bash"
    # Неизвестный инструмент не должен превращаться в вызов.
    unknown = parse_tool_calls('{"tool": "rm_rf", "args": {"path": "/"}}', TOOLS)
    assert unknown == []


def test_parse_fenced_json_call():
    text = 'Проверю:\n```json\n{"tool": "write_file", "args": {"path": "a.txt", "content": "hi"}}\n```'
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    assert calls[0]["name"] == "write_file"


def test_parse_does_not_turn_plain_text_dollar_or_kv_into_calls():
    assert parse_tool_calls("$ rm -rf /", TOOLS) == []
    assert parse_tool_calls("bash: date", TOOLS) == []
    assert parse_tool_calls("Просто текстовый ответ без вызовов.", TOOLS) == []


def test_parse_arguments_as_json_string():
    calls = parse_tool_calls(
        '<tool_call>{"tool": "bash", "args": "{\\"command\\": \\"date\\"}"}</tool_call>',
        TOOLS,
    )
    assert calls[0]["arguments"] == {"command": "date"}


def test_format_tool_result_roundtrip():
    text = format_tool_result("bash", "Thu Nov 27 2026", "call_1")
    assert '<tool_result tool="bash" id="call_1">' in text
    assert "Thu Nov 27 2026" in text
    assert text.rstrip().endswith("</tool_result>")


def test_params_alias():
    calls = parse_tool_calls(
        '<tool_call>{"name": "bash", "params": {"command": "pwd"}}</tool_call>', TOOLS
    )
    assert calls[0]["arguments"] == {"command": "pwd"}

def test_parse_truncated_json_in_fenced_marker():
    """Живой кейс Base: ```-фенс + обрезанный JSON внутри маркера."""
    text = '```\n<tool_call>\n{"tool": "bash", "args": {"command": "date"}\n</tool_call>\n```'
    calls = parse_tool_calls(text, [{"name": "bash"}])
    assert calls and calls[0]["name"] == "bash"
    assert calls[0]["arguments"] == {"command": "date"}


def test_parse_truncated_json_no_close_tag():
    text = '<tool_call>{"tool": "bash", "args": {"command": "date"'
    calls = parse_tool_calls(text, [{"name": "bash"}])
    assert calls and calls[0]["arguments"]["command"] == "date"


def test_repair_does_not_turn_text_into_call():
    assert parse_tool_calls('обычный текст {"foo": 1', [{"name": "bash"}]) == []


def test_native_openai_call_is_translated_to_canonical():
    from tool_contract import parse_tool_calls
    tools = [("shell", {"name": "shell", "description": "shell", "schema": {}})]
    text = '{"name": "shell", "arguments": {"cmd": "date"}}'
    calls = parse_tool_calls(text, tools)
    assert len(calls) == 1
    assert calls[0]["arguments"] == {"cmd": "date"}
    assert calls[0]["name"] == "shell"


def test_native_function_string_arguments_translated():
    from tool_contract import parse_tool_calls
    tools = [("shell", {"name": "shell", "description": "shell", "schema": {}})]
    text = ('```json\n{"function": {"name": "shell", '
            '"arguments": "{\\"cmd\\": \\"date\\"}"}}\n```')
    calls = parse_tool_calls(text, tools)
    assert calls and calls[0]["name"] == "shell"


def test_native_call_respects_allowlist():
    from tool_contract import parse_tool_calls
    tools = [("read_file", {"name": "read_file", "description": "r", "schema": {}})]
    text = '{"name": "shell", "arguments": {"cmd": "rm -rf /"}}'
    assert parse_tool_calls(text, tools) == []


def test_bare_json_with_invalid_dollar_escape_is_repaired():
    from tool_contract import parse_tool_calls
    text = ('Проверю. {"tool": "shell", "args": {"cmd": '
            '"echo \\"code=\\$?\\""}}')
    calls = parse_tool_calls(text, [{"name": "shell"}])
    assert calls and calls[0]["name"] == "shell"
    assert calls[0]["arguments"]["cmd"] == 'echo "code=$?"'


def test_double_backslash_before_paren_and_dollar_are_parsed():
    r"""Реальный ответ Expert: shell-команда с \\( и \\) и awk '\$5'.

    Один невалидный escape (\\$) не должен ломать разбор всей команды, а
    валидная пара \\\\ перед скобкой должна сохраниться как один backslash.
    """
    text = (
        'Проверю.\n{"tool": "bash", "args": {"command": '
        '"find /tmp -type f \\\\( -name \'*.csv\' \\\\) | awk \'{print \\$5}\'"}}'
    )
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    cmd = calls[0]["arguments"]["command"]
    assert "\\(" in cmd and "\\)" in cmd
    assert "$5" in cmd


def test_two_bare_json_calls_in_one_message_are_both_parsed():
    text = (
        'Сначала одно.\n'
        '{"tool": "bash", "args": {"command": "echo one"}}\n\n'
        'Потом другое.\n'
        '{"tool": "bash", "args": {"command": "echo two"}}'
    )
    calls = parse_tool_calls(text, TOOLS)
    assert [c["arguments"]["command"] for c in calls] == ["echo one", "echo two"]
