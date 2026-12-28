"""Defensive MCP: tools/call без auth, невалидный JSON, неизвестный tool.

Все проверки — против публичного handle_tool_call (in-process, без subprocess —
сам stdio-протокол проверяется отдельно в test_mcp_stdio_real.py).
"""
import pytest

pytestmark = pytest.mark.integration


def _server():
    from alice_server import AliceMcpServer
    return AliceMcpServer(manager=None)


def test_tools_call_without_auth_returns_error_not_crash():
    """Без auth и без manager — handle_tool_call возвращает isError, не падает."""
    mcp = _server()
    result = await_sync(mcp.handle_tool_call("alice_ask_pro", {"message": "hi"}))
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "Авторизация" in text or "auth" in text.lower()


def test_tools_call_unknown_tool_returns_error():
    """Несуществующий tool не должен ронять сервер."""
    mcp = _server()
    result = await_sync(mcp.handle_tool_call("alice_ask_nonexistent", {"message": "hi"}))
    assert result["isError"] is True
    # Проверяем, что не упало на AttributeError
    assert any(kw in result["content"][0]["text"].lower() for kw in ("неизвест", "unknown", "auth", "авторизация"))


def test_unknown_tool_is_rejected_before_auth_or_manager_creation():
    mcp = _server()
    calls = []

    async def unexpected_manager(auth):
        calls.append(auth)
        raise AssertionError("unknown tool must be rejected before manager/auth resolution")

    mcp._get_manager_for_call = unexpected_manager
    result = await_sync(mcp.handle_tool_call("alice_ask_not_a_registered_agent", {"message": "hi"}))

    assert result["isError"] is True
    assert "неизвестный инструмент" in result["content"][0]["text"].lower()
    assert calls == []


@pytest.mark.parametrize("arguments", [
    {},
    {"message": 123},
    {"message": "hello", "unexpected": "not advertised"},
])
def test_tools_call_arguments_must_match_advertised_schema_before_auth(arguments):
    """Required/type/additionalProperties rules are enforced before manager creation."""
    mcp = _server()
    calls = []

    async def unexpected_manager(auth):
        calls.append(auth)
        raise AssertionError("schema-invalid tools/call must not initialize auth/manager")

    mcp._get_manager_for_call = unexpected_manager
    result = await_sync(mcp.handle_tool_call("alice_ask_pro", arguments))

    assert result["isError"] is True
    assert "аргумент" in result["content"][0]["text"].lower()
    assert calls == []


def test_click_action_arguments_must_match_its_advertised_schema_before_auth():
    mcp = _server()
    calls = []

    async def unexpected_manager(auth):
        calls.append(auth)
        raise AssertionError("schema-invalid tools/call must not initialize auth/manager")

    mcp._get_manager_for_call = unexpected_manager
    result = await_sync(mcp.handle_tool_call(
        "alice_click_action", {"action_text": "open", "unexpected": True},
    ))

    assert result["isError"] is True
    assert calls == []


def test_legacy_agent_tool_name_uses_same_advertised_schema_before_auth():
    from agents.registry import registry

    mcp = _server()
    agent = next(agent for agent in registry.list_all() if agent.id)
    calls = []

    async def unexpected_manager(auth):
        calls.append(auth)
        raise AssertionError("legacy schema-invalid tools/call must not initialize manager")

    mcp._get_manager_for_call = unexpected_manager
    result = await_sync(mcp.handle_tool_call(f"alice_ask_{agent.id}", {"message": "ok", "extra": True}))

    assert result["isError"] is True
    assert calls == []


def test_legacy_registered_agent_tool_name_still_reaches_auth_resolution():
    from agents.registry import registry

    mcp = _server()
    agent = next(agent for agent in registry.list_all() if agent.id)
    calls = []

    async def auth_resolution(auth):
        calls.append(auth)
        return None, "auth resolution reached"

    mcp._get_manager_for_call = auth_resolution
    result = await_sync(mcp.handle_tool_call(
        f"alice_ask_{agent.id}", {"message": "hi", "auth": "provided"},
    ))

    assert calls == ["provided"]
    assert "auth resolution reached" in result["content"][0]["text"]


def test_disabled_agent_is_not_advertised_or_accepted_by_readable_or_legacy_name(monkeypatch):
    from types import SimpleNamespace

    from agents.registry import registry

    agent = next(agent for agent in registry.list_all() if registry._is_enabled(agent) and agent.id)
    mcp = _server()
    readable_suffix = next(
        suffix for suffix, agent_id in mcp._tool_index().items() if agent_id == agent.id
    )
    readable_name = f"alice_ask_{readable_suffix}"
    legacy_name = f"alice_ask_{agent.id}"
    disabled_overrides = dict(registry._overrides)
    disabled_overrides[agent.id.lower()] = SimpleNamespace(enabled=False)
    monkeypatch.setattr(registry, "_overrides", disabled_overrides)

    advertised = {tool["name"] for tool in mcp._get_tools_definition()}
    assert readable_name not in advertised
    assert agent.id not in mcp._tool_index().values()

    manager_calls = []

    async def unexpected_manager(auth):
        manager_calls.append(auth)
        raise AssertionError("disabled MCP identifiers must be rejected before auth/manager resolution")

    mcp._get_manager_for_call = unexpected_manager
    for tool_name in (readable_name, legacy_name):
        result = await_sync(mcp.handle_tool_call(tool_name, {"message": "must not execute"}))
        assert result["isError"] is True
        assert "неизвестный инструмент" in result["content"][0]["text"].lower()
    assert manager_calls == []


