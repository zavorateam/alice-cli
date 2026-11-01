"""§5: previous_response_id должен продолжать ту же ChatSession.

Регрессия: response_store.put(response_id, ..., session_id) сохранял
исходный session_id (может быть None), а SessionRegistry.acquire(None)
создавал сессию с UUID. В итоге previous_response_id после ответа без
X-Alice-Session-ID создавал новый ChatSession для того же dialog_id.
"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes


class _TrackedSession:
    def __init__(self, sid):
        self.session_id = sid
        self.dialog_id = None
        self.prompts = []
        self._replies = iter(["first", "second", "third"])

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        self.prompts.append(prompt)
        text = next(self._replies, "")
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text=text, is_finished=True)

    async def cancel_current(self):
        return None


class _TrackedRegistry:
    def __init__(self):
        self._sessions = {}
        self.create_count = 0

    async def acquire(self, sid):
        actual = sid if sid is not None else f"auto-{self.create_count}"
        if actual not in self._sessions:
            self.create_count += 1
            self._sessions[actual] = _TrackedSession(actual)
        return self._sessions[actual]


def _client():
    reg = _TrackedRegistry()
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, reg)
    return TestClient(app), reg


def test_previous_response_reuses_same_session_after_none():
    client, reg = _client()
    r1 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "store": True,
    })
    assert r1.status_code == 200, r1.text[:300]
    rid = r1.json()["id"]
    assert reg.create_count == 1

    r2 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "next",
        "previous_response_id": rid,
    })
    assert r2.status_code == 200, r2.text[:300]
    assert reg.create_count == 1, (
        f"previous_response_id создал новую сессию: create_count={reg.create_count}"
    )
    assert list(reg._sessions.keys()) == ["auto-0"]


def test_previous_response_reuses_same_session_with_explicit_sid():
    client, reg = _client()
    r1 = client.post("/v1/responses",
                     headers={"X-Alice-Session-ID": "S1"},
                     json={"model": "alice-base", "input": "hi", "store": True})
    assert r1.status_code == 200
    rid = r1.json()["id"]

    r2 = client.post("/v1/responses",
                     headers={"X-Alice-Session-ID": "S1"},
                     json={"model": "alice-base", "input": "next",
                           "previous_response_id": rid})
    assert r2.status_code == 200
    assert reg.create_count == 1


def test_previous_response_wrong_session_403():
    client, _ = _client()
    r1 = client.post("/v1/responses",
                     headers={"X-Alice-Session-ID": "S-A"},
                     json={"model": "alice-base", "input": "hi", "store": True})
    rid = r1.json()["id"]

    r2 = client.post("/v1/responses",
                     headers={"X-Alice-Session-ID": "S-B"},
                     json={"model": "alice-base", "input": "steal",
                           "previous_response_id": rid})
    assert r2.status_code == 403
    assert r2.json()["error"]["type"] == "previous_response_not_owned"
