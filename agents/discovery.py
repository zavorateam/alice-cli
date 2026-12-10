#!/usr/bin/env python3
"""Discovery приложений Алисы (docs/config-agent-architecture.md §4).

Единственный источник фактических приложений — `rpc.get_alice_apps()`.
Ошибка RPC не маскируется пустым успешным результатом: не-200 →
`AgentDiscoveryError`.

`GenericAppAgent` живёт в tools.manager, который импортирует agents —
жёсткий импорт здесь дал бы цикл. Поэтому фабрика агентов передаётся
параметром (или импортируется лениво внутри `discover()`).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

from agents.base import AliceAgent
from agents.errors import AgentDiscoveryError

if TYPE_CHECKING:  # pragma: no cover
    from tools.transport import AliceRpcClient

logger = logging.getLogger("agents.discovery")

__all__ = ["AgentDiscovery", "AgentFactory"]

AgentFactory = Callable[[Dict[str, Any]], AliceAgent]

DEFAULT_APP_PRESET = "dialogovo_alice_apps_sticky"
DEFAULT_APP_MODE = "External"
DEFAULT_APP_TIMEOUT = 300.0


def _default_agent_factory(app: Dict[str, Any]) -> AliceAgent:
    """Ленивый импорт GenericAppAgent — разрывает цикл agents ↔ tools.manager."""
    from tools.manager import GenericAppAgent  # local import by design

    app_id = str(app.get("app_id") or "")
    name = str(app.get("name") or "Приложение")
    return GenericAppAgent(
        app_id=app_id,
        name=name,
        aliases=[name.lower()] if name else [],
        description=app.get("description", ""),
    )


class AgentDiscovery:
    """Получает список приложений через RPC и нормализует их в AliceAgent."""

    def __init__(self, rpc: "AliceRpcClient", agent_factory: Optional[AgentFactory] = None):
        self.rpc = rpc
        self._agent_factory = agent_factory

    def _make_agent(self, app: Dict[str, Any]) -> AliceAgent:
        """Построить агента через переданную фабрику.

        Контракт фабрики — один позиционный аргумент ``app`` (dict). Прежний
        ``except TypeError``-fallback был небезопасен: TypeError из недр самой
        фабрики (например, из конструктора агента) молча перезапускал её с
        другим набором аргументов и маскировал настоящую ошибку (§0.5).
        """
        factory = self._agent_factory or _default_agent_factory
        return factory(app)

    async def discover(self) -> List[AliceAgent]:
        """Возвращает нормализованные агенты приложений.

        Raises:
            AgentDiscoveryError: RPC вернул не-200 или упал — пустой успех
                не возвращается никогда.
        """
        try:
            result: Tuple[int, Sequence[Dict[str, Any]], str] = await self.rpc.get_alice_apps()
        except (OSError, asyncio.TimeoutError, ValueError, TypeError, RuntimeError) as e:
            # Сеть/таймаут/неожиданный формат. Ловим конкретные классы, чтобы
            # не проглатывать ошибки программирования (AttributeError и т.п.).
            raise AgentDiscoveryError(
                f"get_alice_apps упал: {e!r}", status=None, details=repr(e)
            ) from e

        # Распаковка — тоже валидация внешних данных: None, 2-tuple или dict
        # давали бы TypeError/ValueError мимо AgentDiscoveryError, и ошибка
        # вылетала бы из get-agents трейсбеком вместо понятного сообщения.
        if not isinstance(result, (tuple, list)) or len(result) != 3:
            # Причина — ValueError о самой форме ответа: без него traceback
            # обрывался на AgentDiscoveryError и не показывал, что именно
            # пришло вместо кортежа (§4).
            shape_error = ValueError(
                f"ожидался кортеж (status, apps, details), получено "
                f"{type(result).__name__}"
                f" длиной {len(result) if isinstance(result, (tuple, list)) else 'n/a'}"
            )
            raise AgentDiscoveryError(
                "get_alice_apps вернул неожиданную структуру: ожидался кортеж "
                f"(status, apps, details), получено {type(result).__name__}"
                f" длиной {len(result) if isinstance(result, (tuple, list)) else 'n/a'}",
                status=None, details="",
            ) from shape_error
        status, apps, details = result
        if status != 200:
            # Статус и детали уже есть в самом AgentDiscoveryError, но причина
            # как объект терялась: создаём её явно и прицепляем через `from`,
            # чтобы у ошибки был __cause__ (§4).
            status_error = RuntimeError(f"get_alice_apps вернул статус {status}: {details}")
            raise AgentDiscoveryError(
                "get_alice_apps вернул не-200", status=status, details=details
            ) from status_error
        # Внешние данные недоверенны (Python Hardened §6): строка/словарь вместо
        # списка итерировались бы молча и дали «успешный» пустой результат.
        if apps is None:
            apps = []
        if isinstance(apps, (str, bytes)) or not isinstance(apps, (list, tuple)):
            # Аналогично: причина — неверный тип списка приложений.
            apps_error = TypeError(
                f"ожидался список приложений, получено {type(apps).__name__}"
            )
            raise AgentDiscoveryError(
                "get_alice_apps вернул неожиданную структуру: ожидался список "
                f"приложений, получено {type(apps).__name__}",
                status=status, details=str(details)[:250],
            ) from apps_error

        agents: List[AliceAgent] = []
        skipped = 0
        for app in apps or ():
            if not isinstance(app, dict) or not app.get("app_id"):
                skipped += 1
                continue
            try:
                agents.append(self._make_agent(app))
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                # Одно кривое приложение не должно ронять весь discovery, но
                # ошибка не подавляется молча: она логируется с типом и id,
                # а счётчик пропущенных попадает в итоговый лог (§4).
                # `MemoryError`/`RecursionError` сюда не попадают намеренно —
                # они означают проблему процесса, а не данных приложения.
                logger.error(
                    f"discovery: фабрика агента упала для app_id={app.get('app_id')!r}: "
                    f"{type(e).__name__}: {e}"
                )
                skipped += 1

        logger.info(f"discovery: {len(agents)} приложений, пропущено {skipped}")
        return agents
