"""MCP: читаемые имена инструментов для динамических приложений Алисы."""

from types import SimpleNamespace


def test_dynamic_uuid_app_gets_translit_name():
    from tools.manager import _agent_tool_suffix

    agent = SimpleNamespace(
        id="38add4b2-979d-4ac9-8689-496b0674b36a", name="Тройка"
    )
    assert _agent_tool_suffix(agent) == "troyka"


def test_dynamic_app_with_spaces_and_latin_name():
    from tools.manager import _agent_tool_suffix

    agent = SimpleNamespace(
        id="c01b1a62-d232-4b15-a8b5-dc972e672076", name="Steam"
    )
    assert _agent_tool_suffix(agent) == "steam"


def test_static_agent_keeps_its_id():
    from tools.manager import _agent_tool_suffix

    assert _agent_tool_suffix(SimpleNamespace(id="best_price", name="Найти дешевле")) == "best_price"
    assert _agent_tool_suffix(SimpleNamespace(id="gas", name="Найти АЗС")) == "gas"


def test_tool_index_is_unique_and_tools_are_named_readably(monkeypatch):
    import tools.manager as manager_mod

    fake_agents = [
        SimpleNamespace(
            id="38add4b2-979d-4ac9-8689-496b0674b36a",
            name="Тройка",
            type="app",
            description="Баланс и поездки по карте Тройка",
        ),
        SimpleNamespace(
            id="c01b1a62-d232-4b15-a8b5-dc972e672076",
            name="Steam",
            type="app",
            description="Скидки и игры Steam",
        ),
        SimpleNamespace(
            id="gas", name="Найти АЗС", type="app", description="Поиск АЗС"
        ),
    ]
    by_id = {a.id: a for a in fake_agents}
    monkeypatch.setattr(manager_mod.registry, "list_all", lambda: fake_agents)
    monkeypatch.setattr(manager_mod.registry, "get", lambda aid: by_id[aid])

    server = manager_mod.AliceMcpServer()
    index = server._tool_index()
    assert index["troyka"] == "38add4b2-979d-4ac9-8689-496b0674b36a"
    assert index["steam"] == "c01b1a62-d232-4b15-a8b5-dc972e672076"
    assert index["gas"] == "gas"

    tools = server._get_tools_definition()
    names = {t["name"] for t in tools}
    assert {"alice_ask_troyka", "alice_ask_steam", "alice_ask_gas"} <= names
    # UUID в имени инструмента модель не должна видеть.
    assert not any("38add4b2" in n for n in names)
    gas_tool = next(t for t in tools if t["name"] == "alice_ask_gas")
    assert gas_tool["description"]
    assert "message" in gas_tool["inputSchema"]["properties"]
    assert gas_tool["inputSchema"]["properties"]["auth"]["description"]
    assert gas_tool["inputSchema"]["additionalProperties"] is False