"""§2: sequence_number на каждом SSE-событии + полноценный response.failed.

Парсим весь SSE-поток /v1/responses как клиент, проверяем:
  - каждое событие имеет sequence_number;
  - sequence_number = [0, 1, 2, ...] без пропусков и повторений;
  - response.failed содержит полноценный объект response со status="failed",
    error={code, message}, output и incomplete_details.
"""
import json
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes


class _OkSession:
    dialog_id = "d"
    session_id = "s"
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        # 3 chunk-а как накопительные снимки
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="Hel", is_finished=False)
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="Hello", is_finished=False)
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="Hello world", is_finished=True)
    async def cancel_current(self):
        return None


class _ErrSession:
    dialog_id = "d"
    session_id = "s"
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="", is_finished=True,
                                error="boom from upstream")
    async def cancel_current(self):
        return None


class _ConflictSession:
    dialog_id = "d"
    session_id = "s"
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from tools.manager import SessionConflictError
        raise SessionConflictError("session busy")
        # unreachable
        yield  # pragma: no cover
    async def cancel_current(self):
        return None


class _Reg:
    def __init__(self, s): self._s = s
    async def acquire(self, sid): return self._s


def _client(session):
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, _Reg(session))
    return TestClient(app)


def _parse_sse(text):
    """Parse SSE into [(event_type, data_dict), ...]."""
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        evt_type = None
        data = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                evt_type = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if evt_type and data is not None:
            events.append((evt_type, data))
    return events


def test_success_stream_has_sequence_number():
    client = _client(_OkSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    assert r.status_code == 200
    events = _parse_sse(r.text)
    assert events, "нет SSE-событий"
    seqs = [d.get("sequence_number") for _, d in events]
    assert all(s is not None for s in seqs), f"есть события без sequence_number: {seqs}"
    assert seqs == list(range(len(seqs))), (
        f"sequence_number не 0-based монотонный: {seqs}"
    )


def test_success_stream_includes_all_expected_event_types():
    client = _client(_OkSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    types = [t for t, _ in _parse_sse(r.text)]
    for expected in (
        "response.created",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.output_item.done",
        "response.completed",
    ):
        assert expected in types, f"нет события {expected!r}, got {types}"


def test_completed_response_has_full_structure():
    client = _client(_OkSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    events = _parse_sse(r.text)
    completed = [d for t, d in events if t == "response.completed"][0]
    resp = completed["response"]
    for field in ("id", "object", "created_at", "status", "model",
                  "output", "error", "incomplete_details", "usage"):
        assert field in resp, f"в completed.response нет {field!r}"
    assert resp["object"] == "response"
    assert resp["status"] == "completed"
    assert resp["error"] is None
    assert resp["incomplete_details"] is None
    assert resp["usage"] is None
    # output заполнен и содержит message с output_text
    assert isinstance(resp["output"], list) and resp["output"]
    msg = resp["output"][0]
    assert msg["type"] == "message"
    assert msg["content"][0]["type"] == "output_text"
    assert msg["content"][0]["text"] == "Hello world"


def test_failed_stream_has_sequence_number():
    client = _client(_ErrSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    events = _parse_sse(r.text)
    seqs = [d.get("sequence_number") for _, d in events]
    assert seqs == list(range(len(seqs))), f"sequence_number: {seqs}"
    types = [t for t, _ in events]
    assert "response.failed" in types
    assert "response.completed" not in types


def test_failed_has_full_response_object():
    client = _client(_ErrSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    events = _parse_sse(r.text)
    failed = [d for t, d in events if t == "response.failed"][0]
    assert "response" in failed, f"response.failed без объекта response: {failed}"
    resp = failed["response"]
    for field in ("id", "object", "created_at", "status", "model",
                  "output", "error", "incomplete_details", "usage"):
        assert field in resp, f"в failed.response нет {field!r}"
    assert resp["object"] == "response"
    assert resp["status"] == "failed"
    assert isinstance(resp["error"], dict)
    assert "code" in resp["error"]
    assert "message" in resp["error"]
    assert resp["error"]["code"] == "upstream_error"
    assert resp["incomplete_details"] is None
    assert resp["usage"] is None
    assert resp["output"] == []


def test_failed_session_conflict_full_structure():
    client = _client(_ConflictSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "stream": True,
    })
    events = _parse_sse(r.text)
    failed = [d for t, d in events if t == "response.failed"][0]
    resp = failed["response"]
    assert resp["status"] == "failed"
    assert resp["error"]["code"] == "session_conflict"


def test_tool_arguments_invalid_uses_new_failed_structure():
    """tool_arguments_invalid → response.failed с code="tool_arguments_invalid"."""
    class _BadArgsSession:
        dialog_id = "d"
        session_id = "s"
        async def send_message(self, prompt, agent_id="pro", is_suggest=False):
            from agents.base import AliceTurnResponse
            yield AliceTurnResponse(
                dialog_id="d", request_id="r",
                text='<tool_call>{"tool": "w", "args": {"units": "k"}}</tool_call>',
                is_finished=True,
            )
        async def cancel_current(self):
            return None

    client = _client(_BadArgsSession())
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "w",
        "stream": True,
        "tools": [{"type": "function", "name": "w",
                   "strict": False,
                   "parameters": {"type": "object",
                                  "properties": {"units": {"type": "string", "enum": ["c", "f"]}},
                                  "required": ["units"]}}],
    })
    events = _parse_sse(r.text)
    failed = [d for t, d in events if t == "response.failed"][0]
    assert failed["response"]["status"] == "failed"
    assert failed["response"]["error"]["code"] == "tool_arguments_invalid"
