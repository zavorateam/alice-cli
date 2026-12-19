"""E2E: настоящая сборка gateway в одном FastAPI-приложении.

Собираем приложение ровно так, как это делает ``alice_server.main_async``
(ALICE_HTTP mode):
    app = create_curl_http_app(manager)          # реальный /chat, host-guard
    catalog = ModelCatalog(manager_provider=...)
    registry = SessionRegistry(manager_factory=...)   # реальные ChatSession
    attach_openai_routes(app, catalog, registry)      # /v1/models, /v1/chat/completions

Единственная подмена — транспорт Алисы (нет сети): ``_EchoManager`` —
менеджер-заглушка, отдающий детерминированный ``echo:<prompt>``. Всё
остальное (HTTP, middleware, маршруты, catalog, SessionRegistry, ChatSession,
валидация модели, SSE) — настоящий код.

Если задан ``ALICE_LIVE=1`` — есть отдельный тест с реальным
AliceAgentManager и живым v1-запросом; без флага он skip-ается с явной
причиной.
"""
from __future__ import annotations

import json as _json

import httpx
import pytest
from fastapi.testclient import TestClient

from alice_server import create_curl_http_app
from agents.base import AliceTurnResponse
from tests.live_support import require_live
from tools.gateway import ModelCatalog, attach_openai_routes
from tools.manager import SessionRegistry

# В TestClient Host по умолчанию "testserver"; host-guard в
# create_curl_http_app пускает его только в тестовом режиме. Задаём
# валидный loopback-Host, чтобы не зависеть от PYTEST_CURRENT_TEST.
_BASE = "http://127.0.0.1:8000"

pytestmark = pytest.mark.e2e


class _EchoManager:
    """Минимальный AliceAgentManager: только то, что нужно gateway.

    Сеть не используется. Возвращает тот же структурированный промпт,
    который gateway отправил «Алисе», с префиксом ``echo:`` — так видно,
    что задача реально дошла до менеджера и ответ вернулся через настоящий
    ChatSession/gateway.
    """

    def __init__(self):
        self.active_dialog_id = None
        self.known_dialogs = set()
        self.ephemeral_dialogs = set()
        self.rpc = None
        self.ws = type("_Ws", (), {"enable_api_mode": lambda self: None})()
        self.calls = []

    async def create_new_dialog(self, agent_id=None, is_ephemeral=False):
        self.active_dialog_id = "dialog-e2e"
        self.known_dialogs.add(self.active_dialog_id)
        return self.active_dialog_id

    async def send_message(self, text, agent_id="pro", dialog_id=None, is_suggest=False):
        self.calls.append({"text": text, "agent_id": agent_id, "dialog_id": dialog_id})
        yield AliceTurnResponse(
            dialog_id=dialog_id or self.active_dialog_id,
            request_id="r1",
            text=f"echo:{text}",
            is_finished=True,
        )

    async def shutdown(self):
        return None


class _Capture:
    """Сохраняет manager для ассертов после каждого теста."""

    def __init__(self):
        self.manager = _EchoManager()
        self.catalog = ModelCatalog(manager_provider=lambda: self.manager)
        async def _factory():
            return self.manager
        self.registry = SessionRegistry(manager_factory=_factory)
        self.catalog.set_status("alice-base", "available")
        self.app = create_curl_http_app(self.manager)
        attach_openai_routes(self.app, self.catalog, self.registry)

    def client(self):
        return TestClient(self.app, base_url=_BASE)


@pytest.fixture
def app_ctx(monkeypatch):
    # Ключ задаётся в окружении CI/пользователя — аутентификация здесь не
    # предмет теста (кроме отдельного test_gateway_requires_api_key...).
    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    monkeypatch.delenv("ALICE_TRUSTED_HOSTS", raising=False)
    ctx = _Capture()
    with ctx.client() as c:
        ctx.http = c
        yield ctx


# ---------------------------------------------------------------------------
# Offline: реальный app + реальный HTTP через TestClient
# ---------------------------------------------------------------------------

def test_models_endpoint_returns_catalog(app_ctx):
    r = app_ctx.http.get("/v1/models")
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:300]}"
    body = r.json()
    assert body["object"] == "list"
    ids = [m["id"] for m in body["data"]]
    # Каталог — весь, с честным статусом, а не только "доступные".
    for expected in ("alice-base", "alice-pro", "alice-expert"):
        assert expected in ids, f"в каталоге нет {expected}: {ids}"
    base = next(m for m in body["data"] if m["id"] == "alice-base")
    assert base["object"] == "model"
    assert base["owned_by"] == "alice-cli"
    assert base["alice"]["status"] == "available"
    assert base["alice"]["agent_id"] == "base"


def test_models_diagnostics_and_model_detail(app_ctx):
    r = app_ctx.http.get("/v1/models/diagnostics")
    assert r.status_code == 200, r.text[:300]
    assert any(m["model_id"] == "alice-base" for m in r.json()["data"])

    r = app_ctx.http.get("/v1/models/alice-base")
    assert r.status_code == 200, r.text[:300]
    detail = r.json()
    assert detail["id"] == "alice-base"
    assert detail["alice"]["status"] == "available"

    r = app_ctx.http.get("/v1/models/no-such-model")
    assert r.status_code == 404


