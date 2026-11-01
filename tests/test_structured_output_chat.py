"""§4: Chat Completions — серверная валидация response_format (non-stream)."""
import json
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes


class _ScriptedSession:
    dialog_id = "d"
    session_id = "s"
    def __init__(self, texts):
        self._texts = list(texts)
        self.prompts = []
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        self.prompts.append(prompt)
        text = self._texts.pop(0) if self._texts else ""
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text=text, is_finished=True)
    async def cancel_current(self):
        return None


class _Reg:
    def __init__(self, s): self._s = s
    async def acquire(self, sid): return self._s


def _client(texts):
    s = _ScriptedSession(texts)
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, _Reg(s))
    return TestClient(app), s


SCHEMA = {
    "type": "object",
    "properties": {
        "city": {"type": "string"},
        "units": {"type": "string", "enum": ["c", "f"]},
        "days": {"type": "integer", "minimum": 1, "maximum": 14},
    },
    "required": ["city"],
    "additionalProperties": False,
}


def _schema_format(strict=True):
    return {"type": "json_schema",
            "json_schema": {"name": "weather", "schema": SCHEMA, "strict": strict}}


# --- json_schema strict=true ---

def test_valid_json_passes():
    client, _ = _client(['{"city": "Moscow", "units": "c"}'])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 200, r.text[:300]
    assert r.json()["choices"][0]["message"]["content"] == '{"city": "Moscow", "units": "c"}'


def test_invalid_json_retry_then_fail():
    client, session = _client([
        '{"city": "M"}',  # initial valid? actually valid... use bad
        'not json at all',
        'not json at all',
    ])
    # Reconstruct with truly invalid first
    client, session = _client([
        'oops not json',
        'oops not json again',
    ])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 422, r.text[:300]
    body = r.json()
    assert body["error"]["type"] == "structured_output_invalid"
    # retry actually fired
    assert len(session.prompts) == 2


def test_invalid_json_retry_then_success():
    client, session = _client([
        'oops not json',
        '{"city": "M"}',
    ])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 200, r.text[:300]
    assert r.json()["choices"][0]["message"]["content"] == '{"city": "M"}'
    assert len(session.prompts) == 2
    assert "[RETRY:" in session.prompts[1]


def test_missing_required_field_fails():
    client, _ = _client([
        '{"units": "c"}',
        '{"units": "c"}',
    ])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 422
    assert "structured_output_invalid" in r.text


def test_wrong_type_fails():
    client, _ = _client([
        '{"city": 42}',
        '{"city": 42}',
    ])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 422


def test_enum_violation_fails():
    client, _ = _client([
        '{"city": "M", "units": "k"}',
        '{"city": "M", "units": "k"}',
    ])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 422


def test_additional_properties_fails():
    client, _ = _client([
        '{"city": "M", "extra": "x"}',
        '{"city": "M", "extra": "x"}',
    ])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 422


def test_empty_response_fails():
    client, _ = _client(["", ""])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(),
    })
    assert r.status_code == 422


# --- json_object ---

def test_json_object_valid_passes():
    client, _ = _client(['{"ok": true}'])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "j?"}],
        "response_format": {"type": "json_object"},
    })
    assert r.status_code == 200


def test_json_object_invalid_syntax_fails():
    client, _ = _client(["not json", "not json"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "j?"}],
        "response_format": {"type": "json_object"},
    })
    assert r.status_code == 422
    assert "structured_output_invalid" in r.text


# --- strict=false: no validation, only prompt ---

def test_strict_false_no_validation():
    client, session = _client(["plain text not json"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "w?"}],
        "response_format": _schema_format(strict=False),
    })
    assert r.status_code == 200, r.text[:300]
    # no retry happened
    assert len(session.prompts) == 1
    # but prompt got the schema instruction
    assert "Schema" in session.prompts[0]


# --- invalid response_format type ---

def test_unknown_response_format_type_400():
    client, _ = _client([])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "response_format": {"type": "xml"},
    })
    assert r.status_code == 400
