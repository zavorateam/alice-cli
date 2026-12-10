#!/usr/bin/env python3
"""Иерархия ошибок слоя агентов (см. docs/config-agent-architecture.md §4-7).

Все ошибки резолва/регистрации/discovery наследуются от AgentError, чтобы
вызывающий код мог поймать всё одним except. Fail fast: неизвестный агент,
конфликт aliases и ошибка RPC — исключения, а не молчаливая подмена.
"""

from typing import Any, Iterable, Optional, Sequence

__all__ = [
    "AgentError",
    "AgentNotFoundError",
    "AgentAmbiguousError",
    "AgentAliasConflictError",
    "AgentConfigError",
    "AgentDiscoveryError",
]


class AgentError(Exception):
    """Базовая ошибка слоя агентов."""


class AgentNotFoundError(AgentError):
    """Явный идентификатор не разрешился ни в одного агента (fail fast, без подмены)."""

    def __init__(self, identifier: Optional[str], known: Optional[Sequence[str]] = None):
        self.identifier = identifier
        self.known = list(known) if known is not None else []
        known_hint = ""
        if self.known:
            preview = ", ".join(sorted(self.known)[:15])
            more = f" и ещё {len(self.known) - 15}" if len(self.known) > 15 else ""
            known_hint = f" Доступные id: {preview}{more}."
        super().__init__(
            f"Агент '{identifier}' не найден.{known_hint}"
        )


class AgentAmbiguousError(AgentError):
    """Идентификатор совпал с несколькими агентами — выбор произвольно не делается."""

    def __init__(self, identifier: Optional[str], candidates: Iterable[str]):
        self.identifier = identifier
        self.candidates = list(candidates)
        super().__init__(
            f"Идентификатор '{identifier}' неоднозначен: "
            f"подходят {', '.join(self.candidates)}. Уточни id или alias."
        )


class AgentAliasConflictError(AgentError):
    """Alias/name/id одного агента конфликтует с другим, уже зарегистрированным id."""

    def __init__(self, key: str, existing_id: str, incoming_id: str):
        self.key = key
        self.existing_id = existing_id
        self.incoming_id = incoming_id
        super().__init__(
            f"Конфликт alias '{key}': уже занят агентом '{existing_id}', "
            f"а агент '{incoming_id}' пытается его занять"
        )


class AgentConfigError(AgentError):
    """Секция конфигурации агентов имеет неверную форму.

    Отдельно от `AgentAliasConflictError`: это не конфликт двух агентов, а
    невалидные данные на входе. Раньше такая ошибка бросалась как «конфликт»,
    и сообщение утверждало, что ключ «уже занят агентом», что было ложью.
    """

    def __init__(self, message: str, key: Optional[str] = None):
        self.key = key
        super().__init__(f"{message}" + (f" (ключ: '{key}')" if key else ""))


class AgentDiscoveryError(AgentError):
    """Discovery приложений через RPC упал: ошибка не маскируется пустым успехом."""

    def __init__(self, message: str, status: Optional[int] = None, details: Any = None):
        self.status = status
        self.details = details
        suffix = f" (status={status})" if status is not None else ""
        super().__init__(f"{message}{suffix}")
