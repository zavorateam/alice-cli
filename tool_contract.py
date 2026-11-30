"""Единый versioned tool-контракт для всех маршрутов alice-cli.

Один и тот же контракт используется:
  * CLI: tool_bridge.LocalToolBridge (base/pro/expert через `человеческий` диалог);
  * CLI: expert_bridge.ExpertBridge (JSON-контракт для Expert);
  * HTTP gateway: OpenAI-compatible /v1/chat/completions (DSH subagent);
  * MCP: описания инструментов (alice_server.py).

Принципы:
  * Алиса НЕ теряет свои родные возможности (Python, вычисления, графики,
    поиск). Наши инструменты — дополнительный канал к среде вызывающей
    стороны (DSH/CLI), а не замена её способностей.
  * Канонический формат вызова — маркерный:
        <tool_call>{"tool": "<name>", "args": {...}}</tool_call>
    Маркерный формат уже понимают Base/Pro; он же остаётся единственным
    форматом для CLI-цикла и gateway-парсинга.
  * Для обратной совместимости парсер принимает и «голый» JSON-объект
    {"tool": ...} — но ТОЛЬКО если имя инструмента входит в allowlist
    переданных tools. Произвольный текст, fenced-JSON с неизвестной
    структурой, `$ command` и key-value строки НЕ становятся tool call.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, Iterable, List, Optional

TOOL_CONTRACT_VERSION = "1.0"

TOOL_CALL_OPEN = "<tool_call>"
TOOL_CALL_CLOSE = "</tool_call>"

_RE_TAG = re.compile(
    r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL | re.IGNORECASE
)
# Base/Pro иногда добавляют ```-фенс и/или теряют закрывающие скобки JSON
# (наблюдалось живьём: {"tool": "bash", "args": {"command": "date"}
# </tool_call>). Поэтому берём тело маркера целиком и при необходимости
# «дочиняем» баланс скобок, прежде чем отбрасывать ответ.
_RE_TAG_BODY = re.compile(
    r"<tool_call>\s*(.*?)(?:</tool_call>|```|$)", re.DOTALL | re.IGNORECASE
)
_RE_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_RE_FENCED_BODY = re.compile(r"```(?:json)?\s*(\{.*?)(?:```|$)", re.DOTALL | re.IGNORECASE)

# Единственные инструменты, которые можно исполнять без approval-канала.
# Всё остальное (включая неизвестные/не перечисленные, например MCP-proxy) —
# fail-closed: требует approve_callback или явный allow_without_approval.
READ_ONLY_TOOLS = frozenset({"read_file", "list_dir"})

# Единая политика «опасных» инструментов для обоих CLI-мостов: без
# approval-канала эти инструменты запрещены (fail-closed).
DANGEROUS_TOOLS = frozenset({
    "shell", "write_file", "attach_file", "download_attachment",
    "meeseeks", "meeseeks_batch",
})

# Маркеры вызова для очистки native-текста от технических блоков.
_RE_ANY_TAG = re.compile(r"<tool_call>.*?(?:</tool_call>|$)", re.DOTALL | re.IGNORECASE)


def strip_tool_call_markers(text: str) -> str:
    """Убирает блоки <tool_call> (в т.ч. незакрытые) из текста ответа."""
    return _RE_ANY_TAG.sub("", text or "").strip()


CANONICAL_EXAMPLE = (
    '<tool_call>{"tool": "%s", "args": %s}</tool_call>'
)

_NATIVE_CLAUSE = (
    "Твои собственные возможности (Python, вычисления, графики, поиск в "
    "интернете, работа с файлами в твоей песочнице) остаются доступны и не "
    "ограничены. Если задачу можно решить своими средствами — решай своими."
)

_CALLER_CLAUSE = (
    "Дополнительно тебе доступны инструменты вызывающей среды ({caller}). Они "
    "выполняются на стороне пользователя/DSH, а результат возвращается тебе "
    "как наблюдение. Если для задачи нужно действие именно в этой среде "
    "(shell, файлы пользователя, наш тул-рантайм) — вызови инструмент; если "
    "нет — не вызывай."
)


def normalize_tools(tools: Optional[Iterable[Any]]) -> List[Dict[str, Any]]:
    """Приводит tools к виду {name, description, schema}.

    Принимает OpenAI function dicts ({"type":"function","function":{...}}),
    плоские {"name","description","inputSchema"} и объекты LocalToolRegistry
    с атрибутами name/description (передаются как пары (name, tool)).
    """
    out: List[Dict[str, Any]] = []
    for item in tools or []:
        if isinstance(item, dict):
            fn = item.get("function") if isinstance(item.get("function"), dict) else item
            name = fn.get("name") or fn.get("tool")
            if not name:
                continue
            out.append({
                "name": str(name),
                "description": str(fn.get("description") or "").strip(),
                "schema": fn.get("inputSchema") or fn.get("parameters") or {},
            })
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            name, tool = item
            out.append({
                "name": str(name),
                "description": str(getattr(tool, "description", "") or "").strip(),
                "schema": (
                    getattr(tool, "input_schema", None)
                    or getattr(tool, "arg_schema", None)
                    or getattr(tool, "schema", None)
                    or {}
                ),
            })
        else:
            name = getattr(item, "name", None)
            if not name:
                continue
            out.append({
                "name": str(name),
                "description": str(getattr(item, "description", "") or "").strip(),
                "schema": (
                getattr(item, "input_schema", None)
                or getattr(item, "arg_schema", None)
                or getattr(item, "schema", None)
                or {}
            ),
            })
    return out


def _render_tools(tools: List[Dict[str, Any]]) -> List[str]:
    lines: List[str] = []
    for t in tools:
        desc = t["description"] or "Без описания."
        lines.append(f"- {t['name']}: {desc}")
        schema = t.get("schema") or {}
        props = schema.get("properties") if isinstance(schema, dict) else None
        if props:
            args = ", ".join(props.keys())
            required = ", ".join(schema.get("required") or [])
            suffix = f" (обязательные: {required})" if required else ""
            lines.append(f"  аргументы: {args}{suffix}")
    return lines


def build_contract(
    tools: Optional[Iterable[Any]],
    *,
    caller: str = "DSH",
    version: str = TOOL_CONTRACT_VERSION,
) -> str:
    """Собирает единый prompt-контракт для Алисы.

    Возвращает текст без маркеров [КОНЕЦ СИСТЕМЫ]: их добавляет вызывающая
    сторона, если ей нужна совместимость со старыми промптами.
    """
    tool_list = normalize_tools(tools)
    example_name = tool_list[0]["name"] if tool_list else "bash"
    lines = [
        f"КОНТРАКТ ИНСТРУМЕНТОВ v{version}.",
        "",
        "Ты работаешь как удалённая модель внутри среды {caller}, но это не "
        "делает тебя бесправной: у тебя есть и свои способности, и канал к "
        "инструментам среды.".format(caller=caller),
        "",
        _NATIVE_CLAUSE,
        "",
        _CALLER_CLAUSE.format(caller=caller),
        "",
        "ФОРМАТ ВЫЗОВА (единственный разрешённый, один вызов за раз):",
        CANONICAL_EXAMPLE % (example_name, '{"<аргумент>": "<значение>"}'),
        "",
        "ПРАВИЛА:",
        "1. Если инструмент вызывается — верни ТОЛЬКО блок <tool_call>…</tool_call> "
        "без пояснений до и после.",
        "2. После вызова ты получишь <tool_result>…</tool_result>; используй это "
        "наблюдение и продолжай задачу.",
        "3. Нельзя выдумывать результат инструмента и нельзя утверждать, что "
        "действие выполнено, если наблюдения не было.",
        "4. Когда действий в среде не нужно — отвечай обычным текстом, без "
        "маркеров tool_call. Финальный ответ — обычный текст.",
        "5. Если инструмент вернул ошибку — не имитируй успех; сообщи об ошибке "
        "или попробуй другой разрешённый инструмент.",
        "6. Не смешивай форматы: никаких ```json-блоков, `$ command` и "
        "key-value строк вместо маркера.",
        "",
        "ДОСТУПНЫЕ ИНСТРУМЕНТЫ ВЫЗЫВАЮЩЕЙ СРЕДЫ:",
    ]
    lines.extend(_render_tools(tool_list) or ["- (нет инструментов: отвечай текстом)"])
    return "\n".join(lines)


def known_tool_names(tools: Optional[Iterable[Any]]) -> set:
    return {t["name"] for t in normalize_tools(tools)}


def _call_from_obj(obj: Dict[str, Any], allow: Optional[set]) -> Optional[Dict[str, Any]]:
    name = obj.get("tool") or obj.get("name") or obj.get("action")
    args = obj.get("args")
    if args is None:
        args = obj.get("arguments")
    if args is None:
        args = obj.get("params")
    if not isinstance(name, str) or not name:
        return None
    if allow is not None and name not in allow:
        return None
    if args is None:
        args = {}
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except (json.JSONDecodeError, TypeError):
            return None
        args = parsed
    if not isinstance(args, dict):
        return None
    call_id = obj.get("id") if isinstance(obj.get("id"), str) else None
    return {"id": call_id, "name": name, "arguments": args}


def parse_tool_calls(
    text: str,
    tools: Optional[Iterable[Any]] = None,
    *,
    allow_bare_json: bool = True,
) -> List[Dict[str, Any]]:
    """Извлекает валидные tool calls из ответа Алисы.

    Порядок: маркеры <tool_call> → fenced JSON → «голый» JSON-объект.
    Любой вариант принимается только при известном имени инструмента
    (если передан allowlist tools).
    """
    if not text:
        return []
    allow = known_tool_names(tools) if tools is not None else None
    calls: List[Dict[str, Any]] = []

    for raw in _RE_TAG.findall(text):
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            obj = None
        if not isinstance(obj, dict):
            obj = _repair_json_object(raw)
        if isinstance(obj, dict):
            call = _call_from_obj(obj, allow)
            if call:
                calls.append(call)
    if not calls:
        for body in _RE_TAG_BODY.findall(text):
            body = body.strip().strip("`").strip()
            if body.lower().startswith("json"):
                body = body[4:].strip()
            obj = _repair_json_object(body)
            if isinstance(obj, dict):
                call = _call_from_obj(obj, allow)
                if call:
                    calls.append(call)
    if calls:
        return calls

    for raw in _RE_FENCED_JSON.findall(text):
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            obj = None
        if not isinstance(obj, dict):
            obj = _repair_json_object(raw)
        if isinstance(obj, dict):
            call = _call_from_obj(obj, allow)
            if call:
                calls.append(call)
    if not calls:
        for body in _RE_FENCED_BODY.findall(text):
            obj = _repair_json_object(body)
            if isinstance(obj, dict):
                call = _call_from_obj(obj, allow)
                if call:
                    calls.append(call)
    if calls:
        return calls

    # Native/OpenAI-подобные объекты в тексте — переводчик в наш формат.
    # raw_decode, чтобы видеть вложенные объекты ({"function": {...}}).
    _dec = json.JSONDecoder()
    _pos = 0
    while True:
        _pos = text.find("{", _pos)
        if _pos < 0:
            break
        try:
            obj, _end = _dec.raw_decode(text[_pos:])
        except (json.JSONDecodeError, TypeError):
            try:
                cleaned = _sanitize_json_escapes(text[_pos:])
                obj, _end = _dec.raw_decode(cleaned)
            except (json.JSONDecodeError, TypeError):
                _pos += 1
                continue
        native = _call_from_native_obj(obj)
        if native and (allow is None or native["name"] in allow):
            calls.append(native)
        # Не break: в одном ответе может быть несколько JSON-вызовов подряд.
        _pos += max(_end, 1)
    if calls:
        return calls

    if not allow_bare_json:
        return []

    decoder = json.JSONDecoder()
    i, n = 0, len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        try:
            obj, end = decoder.raw_decode(text[i:])
        except json.JSONDecodeError:
            i += 1
            continue
        if isinstance(obj, dict):
            call = _call_from_obj(obj, allow)
            if call:
                calls.append(call)
        i += end
    return calls


_RE_INVALID_ESCAPE = re.compile(r'(?<!\\)\\(?!["\\/bfnrtu])')


def _sanitize_json_escapes(raw: str) -> str:
    """Убирает невалидные JSON-escape (например \\$), сохраняя \\", \\n и т.п."""
    return _RE_INVALID_ESCAPE.sub("", raw or "")


