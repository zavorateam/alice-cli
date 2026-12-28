"""Контракт AgentRegistry / AgentDiscovery (docs/config-agent-architecture.md §4-7).

Покрывается:
  * разрешение по точному id / alias / name (case-insensitive);
  * единственное подстрочное совпадение — допустимо;
  * неоднозначность -> AgentAmbiguousError;
  * явный неизвестный идентификатор -> AgentNotFoundError (НЕ подменяется
    на "pro");
  * None / "" -> get_default();
  * конфликт alias между разными id -> AgentAliasConflictError, реестр при
    этом НЕ меняется (атомарность);
  * apply_discovery сохраняет пользовательские AgentOverride между
    повторными discovery (aliases union, preset/timeout), не удаляет
    builtin-агентов;
  * AgentDiscovery с замоканным RPC: не-200 -> AgentDiscoveryError,
    исключение -> AgentDiscoveryError, успех -> список агентов;
    отсутствующее приложение НЕ подменяется другим агентом;
  * auto_discover / ensure_agents_registered идемпотентны.

Изоляция: для всех проверок строится собственный ``AgentRegistry()``.
Глобальный синглтон ``agents.registry.registry`` не используется; если он
нужен (ensure_agents_registered), состояние ``_agents`` / ``_alias_map`` /
``_builtin_ids`` / ``_discovered_ids`` / ``_baseline`` / ``_overrides``
снимается и восстанавливается фикстурой.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

from agents.base import AliceAgent
from agents.discovery import AgentDiscovery
from agents.errors import (
    AgentAliasConflictError,
    AgentAmbiguousError,
    AgentDiscoveryError,
    AgentError,
    AgentNotFoundError,
)
from agents.registry import AgentRegistry
from config.model import AgentOverride
from config.schema import ConfigValidationError, validate_config
from tools.manager import GenericAppAgent


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class SimpleAgent(AliceAgent):
    """Минимальный агент с настраиваемыми id/name/aliases."""

    def __init__(self, agent_id: str, name: str = "", aliases: List[str] | None = None,
                 preset: str = "", timeout: float = 60.0):
        self.id = agent_id
        self.name = name or agent_id
        self.aliases = list(aliases or [])
        self.type = "test"
        self.mode = "External"
        self.preset = preset
        self.app_id = None
        self.description = ""
        self.timeout = timeout


class FakeRpc:
    """Замоканный ``AliceRpcClient``: возвращает заранее заданный результат."""

    def __init__(self, status: int = 200, apps: List[Dict[str, Any]] | None = None,
                 exc: Exception | None = None):
        self.status = status
        self.apps = list(apps or [])
        self.exc = exc
        self.calls = 0

    async def get_alice_apps(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.status, list(self.apps), "OK"


@pytest.fixture
def builtin_registry() -> AgentRegistry:
    """Изолированный реестр с встроенными агентами (собственный экземпляр)."""
    reg = AgentRegistry()
    reg.auto_discover()
    return reg


@pytest.fixture
def global_registry_snapshot():
    """Снимок/восстановление глобального singleton-реестра (паттерн
    tests/test_mcp_registry_init.py)."""
    # ВАЖНО: пакет agents/__init__.py привязывает атрибут `agents.registry`
    # к экземпляру AgentRegistry, поэтому `import agents.registry as m`
    # возвращает синглтон, а не модуль. Модуль берём из sys.modules.
    import sys

    registry = sys.modules["agents.registry"].registry
    saved = {
        "_agents": dict(registry._agents),
        "_alias_map": dict(registry._alias_map),
        "_builtin_ids": set(registry._builtin_ids),
        "_discovered_ids": set(registry._discovered_ids),
        "_baseline": dict(registry._baseline),
        "_overrides": dict(registry._overrides),
    }
    try:
        yield registry
    finally:
        registry._agents = saved["_agents"]
        registry._alias_map = saved["_alias_map"]
        registry._builtin_ids = saved["_builtin_ids"]
        registry._discovered_ids = saved["_discovered_ids"]
        registry._baseline = saved["_baseline"]
        registry._overrides = saved["_overrides"]


def ids_of(registry: AgentRegistry) -> set:
    return {agent.id for agent in registry.list_all()}


def discover(discovery: AgentDiscovery) -> List[AliceAgent]:
    return asyncio.run(discovery.discover())


# ---------------------------------------------------------------------------
# Разрешение: точный id / alias / name, case-insensitive
# ---------------------------------------------------------------------------


def test_resolve_exact_id(builtin_registry: AgentRegistry):
    assert builtin_registry.resolve("pro").id == "pro"
    assert builtin_registry.resolve("expert").id == "expert"
    assert builtin_registry.resolve("deep_research").id == "deep_research"


def test_resolve_exact_id_is_case_insensitive(builtin_registry: AgentRegistry):
    assert builtin_registry.resolve("PRO").id == "pro"
    assert builtin_registry.resolve("ExPeRt").id == "expert"
    assert builtin_registry.resolve("  pro  ").id == "pro"


def test_resolve_by_alias(builtin_registry: AgentRegistry):
    assert builtin_registry.resolve("gpt").id == "pro"
    assert builtin_registry.resolve("rn_expert").id == "expert"
    assert builtin_registry.resolve("такси").id == "taxi"


def test_resolve_by_alias_is_case_insensitive(builtin_registry: AgentRegistry):
    assert builtin_registry.resolve("GPT").id == "pro"
    assert builtin_registry.resolve("Такси").id == "taxi"


def test_resolve_by_name(builtin_registry: AgentRegistry):
    assert builtin_registry.resolve("Эксперт").id == "expert"
    assert builtin_registry.resolve("яндекс такси").id == "taxi"
    # точное совпадение по name не зависит от регистра
    assert builtin_registry.resolve("ЯНДЕКС ТАКСИ").id == "taxi"


def test_get_is_alias_of_resolve(builtin_registry: AgentRegistry):
    assert builtin_registry.get("pro").id == "pro"
    assert builtin_registry.get(None).id == builtin_registry.get_default().id


def test_resolve_keys_contains_id_name_and_aliases(builtin_registry: AgentRegistry):
    pro = builtin_registry.resolve("pro")

    keys = builtin_registry.resolve_keys(pro)

    assert keys[0] == "pro"
    assert "gpt" in keys
    assert all(key == key.lower() for key in keys)


# ---------------------------------------------------------------------------
# Подстрочное совпадение: единственное допустимо, несколько — ошибка
# ---------------------------------------------------------------------------


def test_unique_substring_resolution(builtin_registry: AgentRegistry):
    # "деш" есть только в alias "дешевле" (best_price)
    assert builtin_registry.resolve("деш").id == "best_price"
    # "нейро" есть только у legal
    assert builtin_registry.resolve("нейро").id == "legal"


def test_unique_substring_resolution_in_custom_registry():
    registry = AgentRegistry()
    registry.register(SimpleAgent("alpha", "Альфа", ["first"]))
    registry.register(SimpleAgent("beta", "Бета", ["second"]))

    assert registry.resolve("alp").id == "alpha"
    assert registry.resolve("SEC").id == "beta"


def test_ambiguous_substring_raises(builtin_registry: AgentRegistry):
    # "а" встречается в alias/name нескольких агентов
    with pytest.raises(AgentAmbiguousError) as excinfo:
        builtin_registry.resolve("а")

    error = excinfo.value
    assert error.identifier == "а"
    assert len(error.candidates) > 1
    assert len(set(error.candidates)) == len(error.candidates)


def test_ambiguous_substring_raises_in_custom_registry():
    registry = AgentRegistry()
    registry.register(SimpleAgent("alpha", "Альфа", ["shared"]))
    registry.register(SimpleAgent("alphabet", "Алфавит", ["other"]))

    with pytest.raises(AgentAmbiguousError) as excinfo:
        registry.resolve("alph")

    assert set(excinfo.value.candidates) == {"alpha", "alphabet"}


def test_ambiguous_does_not_pick_arbitrarily():
    registry = AgentRegistry()
    registry.register(SimpleAgent("one", "One", ["x"]))
    registry.register(SimpleAgent("two", "Two", ["y"]))

    with pytest.raises(AgentAmbiguousError) as excinfo:
        registry.resolve("o")  # подходит и "one", и "two"

    assert set(excinfo.value.candidates) == {"one", "two"}


# ---------------------------------------------------------------------------
# Неизвестный явный идентификатор — fail fast, без подмены на "pro"
# ---------------------------------------------------------------------------


def test_unknown_explicit_identifier_raises_not_found(builtin_registry: AgentRegistry):
    with pytest.raises(AgentNotFoundError) as excinfo:
        builtin_registry.resolve("no-such-agent")

    error = excinfo.value
    assert error.identifier == "no-such-agent"
    assert "pro" in error.known


def test_unknown_identifier_is_not_silently_substituted_with_pro(builtin_registry: AgentRegistry):
    """doc §6.5: явный идентификатор -> AgentNotFoundError, без подмены."""
    with pytest.raises(AgentNotFoundError):
        builtin_registry.resolve("proo")  # не pro и не алиас pro
    with pytest.raises(AgentNotFoundError):
        builtin_registry.resolve("zzz-unknown")

    # и через backward-compat get() тоже
    with pytest.raises(AgentNotFoundError):
        builtin_registry.get("zzz-unknown")


def test_get_unknown_does_not_return_default_agent(builtin_registry: AgentRegistry):
    default = builtin_registry.get_default()

    with pytest.raises(AgentNotFoundError):
        builtin_registry.get("definitely-not-registered")

    # реестр не изменился подменой
    assert builtin_registry.get_default() is default


# ---------------------------------------------------------------------------
# None / "" -> get_default()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("identifier", [None, "", "   "])
def test_none_and_blank_identifier_return_default(builtin_registry: AgentRegistry, identifier):
    assert builtin_registry.resolve(identifier) is builtin_registry.get_default()


def test_get_default_is_pro_when_registered(builtin_registry: AgentRegistry):
    assert builtin_registry.get_default().id == "pro"


def test_configured_default_disabled_fails_closed(builtin_registry: AgentRegistry):
    builtin_registry.apply_overrides({"base": AgentOverride(enabled=False)})
    builtin_registry.set_default("BASE")

    with pytest.raises(AgentNotFoundError):
        builtin_registry.get_default()
    with pytest.raises(AgentNotFoundError):
        builtin_registry.resolve(None)


def test_toml_disabled_configured_default_fails_closed(
    builtin_registry: AgentRegistry, tmp_path
):
    from config.loader import ConfigLoader

    config_path = tmp_path / "alice.toml"
    config_path.write_text(
        'default_agent = "base"\n[agents.base]\nenabled = false\n',
        encoding="utf-8",
    )
    config = ConfigLoader().load(config_path)
    builtin_registry.apply_overrides(config.agents)
    builtin_registry.set_default(config.default_agent)

    with pytest.raises(AgentNotFoundError):
        builtin_registry.resolve(None)


def test_implicit_default_skips_disabled_pro():
    registry = AgentRegistry()
    registry.register(SimpleAgent("pro", "Pro"))
    registry.register(SimpleAgent("solo", "Solo"))
    registry.apply_overrides({"pro": AgentOverride(enabled=False)})

    assert registry.get_default().id == "solo"
    assert registry.resolve(None).id == "solo"


def test_implicit_default_fails_when_every_agent_is_disabled():
    registry = AgentRegistry()
    registry.register(SimpleAgent("pro", "Pro"))
    registry.apply_overrides({"pro": AgentOverride(enabled=False)})

    with pytest.raises(RuntimeError, match="нет доступных агентов"):
        registry.get_default()


def test_get_default_falls_back_to_first_agent():
    registry = AgentRegistry()
    registry.register(SimpleAgent("solo", "Соло"))

    assert registry.get_default().id == "solo"


def test_get_default_on_empty_registry_raises():
    registry = AgentRegistry()

    with pytest.raises(RuntimeError):
        registry.get_default()


def test_enabled_false_is_not_an_empty_override():
    """enabled=false must survive schema merge and remain a real override."""
    assert AgentOverride(enabled=False).is_empty() is False
    assert AgentOverride(enabled=True).is_empty() is False
    assert AgentOverride().is_empty() is True

    # A second declaration must not silently replace an enabled-only first
    # declaration as though it were an empty table.
    with pytest.raises(ConfigValidationError):
        validate_config({
            "agents": {
                "pro": {"enabled": False},
                "overrides": {"pro": {}},
            }
        })


def test_explicit_mapping_does_not_reenable_disabled_agent():
    registry = AgentRegistry()
    registry.auto_discover()
    registry.apply_overrides({"base": AgentOverride(enabled=False)})
    registry.set_mapping({"preferred": "base", "gpt": "base"})

    # Neither the explicit mapping nor its published autocomplete alias may
    # bypass the disabled state.
    assert "base" in registry.known_ids()
    assert registry.resolve("pro").id == "pro"
    # The mapping target exists, so it is not an absent-target diagnostic;
    # enabled=false still prevents resolving it through that mapping.
    assert registry.unresolved_mappings() == {}
    assert "preferred" not in registry.all_aliases()
    assert "gpt" not in registry.all_aliases()
    with pytest.raises(AgentNotFoundError):
        registry.resolve("preferred")
    with pytest.raises(AgentNotFoundError):
        registry.resolve("gpt")
    with pytest.raises(AgentNotFoundError):
        registry.resolve("base")


# ---------------------------------------------------------------------------
# Регистрация: конфликт alias -> ошибка и НЕТ мутации (атомарность)
# ---------------------------------------------------------------------------


def test_alias_conflict_between_different_ids_raises():
    registry = AgentRegistry()
    registry.register(SimpleAgent("one", "Первый", ["shared-alias"]))

    with pytest.raises(AgentAliasConflictError) as excinfo:
        registry.register(SimpleAgent("two", "Второй", ["shared-alias"]))

    error = excinfo.value
    assert error.key == "shared-alias"
    assert error.existing_id == "one"
    assert error.incoming_id == "two"


def test_alias_conflict_does_not_mutate_registry():
    """Регистрация атомарна: при конфликте состояние реестра не меняется."""
    registry = AgentRegistry()
    first = SimpleAgent("one", "Первый", ["shared-alias"])
    registry.register(first)

    before_agents = dict(registry._agents)
    before_aliases = dict(registry._alias_map)
    before_builtin = set(registry._builtin_ids)

    with pytest.raises(AgentAliasConflictError):
        registry.register(SimpleAgent("two", "Второй", ["shared-alias"]))

    assert registry._agents == before_agents
    assert registry._alias_map == before_aliases
    assert registry._builtin_ids == before_builtin
    assert ids_of(registry) == {"one"}
    assert "two" not in registry.known_ids()
    assert registry.resolve("shared-alias").id == "one"


def test_name_conflict_with_existing_id_raises():
    registry = AgentRegistry()
    registry.register(SimpleAgent("one", "Одноимённый"))

    with pytest.raises(AgentAliasConflictError):
        registry.register(SimpleAgent("two", "Одноимённый"))


def test_register_empty_id_raises():
    registry = AgentRegistry()

    with pytest.raises(AgentError):
        registry.register(SimpleAgent(""))


def test_register_same_id_replaces_without_conflict():
    registry = AgentRegistry()
    registry.register(SimpleAgent("one", "Первый", ["old-alias"]))
    replacement = SimpleAgent("one", "Первый v2", ["new-alias"])

    registry.register(replacement)

    assert registry.resolve("one") is replacement
    assert registry.resolve("new-alias").id == "one"
    # stale alias старого экземпляра убран
    assert "old-alias" not in registry.all_aliases()


# ---------------------------------------------------------------------------
# apply_discovery: overrides переживают повторный discovery, builtin целы
# ---------------------------------------------------------------------------


def test_apply_discovery_preserves_user_overrides_across_rediscovery(builtin_registry: AgentRegistry):
    pro = builtin_registry.resolve("pro")
    raw_aliases = list(pro.aliases)
    overrides = {"pro": AgentOverride(aliases=("гпт", "ai"), preset="custom-preset", timeout=12.5)}

    builtin_registry.apply_discovery(
        [GenericAppAgent(app_id="app-1", name="Тройка", aliases=["тройка"])],
        overrides,
    )

    assert pro.preset == "custom-preset"
    assert pro.timeout == 12.5
    assert pro.aliases == raw_aliases + ["гпт", "ai"]

    # повторный discovery без явных overrides — настройки не теряются
    builtin_registry.apply_discovery(
        [GenericAppAgent(app_id="app-2", name="Steam", aliases=["стим"])]
    )

    assert pro.preset == "custom-preset"
    assert pro.timeout == 12.5
    assert pro.aliases == raw_aliases + ["гпт", "ai"]
    # алиасы не накапливаются дубликатами
    assert len(pro.aliases) == len(set(pro.aliases))


def test_apply_discovery_overrides_survive_three_rounds(builtin_registry: AgentRegistry):
    pro = builtin_registry.resolve("pro")
    raw_aliases = list(pro.aliases)
    overrides = {"pro": AgentOverride(aliases=("гпт",), timeout=99.0)}

    for round_index in range(3):
        builtin_registry.apply_discovery(
            [GenericAppAgent(app_id=f"app-{round_index}", name=f"App {round_index}")],
            overrides if round_index == 0 else None,
        )

    assert pro.aliases == raw_aliases + ["гпт"]
    assert pro.timeout == 99.0


def test_apply_discovery_never_removes_builtin_agents(builtin_registry: AgentRegistry):
    before = ids_of(builtin_registry)

    builtin_registry.apply_discovery([GenericAppAgent(app_id="app-1", name="Тройка")])
    assert before.issubset(ids_of(builtin_registry))

    builtin_registry.apply_discovery([])
    assert ids_of(builtin_registry) == before


def test_apply_discovery_replaces_runtime_layer(builtin_registry: AgentRegistry):
    builtin_registry.apply_discovery([GenericAppAgent(app_id="app-1", name="Тройка")])
    assert "app-1" in ids_of(builtin_registry)

    count = builtin_registry.apply_discovery(
        [GenericAppAgent(app_id="app-2", name="Steam")]
    )

    assert count == 1
    assert "app-2" in ids_of(builtin_registry)
    # runtime-слой заменён, а не накоплен
    assert "app-1" not in ids_of(builtin_registry)


def test_apply_discovery_returns_runtime_count(builtin_registry: AgentRegistry):
    assert builtin_registry.apply_discovery([]) == 0
    assert (
        builtin_registry.apply_discovery(
            [
                GenericAppAgent(app_id="a", name="A"),
                GenericAppAgent(app_id="b", name="B"),
            ]
        )
        == 2
    )


def test_apply_discovery_skips_agents_without_id(builtin_registry: AgentRegistry):
    before = ids_of(builtin_registry)

    count = builtin_registry.apply_discovery([SimpleAgent("", "Без id")])

    assert count == 0
    assert ids_of(builtin_registry) == before


def test_apply_discovery_applies_override_to_discovered_agent(builtin_registry: AgentRegistry):
    discovered = GenericAppAgent(app_id="app-1", name="Тройка", aliases=["тройка"])

    builtin_registry.apply_discovery(
        [discovered],
        {"app-1": AgentOverride(aliases=("карта",), preset="app-preset", timeout=7.0)},
    )

    assert discovered.aliases == ["тройка", "карта"]
    assert discovered.preset == "app-preset"
    assert discovered.timeout == 7.0
    assert builtin_registry.resolve("карта").id == "app-1"


def test_apply_discovery_override_is_idempotent(builtin_registry: AgentRegistry):
    overrides = {"pro": AgentOverride(aliases=("гпт",), timeout=5.0)}
    pro = builtin_registry.resolve("pro")
    raw_aliases = list(pro.aliases)

    builtin_registry.apply_overrides(overrides)
    builtin_registry.apply_overrides(overrides)
    builtin_registry.apply_overrides(overrides)

    assert pro.aliases == raw_aliases + ["гпт"]
    assert pro.timeout == 5.0


def test_apply_discovery_conflict_rolls_back(builtin_registry: AgentRegistry):
    """Конфликт alias при discovery не меняет состояние реестра."""
    before_agents = dict(builtin_registry._agents)
    before_aliases = dict(builtin_registry._alias_map)

    with pytest.raises(AgentAliasConflictError):
        # "gpt" — alias pro, а приложение пытается занять его как собственный id
        builtin_registry.apply_discovery([GenericAppAgent(app_id="gpt", name="GPT App")])

    assert builtin_registry._agents == before_agents
    assert builtin_registry._alias_map == before_aliases
    assert "gpt" not in ids_of(builtin_registry)
    assert builtin_registry.resolve("gpt").id == "pro"


def test_apply_discovery_does_not_overwrite_builtin_with_same_id(builtin_registry: AgentRegistry):
    original_pro = builtin_registry.resolve("pro")
    incoming = GenericAppAgent(app_id="pro", name="Чужой pro")

    builtin_registry.apply_discovery([incoming])

    assert builtin_registry.resolve("pro") is original_pro


# ---------------------------------------------------------------------------
# AgentDiscovery с замоканным RPC
# ---------------------------------------------------------------------------


def test_discovery_success_returns_agents():
    rpc = FakeRpc(
        apps=[
            {"app_id": "app-1", "name": "Тройка"},
            {"app_id": "app-2", "name": "Steam", "description": "games"},
        ]
    )

    agents = discover(AgentDiscovery(rpc))

    assert rpc.calls == 1
    assert [agent.id for agent in agents] == ["app-1", "app-2"]
    assert agents[0].name == "Тройка"
    assert agents[1].description == "games"
    assert all(isinstance(agent, AliceAgent) for agent in agents)


def test_discovery_non_200_raises_discovery_error():
    rpc = FakeRpc(status=500, apps=[])

    with pytest.raises(AgentDiscoveryError) as excinfo:
        discover(AgentDiscovery(rpc))

    error = excinfo.value
    assert error.status == 500
    assert "не-200" in str(error)


def test_discovery_zero_status_raises_discovery_error():
    """status=0 (сетевая ошибка в AliceRpcClient) — тоже ошибка, не пустой успех."""
    rpc = FakeRpc(status=0, apps=[])

    with pytest.raises(AgentDiscoveryError):
        discover(AgentDiscovery(rpc))


def test_discovery_exception_is_wrapped():
    rpc = FakeRpc(exc=RuntimeError("kaboom"))

    with pytest.raises(AgentDiscoveryError) as excinfo:
        discover(AgentDiscovery(rpc))

    error = excinfo.value
    assert error.status is None
    assert "kaboom" in str(error)
    assert isinstance(error.__cause__, RuntimeError)


def test_discovery_error_is_agent_error():
    rpc = FakeRpc(status=503)

    with pytest.raises(AgentError):
        discover(AgentDiscovery(rpc))


def test_discovery_skips_apps_without_app_id():
    rpc = FakeRpc(
        apps=[
            {"app_id": "app-1", "name": "Тройка"},
            {"name": "без id"},
            {"app_id": None, "name": "тоже без id"},
            "not-a-dict",
        ]
    )

    agents = discover(AgentDiscovery(rpc))

    assert [agent.id for agent in agents] == ["app-1"]


def test_discovery_empty_success_returns_empty_list():
    agents = discover(AgentDiscovery(FakeRpc(apps=[])))

    assert agents == []


def test_missing_app_is_not_substituted_by_another_agent():
    """doc §4: отсутствие приложения не приводит к подмене другим агентом."""
    rpc = FakeRpc(apps=[{"app_id": "app-1", "name": "Тройка"}])

    registry = AgentRegistry()
    registry.auto_discover()
    discovered = discover(AgentDiscovery(rpc))
    registry.apply_discovery(discovered)

    # приложение, которого нет в выдаче, не резолвится ни в какой другой агент
    with pytest.raises(AgentNotFoundError):
        registry.resolve("c01b1a62-d232-4b15-a8b5-dc972e672076")  # Steam app_id

    # а обнаруженное приложение резолвится по собственному id
    assert registry.resolve("app-1").id == "app-1"


def test_discovered_app_resolves_by_own_id_and_name():
    rpc = FakeRpc(apps=[{"app_id": "app-troika", "name": "Тройка"}])

    registry = AgentRegistry()
    registry.auto_discover()
    registry.apply_discovery(discover(AgentDiscovery(rpc)))

    assert registry.resolve("app-troika").id == "app-troika"
    assert registry.resolve("тройка").id == "app-troika"


def test_discovery_failure_leaves_registry_untouched():
    """Ошибка discovery не должна доходить до apply_discovery (нет пустого успеха)."""
    registry = AgentRegistry()
    registry.auto_discover()
    before = ids_of(registry)
    discovery = AgentDiscovery(FakeRpc(status=500))

    with pytest.raises(AgentDiscoveryError):
        registry.apply_discovery(discover(discovery))

    assert ids_of(registry) == before


# ---------------------------------------------------------------------------
# auto_discover / ensure_agents_registered: идемпотентность
# ---------------------------------------------------------------------------


def test_auto_discover_registers_builtin_agents():
    registry = AgentRegistry()

    found = registry.auto_discover()

    assert found >= 3
    assert {"pro", "base", "expert"}.issubset(ids_of(registry))
    assert registry.last_conflicts == []


def test_auto_discover_is_idempotent():
    registry = AgentRegistry()

    first = registry.auto_discover()
    second = registry.auto_discover()

    assert first == second
    assert len(registry.list_all()) == first
    assert len(set(registry.known_ids())) == first


def test_auto_discover_on_missing_directory_returns_zero(tmp_path):
    registry = AgentRegistry()

    assert registry.auto_discover(str(tmp_path / "no-such-dir")) == 0
    assert registry.list_all() == []


def test_ensure_agents_registered_is_idempotent(global_registry_snapshot):
    import agents as agents_package

    registry = global_registry_snapshot
    saved_discovered = agents_package._discovered
    try:
        count_first = agents_package.ensure_agents_registered()
        count_second = agents_package.ensure_agents_registered()
    finally:
        agents_package._discovered = saved_discovered

    assert count_first == count_second
    assert count_first >= 3
    ids = ids_of(registry)
    assert {"pro", "base", "expert"}.issubset(ids)


def test_ensure_agents_registered_recovers_from_empty_registry(global_registry_snapshot):
    import agents as agents_package

    registry = global_registry_snapshot
    saved_discovered = agents_package._discovered
    try:
        agents_package.ensure_agents_registered()
        # имитируем «кто-то очистил реестр» — флаг остаётся True
        registry._agents.clear()
        registry._alias_map.clear()
        agents_package._discovered = True

        count = agents_package.ensure_agents_registered()
    finally:
        agents_package._discovered = saved_discovered

    assert count >= 3
    assert {"pro", "base", "expert"}.issubset(ids_of(registry))


def test_builtin_registry_has_no_alias_conflicts():
    registry = AgentRegistry()

    registry.auto_discover()

    assert registry.last_conflicts == []
    # каждая пара (key -> agent) согласована
    for key, agent in registry.all_aliases().items():
        assert registry.resolve(key).id == agent.id


def test_global_registry_singleton_untouched_by_local_registries():
    """Собственные AgentRegistry не влияют на module-level singleton."""
    import sys

    singleton = sys.modules["agents.registry"].registry
    global_before = ids_of(singleton)

    local = AgentRegistry()
    local.auto_discover()
    local.register(SimpleAgent("local-only", "Локальный"))
    local.apply_discovery([GenericAppAgent(app_id="local-app", name="Локальное")])

    assert ids_of(singleton) == global_before
    assert "local-only" not in ids_of(singleton)
