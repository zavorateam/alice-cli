"""Регрессии по итогам DRY/architecture-аудита.

Покрывают исправления, найденные аудитом после первого раунда:
  * атомарность `apply_overrides` при конфликте alias;
  * `default_agent` из ConfigModel реально управляет разрешением;
  * слияние dotted-ключа с последующей таблицей (и наоборот);
  * отказ от инлайн-таблицы при наличии под-таблиц;
  * единая реализация union-списков и merge;
  * MCP-серверы из TOML попадают в LocalToolRegistry.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agents import ensure_agents_registered, registry
from agents.errors import AgentAliasConflictError, AgentNotFoundError
from agents.registry import AgentRegistry
from agents.base import AliceAgent
from config import ConfigLoader
from config.model import AgentOverride


class _Agent(AliceAgent):
    def __init__(self, agent_id: str, name: str, aliases=()):
        self.id = agent_id
        self.name = name
        self.aliases = list(aliases)


# ---------------------------------------------------------------------------
# Атомарность apply_overrides
# ---------------------------------------------------------------------------

def test_apply_overrides_is_atomic_on_alias_conflict():
    """Конфликт alias не должен оставлять агентов с наложенным override."""
    reg = AgentRegistry()
    pro = _Agent("pro", "Pro")
    lavka = _Agent("lavka", "Лавка")
    reg.register(pro)
    reg.register(lavka)

    before_aliases = list(pro.aliases)
    before_preset = pro.preset

    with pytest.raises(AgentAliasConflictError):
        reg.apply_overrides({"pro": AgentOverride(aliases=("lavka",), preset="MUTATED")})

    assert pro.aliases == before_aliases, "override протёк в агента при ошибке"
    assert pro.preset == before_preset, "override протёк в агента при ошибке"
    # Реестр по-прежнему разрешает исходные имена.
    assert reg.resolve("lavka").id == "lavka"


def test_apply_overrides_success_still_works():
    reg = AgentRegistry()
    pro = _Agent("pro", "Pro")
    reg.register(pro)

    assert reg.apply_overrides({"pro": AgentOverride(aliases=("умный",), preset="")}) == 1
    assert reg.resolve("умный").id == "pro"


# ---------------------------------------------------------------------------
# default_agent из ConfigModel
# ---------------------------------------------------------------------------

@pytest.fixture
def saved_default():
    saved = getattr(registry, "_default_agent_id", None)
    yield
    registry.set_default(saved)


def test_default_agent_from_config_is_honoured(saved_default):
    ensure_agents_registered()
    registry.set_default("base")
    assert registry.resolve(None).id == "base"


def test_default_agent_reset_returns_to_builtin(saved_default):
    ensure_agents_registered()
    registry.set_default("base")
    registry.set_default(None)
    assert registry.resolve(None).id == "pro"


def test_missing_configured_default_fails_fast(saved_default):
    ensure_agents_registered()
    registry.set_default("no_such_agent")
    with pytest.raises(AgentNotFoundError):
        registry.resolve(None)


def test_config_model_default_agent_reaches_registry(tmp_path: Path, saved_default):
    ensure_agents_registered()
    (tmp_path / "alice.toml").write_text('default_agent = "base"\n', encoding="utf-8")
    model = ConfigLoader().load(tmp_path / "alice.toml")
    registry.set_default(model.default_agent)
    assert registry.resolve(None).id == "base"


# ---------------------------------------------------------------------------
# Слияние dotted-ключа и таблицы
# ---------------------------------------------------------------------------

def _load(tmp_path: Path, files: dict, root: str = "alice.toml"):
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    return ConfigLoader().load(tmp_path / root)


def test_dotted_key_before_table_merges(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": 'mcp_servers.fetch.command = "uvx"\n[mcp_servers.fetch]\nargs = ["x"]\n',
    })
    assert model.mcp_servers["fetch"] == {"command": "uvx", "args": ["x"]}


def test_dotted_key_after_table_merges(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": '[mcp_servers.fetch]\nargs = ["x"]\nmcp_servers.fetch.command = "uvx"\n',
    })
    assert model.mcp_servers["fetch"] == {"args": ["x"], "command": "uvx"}


def test_repeated_table_merges(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": '[agents.pro]\nmode = "Base"\n[agents.pro]\ntimeout = 3.0\n',
    })
    assert model.agents["pro"].mode == "Base"
    assert model.agents["pro"].timeout == 3.0


def test_inline_table_not_confused_with_subtable(tmp_path: Path):
    """Ключ с под-таблицами не считается инлайн-таблицей."""
    model = _load(tmp_path, {
        "frag.toml": "[mcp_servers.fetch]\ncommand = \"uvx\"\n",
        "alice.toml": 'include = ["frag.toml"]\n[mcp_servers.fetch]\nargs = ["x"]\n',
    })
    assert model.mcp_servers["fetch"] == {"command": "uvx", "args": ["x"]}


# ---------------------------------------------------------------------------
# Единая реализация правил
# ---------------------------------------------------------------------------

def test_union_list_rule_is_single_source():
    """loader и schema используют одну функцию is_union_list."""
    import config.loader as loader_mod
    import config.schema as schema_mod

    assert schema_mod.is_union_list("include") is True
    assert schema_mod.is_union_list("agents.pro.aliases") is True
    assert schema_mod.is_union_list("agents.pro.timeout") is False
    assert not hasattr(loader_mod, "_is_union_list"), (
        "в loader осталась вторая реализация правила union-списков"
    )


def test_loader_uses_schema_merge():
    """loader не дублирует merge: deep merge идёт через merge_configs."""
    import config.loader as loader_mod
    from config.schema import merge_configs

    assert loader_mod.merge_configs is merge_configs


# ---------------------------------------------------------------------------
# MCP-серверы из TOML доходят до LocalToolRegistry
# ---------------------------------------------------------------------------

def test_toml_mcp_servers_reach_tool_registry(tmp_path: Path, monkeypatch):
    import asyncio
    import local_tools

    model = _load(tmp_path, {
        "alice.toml": '[mcp_servers.fetch]\ncommand = "uvx"\nargs = ["mcp-server-fetch"]\n',
    })

    calls = []

    async def _fake_add(self, name, cmd, env=None):
        calls.append((name, cmd, env))
        return 0

    monkeypatch.setattr(local_tools.LocalToolRegistry, "add_mcp_server", _fake_add)
    asyncio.run(local_tools.load_tools_from_config_async(
        str(tmp_path / "missing.json"), config=model,
    ))
    assert calls == [("fetch", ["uvx", "mcp-server-fetch"], None)]


def test_mcp_server_without_command_is_skipped(tmp_path: Path, monkeypatch):
    import asyncio
    import local_tools

    model = _load(tmp_path, {"alice.toml": "[mcp_servers.broken]\nargs = []\n"})
    calls = []

    async def _fake_add(self, name, cmd, env=None):
        calls.append(name)
        return 0

    monkeypatch.setattr(local_tools.LocalToolRegistry, "add_mcp_server", _fake_add)
    asyncio.run(local_tools.load_tools_from_config_async("", config=model))
    assert calls == []
