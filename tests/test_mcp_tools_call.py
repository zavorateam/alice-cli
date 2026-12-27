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


def test_tools_call_bad_auth_param_returns_error():
    """Мусорный auth-параметр не должен ронять verify_credentials."""
    mcp = _server()
    result = await_sync(mcp.handle_tool_call(
        "alice_ask_pro", {"message": "hi", "auth": "!!!not-a-token!!!"},
    ))
    assert result["isError"] is True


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


def test_tools_call_exception_is_caught_and_returned_as_iserror():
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
            raise ConnectionError("connection reset by peer")
            yield  # pragma: no cover

    async def fake_get_manager(*a, **kw):
        return _Boom(), None

    mcp._get_manager_for_call = fake_get_manager
    result = await_sync(mcp.handle_tool_call("alice_ask_pro", {"message": "hi"}))
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "Ошибка" in text
    assert "ConnectionError" in text
    assert "connection reset" in text
