"""Offline tests for the dedicated, capability-restricted Alice observer route."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agents.observer import ObserverAgent
from alice_server import _build_observer_only_gateway, create_curl_http_app
from tools.gateway import (
    ModelCatalog,
    OBSERVER_GOAL_ID,
    attach_openai_routes,
    validate_observer_review_payload,
)
from tools.manager import SessionRegistry


def _payload(**overrides):
    body = {
        "request_id": "a9f0ce94-6bdb-4d66-a2d5-3eb217f5d3d1",
        "goal_id": OBSERVER_GOAL_ID,
        "observed_at": "2026-12-26T12:00:00Z",
        "snapshot_sha256": "a" * 64,
        "watchdog": {
            "status": "WARN",
            "score": 90,
            "findings": [{"code": "PROJECT_STATE_STALE", "severity": "WARN"}],
        },
        "task_register_summary": "One active goal; two blocked integration tasks.",
        "peer_challenges": ["DSH has not acknowledged a transport smoke test."],
        "redacted_evidence_summaries": ["26 offline unit tests passed."],
    }
    body.update(overrides)
    return body


class _ObserverManager:
    def __init__(self):
        self.calls = []
        self.dialog_calls = []

    async def create_new_dialog(self, agent_id=None, is_ephemeral=False):
        self.dialog_calls.append((agent_id, is_ephemeral))
        return "observer-dialog-fixed"

    async def send_message(self, text, agent_id=None, dialog_id=None, attachments=None):
        self.calls.append({
            "text": text,
            "agent_id": agent_id,
            "dialog_id": dialog_id,
            "attachments": attachments,
        })
        yield SimpleNamespace(
            text="SUMMARY: one blocker remains.\nRISKS: DSH delivery is not verified.",
            is_finished=True,
            error=None,
            widgets=[{"should": "not escape"}],
            suggestions=[{"should": "not escape"}],
        )


@pytest.fixture
def observer_app(monkeypatch):
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    monkeypatch.delenv("ALICE_TRUSTED_HOSTS", raising=False)
    manager = _ObserverManager()
    catalog = ModelCatalog(manager_provider=lambda: manager)

    async def factory():
        return manager

    app = create_curl_http_app(manager)
    attach_openai_routes(app, catalog, SessionRegistry(manager_factory=factory))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client, manager


def test_observer_agent_sends_only_plain_chat_capabilities():
    agent = ObserverAgent()
    assert agent.id == "observer"
    assert agent.preset == "agents_RnServiceAliceExpert"
    assert agent.build_experiments() == ["standalone_alice_2_0"]
    capabilities = agent.build_capabilities("dialog-probe", "uuid-probe")
    assert {item["@type"] for item in capabilities} == {
        "type.googleapis.com/NAlice.TAliceCapability",
        "type.googleapis.com/NAlice.TAliceChatCapability",
    }
    serialized = str(capabilities)
    assert "TJeevesCapability" not in serialized
    assert "TAliceAppsCapability" not in serialized
    assert "Shell" not in serialized and "Python" not in serialized and "WebSearch" not in serialized


def test_observer_payload_accepts_the_exact_bounded_contract():
    payload, error = validate_observer_review_payload(_payload())
    assert error is None
    assert payload["goal_id"] == OBSERVER_GOAL_ID


@pytest.mark.parametrize("extra", [
    {"tools": [{"type": "function", "function": {"name": "shell"}}]},
    {"model": "alice-expert"},
    {"attachments": [{"file": "/etc/passwd"}]},
])
def test_observer_payload_rejects_tool_model_and_attachment_extensions(extra):
    payload, error = validate_observer_review_payload(_payload(**extra))
    assert payload is None
    assert error


def test_observer_payload_rejects_wrong_goal_bad_digest_and_secret():
    assert validate_observer_review_payload(_payload(goal_id="OTHER"))[0] is None
    assert validate_observer_review_payload(_payload(snapshot_sha256="not-a-digest"))[0] is None
    bad = _payload(peer_challenges=["Authorization: Bearer abcdefghijklmnop"])
    assert validate_observer_review_payload(bad)[0] is None


def test_observer_payload_rejects_oversize_sections():
    payload = _payload(task_register_summary="x" * 12_001)
    assert validate_observer_review_payload(payload)[0] is None
    payload = _payload(peer_challenges=["x"] * 9)
    assert validate_observer_review_payload(payload)[0] is None


def test_dedicated_route_calls_only_observer_agent_and_returns_text(observer_app):
    client, manager = observer_app
    response = client.post("/v1/observer/review", json=_payload())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["observer_id"] == "alice-expert-readonly-observer"
    assert body["status"] == "completed"
    assert body["report"]["text"].startswith("SUMMARY:")
    assert "widgets" not in body["report"]
    assert manager.dialog_calls == [("observer", True)]
    assert len(manager.calls) == 1
    assert manager.calls[0]["agent_id"] == "observer"
    assert manager.calls[0]["dialog_id"] == "observer-dialog-fixed"
    assert manager.calls[0]["attachments"] is None
    assert "TJeevesCapability" not in manager.calls[0]["text"]
    assert "<observer_data>" in manager.calls[0]["text"]
    duplicate = client.post("/v1/observer/review", json=_payload())
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert len(manager.calls) == 1


def test_observer_health_is_read_only_and_reports_restricted_capabilities(observer_app):
    client, manager = observer_app
    response = client.get("/v1/observer/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["execution_tools_enabled"] is False
    assert body["local_tool_registry_attached"] is False
    assert len(body["capability_types"]) == 2
    assert manager.calls == []
    assert manager.dialog_calls == []


def test_observer_route_rejects_client_tool_injection_before_manager_call(observer_app):
    client, manager = observer_app
    response = client.post("/v1/observer/review", json=_payload(tools=[{"name": "shell"}]))
    assert response.status_code == 400
    assert manager.calls == []
    assert manager.dialog_calls == []


def test_observer_route_uses_existing_gateway_bearer_auth(observer_app, monkeypatch):
    client, manager = observer_app
    monkeypatch.setenv("ALICE_API_KEY", "observer-test-key")
    denied = client.post("/v1/observer/review", json=_payload())
    assert denied.status_code == 401
    allowed = client.post(
        "/v1/observer/review",
        json=_payload(),
        headers={"Authorization": "Bearer observer-test-key"},
    )
    assert allowed.status_code == 200
    assert len(manager.calls) == 1


def test_observer_only_server_exposes_exactly_two_routes(monkeypatch):
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    monkeypatch.delenv("ALICE_TRUSTED_HOSTS", raising=False)

    class _DummyManager:
        def __init__(self):
            self.ws = SimpleNamespace(enable_api_mode=lambda: None)

    manager = _DummyManager()
    app, session_registry = asyncio.run(_build_observer_only_gateway(manager))
    try:
        paths = {route.path for route in app.router.routes}
        assert paths == {"/v1/observer/health", "/v1/observer/review"}
        with TestClient(app, base_url="http://127.0.0.1:8001") as client:
            assert client.get("/v1/observer/health").status_code == 200
            assert client.get("/v1/models").status_code == 404
            assert client.post("/v1/chat/completions", json={}).status_code == 404
            assert client.post("/chat", content="hello").status_code == 404
    finally:
        asyncio.run(session_registry.close())

