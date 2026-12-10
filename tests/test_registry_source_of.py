"""Тесты `AgentRegistry.source_of` и экспорта ошибок агентов.

`source_of` — единственная точка правды о происхождении записи в реестре.
Раньше для неизвестного id она возвращала ``"override"``, то есть выдумывала
источник несуществующего агента.
"""

from __future__ import annotations

from agents.base import AliceAgent
from agents.errors import AgentConfigError, AgentError
from agents.registry import AgentRegistry


class _Agent(AliceAgent):
    """Минимальный агент для тестов: только то, что нужно реестру."""

    def __init__(self, agent_id: str, name: str, aliases=()):
        self.id = agent_id
        self.name = name
        self.aliases = list(aliases)


def _registry() -> AgentRegistry:
    reg = AgentRegistry()
    reg.register(_Agent("pro", "Pro"))
    return reg


def test_source_of_builtin():
    assert _registry().source_of("pro") == "builtin"


def test_source_of_discovered():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    assert reg.source_of("uuid-1") == "discovered"


def test_source_of_unknown_id_is_none():
    """Неизвестный id — это None, а не выдуманный «override»."""
    assert _registry().source_of("нет-такого") is None


def test_source_of_empty_id_is_none():
    assert _registry().source_of("") is None


def test_source_of_none_id_is_none():
    assert _registry().source_of(None) is None  # type: ignore[arg-type]


def test_source_of_after_removal_is_none():
    """После исчезновения из реестра источник больше не выдумывается."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    assert reg.source_of("uuid-1") == "discovered"
    reg.apply_discovery([])
    assert reg.source_of("uuid-1") is None


def test_agent_config_error_is_exported():
    """`AgentConfigError` входит в `__all__` и в иерархию AgentError."""
    import agents.errors as errors_module

    assert "AgentConfigError" in errors_module.__all__
    assert issubclass(AgentConfigError, AgentError)
