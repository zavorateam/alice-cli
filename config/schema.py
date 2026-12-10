#!/usr/bin/env python3
"""Валидация и нормализация конфигурации.

``validate_config(raw, provenance)`` — единственная точка превращения
распарсенного TOML-dict в ``ConfigModel`` (docs/config-agent-architecture.md,
§1 и §3).

Семантика merge (include-файлы уже текстово подставлены в точке включения,
поэтому их объявления физически стоят раньше объявлений включающего файла):

* скаляры — переопределение (позднее значение побеждает);
* словари — deep merge;
* списки — переопределение целиком, кроме ``include`` и
  ``agents.<id>.aliases`` (объединение с дедупликацией);
* скаляр vs таблица — ``ConfigValidationError``;
* provenance: dotted-ключ -> файл, в котором значение объявлено.

Неизвестные ключи верхнего уровня и неизвестные поля ``agents.<id>`` —
``ConfigValidationError`` (fail fast, §9).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from config.errors import ConfigValidationError
from config.model import AgentOverride, ConfigModel

# Ключи верхнего уровня. mcpServers — историческое написание (local_tools.py),
# mcp_servers — нормализованное имя в ConfigModel.
SUPPORTED_TOP_LEVEL_KEYS: Tuple[str, ...] = (
    "include",
    "agents",
    "default_agent",
    "shell",
    "files",
    "meeseeks",
    "mcpServers",
    "mcp_servers",
)
_MCP_KEYS = ("mcpServers", "mcp_servers")

# Допустимые поля [agents.<id>].
AGENT_OVERRIDE_FIELDS: Tuple[str, ...] = (
    "aliases",
    "name",
    "preset",
    "mode",
    "timeout",
    "description",
    "enabled",
)
# Ключи, списки которых объединяются с дедупликацией (doc §3).
UNION_LIST_KEYS = frozenset({"include", "aliases"})

# Зарезервированные под-таблицы `[agents]`. Они НЕ являются id агентов:
# `[agents.mapping]` — пользовательские соответствия alias -> id (§3.2),
# `[agents.overrides.<id>]` — переопределения имени/aliases (§2.1).
AGENTS_MAPPING_KEY = "mapping"
AGENTS_OVERRIDES_KEY = "overrides"

# Минимальный набор значений, для которых осмысленно требовать строку.
_STRING_FIELDS = ("name", "preset", "mode", "description")

_TOP_LEVEL_ALIASES = {
    "mcp_servers": "mcpServers",
}

_MISSING = object()


def normalize_key(key: Any) -> str:
    """Нормализовать имя ключа для сравнения/provenance (case-insensitive).

    Provenance хранится в lowercase, чтобы поиск ``model.provenance[key]``
    не зависел от написания в TOML.
    """
    return str(key).strip().lower()


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


def merge_configs(base: Dict[str, Any], override: Mapping[str, Any], *,
                  provenance: Optional[Dict[str, Path]] = None,
                  source: Optional[Path] = None,
                  _prefix: str = "") -> Dict[str, Any]:
    """Слить ``override`` поверх ``base`` по правилам doc §3 (in place).

    Args:
        base: целевой dict (изменяется).
        override: более поздние объявления.
        provenance: dotted-ключ -> файл (заполняется при ``source``).
        source: файл, которому принадлежат ключи ``override``.
        _prefix: внутренний префикс рекурсии.

    Raises:
        ConfigValidationError: конфликт типов (скаляр vs таблица).
    """
    for raw_key, value in override.items():
        key = _canonical_key(raw_key)
        dotted = f"{_prefix}.{key}" if _prefix else key
        existing = base.get(key, _MISSING)

        if isinstance(value, Mapping) and not isinstance(value, (str, bytes)):
            if existing is _MISSING:
                base[key] = {}
                if provenance is not None and source is not None:
                    provenance[dotted] = source
                merge_configs(base[key], value, provenance=provenance,
                              source=source, _prefix=dotted)
                continue
            if not isinstance(existing, dict):
                raise ConfigValidationError(
                    "конфликт типов: значение, объявленное ранее как "
                    f"{_describe(existing)}, переопределяется таблицей",
                    source, key=dotted,
                )
            merge_configs(existing, value, provenance=provenance,
                          source=source, _prefix=dotted)
            continue

        if isinstance(existing, dict):
            raise ConfigValidationError(
                "конфликт типов: таблица переопределяется скаляром "
                f"({_describe(value)})",
                source, key=dotted,
            )

        if isinstance(value, (list, tuple)) and isinstance(existing, (list, tuple)):
            if is_union_list(dotted, key):
                merged = list(existing)
                for item in value:
                    if item not in merged:
                        merged.append(item)
                base[key] = merged
                if provenance is not None and source is not None:
                    provenance[dotted] = source
                continue

        base[key] = value
        if provenance is not None and source is not None:
            provenance[dotted] = source
    return base


def is_union_list(dotted: str, key: str = "") -> bool:
    """Единственная реализация правила union-списков (§3).

    Объединяются только ``include`` и ``agents.<id>.aliases``; остальные
    списки переопределяются целиком.
    """
    if key in UNION_LIST_KEYS:
        return True
    parts = [normalize_key(p) for p in dotted.split(".")]
    # Вызывающий может передать только dotted-путь (loader): корневой
    # `include` — это и есть последний элемент пути.
    if len(parts) == 1 and parts[0] in UNION_LIST_KEYS:
        return True
    return len(parts) >= 3 and parts[0] == "agents" and parts[-1] == "aliases"


def _canonical_key(key: Any) -> str:
    name = str(key)
    return _TOP_LEVEL_ALIASES.get(name, name)


def _describe(value: Any) -> str:
    if isinstance(value, Mapping):
        return "таблицей"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "числом"
    if isinstance(value, str):
        return "строкой"
    if isinstance(value, (list, tuple)):
        return "списком"
    return type(value).__name__


# ---------------------------------------------------------------------------
# validate_config
# ---------------------------------------------------------------------------


def validate_config(raw: Optional[Mapping[str, Any]],
                    provenance: Optional[Mapping[str, Path]] = None) -> ConfigModel:
    """Проверить структуру и собрать ``ConfigModel``.

    Args:
        raw: результат ``parse_toml`` (включая подставленные include-файлы).
        provenance: dotted-ключ -> файл-источник; заполняется при загрузке
            через ``ConfigLoader``. Ключи здесь нормализуются к lowercase.

    Raises:
        ConfigValidationError: неизвестные ключи, неверные типы/значения.
    """
    prov: Dict[str, Path] = {}
    for key, path in (provenance or {}).items():
        prov[normalize_key_path(key)] = Path(path)

    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ConfigValidationError(
            f"корень конфигурации должен быть таблицей, получено: {type(raw).__name__}",
            None,
        )

    _reject_unknown_top_level(raw, prov)

    agents_table = _as_table(raw.get("agents", {}), "agents", prov)
    agents_raw, overrides_raw, mapping_raw = _split_agents_table(agents_table, prov)
    default_agent = _validate_default_agent(raw.get("default_agent", _MISSING), prov)
    shell = _as_table(raw.get("shell", {}), "shell", prov)
    files = _as_table(raw.get("files", {}), "files", prov)
    meeseeks = _as_table(raw.get("meeseeks", {}), "meeseeks", prov)
    mcp_servers = _validate_mcp_servers(raw, prov)
    agents = _validate_agents(agents_raw, prov)
    # `[agents.overrides.<id>]` — то же, что `[agents.<id>]`, но не конфликтует
    # с id, совпадающими с зарезервированными именами.
    for extra_id, extra_body in _validate_agents(overrides_raw, prov).items():
        existing = agents.get(extra_id)
        if existing is not None and not existing.is_empty():
            raise ConfigValidationError(
                f"агент '{extra_id}' объявлен и в [agents], и в [agents.overrides]; "
                "оставьте одно объявление",
                prov.get(f"agents.overrides.{normalize_key(extra_id)}"),
                key=f"agents.overrides.{normalize_key(extra_id)}",
            )
        agents[extra_id] = extra_body
    agent_mapping = _validate_agent_mapping(mapping_raw, prov)

    return ConfigModel(
        agents=agents,
        agent_mapping=agent_mapping,
        default_agent=default_agent,
        shell=_deep_copy(shell),
        files=_deep_copy(files),
        meeseeks=_deep_copy(meeseeks),
        mcp_servers=mcp_servers,
        sources=(),
        provenance=prov,
    )


def normalize_key_path(dotted: Any) -> str:
    """Lowercase-нормализация dotted-ключа (для provenance)."""
    parts = [normalize_key(p) for p in str(dotted).split(".")]
    return ".".join(p for p in parts if p)


def _reject_unknown_top_level(raw: Mapping[str, Any], prov: Mapping[str, Path]) -> None:
    known = {normalize_key(k) for k in SUPPORTED_TOP_LEVEL_KEYS}
    unknown = [str(k) for k in raw if normalize_key(k) not in known]
    if unknown:
        supported = ", ".join(sorted({normalize_key(k) for k in SUPPORTED_TOP_LEVEL_KEYS}))
        raise ConfigValidationError(
            f"неизвестные ключи верхнего уровня: {', '.join(sorted(unknown))}. "
            f"Поддерживаются: {supported}",
            _first_source(prov, [normalize_key(u) for u in unknown]),
            key=unknown[0],
        )


def _first_source(prov: Mapping[str, Path], keys: Iterable[str]) -> Optional[Path]:
    for key in keys:
        for dotted, path in prov.items():
            if dotted == key or dotted.startswith(key + "."):
                return path
    return None


def _as_table(value: Any, dotted: str, prov: Mapping[str, Path]) -> Dict[str, Any]:
    if value is _MISSING or value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    raise ConfigValidationError(
        f"ожидалась таблица, получено: {_describe(value)}",
        prov.get(normalize_key_path(dotted)), key=dotted,
    )


def _validate_default_agent(value: Any, prov: Mapping[str, Path]) -> str:
    if value is _MISSING or value is None:
        return "pro"
    if not isinstance(value, str) or not value.strip():
        raise ConfigValidationError(
            "ожидалась непустая строка с id агента",
            prov.get("default_agent"), key="default_agent",
        )
    return value.strip()


def _validate_mcp_servers(raw: Mapping[str, Any],
                          prov: Mapping[str, Path]) -> Dict[str, Dict[str, Any]]:
    """``[mcpServers.x]`` и ``[mcp_servers.x]`` -> нормализованный dict.

    Оба написания объединяются (mcpServers раньше mcp_servers), серверы с
    одинаковым именем — deep merge.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for source_key in _MCP_KEYS:
        section = raw.get(source_key, _MISSING)
        if section is _MISSING or section is None:
            continue
        if not isinstance(section, Mapping):
            raise ConfigValidationError(
                f"ожидалась таблица, получено: {_describe(section)}",
                prov.get(normalize_key_path(source_key)), key=source_key,
            )
        prefix = normalize_key_path(source_key)
        for name, server in section.items():
            key = str(name)
            dotted = f"{prefix}.{normalize_key(key)}"
            if not isinstance(server, Mapping):
                raise ConfigValidationError(
                    f"конфигурация сервера должна быть таблицей, "
                    f"получено: {_describe(server)}",
                    prov.get(dotted), key=dotted,
                )
            existing = merged.setdefault(key, {})
            existing.update(dict(server))
    return merged


