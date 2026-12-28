"""CLI-тесты: get-agents, переключение по alias/UUID, autocomplete (§4, §7).

RPC всегда подменяется fake-транспортом — реальный аккаунт Яндекса не
используется.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple
from types import SimpleNamespace

import pytest

import alice_cli
from agents import ensure_agents_registered, registry
from agents.base import AliceAgent
from agents.errors import AgentDiscoveryError, AgentNotFoundError
from agents.registry import AgentRegistry
from config.loader import ConfigLoader
from config.model import AgentOverride, ConfigModel


@pytest.fixture(autouse=True)
def _registered():
    """Встроенные агенты должны быть в реестре: CLI читает общий реестр."""
    ensure_agents_registered()
    yield
    registry.set_mapping({})


def _strip_ansi(text: str) -> str:
    """Убрать ANSI-коды: иначе жирность внутри строки ломает сравнение."""
    import re

    return re.sub(r"\x1b\[[0-9;]*m", "", text)


class _FakeManager:
    """Минимальный AliceAgentManager для CLI-сессии."""

    active_dialog_id = "dlg-test"
    known_dialogs: set = set()
    ephemeral_dialogs: set = set()

    def __init__(self, *, added: int = 0, error: Exception | None = None) -> None:
        self._added = added
        self._error = error
        self.calls = 0

    async def refresh_discovered_apps(self) -> int:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._added


def _session(manager: _FakeManager | None = None,
             config: ConfigModel | None = None) -> alice_cli.AliceCliSession:
    return alice_cli.AliceCliSession(
        manager=manager or _FakeManager(), config=config,
    )


# ---------------------------------------------------------------------------
# get-agents
# ---------------------------------------------------------------------------

def test_get_agents_reports_added_count(capsys):
    session = _session(_FakeManager(added=3))
    asyncio.run(session._cmd_get_agents())
    out = _strip_ansi(capsys.readouterr().out)
    assert "Обновлено приложений: 3" in out


def test_get_agents_surfaces_rpc_error(capsys):
    """§3.1: ошибка RPC видна пользователю и не выдаётся за успех."""
    manager = _FakeManager(error=AgentDiscoveryError("HTTP 500", 500, "boom"))
    asyncio.run(_session(manager)._cmd_get_agents())
    out = capsys.readouterr().out
    assert "Не удалось получить агентов" in out
    assert "Данные реестра не обновлены" in out


def test_get_agents_calls_refresh_once():
    manager = _FakeManager(added=1)
    asyncio.run(_session(manager)._cmd_get_agents())
    assert manager.calls == 1


def test_get_agents_shows_all_columns(capsys):
    asyncio.run(_session()._cmd_get_agents())
    out = capsys.readouterr().out
    # §3.1 требует все семь колонок, включая статус доступности.
    for header in ("ID", "ИМЯ ЯНДЕКСА", "ИМЯ (TOML)", "ALIASES", "ТИП",
                   "ИСТОЧНИК", "ДОСТУПЕН"):
        assert header in out


def test_get_agents_shows_toml_name(capsys):
    cfg = ConfigModel(agents={"pro": AgentOverride(name="Мой Pro")})
    asyncio.run(_session(config=cfg)._cmd_get_agents())
    assert "Мой Pro" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Переключение агентов
# ---------------------------------------------------------------------------

def test_agent_command_switches_by_id():
    session = _session()
    assert session._handle_command("agent base") == "handled"
    assert session.current_agent == "base"


def test_agent_command_switches_by_builtin_alias():
    session = _session()
    assert session._handle_command("agent умный") == "handled"
    assert session.current_agent == "pro"


def test_agent_command_switches_by_toml_mapping_alias():
    """§3.2: `agent weather` разрешается через [agents.mapping]."""
    registry.set_mapping({"weather": "pro"})
    try:
        session = _session()
        assert session._handle_command("agent weather") == "handled"
        assert session.current_agent == "pro"
    finally:
        registry.set_mapping({})


def test_agent_command_unknown_is_rejected(capsys):
    """§3.4/§0.5: неизвестный агент не переключает молча на pro."""
    session = _session()
    before = session.current_agent
    assert session._handle_command("agent нет-такого-агента") == "handled"
    assert session.current_agent == before
    assert "не найден" in capsys.readouterr().out


def test_agent_command_reports_available_ids(capsys):
    session = _session()
    session._handle_command("agent нет-такого-агента")
    out = capsys.readouterr().out
    assert "pro" in out


def test_list_command_shows_agents(capsys):
    session = _session()
    assert session._handle_command("list") == "handled"
    out = capsys.readouterr().out
    assert "pro" in out


def test_agents_command_is_alias_of_list(capsys):
    session = _session()
    assert session._handle_command("agents") == "handled"
    assert "pro" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Autocomplete
# ---------------------------------------------------------------------------

def test_autocomplete_includes_mapping_alias():
    """Alias из TOML должен попадать в подсказки, а не только в resolve()."""
    registry.set_mapping({"weather": "pro"})
    try:
        assert "weather" in registry.all_aliases()
    finally:
        registry.set_mapping({})


def test_completer_offers_agent_aliases():
    completer = alice_cli.AliceCompleter(["agent"], ["pro", "base"])
    assert completer.complete("agent p", 0) == "agent pro"


def test_completer_offers_commands():
    completer = alice_cli.AliceCompleter(["get-agents", "help"], [])
    assert completer.complete("get", 0) == "get-agents"


# ---------------------------------------------------------------------------
# Конфигурация и флаги
# ---------------------------------------------------------------------------

def test_session_without_config_works(capsys):
    asyncio.run(_session(config=None)._cmd_get_agents())
    assert "Обновлено" in capsys.readouterr().out


def test_no_tools_flag_skips_tool_loading(tmp_path, monkeypatch):
    """--no-tools должен реально отключать загрузку инструментов.

    Проверяется РЕАЛЬНАЯ функция ветвления `_resolve_tools`, а не копия
    условия в тесте: иначе тест зелёный и при полностью сломанном флаге.
    """
    calls = {"n": 0}

    async def _fake_load(*args, **kwargs):
        calls["n"] += 1
        return None, {}

    monkeypatch.setattr(alice_cli, "_load_tools_or_none", _fake_load)

    # С флагом загрузки нет.
    args = alice_cli.build_arg_parser().parse_args(["--no-tools"])
    tools, raw = asyncio.run(alice_cli._resolve_tools(args, None))
    assert (tools, raw) == (None, {})
    assert calls["n"] == 0

    # Без флага загрузка происходит.
    args2 = alice_cli.build_arg_parser().parse_args([])
    asyncio.run(alice_cli._resolve_tools(args2, None))
    assert calls["n"] == 1


def test_config_flag_parsed(tmp_path):
    cfg = tmp_path / "alice.toml"
    cfg.write_text('default_agent = "base"\n', encoding="utf-8")
    args = alice_cli.build_arg_parser().parse_args(["--config", str(cfg)])
    assert args.config == str(cfg)


def test_legacy_tools_config_flag_still_accepted(tmp_path):
    args = alice_cli.build_arg_parser().parse_args(
        ["--tools-config", str(tmp_path / "alice_tools.json")]
    )
    assert args.tools_config is not None


def test_default_agent_comes_from_config(tmp_path):
    cfg = tmp_path / "alice.toml"
    cfg.write_text('default_agent = "base"\n', encoding="utf-8")
    model = alice_cli._load_alice_config(str(cfg))
    assert model is not None
    assert model.default_agent == "base"


# ---------------------------------------------------------------------------
# Сквозной путь: TOML -> refresh_discovered_apps -> resolve (§3.2, §3.3)
# ---------------------------------------------------------------------------

class _FakeRpcForManager:
    """RPC-заглушка для реального AliceAgentManager (аккаунт не затрагивается)."""

    def __init__(self, apps: List[Dict[str, Any]]) -> None:
        self._apps = apps

    async def get_alice_apps(self) -> Tuple[int, List[Dict[str, Any]], str]:
        return 200, self._apps, "OK"


def _manager_with_rpc(cfg: ConfigModel, apps: List[Dict[str, Any]]):
    """AliceAgentManager с подменённым RPC (реальный аккаунт не затрагивается).

    Конструктор строит настоящий AliceRpcClient, поэтому инстанцируем через
    `__new__` и заполняем только то, что нужно `refresh_discovered_apps`.
    """
    from tools.manager import AliceAgentManager

    manager = AliceAgentManager.__new__(AliceAgentManager)
    manager.config = cfg
    manager.rpc = _FakeRpcForManager(apps)  # type: ignore[assignment]
    return manager


def test_toml_mapping_reaches_registry_end_to_end():
    """`[agents.mapping]` из TOML должен доехать до реестра через refresh.

    Это единственный путь, которым пользовательский alias попадает в
    работающий CLI; проверка одного `set_mapping` его не покрывает.
    """
    cfg = ConfigModel(agent_mapping={"weather": "uuid-w"})
    manager = _manager_with_rpc(cfg, [{"app_id": "uuid-w", "name": "Погода"}])

    asyncio.run(manager.refresh_discovered_apps())

    assert registry.resolve("weather").id == "uuid-w"
    assert registry.resolve("Погода").id == "uuid-w"
    assert registry.resolve("uuid-w").id == "uuid-w"


def test_toml_override_name_reaches_registry_end_to_end():
    from tools.manager import AliceAgentManager

    cfg = ConfigModel(agents={"uuid-w": AgentOverride(name="Моя погода")})
    manager = _manager_with_rpc(cfg, [{"app_id": "uuid-w", "name": "Погода"}])

    asyncio.run(manager.refresh_discovered_apps())

    assert registry.resolve("Моя погода").id == "uuid-w"


def test_default_agent_from_config_is_applied():
    """`default_agent` из TOML должен стать агентом по умолчанию.

    Применяется в `initialize()` (не в refresh), поэтому проверяем
    соответствующий вызов, а не полный bootstrap с сетью.
    """
    cfg = ConfigModel(default_agent="base")
    registry.set_default(cfg.default_agent)
    try:
        assert registry.get_default().id == "base"
    finally:
        registry.set_default(None)


class _FakeInitializeRpc(_FakeRpcForManager):
    async def list_dialogs(self, limit=5):
        return 200, [], "OK"


class _FakeInitializeWs:
    def __init__(self):
        self.connected = False
        self.subscriptions_updated = False

    async def connect(self):
        self.connected = True

    async def update_subscriptions(self, *_args, **_kwargs):
        self.subscriptions_updated = True


def _manager_for_initialize(config, monkeypatch):
    from tools import manager as manager_module

    local_registry = AgentRegistry()
    monkeypatch.setattr(manager_module, "registry", local_registry)
    monkeypatch.setattr(manager_module, "ensure_agents_registered", local_registry.auto_discover)
    manager = manager_module.AliceAgentManager.__new__(manager_module.AliceAgentManager)
    manager.config = config
    manager.rpc = _FakeInitializeRpc([])
    manager.ws = _FakeInitializeWs()
    manager.active_agent_id = "unselected"
    manager.active_dialog_id = None
    manager.dialog_prev_req_ids = {}
    manager.known_dialogs = set()
    manager.ephemeral_dialogs = set()
    return manager, local_registry


def test_initialize_rejects_disabled_configured_default_after_overrides(tmp_path, monkeypatch):
    config_path = tmp_path / "alice.toml"
    config_path.write_text(
        'default_agent = "base"\n[agents.base]\nenabled = false\n',
        encoding="utf-8",
    )
    config = ConfigLoader().load(config_path)
    manager, local_registry = _manager_for_initialize(config, monkeypatch)

    with pytest.raises(AgentNotFoundError):
        asyncio.run(manager.initialize())

    assert "base" in local_registry.known_ids()
    with pytest.raises(AgentNotFoundError):
        local_registry.resolve("base")
    assert manager.active_agent_id == "unselected"
    assert manager.ws.connected is False


def test_initialize_without_config_keeps_pro_as_default(monkeypatch):
    manager, local_registry = _manager_for_initialize(None, monkeypatch)

    asyncio.run(manager.initialize())

    assert manager.active_agent_id == "pro"
    assert local_registry.get_default().id == "pro"
    assert manager.ws.connected is True


def test_get_agents_warns_about_unresolved_mapping(capsys):
    """Ключ mapping'а без найденного агента должен быть виден пользователю.

    Иначе `get-agents` выглядит успешным, а `agent <alias>` падает с
    AgentNotFoundError без объяснения причины.
    """
    ensure_agents_registered()
    registry.set_mapping({"нет-такого-ключа": "uuid-отсутствует"})
    try:
        session = alice_cli.AliceCliSession(manager=_FakeManager())
        session._print_agents_detail()
        out = _strip_ansi(capsys.readouterr().out)
        assert "без найденного агента" in out
        assert "нет-такого-ключа" in out
        assert "uuid-отсутствует" in out
    finally:
        registry.set_mapping({})


def test_get_agents_no_warning_when_mapping_resolves(capsys):
    ensure_agents_registered()
    registry.set_mapping({"pro": "pro"})
    try:
        session = alice_cli.AliceCliSession(manager=_FakeManager())
        session._print_agents_detail()
        out = _strip_ansi(capsys.readouterr().out)
        assert "без найденного агента" not in out
    finally:
        registry.set_mapping({})


def test_missing_config_file_exits_with_error(tmp_path, capsys):
    """`--config /nope.toml` — понятная ошибка и код возврата 1, без трейсбека."""
    missing = tmp_path / "nope.toml"
    with pytest.raises(SystemExit) as exc_info:
        alice_cli._load_alice_config(str(missing))
    assert exc_info.value.code == 1
    out = _strip_ansi(capsys.readouterr().out)
    assert "файл не найден" in out
    assert str(missing) in out


def test_async_main_shuts_down_manager_when_agent_resolution_fails(monkeypatch):
    """A successful manager initialization is cleaned up on later startup errors."""
    args = SimpleNamespace(
        verbose=False, config=None, auth=None, token=None, cookies=None,
        thinking=False, dialog_id=None, agent="agent-that-does-not-exist",
        ephemeral=False, yolo=False, no_tools=True, tools_config=None,
        no_meeseeks=True,
    )
    monkeypatch.setattr(alice_cli, "build_arg_parser", lambda: SimpleNamespace(parse_args=lambda: args))
    monkeypatch.setattr(alice_cli, "_load_alice_config", lambda _path: None)
    monkeypatch.setattr(alice_cli, "load_credentials_with_cookies", lambda **_kwargs: SimpleNamespace(
        auth_type="token", cookie_dict={},
    ))

    async def _verified(_creds):
        return True, "verified"

    monkeypatch.setattr(alice_cli, "verify_credentials", _verified)
    state = {"initialized": False, "shutdown": False}

    class _Manager:
        def __init__(self, *_args, **_kwargs):
            pass

        async def initialize(self, **_kwargs):
            state["initialized"] = True

        async def shutdown(self):
            state["shutdown"] = True

    monkeypatch.setattr(alice_cli, "AliceAgentManager", _Manager)

    with pytest.raises(SystemExit) as exc_info:
        asyncio.run(alice_cli.async_main())

    assert exc_info.value.code == 1
    assert state == {"initialized": True, "shutdown": True}
