"""Регрессия continuation после tool_calls у base/pro (§live-баг Lead).

Было: role="tool" без name → `<tool_result id=... name=>`, уже выполненные
assistant.tool_calls рендерились как <tool_call> (инструкция вызвать снова),
и Алиса либо зацикливала вызов, либо отвечала мусором.

Стало:
  - имя инструмента берётся из assistant.tool_calls по tool_call_id;
  - выполненные вызовы — история (<assistant_tool_calls>/<already_called>),
    а не приглашение вызвать заново;
  - в prompt continuation последней строкой идёт [ПРОДОЛЖЕНИЕ] с требованием
    финального ответа без <tool_call>.
"""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, _flatten_messages, attach_openai_routes

TOOLS = [{
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run shell command on user's machine",
        "parameters": {"type": "object",
                       "properties": {"command": {"type": "string"}},
                       "required": ["command"]},
    },
}]


class _FakeSession:
    def __init__(self, scripted):
        self.scripted = list(scripted)
        self.prompts = []

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        self.prompts.append(prompt)
        text = self.scripted.pop(0) if self.scripted else ""
        yield AliceTurnResponse(dialog_id="d", request_id="r", text=text,
                                is_finished=True)

    async def cancel_current(self):
        return None


class _FakeRegistry:
    def __init__(self, session):
        self.session = session

    async def acquire(self, sid):
        return self.session


def _client(session):
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, _FakeRegistry(session))
    return TestClient(app)


def _continuation_history():
    tc = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "bash",
                     "arguments": json.dumps({"command": "date"})},
    }
    return {
        "model": "alice-base",
        "messages": [
            {"role": "user", "content": "Узнай дату командой date через bash."},
            {"role": "assistant", "content": None, "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": "call_1",
             "content": "Fri Nov 27 17:45:00 MSK 2026"},
        ],
        "tools": TOOLS,
    }


def test_flatten_maps_tool_name_from_assistant_calls():
    body = _continuation_history()
    flat = _flatten_messages(body["messages"])
    assert '<tool_result tool="bash" id="call_1">' in flat
    assert "Fri Nov 27 17:45:00 MSK 2026" in flat
    # Выполненный вызов не выглядит как инструкция вызвать его снова.
    assert "<tool_call>" not in flat
    assert "<already_called" in flat


def test_continuation_prompt_has_directive_and_tool_name():
    session = _FakeSession(["Дата: Fri Nov 27 17:45:00 MSK 2026"])
    client = _client(session)
    r = client.post("/v1/chat/completions", json=_continuation_history())
    assert r.status_code == 200, r.text[:500]
    body = r.json()
    assert body["choices"][0]["finish_reason"] == "stop"
    content = body["choices"][0]["message"]["content"]
    assert "Fri Nov 27 17:45:00 MSK 2026" in content
    assert "<tool_call>" not in content
    prompt = session.prompts[0]
    assert '<tool_result tool="bash" id="call_1">' in prompt
    assert "[ПРОДОЛЖЕНИЕ]" in prompt
    assert prompt.rstrip().endswith(
        "Не повторяй тот же вызов без необходимости."
    )


def test_continuation_required_asks_next_call_not_final_answer():
    session = _FakeSession([
        '<tool_call>{"tool": "bash", "args": {"command": "pwd"}}</tool_call>',
    ])
    client = _client(session)
    body = _continuation_history()
    body["tool_choice"] = "required"
    r = client.post("/v1/chat/completions", json=body)
    assert r.status_code == 200, r.text[:500]
    assert r.json()["choices"][0]["finish_reason"] == "tool_calls"
    prompt = session.prompts[0]
    assert "[ПРОДОЛЖЕНИЕ]" in prompt
    assert "Верни следующий вызов инструмента" in prompt


def test_full_base_cycle_tool_call_then_final_answer_live_style():
    """Первый ход — tool_call, второй — финальный текст, без повторного вызова."""
    session = _FakeSession([
        '<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>',
        "Дата на машине: Fri Nov 27 17:45:00 MSK 2026.",
    ])
    client = _client(session)

    first = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user",
                      "content": "Узнай дату командой date через bash."}],
        "tools": TOOLS,
    }).json()
    assert first["choices"][0]["finish_reason"] == "tool_calls"
    call = first["choices"][0]["message"]["tool_calls"][0]

    second = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [
            {"role": "user",
             "content": "Узнай дату командой date через bash."},
            {"role": "assistant", "content": None,
             "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"],
             "content": "Fri Nov 27 17:45:00 MSK 2026"},
        ],
        "tools": TOOLS,
    }).json()
    msg = second["choices"][0]["message"]
    assert second["choices"][0]["finish_reason"] == "stop"
    assert "Fri Nov 27 17:45:00 MSK 2026" in msg["content"]
    assert "<tool_call>" not in msg["content"]
    assert msg.get("tool_calls") is None