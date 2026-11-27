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
