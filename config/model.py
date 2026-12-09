#!/usr/bin/env python3
"""Нормализованное типизированное состояние конфигурации.

``ConfigModel`` — единственный объект, который читают потребители
(docs/config-agent-architecture.md, §1). Сырой dict наружу не отдаётся.
Runtime-данных агентов здесь нет: discovered apps живут только в
``AgentRegistry``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple


@dataclass(frozen=True)
class AgentOverride:
    """Пользовательское переопределение агента из TOML.

    ``None`` означает «не задано» — значение берётся из builtin-агента.
    ``aliases`` — дополнительные алиасы (объединяются с встроенными).
    """

    aliases: Tuple[str, ...] = ()
    preset: Optional[str] = None
    mode: Optional[str] = None
    timeout: Optional[float] = None
    description: Optional[str] = None

    def __post_init__(self) -> None:
        # frozen=True + tuple/dict-free: защищаемся от передачи list в обход
        # валидатора (конструктор публичный).
        object.__setattr__(self, "aliases", tuple(self.aliases))

    def to_dict(self) -> dict:
        return {
            "aliases": list(self.aliases),
            "preset": self.preset,
            "mode": self.mode,
            "timeout": self.timeout,
            "description": self.description,
        }

    def is_empty(self) -> bool:
        """True, если переопределение не задаёт ни одного поля."""
        return (
            not self.aliases
            and self.preset is None
            and self.mode is None
            and self.timeout is None
            and self.description is None
        )


@dataclass(frozen=True)
class ConfigModel:
    """Нормализованная конфигурация.

    Attributes:
        agents: канонический agent id -> ``AgentOverride``.
        default_agent: агент по умолчанию (doc §6: ``pro``).
        shell: секция ``[shell]`` (как есть, типизировано как Mapping).
        files: секция ``[files]``.
        meeseeks: секция ``[meeseeks]``.
        mcp_servers: ``[mcpServers.<name>]`` / ``[mcp_servers.<name>]``.
        sources: все файлы, участвовавшие в загрузке (в порядке применения).
        provenance: dotted-ключ -> файл-источник.
    """

    agents: Mapping[str, AgentOverride] = field(default_factory=dict)
    default_agent: str = "pro"
    shell: Mapping[str, Any] = field(default_factory=dict)
    files: Mapping[str, Any] = field(default_factory=dict)
    meeseeks: Mapping[str, Any] = field(default_factory=dict)
    mcp_servers: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    sources: Tuple[Path, ...] = ()
    provenance: Mapping[str, Path] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Копии в неизменяемые структуры: наружу не отдаём мутабельный dict,
        # который кто-то мог бы изменить «на лету».
        object.__setattr__(self, "agents", dict(self.agents or {}))
        object.__setattr__(self, "shell", dict(self.shell or {}))
        object.__setattr__(self, "files", dict(self.files or {}))
        object.__setattr__(self, "meeseeks", dict(self.meeseeks or {}))
        object.__setattr__(
            self,
            "mcp_servers",
            {k: dict(v) for k, v in (self.mcp_servers or {}).items()},
        )
        object.__setattr__(self, "sources", tuple(self.sources or ()))
        object.__setattr__(self, "provenance", dict(self.provenance or {}))

    # --- удобные read-only аксессоры (без мутации состояния) ---

    def agent_override(self, agent_id: str) -> Optional[AgentOverride]:
        """Переопределение агента по каноническому id (case-insensitive)."""
        if not agent_id:
            return None
        if agent_id in self.agents:
            return self.agents[agent_id]
        lowered = agent_id.strip().lower()
        for key, override in self.agents.items():
            if key.lower() == lowered:
                return override
        return None

    def mcp_server(self, name: str) -> Optional[Mapping[str, Any]]:
        """Конфигурация MCP-сервера по имени (case-insensitive)."""
        if not name:
            return None
        if name in self.mcp_servers:
            return self.mcp_servers[name]
        lowered = name.strip().lower()
        for key, value in self.mcp_servers.items():
            if key.lower() == lowered:
                return value
        return None

    def source_of(self, dotted_key: str) -> Optional[Path]:
        """Файл-источник ключа или ``None``."""
        return self.provenance.get(dotted_key)

    def is_empty(self) -> bool:
        """True, если конфигурация не задаёт ничего, кроме дефолтов."""
        return not (
            self.agents
            or self.shell
            or self.files
            or self.meeseeks
            or self.mcp_servers
        )

    def to_dict(self) -> dict:
        """Плоское представление (для логов/отладки, не для потребителей)."""
        return {
            "agents": {k: v.to_dict() for k, v in self.agents.items()},
            "default_agent": self.default_agent,
            "shell": dict(self.shell),
            "files": dict(self.files),
            "meeseeks": dict(self.meeseeks),
            "mcp_servers": {k: dict(v) for k, v in self.mcp_servers.items()},
            "sources": [str(p) for p in self.sources],
            "provenance": {k: str(v) for k, v in self.provenance.items()},
        }


__all__ = ["AgentOverride", "ConfigModel"]