def _split_agents_table(
    agents_table: Mapping[str, Any], prov: Mapping[str, Path]
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Разделить `[agents]` на обычных агентов, overrides и mapping.

    `[agents.mapping]` и `[agents.overrides]` — зарезервированные под-таблицы,
    а не id агентов. Без этого разделения пользовательский alias `mapping`
    молча стал бы агентом с именем "mapping".
    """
    plain: Dict[str, Any] = {}
    overrides: Dict[str, Any] = {}
    mapping: Dict[str, Any] = {}
    for raw_key, value in agents_table.items():
        key = normalize_key(str(raw_key))
        if key == AGENTS_MAPPING_KEY:
            if not isinstance(value, Mapping):
                raise ConfigValidationError(
                    f"[agents.mapping] должен быть таблицей, получено: {_describe(value)}",
                    prov.get("agents.mapping"), key="agents.mapping",
                )
            mapping = dict(value)
            continue
        if key == AGENTS_OVERRIDES_KEY:
            if not isinstance(value, Mapping):
                raise ConfigValidationError(
                    f"[agents.overrides] должен быть таблицей, получено: {_describe(value)}",
                    prov.get("agents.overrides"), key="agents.overrides",
                )
            overrides = dict(value)
            continue
        plain[str(raw_key)] = value
    return plain, overrides, mapping


def _validate_agent_mapping(
    mapping_raw: Mapping[str, Any], prov: Mapping[str, Path]
) -> Dict[str, str]:
    """Проверить `[agents.mapping]`: alias -> реальный Alice id.

    Пользовательский alias не может быть пустым, а значение обязано быть
    непустой строкой. Дубликаты по регистру — fail fast: иначе один из
    aliases молча перестал бы работать.
    """
    result: Dict[str, str] = {}
    seen: Dict[str, str] = {}
    for raw_alias, raw_target in mapping_raw.items():
        alias = str(raw_alias).strip()
        dotted = f"agents.mapping.{normalize_key(alias)}"
        if not alias:
            raise ConfigValidationError(
                "пустой alias в [agents.mapping]", prov.get(dotted), key=dotted,
            )
        if not isinstance(raw_target, str) or not raw_target.strip():
            raise ConfigValidationError(
                f"ожидался непустой id агента (строка), получено: {_describe(raw_target)}",
                prov.get(dotted), key=dotted,
            )
        lowered = alias.lower()
        if lowered in seen:
            raise ConfigValidationError(
                f"alias '{alias}' объявлен дважды (также как '{seen[lowered]}')",
                prov.get(dotted), key=dotted,
            )
        seen[lowered] = alias
        result[alias] = raw_target.strip()
    return result


def _validate_agents(agents_raw: Mapping[str, Any],
                     prov: Mapping[str, Path]) -> Dict[str, AgentOverride]:
    agents: Dict[str, AgentOverride] = {}
    for raw_id, body in agents_raw.items():
        agent_id = str(raw_id).strip()
        dotted = f"agents.{normalize_key(agent_id)}"
        if not agent_id:
            raise ConfigValidationError(
                "пустой id агента", prov.get("agents"), key="agents",
            )
        if not isinstance(body, Mapping):
            raise ConfigValidationError(
                f"ожидалась таблица, получено: {_describe(body)}",
                prov.get(dotted), key=dotted,
            )
        unknown = [str(k) for k in body if normalize_key(k) not in AGENT_OVERRIDE_FIELDS]
        if unknown:
            raise ConfigValidationError(
                f"неизвестные поля: {', '.join(sorted(unknown))}. "
                f"Поддерживаются: {', '.join(AGENT_OVERRIDE_FIELDS)}",
                prov.get(dotted), key=dotted,
            )
        agents[agent_id] = _build_agent_override(agent_id, body, prov, dotted)
    return agents


def _build_agent_override(agent_id: str, body: Mapping[str, Any],
                          prov: Mapping[str, Path], dotted: str) -> AgentOverride:
    fields = {normalize_key(k): v for k, v in body.items()}

    aliases_raw = fields.get("aliases", ())
    aliases = _validate_aliases(aliases_raw, prov, f"{dotted}.aliases")

    for name in _STRING_FIELDS:
        value = fields.get(name)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ConfigValidationError(
                f"ожидалась строка, получено: {_describe(value)}",
                prov.get(f"{dotted}.{name}"), key=f"{dotted}.{name}",
            )

    timeout = fields.get("timeout")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ConfigValidationError(
                f"ожидалось число, получено: {_describe(timeout)}",
                prov.get(f"{dotted}.timeout"), key=f"{dotted}.timeout",
            )
        timeout = float(timeout)
        if timeout <= 0:
            raise ConfigValidationError(
                "timeout должен быть > 0",
                prov.get(f"{dotted}.timeout"), key=f"{dotted}.timeout",
            )

    enabled = fields.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ConfigValidationError(
            f"ожидалось true/false, получено: {_describe(enabled)}",
            prov.get(f"{dotted}.enabled"), key=f"{dotted}.enabled",
        )

    return AgentOverride(
        aliases=aliases,
        name=fields.get("name"),
        preset=fields.get("preset"),
        mode=fields.get("mode"),
        timeout=timeout,
        description=fields.get("description"),
        enabled=enabled,
    )


def _validate_aliases(value: Any, prov: Mapping[str, Path], dotted: str) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ConfigValidationError(
            f"ожидался список строк, получено: {_describe(value)}",
            prov.get(dotted), key=dotted,
        )
    result: List[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ConfigValidationError(
                f"алиас должен быть строкой, получено: {_describe(item)}",
                prov.get(dotted), key=dotted,
            )
        alias = item.strip()
        if alias and alias not in result:
            result.append(alias)
    return tuple(result)


def _deep_copy(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_deep_copy(v) for v in value)
    return value


__all__ = [
    "AGENT_OVERRIDE_FIELDS",
    "SUPPORTED_TOP_LEVEL_KEYS",
    "UNION_LIST_KEYS",
    "merge_configs",
    "normalize_key",
    "normalize_key_path",
    "validate_config",
]
