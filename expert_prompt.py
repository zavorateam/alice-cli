"""Единый Expert-промпт в формате пользователя (raw JSON, не <tool_call>).

Источник — prompts/expert_preagreement.txt. Используется ВЕЗДЕ: ExpertBridge,
gateway expert-route, browser-тест. Никаких дублирующих формулировок.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Iterable, List, Optional

from tool_contract import normalize_tools

_TEMPLATE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "prompts", "expert_preagreement.txt",
)


def render_tools_list(tools: Optional[Iterable[Any]], *,
                      include_schemas: bool = False) -> str:
    lines: List[str] = []
    for tool in normalize_tools(tools):
        name = tool["name"]
        desc = (tool.get("description") or "").strip().replace("\n", " ")
        if not include_schemas and len(desc) > 160:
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
        line = f"  • {name}({arg_hint}) — {desc}" if arg_hint else f"  • {name} — {desc}"
        if include_schemas:
            schema_json = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            line += f"\n    JSON Schema: {schema_json}"
        lines.append(line)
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


def build_expert_contract(tools: Optional[Iterable[Any]], *,
                          include_schemas: bool = False) -> str:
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
    return template.replace(
        "{TOOLS_LIST}", render_tools_list(tools, include_schemas=include_schemas)
    )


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


def _tool_arg_keys(tool: Dict[str, Any], limit: int = 6) -> str:
    """Компактные имена аргументов: обязательные без ?, необязательные с ?."""
    schema = tool.get("schema") or {}
    props = schema.get("properties") or {}
    required = [str(k) for k in (schema.get("required") or [])]
    keys = required[:limit]
    if len(keys) < limit:
        optional = [str(k) for k in props if str(k) not in required]
        keys += [f"{k}?" for k in optional[:limit - len(keys)]]
    if not keys:
        keys = [f"{k}?" for k in list(props)[:limit]]
    return ",".join(keys)


_COMMON_TOOL_ORDER = (
    "bash", "read", "write", "edit", "glob", "grep",
    "list_dir", "apply_patch", "multi_tool_use",
)


def _compact_tool_index(normalized: List[Dict[str, Any]]) -> str:
    """Короткий список: общие инструменты DSH, без полного каталога MCP."""
    by_name = {str(t["name"]): t for t in normalized}
    parts: List[str] = []
    for name in _COMMON_TOOL_ORDER:
        tool = by_name.get(name)
        if tool is None:
            continue
        keys = _tool_arg_keys(tool)
        parts.append(f"{name}({keys})" if keys else name)
    if len(normalized) <= 24:
        for tool in normalized:
            name = str(tool["name"])
            if name in _COMMON_TOOL_ORDER:
                continue
            keys = _tool_arg_keys(tool)
            parts.append(f"{name}({keys})" if keys else name)
    return ", ".join(parts)


def build_expert_turn_instruction(
    tools: Optional[Iterable[Any]],
    *,
    new_chat: bool = False,
    continuation: bool = False,
) -> str:
    """Компактная памятка на каждый ход Expert'а.

    Полный каталог с описаниями отправляется в handshake. Здесь — только
    must-haves и частые имена/ключи: 8.8 КБ на каждый ход засоряли контекст
    модели. После compact/reset gateway снова делает handshake, поэтому
    редкие команды берутся оттуда.
    """
    raw_tools = list(tools or [])
    normalized = normalize_tools(raw_tools)
    if not normalized:
        return ""

    names = [str(t["name"]) for t in normalized]
    lines = ["ПАМЯТКА НА ЭТОТ ХОД."]
    if new_chat:
        lines.append(
            "Это новый чат: контекст сброшен. Не опирайся на старую историю."
        )
    lines += [
        "Ты в DSH. Свои Python, поиск и песочница остаются.",
        "Команды ниже выполняет МОЙ процесс; ты пишешь JSON, я исполняю и "
        "возвращаю stdout/exit_code/stderr.",
        "Действия в workspace (файлы, git, тесты, shell) — начни с JSON-вызова, не план.",
        "Формат: строка-описание, затем "
        '{"tool": "<имя>", "args": {...}}; Без ```json, без <tool_call>, '
        "без markdown; несколько вызовов — по строке на каждый.",
        "Имена и ключи — только из handshake-контракта или списка ниже; "
        "обязательные аргументы не пропускай.",
        "Не утверждай «создано», «выполнено», «проверено» без наблюдения; "
        "ошибка инструмента — не успех.",
        "Если действий нет — обычный финал; не пересказывай памятку/задачу.",
        "Секреты, токены и .env не передавай.",
    ]
    if continuation:
        lines.append(
            "Это продолжение: выше — наблюдения инструментов. Используй их, не повторяй вызов без причины."
        )
    index = _compact_tool_index(normalized)
    if index:
        lines.append("Частые команды: " + index + ".")
    if len(normalized) > len([n for n in _COMMON_TOOL_ORDER if n in names]):
        lines.append("Полный список команд — в handshake-контракте.")
    try:
        example = _example_call(raw_tools)
    except Exception:
        example = '{"tool": "' + names[0] + '", "args": {}}'
    lines.append("Пример: " + example)
    return "\n".join(lines)
