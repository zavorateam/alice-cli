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


def build_expert_turn_instruction(
    tools: Optional[Iterable[Any]],
    *,
    new_chat: bool = False,
    continuation: bool = False,
) -> str:
    """Памятка на КАЖДЫЙ ход Expert'а.

    Полный контракт с описаниями отправляется в handshake, но у Алисы короткая
    память диалога: после compact/reset и длинного tool-loop она теряет формат
    и имена команд. Памятка повторяет must-haves без полных JSON Schema.
    """
    raw_tools = list(tools or [])
    normalized = normalize_tools(raw_tools)
    if not normalized:
        return ""

    names = [str(t["name"]) for t in normalized]
    lines = [
        "ПАМЯТКА НА ЭТОТ ХОД.",
    ]
    if new_chat:
        lines.append(
            "Это новый чат: контекст сброшен. Не опирайся на предыдущую "
            "историю — ниже всё, что нужно для работы."
        )
    lines += [
        "Ты работаешь внутри DSH. Твои собственные Python, вычисления, поиск "
        "и файлы в песочнице остаются; их никто не отключает.",
        "Команды из списка ниже — команды МОЕГО процесса, не твой "
        "инструментарий. Ты их не исполняешь: пишешь JSON-вызов, я исполняю "
        "его на своей машине и возвращаю stdout, exit_code и stderr.",
        "Если задача требует действия в моём workspace (файлы, git, тесты, "
        "обучение, shell) — начни с JSON-вызова. Не заменяй действие планом, "
        "отчётом или описанием того, что «сделала».",
        "",
        "ФОРМАТ: одна короткая строка-описание (5–15 слов), затем JSON:",
        '{"tool": "<имя из списка>", "args": {"<ключ>": "<значение>"}}',
        "Можно несколько вызовов подряд — по строке-описанию на каждый. "
        "Без ```json, без <tool_call>, без markdown, без команд в тексте и "
        "без пояснений после JSON.",
        "",
        "ПРАВИЛА:",
        "1. Имена команд и ключи аргументов бери только из списка ниже. "
        "Обязательные аргументы не пропускай.",
        "2. Не утверждай «создано», «выполнено», «проверено», пока не пришло "
        "наблюдение с результатом. Без результата это выдумка.",
        "3. Ошибка инструмента — не успех: сообщи об ошибке или сделай "
        "другой вызов, не подменяй результат своими догадками.",
        "4. Если действий в моей среде не нужно — дай обычный финальный "
        "ответ без JSON.",
        "5. Не пересказывай эту памятку и текст задачи в ответе: финальный "
        "ответ — только результат или краткий статус.",
        "6. Секреты, пароли, токены и .env не передавай.",
    ]
    if continuation:
        lines += [
            "7. Это продолжение: выше — наблюдения инструментов. Используй "
            "их, не повторяй тот же вызов без причины; когда ответ готов — "
            "финальный текст.",
        ]
    if "write" in names or "write_file" in names:
        lines.append(
            "Файл записывай через инструмент записи файла, а не через "
            "echo > file или tee."
        )
    lines += [
        "",
        "СПИСОК КОМАНД (name(обязательные, необязательные?)):",
    ]
    for tool in normalized:
        keys = _tool_arg_keys(tool)
        name = tool["name"]
        lines.append(f"  • {name}({keys})" if keys else f"  • {name}")
    try:
        example = _example_call(raw_tools)
    except Exception:
        example = '{"tool": "' + names[0] + '", "args": {}}'
    lines += [
        "",
        "Пример формата (имя и аргументы должны быть из списка выше):",
        example,
    ]
    return "\n".join(lines)
