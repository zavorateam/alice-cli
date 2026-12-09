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

import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

from agents.base import AliceAgent
from agents.errors import AgentDiscoveryError

if TYPE_CHECKING:  # pragma: no cover
    from tools.transport import AliceRpcClient

logger = logging.getLogger("agents.discovery")

__all__ = ["AgentDiscovery", "AgentFactory"]

AgentFactory = Callable[..., AliceAgent]

DEFAULT_APP_PRESET = "dialogovo_alice_apps_sticky"
DEFAULT_APP_MODE = "External"
DEFAULT_APP_TIMEOUT = 300.0


def _default_agent_factory(app: Dict[str, Any]) -> AliceAgent:
    """Ленивый импорт GenericAppAgent — разрывает цикл agents ↔ tools.manager."""
    from tools.manager import GenericAppAgent  # local import by design

    app_id = app.get("app_id")
    name = app.get("name") or "Приложение"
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
        factory = self._agent_factory or _default_agent_factory
        try:
            return factory(app)
        except TypeError:
            # Фабрика, принимающая keyword-аргументы вместо dict
            return factory(
                app_id=app.get("app_id"),
                name=app.get("name") or "Приложение",
                aliases=[(app.get("name") or "").lower()] if app.get("name") else [],
                description=app.get("description", ""),
            )

    async def discover(self) -> List[AliceAgent]:
        """Возвращает нормализованные агенты приложений.

        Raises:
            AgentDiscoveryError: RPC вернул не-200 или упал — пустой успех
                не возвращается никогда.
        """
        try:
            result: Tuple[int, Sequence[Dict[str, Any]], str] = await self.rpc.get_alice_apps()
        except Exception as e:  # сеть/таймаут/неожиданный формат
            raise AgentDiscoveryError(
                f"get_alice_apps упал: {e!r}", status=None, details=repr(e)
            ) from e

        status, apps, details = result
        if status != 200:
            raise AgentDiscoveryError(
                "get_alice_apps вернул не-200", status=status, details=details
            )

        agents: List[AliceAgent] = []
        skipped = 0
        for app in apps or ():
            if not isinstance(app, dict) or not app.get("app_id"):
                skipped += 1
                continue
            try:
                agents.append(self._make_agent(app))
            except Exception as e:
                logger.error(
                    f"discovery: фабрика агента упала для app_id={app.get('app_id')!r}: {e!r}"
                )
                skipped += 1

        logger.info(f"discovery: {len(agents)} приложений, пропущено {skipped}")
        return agents
