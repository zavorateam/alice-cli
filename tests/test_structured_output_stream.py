"""§4 stream: structured output validation для streaming (Chat + Responses).

Политика:
  - json_schema + strict:true → buffer, validate at finish.
    Chat: SSE error (no stop, no [DONE]) when invalid; one content delta + stop + [DONE] when valid.
    Responses: response.failed (no completed) when invalid; full events + completed when valid.
  - json_object → buffer, validate JSON syntax only.
  - json_schema + strict:false → no validation, real-time deltas.
  - no response_format/text.format → real-time deltas (regression).
"""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes


class _ScriptedSession:
    def __init__(self, texts):
        self._texts = list(texts)
        self.dialog_id = "d"
        self.session_id = "s"

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        for i, t in enumerate(self._texts):
            yield AliceTurnResponse(
                dialog_id="d", request_id="r",
                text=t, is_finished=(i == len(self._texts) - 1),
            )

    async def cancel_current(self):
        return None


class _Reg:
    def __init__(self, s): self._s = s
    async def acquire(self, sid): return self._s


def _client(texts):
    s = _ScriptedSession(texts)
    cat = ModelCatalog(manager_provider=lambda: None)
    cat.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, cat, _Reg(s))
    return TestClient(app), s


def _parse_chat_sse(text):
    out = []
    for line in text.split("\n\n"):
        line = line.strip()
        if line.startswith("data: "):
            payload = line[len("data: "):].strip()
            if payload == "[DONE]":
                out.append("[DONE]")
            else:
                out.append(json.loads(payload))
    return out


def _parse_responses_sse(text):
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


SCHEMA = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}

CHAT_RF_STRICT = {
    "type": "json_schema",
    "json_schema": {"name": "X", "schema": SCHEMA, "strict": True},
}
CHAT_RF_NON_STRICT = {
    "type": "json_schema",
    "json_schema": {"name": "X", "schema": SCHEMA, "strict": False},
}
RESPONSES_TF_STRICT = {
    "format": {"type": "json_schema", "name": "X",
               "schema": SCHEMA, "strict": True},
}


# ---------------- Chat ----------------

def test_chat_stream_strict_valid_buffered():
    client, _ = _client(['{"city": "Moscow"}'])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "gimme json"}],
        "stream": True,
        "response_format": CHAT_RF_STRICT,
    })
    assert r.status_code == 200
    events = _parse_chat_sse(r.text)
    assert "[DONE]" in events
    contents = []
    for e in events:
        if e == "[DONE]":
            continue
        for ch in (e.get("choices") or []):
            d = ch.get("delta") or {}
            if d.get("content"):
                contents.append(d["content"])
    assert "".join(contents) == '{"city": "Moscow"}'
    finishes = [ch["finish_reason"] for e in events if e != "[DONE]"
                for ch in (e.get("choices") or []) if ch.get("finish_reason")]
    assert finishes == ["stop"]
    assert not any(isinstance(e, dict) and "error" in e for e in events)


def test_chat_stream_strict_invalid_fails():
    client, _ = _client(['{"city": 42}'])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "gimme json"}],
        "stream": True,
        "response_format": CHAT_RF_STRICT,
    })
    assert r.status_code == 200
    events = _parse_chat_sse(r.text)
    errs = [e for e in events if isinstance(e, dict) and "error" in e]
    assert errs, f"no error: {events}"
    assert errs[0]["error"]["code"] == "structured_output_invalid"
    for e in events:
        if e == "[DONE]":
            continue
        for ch in (e.get("choices") or []):
            assert ch.get("finish_reason") != "stop"
    assert "[DONE]" not in events


def test_chat_stream_json_object_invalid_syntax_fails():
    client, _ = _client(['not json at all'])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "json"}],
        "stream": True,
        "response_format": {"type": "json_object"},
    })
    events = _parse_chat_sse(r.text)
    errs = [e for e in events if isinstance(e, dict) and "error" in e]
    assert errs
    assert "[DONE]" not in events


def test_chat_stream_strict_false_realtime():
    client, _ = _client(["Hello", "Hello world"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "x"}],
        "stream": True,
        "response_format": CHAT_RF_NON_STRICT,
    })
    events = _parse_chat_sse(r.text)
    contents = []
    for e in events:
        if e == "[DONE]":
            continue
        for ch in (e.get("choices") or []):
            d = ch.get("delta") or {}
            if d.get("content"):
                contents.append(d["content"])
    assert contents == ["Hello", " world"]
    assert "[DONE]" in events


def test_chat_stream_no_response_format_realtime():
    client, _ = _client(["Hel", "Hello"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    events = _parse_chat_sse(r.text)
    contents = []
    for e in events:
        if e == "[DONE]":
            continue
        for ch in (e.get("choices") or []):
            d = ch.get("delta") or {}
            if d.get("content"):
                contents.append(d["content"])
    assert contents == ["Hel", "lo"]
    assert "[DONE]" in events


# ---------------- Responses ----------------

def test_responses_stream_strict_valid():
    client, _ = _client(['{"city": "Moscow"}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "x",
        "stream": True,
        "text": RESPONSES_TF_STRICT,
    })
    assert r.status_code == 200
    events = _parse_responses_sse(r.text)
    types = [t for t, _ in events]
    assert "response.failed" not in types
    assert "response.completed" in types
    done = [d for t, d in events if t == "response.output_text.done"][0]
    assert done["text"] == '{"city": "Moscow"}'


def test_responses_stream_strict_invalid_fails():
    client, _ = _client(['{"city": 42}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "x",
        "stream": True,
        "text": RESPONSES_TF_STRICT,
    })
    assert r.status_code == 200
    events = _parse_responses_sse(r.text)
    types = [t for t, _ in events]
    assert "response.failed" in types
    assert "response.completed" not in types
    failed = [d for t, d in events if t == "response.failed"][0]
    assert failed["response"]["error"]["code"] == "structured_output_invalid"


def test_responses_stream_json_object_invalid_syntax_fails():
    client, _ = _client(['not json'])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "x",
        "stream": True,
        "text": {"format": {"type": "json_object"}},
    })
    events = _parse_responses_sse(r.text)
    types = [t for t, _ in events]
    assert "response.failed" in types


def test_responses_stream_no_format_realtime():
    client, _ = _client(["Hel", "Hello"])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "x",
        "stream": True,
    })
    events = _parse_responses_sse(r.text)
    deltas = [d["delta"] for t, d in events if t == "response.output_text.delta"]
    assert deltas == ["Hel", "lo"]
    assert any(t == "response.completed" for t, _ in events)