def test_tools_call_bad_auth_param_returns_error():
    """Мусорный auth-параметр не должен ронять verify_credentials."""
    mcp = _server()
    result = await_sync(mcp.handle_tool_call(
        "alice_ask_pro", {"message": "hi", "auth": "!!!not-a-token!!!"},
    ))
    assert result["isError"] is True


def test_tools_call_auth_verification_does_not_reflect_upstream_body(monkeypatch, caplog):
    import tools.manager as manager_module

    mcp = _server()
    monkeypatch.setattr(manager_module, "resolve_auth_source", lambda _source: object())

    async def rejected(_creds):
        return False, "SECRET_SENTINEL /private/auth/body cookie=secret"

    monkeypatch.setattr(manager_module, "verify_credentials", rejected)
    mgr, error = await_sync(mcp._get_manager_for_call("provided-auth"))

    assert mgr is None
    assert "код ошибки" in error
    assert "SECRET_SENTINEL" not in error
    assert "/private/auth/body" not in error
    assert "SECRET_SENTINEL" not in caplog.text
    assert "cookie=secret" not in caplog.text
    assert "error_id=" in caplog.text


@pytest.mark.parametrize(("tool_name", "arguments"), [
    ("alice_ask_pro", {"message": "hi", "dialog_id": "dialog-1"}),
    ("alice_click_action", {"action_text": "run", "dialog_id": "dialog-1"}),
])
def test_tools_call_upstream_error_does_not_reflect_error_payload(
        tool_name, arguments, caplog):
    from agents.base import AliceTurnResponse

    mcp = _server()

    class _UpstreamError:
        async def send_message(self, *args, **kwargs):
            yield AliceTurnResponse(
                dialog_id="dialog-1", request_id="request-1", text="",
                is_finished=True,
                error="SECRET_SENTINEL https://private.example/token?secret=value",
            )

    async def fake_get_manager(_auth):
        return _UpstreamError(), None

    mcp._get_manager_for_call = fake_get_manager
    result = await_sync(mcp.handle_tool_call(tool_name, arguments))

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "код ошибки" in text
    assert "SECRET_SENTINEL" not in text
    assert "private.example" not in text
    assert "SECRET_SENTINEL" not in caplog.text
    assert "private.example" not in caplog.text
    assert "error_id=" in caplog.text


def test_click_action_without_auth():
    mcp = _server()
    result = await_sync(mcp.handle_tool_call("alice_click_action", {"action_text": "1"}))
    assert result["isError"] is True


def test_tools_definition_stable_across_instances():
    """Два вызова _get_tools_definition дают одинаковый набор имён."""
    mcp = _server()
    a = {t["name"] for t in mcp._get_tools_definition()}
    b = {t["name"] for t in mcp._get_tools_definition()}
    assert a == b
    assert "alice_ask_pro" in a
    assert "alice_click_action" in a


def await_sync(coro):
    """Запуск корутина из sync-теста."""
    import asyncio
    return asyncio.run(coro)


def test_tools_call_exception_is_caught_without_reflecting_exception_details(caplog):
    """Исключение внутри tools/call → isError с текстом, а не JSON-RPC id:null.

    Раньше исключение долетало до внешнего обработчика run_stdio и клиент
    получал response с id=null, который не сопоставлялся с запросом —
    наружу вылезало голое "[object Object]".
    """
    mcp = _server()

    class _Boom:
        async def create_new_dialog(self, *a, **kw):
            return "dialog-boom-1"

        async def send_message(self, *a, **kw):
            raise ConnectionError("SECRET_SENTINEL /home/private/token.txt connection reset")
            yield  # pragma: no cover

    async def fake_get_manager(*a, **kw):
        return _Boom(), None

    mcp._get_manager_for_call = fake_get_manager
    result = await_sync(mcp.handle_tool_call("alice_ask_pro", {"message": "hi"}))
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "Ошибка" in text
    assert "локальном журнале" in text
    assert "ConnectionError" not in text
    assert "SECRET_SENTINEL" not in text
    assert "/home/private/token.txt" not in text
    assert "SECRET_SENTINEL" not in caplog.text
    assert "/home/private/token.txt" not in caplog.text
    assert "error_id=" in caplog.text
