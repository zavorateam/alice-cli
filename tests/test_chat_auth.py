"""§7: /chat под ALICE_API_KEY, X-Alice-Auth не обходит gateway."""
import pytest
from fastapi.testclient import TestClient

from alice_server import create_curl_http_app
from tools.gateway import ModelCatalog, attach_openai_routes


class _FakeMgr:
    async def send_message(self, text, agent_id="pro", dialog_id=None, **kw):
        from agents.base import AliceTurnResponse
        yield AliceTurnResponse(
            dialog_id="d", request_id="r",
            text=f"echo:{text}", is_finished=True,
        )

    async def shutdown(self):
        pass


class _FakeRegistry:
    async def acquire(self, sid):
        return None


def _build_client():
    mgr = _FakeMgr()
    catalog = ModelCatalog(manager_provider=lambda: mgr)
    app = create_curl_http_app(mgr)
    attach_openai_routes(app, catalog, _FakeRegistry())
    return TestClient(app)


def test_chat_requires_api_key_when_configured(monkeypatch):
    monkeypatch.setenv("ALICE_API_KEY", "secret-key-xyz")
    client = _build_client()
    r = client.post("/chat", content=b"hi")
    assert r.status_code == 401
    assert "Authorization" in r.text


def test_chat_rejects_wrong_key(monkeypatch):
    monkeypatch.setenv("ALICE_API_KEY", "secret-key-xyz")
    client = _build_client()
    r = client.post("/chat", content=b"hi",
                    headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert "invalid API key" in r.text


def test_chat_accepts_correct_key(monkeypatch):
    monkeypatch.setenv("ALICE_API_KEY", "secret-key-xyz")
    client = _build_client()
    r = client.post("/chat", content=b"hi",
                    headers={"Authorization": "Bearer secret-key-xyz"})
    assert r.status_code == 200, r.text[:300]
    assert r.text.strip() == "echo:hi"


def test_chat_rejects_oversized_request_before_dispatch(monkeypatch):
    import tools.gateway as gateway

    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    monkeypatch.setattr(gateway, "MAX_GATEWAY_REQUEST_BODY_BYTES", 4)
    client = _build_client()
    r = client.post("/chat", content=b"12345")
    assert r.status_code == 413
    assert "too large" in r.text.lower()


def test_chat_enforces_limit_when_content_length_is_absent(monkeypatch):
    import tools.gateway as gateway

    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    monkeypatch.setattr(gateway, "MAX_GATEWAY_REQUEST_BODY_BYTES", 4)
    client = _build_client()
    # An iterator forces a streamed/chunked request instead of a fixed body.
    r = client.post("/chat", content=iter((b"12", b"345")))
    assert r.status_code == 413


def test_chat_rejects_non_utf8_request_body(monkeypatch):
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    client = _build_client()
    r = client.post("/chat", content=b"\xff")
    assert r.status_code == 400
    assert "utf-8" in r.text.lower()


def test_chat_body_reader_enforces_absolute_read_deadline():
    import asyncio
    from alice_server import RequestBodyTimeoutError, _read_request_body_limited

    class SlowRequest:
        headers = {}

        async def stream(self):
            yield b"start"
            await asyncio.sleep(1)
            yield b"end"

    async def run():
        try:
            await _read_request_body_limited(
                SlowRequest(), max_bytes=100, timeout_seconds=0.01,
            )
        except RequestBodyTimeoutError:
            return
        raise AssertionError("body reader did not enforce its absolute deadline")

    asyncio.run(run())


def test_chat_route_returns_408_and_releases_concurrency_slot(monkeypatch):
    import alice_server
    from alice_server import RequestBodyTimeoutError
    from tools.gateway import _GatewayConcurrencyLimitMiddleware

    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    client = _build_client()
    for middleware in client.app.user_middleware:
        if middleware.cls is _GatewayConcurrencyLimitMiddleware:
            middleware.kwargs["limit"] = 1
            break
    else:
        raise AssertionError("gateway concurrency middleware was not installed")

    async def timed_out(*_args, **_kwargs):
        raise RequestBodyTimeoutError

    monkeypatch.setattr(alice_server, "_read_request_body_limited", timed_out)
    timed_out_response = client.post("/chat", content=b"first")
    assert timed_out_response.status_code == 408

    async def read_ok(*_args, **_kwargs):
        return b"after-timeout"

    monkeypatch.setattr(alice_server, "_read_request_body_limited", read_ok)
    recovered_response = client.post("/chat", content=b"second")
    assert recovered_response.status_code == 200, recovered_response.text
    assert recovered_response.text.strip() == "echo:after-timeout"


def test_chat_x_alice_auth_does_not_bypass_gateway(monkeypatch):
    monkeypatch.setenv("ALICE_API_KEY", "secret-key-xyz")
    client = _build_client()
    r = client.post("/chat", content=b"hi",
                    headers={"X-Alice-Auth": "y0_some_alice_token"})
    assert r.status_code == 401


def test_chat_no_key_passes_through_to_manager(monkeypatch):
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    client = _build_client()
    r = client.post("/chat", content=b"hi")
    assert r.status_code == 200, r.text[:300]
    assert r.text.strip() == "echo:hi"


def test_chat_does_not_reflect_upstream_error_text(monkeypatch):
    from agents.base import AliceTurnResponse

    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    mgr = _FakeMgr()

    async def upstream_error(text, agent_id="pro", dialog_id=None, **kw):
        yield AliceTurnResponse(
            dialog_id="d", request_id="r", text="", is_finished=True,
            error="SECRET_SENTINEL /internal/path/token.txt",
        )

    mgr.send_message = upstream_error
    catalog = ModelCatalog(manager_provider=lambda: mgr)
    app = create_curl_http_app(mgr)
    attach_openai_routes(app, catalog, _FakeRegistry())
    response = TestClient(app).post("/chat", content=b"hi")

    assert response.status_code == 500
    assert response.text.strip() == "Ошибка обработки запроса"
    assert "SECRET_SENTINEL" not in response.text
    assert "/internal/path/token.txt" not in response.text


def test_chat_no_key_legacy_authorization_is_alice_creds(monkeypatch):
    """Без ALICE_API_KEY: Authorization: <garbage> → 401, не 500."""
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    client = _build_client()
    r = client.post("/chat", content=b"hi",
                    headers={"Authorization": "not-a-valid-token"})
    assert r.status_code == 401


def test_v1_endpoints_still_protected(monkeypatch):
    monkeypatch.setenv("ALICE_API_KEY", "secret-key-xyz")
    client = _build_client()
    r = client.get("/v1/models")
    assert r.status_code == 401


def test_chat_rejects_foreign_host(monkeypatch):
    """DNS-rebinding: чужой Host не должен приниматься loopback-сервером."""
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    client = _build_client()
    r = client.post("/chat", content=b"hi",
                    headers={"host": "attacker.example"})
    assert r.status_code == 400


def test_chat_rejects_foreign_browser_origin(monkeypatch):
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    monkeypatch.delenv("ALICE_ALLOWED_ORIGINS", raising=False)
    client = _build_client()
    r = client.post("/chat", content=b"hi",
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_chat_accepts_ipv6_loopback(monkeypatch):
    """IPv6 loopback не должен ломаться о Starlette TrustedHost."""
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    client = _build_client()
    r = client.post("/chat", content=b"hi", headers={"host": "[::1]:8000"})
    assert r.status_code == 200, r.text[:200]
