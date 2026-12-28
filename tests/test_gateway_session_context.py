"""Стабильность Alice-диалога при повторяющемся runtime-context DSH (§3).

DSH повторяет блок "Current runtime context" в истории НА КАЖДОМ ходе. Старый
код сбрасывал диалог при любом вхождении подстроки — то есть на каждом шаге
tool-loop. Теперь сбрасываем только при смене отпечатка блока. Volatile
time-context (меняется каждую минуту) сброс НЕ вызывает.
"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.base import AliceTurnResponse
from tools.gateway import ModelCatalog, _principal_session_id, attach_openai_routes


def _session_key(session_id):
    return _principal_session_id("local-loopback", session_id)

RUNTIME_1 = ("Current runtime context. Snapshot 1.\n"
             "Current working directory: /Users/u/project")
RUNTIME_2 = ("Current runtime context. Snapshot 2.\n"
             "Current working directory: /Users/u/other")


class _FakeSession:
    def __init__(self):
        self.dialog_id = None
        self._ephemeral_owner = False
        self._active = 0
        self.prompts = []
        self.closed = 0
        self.sent = 0

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        self._active += 1
        try:
            self.sent += 1
            self.prompts.append(prompt)
            if self.dialog_id is None:
                self.dialog_id = "dialog-stable-1"
            yield AliceTurnResponse(
                dialog_id=self.dialog_id, request_id=f"r{self.sent}",
                text=f"reply-{self.sent}", is_finished=True,
            )
        finally:
            self._active -= 1

    async def close(self, delete_dialog=False):
        self.closed += 1
        self.dialog_id = None

    async def cancel_current(self):
        return None


class _FakeRegistry:
    def __init__(self):
        self.sessions = {}

    async def acquire(self, sid):
        key = sid or "auto"
        if key not in self.sessions:
            self.sessions[key] = _FakeSession()
        return self.sessions[key]


def _client():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    registry = _FakeRegistry()
    app = FastAPI()
    attach_openai_routes(app, catalog, registry)
    return TestClient(app), registry


def _post(client, runtime_text, time_text="time-1"):
    messages = [
        {"role": "user", "content": "посчитай что-нибудь"},
        {"role": "user", "content": runtime_text},
        {"role": "user", "content": f"Time sampled while preparing: {time_text}"},
    ]
    return client.post(
        "/v1/chat/completions",
        headers={"X-Alice-Session-ID": "dsh-session-1"},
        json={"model": "alice-base", "messages": messages},
    )


def test_repeated_runtime_context_keeps_single_dialog():
    client, registry = _client()
    for i in range(3):
        r = _post(client, RUNTIME_1, time_text=f"time-{i}")
        assert r.status_code == 200, r.text[:500]
    session = registry.sessions[_session_key("dsh-session-1")]
    assert session.sent == 3
    assert session.closed == 0, "одинаковый runtime-context не должен рвать диалог"
    assert session.dialog_id == "dialog-stable-1"
    # Первый ход — новый диалог, поэтому есть рамка; дальше — без неё.
    assert "<system_instructions>" in session.prompts[0]
    assert "<system_instructions>" not in session.prompts[1]
    assert "<system_instructions>" not in session.prompts[2]
    # Time-context менялся, но это не повод сбрасывать диалог.
    assert "time-0" in session.prompts[0]
    assert "time-2" in session.prompts[2]


def test_changed_runtime_context_resets_dialog():
    client, registry = _client()
    assert _post(client, RUNTIME_1).status_code == 200
    assert _post(client, RUNTIME_1).status_code == 200
    session = registry.sessions[_session_key("dsh-session-1")]
    assert session.closed == 0 and session.sent == 2

    r = _post(client, RUNTIME_2)
    assert r.status_code == 200
    assert session.closed == 1, "смена runtime-context должна закрыть диалог"
    assert session.sent == 3
    # После сброса это снова новый диалог → рамка снова в промпте.
    assert "<system_instructions>" in session.prompts[2]


def test_new_session_header_isolated_from_previous():
    client, registry = _client()
    _post(client, RUNTIME_1)
    r = client.post(
        "/v1/chat/completions",
        headers={"X-Alice-Session-ID": "dsh-session-2"},
        json={"model": "alice-base",
              "messages": [{"role": "user", "content": "другая задача"}]},
    )
    assert r.status_code == 200
    assert set(registry.sessions) == {
        _session_key("dsh-session-1"), _session_key("dsh-session-2")
    }
    assert registry.sessions[_session_key("dsh-session-2")].dialog_id == "dialog-stable-1"
    assert registry.sessions[_session_key("dsh-session-1")].dialog_id == "dialog-stable-1"

def test_persistent_session_sends_only_new_tail():
    """Клиент шлёт всю историю; в существующий Alice-диалог — только хвост.

    Раньше gateway каждый ход flatten'ил всю историю в тот же диалог — она
    дублировалась (риск блума/зацикливания tool-loop).
    """
    client, registry = _client()
    headers = {"X-Alice-Session-ID": "dsh-session-tail"}
    first = [
        {"role": "user", "content": "первый вопрос про диск"},
        {"role": "user", "content": RUNTIME_1},
    ]
    r = client.post("/v1/chat/completions", headers=headers,
                    json={"model": "alice-base", "messages": first})
    assert r.status_code == 200

    second = first + [
        {"role": "assistant", "content": "ответ"},
        {"role": "user", "content": "второй вопрос про память"},
    ]
    r = client.post("/v1/chat/completions", headers=headers,
                    json={"model": "alice-base", "messages": second})
    assert r.status_code == 200

    session = registry.sessions[_session_key("dsh-session-tail")]
    assert session.closed == 0
    assert len(session.prompts) == 2
    # Первый prompt содержит всю историю, второй — только новый хвост.
    assert "первый вопрос про диск" in session.prompts[0]
    assert "первый вопрос про диск" not in session.prompts[1]
    assert "второй вопрос про память" in session.prompts[1]


def test_missing_runtime_context_does_not_reset_dialog():
    """DSH может не приложить runtime-context к очередному сообщению.

    Отсутствие блока — не смена контекста. Раньше fingerprint=None сравнивался
    с сохранённым и диалог закрывался на каждом таком ходе; Алиса теряла
    предыдущий вызов и отвечала «контекст сброшен».
    """
    client, registry = _client()
    assert _post(client, RUNTIME_1).status_code == 200
    session = registry.sessions[_session_key("dsh-session-1")]
    assert session.closed == 0

    # Сообщение без runtime-context: диалог должен остаться.
    r = client.post(
        "/v1/chat/completions",
        headers={"X-Alice-Session-ID": "dsh-session-1"},
        json={"model": "alice-base",
              "messages": [{"role": "user", "content": "продолжай"}]},
    )
    assert r.status_code == 200
    assert session.closed == 0, "нет runtime-блока — не повод рвать диалог"
    assert session.sent == 2

    # Возврат того же runtime-блока тоже не должен рвать диалог.
    assert _post(client, RUNTIME_1).status_code == 200
    assert session.closed == 0
    assert session.sent == 3
