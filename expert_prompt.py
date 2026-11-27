"""Единый Expert-промпт в формате пользователя (raw JSON, не <tool_call>).

Источник — prompts/expert_preagreement.txt. Используется ВЕЗДЕ: ExpertBridge,
gateway expert-route, browser-тест. Никаких дублирующих формулировок.
"""
from __future__ import annotations

import json
import os
from typing import Any, Iterable, List, Optional

from tool_contract import normalize_tools

_TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "prompts", "expert_preagreement.txt",
)


def render_tools_list(tools: Optional[Iterable[Any]]) -> str:
    lines: List[str] = []
    for tool in normalize_tools(tools):
        name = tool["name"]
        desc = (tool.get("description") or "").strip().replace("\n", " ")
        if len(desc) > 160:
            desc = desc[:157] + "..."
        if not desc:
            desc = "инструмент вызывающей среды"
        schema = tool.get("schema") or {}
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        required_keys = [str(k) for k in required]
        keys = required_keys[:6]
        if len(keys) < 6:
            optional = [str(k) for k in props if k not in required_keys]
            keys += [f"{k}?" for k in optional[:6 - len(keys)]]
        if not keys:
            keys = [f"{k}?" for k in list(props)[:4]]
        arg_hint = ",".join(keys)
        if arg_hint:
            lines.append(f"  • {name}({arg_hint}) — {desc}")
        else:
            lines.append(f"  • {name} — {desc}")
    return "\n".join(lines) or "  • (нет инструментов — отвечай текстом)"


def _example_call(tools: Optional[Iterable[Any]]) -> str:
    normalized = normalize_tools(tools)
    if not normalized:
        return '{"tool": "shell", "args": {"cmd": "uname -a"}}'
    preferred = ("bash", "shell", "run_shell", "execute", "terminal")
    tool = next(
        (t for name in preferred for t in normalized if t["name"] == name),
        normalized[0],
    )
    schema = tool.get("schema") or {}
    props = schema.get("properties") or {}
    keys = list(schema.get("required") or []) or list(props)[:1] or ["args"]
    args = {
        key: ("uname -a" if key in ("cmd", "command") else "<значение>")
        for key in keys
    }
    return json.dumps({"tool": tool["name"], "args": args}, ensure_ascii=False)


def build_expert_contract(tools: Optional[Iterable[Any]]) -> str:
    """Точный пользовательский формат: JSON-вызов + динамический список tools.

    Пример вызова подставляется из первого реального инструмента, чтобы
    gateway (bash/command) и CLI (shell/cmd) не копировали чужое имя.
    """
    with open(_TEMPLATE_PATH, encoding="utf-8") as f:
        template = f.read()
    example = _example_call(tools)
    template = template.replace(
        '{"tool": "shell", "args": {"cmd": "uname -a"}}', example
    )
    template = template.replace(
        '{"tool": "shell", "args": {"cmd": "uname -a; nproc"}}', example
    )
    return template.replace("{TOOLS_LIST}", render_tools_list(tools))


def format_tool_observation(
    name: str,
    stdout: Optional[str],
    *,
    exit_code: Optional[int] = None,
    stderr: Optional[str] = None,
    stderr_suppressed: bool = False,
    error: Optional[str] = None,
) -> str:
    """Короткая фактическая обёртка результата: вывод + exit/stderr.

    Никаких служебных ярлыков и повторных инструкций про формат.
    """
    body = (stdout or "").rstrip("\n")
    if not body and error:
        body = f"error: {error}"
    elif not body:
        body = "(пусто)"
    lines = [f"{name} вернул:", "", body]
    if exit_code is not None:
        lines.append(f"exit_code: {exit_code}")
    if error and body != f"error: {error}":
        lines.append(f"error: {error}")
    if stderr is not None and stderr.strip():
        lines.append(f"stderr: {stderr.strip()}")
    elif stderr_suppressed:
        lines.append("stderr: (подавлен командой 2>/dev/null)")
    elif exit_code is not None:
        lines.append("stderr: (пусто)")
    return "\n".join(lines)
