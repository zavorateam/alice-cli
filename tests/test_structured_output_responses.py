"""§4: Responses — серверная валидация text.format (non-stream)."""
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
    "properties": {"temp": {"type": "integer"}},
    "required": ["temp"],
    "additionalProperties": False,
}


def _text_format(strict=True):
    return {"format": {"type": "json_schema", "name": "w",
                       "schema": SCHEMA, "strict": strict}}


def test_valid_json_passes():
    client, _ = _client(['{"temp": 5}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(),
    })
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["status"] == "completed"
    assert body["output"][0]["content"][0]["text"] == '{"temp": 5}'


def test_invalid_json_retry_then_fail():
    client, session = _client(["not json", "not json"])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(),
    })
    assert r.status_code == 422, r.text[:300]
    assert r.json()["error"]["type"] == "structured_output_invalid"
    assert len(session.prompts) == 2


def test_invalid_json_retry_then_success():
    client, session = _client(["not json", '{"temp": 7}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(),
    })
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["status"] == "completed"
    assert '{"temp": 7}' in body["output"][0]["content"][0]["text"]
    assert len(session.prompts) == 2
    assert "[RETRY:" in session.prompts[1]


def test_missing_required_fails():
    client, _ = _client(["{}", "{}"])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(),
    })
    assert r.status_code == 422


def test_wrong_type_fails():
    client, _ = _client(['{"temp": "hot"}', '{"temp": "hot"}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(),
    })
    assert r.status_code == 422


def test_additional_property_fails():
    client, _ = _client(['{"temp": 5, "extra": 1}', '{"temp": 5, "extra": 1}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(),
    })
    assert r.status_code == 422


def test_strict_false_no_validation():
    client, session = _client(["plain text"])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": _text_format(strict=False),
    })
    assert r.status_code == 200
    assert len(session.prompts) == 1


def test_json_object_syntax_only():
    client, _ = _client(['{"anything": "goes"}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": {"format": {"type": "json_object"}},
    })
    assert r.status_code == 200


def test_json_object_invalid_syntax_fails():
    client, _ = _client(["not json", "still not json"])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "text": {"format": {"type": "json_object"}},
    })
    assert r.status_code == 422