def _repair_json_object(raw: str) -> Optional[Dict[str, Any]]:
    """Пытается восстановить обрезанный JSON-объект вызова.

    Ремонт консервативный: только балансировка незакрытых { } [ ] и
    незакрытой строки. Структура потом проверяется _call_from_obj, поэтому
    случайный текст не станет tool call.
    """
    raw = (raw or "").strip()
    start = raw.find("{")
    if start < 0:
        return None
    raw = raw[start:]
    stack: List[str] = []
    in_str = False
    esc = False
    for ch in raw:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
    fixed = raw
    if in_str:
        fixed += '"'
    fixed += "".join("}" if c == "{" else "]" for c in reversed(stack))
    try:
        obj = json.loads(fixed)
    except (json.JSONDecodeError, TypeError):
        try:
            obj = json.loads(_sanitize_json_escapes(fixed))
        except (json.JSONDecodeError, TypeError):
            return None
    return obj if isinstance(obj, dict) else None


_RE_NATIVE_JSON = re.compile(r"\{[^{}]*\}", re.DOTALL)


def _call_from_native_obj(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Перевод нативного (OpenAI-подобного) вызова в наш канонический вид.

    Expert/платформа иногда сериализует вызов как
      {"name": "shell", "arguments": {"cmd": "date"}}
      {"function": {"name": "shell", "arguments": "{\"cmd\": \"date\"}"}}
      {"tool_calls": [{"function": {...}}]}
    Такой объект — это ещё не наш <tool_call>; переводим его в {name, arguments}.
    """
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function")
    if isinstance(fn, dict):
        name = fn.get("name")
        args = fn.get("arguments")
        if args is None:
            args = fn.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                return None
        if isinstance(name, str) and name:
            return {"id": None, "name": name, "arguments": args if isinstance(args, dict) else {}}
        return None
    name = obj.get("name") or obj.get("tool")
    if isinstance(name, str) and name and ("arguments" in obj or "args" in obj):
        args = obj.get("arguments")
        if args is None:
            args = obj.get("args")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                return None
        if isinstance(args, dict):
            return {"id": None, "name": name, "arguments": args}
    calls = obj.get("tool_calls")
    if isinstance(calls, list) and calls:
        return _call_from_native_obj(calls[0])
    return None


def new_call_id(name: str) -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


def format_tool_result(name: str, result: str, call_id: Optional[str] = None) -> str:
    """Единый формат наблюдения, который уходит обратно Алисе."""
    cid = f' id="{call_id}"' if call_id else ""
    return f'<tool_result tool="{name}"{cid}>\n{result}\n</tool_result>'


def format_assistant_call(call: Dict[str, Any]) -> str:
    """Каноническая сериализация вызова (для истории/continuation)."""
    body = json.dumps(
        {"tool": call["name"], "args": call.get("arguments") or {}},
        ensure_ascii=False,
    )
    return f"{TOOL_CALL_OPEN}{body}{TOOL_CALL_CLOSE}"