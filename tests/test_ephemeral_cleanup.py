"""§6: одноразовые сессии освобождаются после завершения запроса.

Покрывает:
  - Chat non-stream без X-Alice-Session-ID → сессия удалена, dialog удалён.
  - Chat stream (успех) без X-Alice-Session-ID → сессия удалена.
  - Chat с X-Alice-Session-ID → сессия сохранена.
  - Chat stream с ошибкой upstream → сессия освобождена (finally).
  - Responses store=True (default) без X-Alice-Session-ID → сессия жива
    (previous_response_id должен её найти).
  - Responses store=False → сессия освобождена.
  - Responses store=False + попытка previous_response_id → 400.
  - Две параллельные ephemeral-сессии — каждая освобождает себя.
  - SessionConflictError (активная сессия) не освобождает чужую.
"""
import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes
from tools.manager import ChatSession, SessionRegistry


class _CountingManager:
    """Fake manager: считает созданные/удалённые диалоги."""
    def __init__(self):
        self.active_dialog_id = "init"
        self._seq = 0
        self.created = []
        self.deleted = []

    async def create_new_dialog(self, agent_id="pro", is_ephemeral=False):
        self._seq += 1
        did = f"d-{self._seq}"
        self.created.append(did)
        self.active_dialog_id = did
        return did

    async def send_message(self, text, agent_id="pro", dialog_id=None, **kw):
        from agents.base import AliceTurnResponse
        yield AliceTurnResponse(dialog_id=dialog_id or self.active_dialog_id,
                                request_id="r", text=f"echo:{text}",
                                is_finished=True)

    async def _on_dialog_closed(self, dialog_id):
        pass

    @property
    def rpc(self):
        outer = self
        class _Rpc:
            async def delete_dialog(self, did):
                outer.deleted.append(did)
                return (200, "ok")
        return _Rpc()


def _setup():
    mgr = _CountingManager()

    async def factory():
        return mgr

    reg = SessionRegistry(manager_factory=factory)
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, reg)
    return TestClient(app), mgr, reg


def _ok_session():
    """Прямой ChatSession, чтобы SessionConflictError был реальным."""
    mgr = _CountingManager()
    return ChatSession("x", mgr), mgr


# ---------------- Chat ----------------

def test_chat_nonstream_ephemeral_cleanup():
    client, mgr, reg = _setup()
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200
    assert len(reg) == 0, f"ephemeral сессия не освобождена: {list(reg._sessions)}"
    assert mgr.created == mgr.deleted, (
        f"не все dialog удалены: created={mgr.created} deleted={mgr.deleted}"
    )


def test_chat_stream_ephemeral_cleanup():
    client, mgr, reg = _setup()
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert r.status_code == 200
    assert "data: [DONE]" in r.text
    assert len(reg) == 0
    assert mgr.created == mgr.deleted


def test_chat_explicit_sid_kept():
    from tools.gateway import _principal_session_id

    client, mgr, reg = _setup()
    r = client.post("/v1/chat/completions",
                    headers={"X-Alice-Session-ID": "sticky"},
                    json={"model": "alice-base",
                          "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert len(reg) == 1
    expected_session_id = _principal_session_id("local-loopback", "sticky")
    assert expected_session_id in reg._sessions
    assert "sticky" not in reg._sessions
    assert mgr.deleted == []  # сессия не тронута


def test_chat_stream_upstream_error_still_releases():
    """Ошибка upstream → Chat stream отдаёт SSE error → finally освобождает."""
    class _ErrSession:
        dialog_id = "d-err"
        session_id = "auto-err"
        _ephemeral_owner = True
        _active = 0
        def __init__(self):
            self.deleted = False
        async def send_message(self, prompt, agent_id="pro", is_suggest=False):
            from agents.base import AliceTurnResponse
            yield AliceTurnResponse(dialog_id="d-err", request_id="r",
                                    text="", is_finished=True,
                                    error="boom")
        async def cancel_current(self):
            return None
        async def release_if_ephemeral(self):
            self.deleted = True

    class _R:
        def __init__(self, s): self._s = s
        async def acquire(self, sid): return self._s

    s = _ErrSession()
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, _R(s))
    client = TestClient(app)
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert r.status_code == 200
    assert s.deleted, "upstream error не освободил ephemeral-сессию"


# ---------------- Responses ----------------

def test_responses_store_true_keeps_ephemeral():
    client, mgr, reg = _setup()
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
    })
    assert r.status_code == 200
    # сессия жива — previous_response_id должен её найти
    assert len(reg) == 1, "store=True не должен освобождать ephemeral-сессию"
    assert mgr.deleted == []


def test_responses_store_false_releases_ephemeral():
    client, mgr, reg = _setup()
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "store": False,
    })
    assert r.status_code == 200
    assert len(reg) == 0, "store=False должен освободить ephemeral-сессию"
    assert mgr.created == mgr.deleted


def test_responses_previous_response_continues_after_store_true():
    client, mgr, reg = _setup()
    r1 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
    })
    rid = r1.json()["id"]
    r2 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "next",
        "previous_response_id": rid,
    })
    assert r2.status_code == 200, r2.text[:300]
    # обе response ссылаются на одну сессию; она должна жить
    assert len(reg) == 1


def test_responses_stream_store_false_releases_ephemeral():
    """§6: Responses stream store=False освобождает ephemeral после завершения."""
    client, mgr, reg = _setup()
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True, "store": False,
    })
    assert r.status_code == 200
    assert "response.completed" in r.text
    assert len(reg) == 0, "Responses stream store=False не освободил ephemeral"
    assert mgr.created == mgr.deleted


def test_responses_stream_store_true_keeps_ephemeral():
    """§6: Responses stream store=True (default) сохраняет сессию."""
    client, mgr, reg = _setup()
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    assert r.status_code == 200
    assert len(reg) == 1, "store=True не должен освобождать ephemeral"


def test_responses_store_false_previous_response_not_found():
    client, mgr, reg = _setup()
    r1 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "store": False,
    })
    rid = r1.json()["id"]
    r2 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "next",
        "previous_response_id": rid,
    })
    assert r2.status_code == 400
    assert r2.json()["error"]["type"] == "previous_response_not_found"


# ---------------- concurrency + conflict ----------------

def test_two_parallel_ephemeral_sessions_each_released():
    client, mgr, reg = _setup()
    r1 = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "a"}],
    })
    r2 = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "b"}],
    })
    assert r1.status_code == 200 and r2.status_code == 200
    assert len(reg) == 0
    assert mgr.created == mgr.deleted


def test_active_session_not_released_on_conflict():
    """Прямой ChatSession: _active > 0 → release_if_ephemeral no-op."""
    mgr = _CountingManager()
    s = ChatSession("sid", mgr)
    s._ephemeral_owner = True
    s.dialog_id = "d-held"
    s._active = 1  # кто-то ещё держит
    asyncio.run(s.release_if_ephemeral())
    assert s.dialog_id == "d-held", "активная сессия не должна освобождаться"
    assert mgr.deleted == []


def test_stable_session_release_is_noop():
    mgr = _CountingManager()
    s = ChatSession("sid", mgr)
    s._ephemeral_owner = False
    s.dialog_id = "d-stable"
    asyncio.run(s.release_if_ephemeral())
    assert s.dialog_id == "d-stable"
    assert mgr.deleted == []