def test_chat_completions_goes_through_real_session(app_ctx):
    r = app_ctx.http.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:500]}"
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "alice-base"
    assert body["id"].startswith("chatcmpl-")
    choice = body["choices"][0]
    assert choice["finish_reason"] == "stop"
    content = choice["message"]["content"]
    # Gateway передаёт Алисе структурированный промпт и получает ответ
    # через настоящий ChatSession (manager.create_new_dialog вызван).
    assert content.startswith("echo:")
    assert "<user_query>" in content and "hi" in content
    # Реальный менеджер получил ровно один message с правильным агентом.
    assert len(app_ctx.manager.calls) == 1
    assert app_ctx.manager.calls[0]["agent_id"] == "base"
    assert app_ctx.manager.calls[0]["dialog_id"] == "dialog-e2e"
    assert "<user_query>" in app_ctx.manager.calls[0]["text"]


def test_chat_completions_stream_sse(app_ctx):
    r = app_ctx.http.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:500]}"
    chunks = [ln for ln in r.text.split("\n\n") if ln.startswith("data: ")]
    assert chunks and chunks[-1].strip() == "data: [DONE]"
    deltas = []
    for ln in chunks[:-1]:
        obj = _json.loads(ln[len("data: "):])
        assert obj["object"] == "chat.completion.chunk"
        d = obj["choices"][0]["delta"]
        if "content" in d and d["content"]:
            deltas.append(d["content"])
    text = "".join(deltas)
    assert text.startswith("echo:")
    assert "<user_query>" in text and "hi" in text


def test_old_chat_endpoint_still_works(app_ctx):
    r = app_ctx.http.post("/chat", content="hello")
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:300]}"
    assert r.text.strip() == "echo:hello"
    # /chat идёт через тот же менеджер (без ChatSession — напрямую).
    assert app_ctx.manager.calls[-1]["text"] == "hello"


def test_unknown_model_404_and_invalid_request_400(app_ctx):
    r = app_ctx.http.post("/v1/chat/completions", json={
        "model": "alice-unknown",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 404, r.text[:300]
    assert r.json()["error"]["type"] == "invalid_request_error"

    r = app_ctx.http.post("/v1/chat/completions", json={
        "model": "alice-base", "messages": [],
    })
    assert r.status_code == 400, r.text[:300]
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_route_registry_no_conflict(app_ctx):
    """GET/POST /v1/* не должны перекрывать /chat."""
    paths = [(getattr(r, "path", None), tuple(getattr(r, "methods", None) or ()))
             for r in app_ctx.app.router.routes]
    chat_paths = [p for p, m in paths if p == "/chat"]
    v1_paths = [p for p, m in paths if p and p.startswith("/v1/")]
    assert "/chat" in chat_paths
    assert "/v1/chat/completions" in v1_paths
    assert "/v1/models" in v1_paths
    assert "/v1/models/diagnostics" in v1_paths


def test_gateway_requires_api_key_when_configured(app_ctx, monkeypatch):
    """ALICE_API_KEY защищает и /chat, и /v1/* — middleware настоящий."""
    monkeypatch.setenv("ALICE_API_KEY", "s3cret-key")
    r = app_ctx.http.get("/v1/models")
    assert r.status_code == 401, r.text[:300]
    assert r.json()["error"]["type"] == "invalid_request_error"

    r = app_ctx.http.post("/chat", content="hello")
    assert r.status_code == 401, r.text[:300]

    ok = app_ctx.http.get("/v1/models", headers={"Authorization": "Bearer s3cret-key"})
    assert ok.status_code == 200, ok.text[:300]


def test_foreign_host_is_rejected(app_ctx):
    """Host-guard create_curl_http_app реально работает и на /v1/*."""
    client = TestClient(app_ctx.app, base_url="http://evil.example")
    r = client.get("/v1/models")
    assert r.status_code == 400
    assert "Invalid host header" in r.text


# ---------------------------------------------------------------------------
# Live (реальная Алиса) — только по явному ALICE_LIVE=1
# ---------------------------------------------------------------------------

@pytest.mark.live
def test_live_chat_completion_end_to_end():
    """Настоящий AliceAgentManager + реальный gateway: ответ Алисы придёт.

    Запускается РЕАЛЬНЫЙ процесс ``alice_server.py --http`` (через
    ``gateway_server``), а не TestClient поверх manager'а из чужого loop:
    AliceAgentManager привязывает WebSocket к loop, в котором прошёл
    ``initialize()``, и при подмене loop HTTP-запрос висит до таймаута.

    Без ALICE_LIVE=1 пропускается с явной причиной (require_live).
    """
    require_live()

    from tests.live_support import gateway_server

    with gateway_server() as base_url:
        with httpx.Client(timeout=180.0) as client:
            r = client.post(f"{base_url}/v1/chat/completions", json={
                "model": "alice-pro",
                "messages": [{"role": "user", "content": "Ответь одним словом: ok"}],
            })
            assert r.status_code == 200, f"got {r.status_code}: {r.text[:500]}"
            body = r.json()
            assert body["object"] == "chat.completion"
            assert body["choices"][0]["message"]["content"].strip()
            assert body["choices"][0]["finish_reason"] == "stop"
