#!/usr/bin/env python3
"""Единственная точка TOML parsing + рекурсивный include.

Контракт — docs/config-agent-architecture.md, §2:

1. Формат — TOML.
2. ``include = ["a.toml", ...]`` — рекурсивный. Текстовая подстановка
   выполняется **в точке включения, до финального TOML parsing**: содержимое
   включённых файлов подставляется вместо директивы, и полученный текст
   парсится один раз. Поэтому include-файл может объявлять таблицы
   (``[agents.x]``) и key/value — по правилам TOML.
3. Один механизм для всех файлов: контроль циклов, ``Path.resolve()``,
   обработка ошибок.
4. Пути в ``include`` разрешаются относительно файла, в котором объявлены.
5. Цикл -> ``ConfigCycleError`` с полной цепочкой.
6. Ошибки -> ``ConfigParseError`` / ``ConfigIncludeError``; частичной
   конфигурации не существует.
7. ``parse_toml`` использует ``tomllib`` (3.11+) либо ``tomli`` (3.10).
   Единственная реализация — здесь.

Деталь совместимости: подставленные фрагменты — это тот же документ, а TOML
запрещает объявлять одну и ту же таблицу дважды (``[agents.pro]`` в
include-файле и в включающем файле). Поэтому фрагменты не вставляются
дословно: каждый файл сначала разбирается в «план» (заголовки таблиц и
key/value строки), затем план собирается в итоговый текст с разрешением
повторов заголовков — повторно объявляемая таблица просто переоткрывается
в точке повторного объявления. Это сохраняет текстовую природу подстановки
(фрагмент остаётся на месте директивы) и снимает дубликаты заголовков.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from config.errors import (
    ConfigCycleError,
    ConfigIncludeError,
    ConfigParseError,
)
from config.model import ConfigModel
from config.schema import (
    is_union_list,
    merge_configs,
    normalize_key,
    validate_config,
)

logger = logging.getLogger("config.loader")

# --- Python 3.10 compatibility: tomllib -> tomli ---------------------------
# Единственная точка выбора бэкенда: остальной код импортирует parse_toml.
try:  # pragma: no cover - зависит от версии интерпретатора
    import tomllib as _toml_module  # type: ignore[import-not-found]
    _TOML_BACKEND = "tomllib"
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    try:
        import tomli as _toml_module  # type: ignore[import-not-found,no-redef]
        _TOML_BACKEND = "tomli"
    except ModuleNotFoundError:  # pragma: no cover
        _toml_module = None  # type: ignore[assignment]
        _TOML_BACKEND = None

TOML_BACKEND = _TOML_BACKEND

# --- Распознавание директивы include ---------------------------------------
# `include` — ключ корневой таблицы, поэтому директива распознаётся только в
# корневом контексте (до первой таблицы или после повторного объявления
# родительской таблицы). Внутри `[...]` допускаются строки с экранированием,
# поэтому регэксп запрещает незакавыченные `[`/`]`.
_INCLUDE_KEY = r"""(?:include|"include"|'include')"""
_INCLUDE_ARRAY = (
    r"\[[^\[\]\n]*(?:(?:\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\n])*')[^\[\]\n]*)*\]"
)
_RE_INCLUDE = re.compile(
    r"^[ \t]*" + _INCLUDE_KEY + r"[ \t]*=[ \t]*(?P<value>" + _INCLUDE_ARRAY + r")"
    r"[ \t]*(?:#.*)?$"
)
_RE_TABLE_HEADER = re.compile(r"^[ \t]*\[(?P<header>[^\[\]]*)\][ \t]*(?:#.*)?$")
_RE_TABLE_ARRAY_HEADER = re.compile(r"^[ \t]*\[\[.*\]\][ \t]*(?:#.*)?$")
_RE_BARE_STRING = re.compile(r"""^([A-Za-z0-9_.~/${}\\:\-]+|\.{1,2}(?:/[^,\s]*)?)$""")
_QUOTED_STRING = re.compile(r"""^(?P<q>["'])(?P<v>.*)(?P=q)$""")
# Маркеры границ подставленного фрагмента (TOML-комментарии).
_MARKER_OPEN = "# alice-cli include-begin: {path}"
_MARKER_CLOSE = "# alice-cli include-end: {path}"


def parse_toml(text: str, *, source: Optional[Path] = None) -> Dict[str, Any]:
    """Разобрать TOML-текст в dict. Единственная реализация в проекте.

    Args:
        text: содержимое TOML.
        source: путь файла — только для сообщения об ошибке.

    Raises:
        ConfigParseError: невалидный TOML (или отсутствует бэкенд).
    """
    if _toml_module is None:  # pragma: no cover - 3.10 без tomli
        raise ConfigParseError(
            "TOML-парсер недоступен: нужен Python 3.11+ (tomllib) "
            "или установленный пакет tomli для Python 3.10",
            source,
        )
    try:
        return _toml_module.loads(text)
    except Exception as exc:  # tomllib.TOMLDecodeError / ValueError
        detail = str(exc).strip() or exc.__class__.__name__
        raise ConfigParseError(f"некорректный TOML: {detail}", source) from exc


def _parse_include_value(raw: str, path: Path) -> List[str]:
    """Разобрать правую часть ``include = [...]`` в список путей.

    Разрешаются однострочные массивы строк (в т.ч. с завершающей запятой).
    Иное -> ``ConfigIncludeError``.
    """
    body = raw.strip()
    if not (body.startswith("[") and body.endswith("]")):
        raise ConfigIncludeError(
            "include должен быть массивом строк, например include = [\"a.toml\"]",
            path,
        )
    inner = body[1:-1].strip()
    if not inner:
        return []
    items: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    for ch in inner:
        if quote is not None:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch == ",":
            item = "".join(current).strip()
            if item:
                items.append(item)
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        items.append(tail)

    result: List[str] = []
    for item in items:
        match = _QUOTED_STRING.match(item)
        if match:
            value = match.group("v")
            if not value.strip():
                raise ConfigIncludeError("пустой путь в include", path)
            result.append(value)
            continue
        if _RE_BARE_STRING.match(item):
            logger.debug("include: bare-значение %r трактуется как путь", item)
            result.append(item)
            continue
        raise ConfigIncludeError(
            f"неподдерживаемое значение в include ({item!r}): нужен массив строк",
            path,
        )
    return result


# ---------------------------------------------------------------------------
# План документа: заголовки таблиц + key/value строки
# ---------------------------------------------------------------------------


@dataclass
class _Entry:
    """Один элемент плана: строка key/value или заголовок таблицы.

    ``dotted`` — нормализованный dotted-ключ (для заголовка — имя таблицы,
    для key/value — полный путь ключа).
    """

    kind: str                     # "kv" | "header" | "raw"
    text: str
    path: Path
    dotted: str = ""
    header_raw: str = ""
    context: Tuple[str, ...] = ()  # стек таблиц, действующий для этой строки


def _split_dotted(dotted: str) -> Sequence[str]:
    """Разбить dotted-ключ TOML на сегменты, уважая кавычки."""
    parts: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    for ch in dotted.strip():
        if quote is not None:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch == ".":
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _normalize_dotted(dotted: str) -> str:
    return ".".join(p for p in (normalize_key(s) for s in _split_dotted(dotted)) if p)


def _update_context(context: Tuple[str, ...], header: str) -> Tuple[str, ...]:
    """Новый стек таблиц после заголовка ``[a.b]`` (как в TOML).

    Заголовок объявляет таблицу и делает её текущей. Повторное объявление
    уже открытой таблицы контекст не меняет (так разрешаются дубликаты после
    include), объявление предка откатывает контекст к этому предку.
    """
    names = tuple(n for n in (normalize_key(s) for s in _split_dotted(header)) if n)
    if not names:
        return ()
    if names == context:
        return context
    if len(names) < len(context) and context[:len(names)] == names:
        return names
    if context[:len(names)] == names:
        return context
    return names


def _key_part(line: str) -> Optional[str]:
    """Левый операнд ``key = value`` (``None`` для не-key/value строки)."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("["):
        return None
    quote: Optional[str] = None
    for index, ch in enumerate(stripped):
        if quote is not None:
            if ch == "\\" and quote == '"':
                continue
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "=":
            key = stripped[:index].strip()
            return key or None
    return None


def _rewrite_key(line: str, new_key: str) -> str:
    """Заменить левый операнд ``key = value`` на ``new_key`` (значение и комментарий целы)."""
    old_key = _key_part(line)
    if old_key is None:
        return line
    stripped = line.strip()
    if not stripped.startswith(old_key):
        return line
    return new_key + stripped[len(old_key):]


def _is_include_key(line: str) -> bool:
    """Строка объявляет ``include`` (любое значение) в корневом контексте?"""
    key = _key_part(line)
    return key is not None and _normalize_dotted(key) == "include"


def _plan(text: str, path: Path) -> List[_Entry]:
    """Разобрать файл в плоский план (без include)."""
    entries: List[_Entry] = []
    lines = text.splitlines()
    context: Tuple[str, ...] = ()
    i = 0
    while i < len(lines):
        line = lines[i]

        # Многострочные строки: содержимое не разбираем.
        delim = '"""' if '"""' in line else ("'''" if "'''" in line else None)
        if delim is not None:
            block = [line]
            if line.count(delim) % 2 == 0:
                i += 1
                while i < len(lines):
                    block.append(lines[i])
                    if delim in lines[i]:
                        break
                    i += 1
            key = _key_part(line)
            dotted = ""
            if key is not None:
                dotted = _join(context, _normalize_dotted(key))
            entries.append(_Entry("kv", "\n".join(block), path,
                                  dotted=dotted, context=context))
            i += 1
            continue

        header = _RE_TABLE_HEADER.match(line)
        if header is not None:
            name = header.group("header").strip()
            context = _update_context(context, name)
            entries.append(_Entry("header", line, path,
                                  dotted=".".join(context),
                                  header_raw=name, context=context))
            i += 1
            continue

        if _RE_TABLE_ARRAY_HEADER.match(line):
            entries.append(_Entry("raw", line, path, context=context))
            i += 1
            continue

        match = _RE_INCLUDE.match(line)
        if match is not None and not context:
            entries.append(_Entry("include", line, path,
                                  dotted=match.group("value"), context=context))
            i += 1
            continue
        # `include` вне корня (внутри таблицы) — fail fast: иначе директива
        # молча станет обычным ключом и файл не подключится (тихая ошибка).
        if _is_include_key(line):
            where = ".".join(context) if context else "<root>"
            raise ConfigIncludeError(
                "include допустим только в корне документа (до первой таблицы); "
                f"найден в [{where}]", path,
            )

        key = _key_part(line)
        if key is not None and context:
            # Внутри таблицы абсолютный dotted-ключ, который начинается с уже
            # открытой таблицы, трактуется как ключ ЭТОЙ таблицы:
            #   [a.b]
            #   a.b.c = 1     ->  c = 1  (а не a.b.a.b.c)
            norm = _normalize_dotted(key)
            prefix = ".".join(context)
            if norm == prefix or norm.startswith(prefix + "."):
                key = norm[len(prefix):].lstrip(".")
                line = _rewrite_key(line, key) if key else line
                dotted = _join(context, key) if key else ".".join(context)
                entries.append(_Entry("kv", line, path, dotted=dotted, context=context))
                i += 1
                continue
        dotted = _join(context, _normalize_dotted(key)) if key else ""
        entries.append(_Entry("kv", line, path, dotted=dotted, context=context))
        i += 1
    return entries


def _join(context: Tuple[str, ...], key: str) -> str:
    if not context:
        return key
    return f"{'.'.join(context)}.{key}" if key else ".".join(context)


def _render(entries: List[_Entry], *, context: Tuple[str, ...] = ()) -> List[str]:
    """Собрать план в текст, соблюдая ограничения TOML.

    TOML запрещает объявлять таблицу дважды, а после подстановки include
    повторные заголовки неизбежны (``[agents.pro]`` и в include-файле, и в
    включающем). Кроме того, ключ в TOML всегда принадлежит последней
    открытой таблице, поэтому «вернуться» в уже закрытую таблицу нельзя.

    Поэтому план перегруппировывается:

    1. корневые key/value — первыми, до любого заголовка;
    2. затем по таблицам в порядке первого появления: заголовок выводится
       один раз, под ним — все ключи этой таблицы в порядке объявления.

    Такой порядок не меняет семантику: ключи разных таблиц независимы, а
    порядок внутри таблицы сохраняется (позднее объявление переопределяет
    раннее, как и в исходной текстовой подстановке).
    """
    root_entries: List[_Entry] = []
    order: List[Tuple[str, ...]] = []
    buckets: Dict[Tuple[str, ...], List[_Entry]] = {}
    headers: Dict[Tuple[str, ...], str] = {}
    trailing: List[_Entry] = []

    # Пути, у которых есть собственная таблица в этом документе.
    # ВАЖНО: сюда входят и промежуточные таблицы (`[a.b.c]` объявляет a.b),
    # иначе `a.b.x = 1` перед `[a.b]` не будет опознан как ключ таблицы.
    table_paths = set()
    for entry in entries:
        if entry.kind == "header" and entry.dotted:
            parts = tuple(entry.dotted.split("."))
            for cut in range(1, len(parts) + 1):
                table_paths.add(parts[:cut])
        elif entry.kind == "kv" and entry.context:
            table_paths.add(tuple(entry.dotted.split(".")[:-1]))

    def _owner_table(dotted: str):
        """Самая длинная объявленная таблица — владелец dotted-ключа."""
        parts = tuple(dotted.split("."))
        for cut in range(len(parts) - 1, 0, -1):
            prefix = parts[:cut]
            if prefix in table_paths:
                return prefix
        return None

    for entry in entries:
        if entry.kind == "kv" and not entry.context:
            # `a.b.c = 1`, где `[a.b]` объявлена таблицей, — это ключ таблицы.
            owner = _owner_table(entry.dotted) if entry.dotted else None
            if owner is not None:
                if owner not in buckets:
                    order.append(owner)
                    buckets[owner] = []
                local = ".".join(entry.dotted.split(".")[len(owner):])
                buckets[owner].append(
                    _Entry("kv", _rewrite_key(entry.text, local), entry.path,
                           dotted=entry.dotted, context=owner)
                )
                continue
            root_entries.append(entry)
            continue
        if entry.kind == "header":
            target = tuple(entry.dotted.split(".")) if entry.dotted else ()
            if not target:
                continue
            if target not in buckets:
                order.append(target)
                buckets[target] = []
            if target not in headers:
                headers[target] = entry.text
            continue
        if entry.kind == "kv" and entry.dotted:
            parent = entry.context
            if parent not in buckets:
                order.append(parent)
                buckets[parent] = []
            buckets[parent].append(entry)
            continue
        trailing.append(entry)

    # Ключи, у которых в документе есть ПОД-таблица (`[a.b.c]` при ключе a.b).
    # Только для них `key = {...}` не считается инлайн-таблицей: там {...} —
    # это значение, а структуру задают заголовки.
    declared = set()
    for target in order:
        parts = tuple(target)
        for cut in range(1, len(parts)):
            declared.add(parts[:cut])

    out: List[str] = _dedupe(root_entries, declared)
    for target in order:
        if target in headers:
            out.append(headers[target])
        out.extend(_dedupe(buckets[target], declared))
    out.extend(entry.text for entry in trailing)
    return out


def _dedupe(entries: List[_Entry], declared: Optional[set] = None) -> List[str]:
    """Схлопнуть повторные объявления одного ключа.

    Дословная текстовая подстановка даёт дубликаты ключей (TOML их не
    допускает). Семантика совпадает с merge в doc §3:

    * ``agents.<id>.aliases`` — объединение с дедупликацией (пользователь
      добавляет алиас, не переписывая встроенные);
    * остальные ключи — побеждает последнее объявление.
    """
    position: Dict[str, int] = {}
    ordered: List[str] = []
    merged_aliases: Dict[str, List[str]] = {}
    merged_tables: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        key = entry.dotted
        if key and is_union_list(key):
            values = _array_values(entry.text)
            bucket = merged_aliases.setdefault(key, [])
            for value in values:
                if value not in bucket:
                    bucket.append(value)
            rendered = _replace_array(entry.text, bucket)
            if key in position:
                ordered[position[key]] = rendered
            else:
                position[key] = len(ordered)
                ordered.append(rendered)
            continue
        # Инлайн-таблица должна deep-merge'иться так же, как эквивалентная
        # форма `[a.b]` (doc §3: словари объединяются). Иначе два написания
        # одной конфигурации давали бы разные результаты.
        inline = None
        if key and not (declared and tuple(key.split(".")) in declared):
            inline = _parse_inline_table(entry.text)
        if inline is not None:
            bucket_tbl = merged_tables.get(key)
            if bucket_tbl is None:
                merged_tables[key] = dict(inline)
                rendered = _render_inline_table(_local_key(entry), merged_tables[key])
                position[key] = len(ordered)
                ordered.append(rendered)
            else:
                _deep_merge_dict(bucket_tbl, inline)
                ordered[position[key]] = _render_inline_table(_local_key(entry), bucket_tbl)
            continue
        if key and key in position:
            ordered[position[key]] = entry.text
            continue
        if key:
            position[key] = len(ordered)
        ordered.append(entry.text)
    return ordered


def _local_key(entry: "_Entry") -> str:
    """Ключ в пределах своей таблицы: ``shell.network`` -> ``network``."""
    key = _key_part(entry.text)
    if key is None:
        return entry.dotted
    return _normalize_dotted(key)


def _parse_inline_table(line: str) -> Optional[Dict[str, Any]]:
    """Разобрать `key = { ... }` в dict. None — если это не инлайн-таблица."""
    if "=" not in line:
        return None
    raw = line.split("=", 1)[1].strip()
    if not (raw.startswith("{") and raw.endswith("}")):
        return None
    try:
        parsed = parse_toml(f"__v__ = {raw}\n")
    except Exception:
        return None
    value = parsed.get("__v__")
    return value if isinstance(value, dict) else None


def _deep_merge_dict(base: Dict[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    """Deep merge по правилам §3 — через единый `merge_configs` (не дублируем).

    Отдельная копия логики слияния разошлась бы с merge в schema.py: там
    проверяются конфликты типов, здесь их легко потерять.
    """
    return merge_configs(base, override)


def _render_inline_table(key: str, value: Mapping[str, Any]) -> str:
    """Отрендерить dict обратно в `key = { ... }` (TOML inline-таблица)."""
    return f"{key} = {_format_inline_table(value)}"


def _format_inline_table(value: Mapping[str, Any]) -> str:
    parts = [f"{k} = {_format_inline_value(v)}" for k, v in value.items()]
    return "{ " + ", ".join(parts) + " }" if parts else "{}"


def _format_inline_value(value: Any) -> str:
    if isinstance(value, Mapping):
        return _format_inline_table(value)
    if isinstance(value, list):
        return "[" + ", ".join(_format_inline_value(v) for v in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    return repr(value) if not isinstance(value, (int, float)) else str(value)


def _array_values(line: str) -> List[str]:
    """Достать элементы inline-массива строк из ``key = [...]``."""
    if "=" not in line:
        return []
    raw = line.split("=", 1)[1].strip()
    if not (raw.startswith("[") and raw.endswith("]")):
        return []
    inner = raw[1:-1].strip()
    if not inner:
        return []
    values: List[str] = []
    current: List[str] = []
    quote: Optional[str] = None
    for ch in inner:
        if quote is not None:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch == ",":
            item = "".join(current).strip()
            if item:
                values.append(item)
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        values.append(tail)
    return values


def _format_array(values: List[str]) -> str:
    return "[" + ", ".join(values) + "]"


def _replace_array(line: str, values: List[str]) -> str:
    """Заменить inline-массив в строке ``key = [...]`` на объединённый."""
    if "=" not in line:
        return line
    key, _ = line.split("=", 1)
    return f"{key.rstrip()} = {_format_array(values)}"


class ConfigLoader:
    """Загрузчик конфигурации с рекурсивным include.

    Пример::

        loader = ConfigLoader()
        model = loader.load(Path("alice.toml"))

    ``load()`` атомарен: возвращает полный ``ConfigModel`` либо бросает
    ``ConfigError``. Частичной конфигурации не бывает.
    """

    def __init__(self, *, base_dir: Optional[Path] = None):
        self.base_dir = Path(base_dir).resolve() if base_dir is not None else None

    # --- публичный API ----------------------------------------------------

    def load(self, path: Path) -> ConfigModel:
        """Загрузить конфигурацию из файла (с include).

        Args:
            path: путь к корневому TOML. Относительный путь разрешается
                относительно ``base_dir`` (если задан), иначе — cwd.

        Raises:
            ConfigIncludeError: файл/включение не найдено или не читается.
            ConfigCycleError: цикл include.
            ConfigParseError: невалидный TOML после подстановки.
            ConfigValidationError: некорректная структура/значения.
        """
        root = self._resolve_root(path)
        sources: List[Path] = []
        provenance: Dict[str, Path] = {}
        entries = self._plan_file(root, (), sources, provenance, context=())
        text = "\n".join(_render(entries)) + "\n"
        raw = parse_toml(text, source=root)
        model = validate_config(raw, provenance)
        return _with_sources(model, tuple(sources))

    def load_text(self, text: str, *, source: Optional[Path] = None) -> ConfigModel:
        """Разобрать TOML из строки (include разрешаются относительно source)."""
        root = Path(source).resolve() if source is not None else self.base_dir
        if root is None:
            raise ConfigIncludeError(
                "load_text без source: невозможно разрешить include", None,
            )
        sources: List[Path] = []
        provenance: Dict[str, Path] = {}
        entries = self._plan_text(root, text, (), sources, provenance, context=())
        merged = "\n".join(_render(entries)) + "\n"
        raw = parse_toml(merged, source=root)
        model = validate_config(raw, provenance)
        return _with_sources(model, tuple(sources))

    # --- разрешение путей --------------------------------------------------

    def _resolve_root(self, path: Path) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute() and self.base_dir is not None:
            candidate = self.base_dir / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:  # pragma: no cover - экзотические ФС
            raise ConfigIncludeError(f"не удалось нормализовать путь: {exc}",
                                     candidate) from exc
        if not resolved.exists():
            raise ConfigIncludeError("файл конфигурации не найден", resolved)
        if not resolved.is_file():
            raise ConfigIncludeError("путь конфигурации не является файлом",
                                     resolved)
        return resolved

    def _resolve_include(self, value: str, declaring: Path) -> Path:
        raw = Path(value).expanduser()
        candidate = raw if raw.is_absolute() else declaring.parent / raw
        try:
            resolved = candidate.resolve()
        except OSError as exc:  # pragma: no cover
            raise ConfigIncludeError(f"не удалось нормализовать include: {exc}",
                                     candidate, include_path=value,
                                     declared_in=declaring) from exc
        if not resolved.exists():
            raise ConfigIncludeError("include-файл не найден", resolved,
                                     include_path=value, declared_in=declaring)
        if not resolved.is_file():
            raise ConfigIncludeError("include не является файлом", resolved,
                                     include_path=value, declared_in=declaring)
        return resolved

    def _read(self, path: Path) -> str:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read()
        except UnicodeDecodeError as exc:
            raise ConfigParseError(f"файл не в UTF-8: {exc}", path) from exc
        except OSError as exc:
            raise ConfigIncludeError(f"не удалось прочитать файл: {exc}", path) from exc

    # --- рекурсивная подстановка include -----------------------------------

    def _plan_file(self, path: Path, stack: Tuple[Path, ...],
                   sources: List[Path], provenance: Dict[str, Path],
                   *, context: Tuple[str, ...]) -> List[_Entry]:
        if path in stack:
            raise ConfigCycleError(list(stack) + [path],
                                   declared_in=stack[-1] if stack else None)
        text = self._read(path)
        planned = self._plan_text(path, text, stack + (path,), sources,
                                  provenance, context=context)
        # Порядок источников: include-файлы применяются до включающего файла,
        # поэтому включающий файл попадает в список последним.
        if path not in sources:
            sources.append(path)
        return planned

    def _plan_text(self, path: Path, text: str, stack: Tuple[Path, ...],
                   sources: List[Path], provenance: Dict[str, Path],
                   *, context: Tuple[str, ...]) -> List[_Entry]:
        """Развернуть include в плане: фрагменты остаются в точке включения."""
        planned = _plan(text, path)
        _record_provenance(planned, path, provenance)
        result: List[_Entry] = []
        for entry in planned:
            if entry.kind != "include":
                result.append(entry)
                continue
            values = _parse_include_value(entry.dotted, path)
            for value in values:
                target = self._resolve_include(value, path)
                fragment_context = entry.context
                fragment = self._plan_file(target, stack, sources, provenance,
                                           context=fragment_context)
                result.append(_Entry("raw", _MARKER_OPEN.format(path=target), path,
                                     context=fragment_context))
                result.extend(fragment)
                result.append(_Entry("raw", _MARKER_CLOSE.format(path=target), path,
                                     context=fragment_context))
        return result


def _with_sources(model: ConfigModel, sources: Tuple[Path, ...]) -> ConfigModel:
    """Вернуть копию модели с проставленными sources."""
    return ConfigModel(
        agents=model.agents,
        default_agent=model.default_agent,
        shell=model.shell,
        files=model.files,
        meeseeks=model.meeseeks,
        mcp_servers=model.mcp_servers,
        sources=sources,
        provenance=model.provenance,
    )


def _record_provenance(entries: List[_Entry], path: Path,
                       provenance: Dict[str, Path]) -> None:
    """Записать «место объявления» ключей из плана одного файла.

    Точные значения перезаписывает валидатор (merge учитывает include-файлы
    как применённые раньше включающего файла). Здесь фиксируются лишь ключи,
    которые в итоговом dict могли не остаться (например, пустые таблицы).
    """
    for entry in entries:
        if entry.kind == "header" and entry.dotted:
            provenance.setdefault(entry.dotted, path)
        elif entry.kind == "kv" and entry.dotted:
            provenance.setdefault(entry.dotted, path)


__all__ = [
    "ConfigLoader",
    "parse_toml",
    "TOML_BACKEND",
    "normalize_key",
    "validate_config",
    "ConfigModel",
]
