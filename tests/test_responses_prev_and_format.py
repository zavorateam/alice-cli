"""§5.4 previous_response_id + response_format."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes, ResponseStore


class _ScriptedSession:
    def __init__(self, texts):
        self._texts = list(texts)
        self.dialog_id = None
        self.prompts = []
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        self.prompts.append(prompt)
        text = self._texts.pop(0) if self._texts else ""
        yield AliceTurnResponse(dialog_id=self.dialog_id or "d",
                                request_id="r", text=text, is_finished=True)
    async def cancel_current(self):
        return None


class _Reg:
    def __init__(self, session):
        self._s = session
    async def acquire(self, sid):
        # real ChatSession always has session_id; sync the fake to match.
        # The §5 fix stores this value in ResponseStore so that
        # previous_response_id can continue the exact same ChatSession.
        self._s.session_id = sid or "auto-session"
        return self._s


def _client(texts):
    s = _ScriptedSession(texts)
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, _Reg(s))
    return TestClient(app), s


# ---------------- ResponseStore ----------------

def test_response_store_put_get_lru():
    store = ResponseStore(ttl_seconds=10, max_entries=2)
    store.put("r1", "d1", "alice-base", "s1")
    store.put("r2", "d2", "alice-base", "s2")
    assert store.get("r1")["dialog_id"] == "d1"
    # r1 теперь MRU; r2 — oldest
    store.put("r3", "d3", "alice-base", "s3")
    assert store.get("r2") is None, "r2 должен быть вытеснен (LRU)"
    assert store.get("r1") is not None
    assert store.get("r3") is not None


def test_response_store_ttl():
    import time
    store = ResponseStore(ttl_seconds=0.05)
    store.put("r1", "d1", "alice-base", "s1")
    assert store.get("r1") is not None
    time.sleep(0.1)
    assert store.get("r1") is None, "TTL не сработал"


# ---------------- previous_response_id ----------------

def test_previous_response_not_found():
    client, _ = _client([])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "previous_response_id": "resp_does_not_exist",
    })
    assert r.status_code == 400
    body = r.json()
    assert body["error"]["type"] == "previous_response_not_found"


def test_previous_response_id_continues_dialog():
    """После 1-го ответа передаём previous_response_id → тот же dialog_id."""
    client, session = _client(["first answer", "second answer"])

    r1 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "first",
        "store": True,
    })
    assert r1.status_code == 200
    rid = r1.json()["id"]
    assert rid.startswith("resp_")

    r2 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "second",
        "previous_response_id": rid,
    })
    assert r2.status_code == 200, r2.text[:400]


def test_store_false_no_save():
    client, _ = _client(["answer"])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "store": False,
    })
    assert r.status_code == 200
    rid = r.json()["id"]
    # Этого response_id в store нет — значит previous_response_id → 400
    r2 = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "previous_response_id": rid,
    })
    assert r2.status_code == 400
    assert r2.json()["error"]["type"] == "previous_response_not_found"


# ---------------- response_format ----------------

def test_response_format_text_no_op():
    client, session = _client(["x"])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "response_format": {"type": "text"},
    })
    assert r.status_code == 200
    assert "answer ONLY" not in session.prompts[0]


def test_response_format_json_object():
    client, session = _client(['{"ok": true}'])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "give json",
        "response_format": {"type": "json_object"},
    })
    assert r.status_code == 200
    assert "valid JSON" in session.prompts[0]


def test_response_format_json_schema():
    client, session = _client(['{"a": 1}'])
    schema = {"type": "object", "properties": {"a": {"type": "integer"}},
              "required": ["a"]}
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "give json",
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "X", "schema": schema, "strict": True},
        },
    })
    assert r.status_code == 200
    p = session.prompts[0]
    assert "Schema" in p
    assert '"type": "object"' in p
    assert "strictly valid" in p


def test_responses_text_format_description_is_preserved_in_prompt():
    client, session = _client(['{"ok": true}'])
    response = client.post("/v1/responses", json={
        "model": "alice-base", "input": "return json",
        "text": {"format": {
            "type": "json_schema", "schema": {"type": "object"},
            "description": "A result object with an ok flag.",
        }},
    })
    assert response.status_code == 200, response.text[:400]
    assert "Schema description: A result object with an ok flag." in session.prompts[0]


def test_response_format_unknown_type_400():
    client, _ = _client([])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "response_format": {"type": "xml"},
    })
    assert r.status_code == 400
    assert "not supported" in r.text


def test_response_format_json_schema_missing_schema():
    client, _ = _client([])
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "X"}},
    })
    assert r.status_code == 400
    assert "schema" in r.text.lower()


def test_responses_contract_fields_fail_before_catalog_or_session():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog_calls = []
    catalog.get_state = lambda model: catalog_calls.append(model)

    class CountingRegistry(_Reg):
        def __init__(self):
            super().__init__(_ScriptedSession(["unused"]))
            self.calls = 0

        async def acquire(self, sid):
            self.calls += 1
            return await super().acquire(sid)

    registry = CountingRegistry()
    app = FastAPI()
    attach_openai_routes(app, catalog, registry)
    client = TestClient(app)
    base = {"model": "alice-base", "input": "hi"}
    invalid_bodies = [
        {"metadata": "bad"}, {"metadata": []},
        {"metadata": {"session_id": 7}}, {"metadata": {"session_id": []}},
        {"metadata": {"session_id": "s", "tag": "ignored"}},
        {"stream": "false"}, {"stream": 1},
        {"store": "false"}, {"store": 0},
        {"parallel_tool_calls": "false"}, {"parallel_tool_calls": 1},
        {"tools": {}}, {"tools": ["not-an-object"]},
        {"tools": [{"type": "function", "function": []}]},
        {"tools": [{"type": "other"}]},
        {"previous_response_id": []}, {"instructions": 7},
        {"tool_choice": 1}, {"tool_choice": {"type": "function", "function": []}},
        {"input": [{"type": "message", "role": "function", "content": "bad"}]},
        {"text": {"format": {"type": "json_schema", "schema": {
            "type": "object",
        }, "strict": "false"}}},
        {"text": {"format": {"type": "json_schema", "schema": {
            "type": "object",
        }, "strict": 1}}},
        {"text": {"format": {"type": "json_schema", "schema": {
            "type": "object",
        }, "description": ["not a string"]}}},
        {"text": {"format": {"type": "json_schema", "schema": {
            "type": "SECRET_SENTINEL_INVALID_SCHEMA",
        }, "strict": True}}},
        {"tools": [{"type": "function", "name": "lookup",
                    "parameters": {"type": "object"}}]},
        {"tools": [{"type": "function", "name": "lookup",
                    "parameters": {"type": "object"}, "strict": True}]},
        {"tools": [{"type": "function", "name": "lookup",
                    "parameters": {"type": "object"}, "strict": "false"}]},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "parameters": {"type": "object"}, "strict": True,
        }}]},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "parameters": {"type": "object"}, "strict": 1,
        }}]},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "description": [], "strict": False,
            "parameters": {"type": "object"},
        }}]},
        {"text": {"verbosity": "high"}},
        {"stream_options": {"include_obfuscation": False}},
        {"input": [{"type": "message", "role": "assistant", "phase": "final_answer", "content": "x"}]},
        {"input": [{"type": "message", "role": "user", "content": [{
            "type": "input_text", "text": "hi", "prompt_cache_breakpoint": {"mode": "explicit"},
        }]}]},
        {"input": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": "{}", "namespace": "n"}]},
    ]
    unsupported_fields = (
        "temperature", "top_p", "max_output_tokens", "truncation", "reasoning",
        "include", "background", "max_tool_calls", "prompt", "service_tier",
        "user", "safety_identifier", "prompt_cache_key", "prompt_cache_retention",
        "conversation", "top_logprobs", "access_programs", "background_options",
        "context_management", "image", "moderation", "prompt_cache_options",
        "storage_routing",
    )
    invalid_bodies.extend({field: None} for field in unsupported_fields)
    for extra in invalid_bodies:
        response = client.post("/v1/responses", json={**base, **extra})
        assert response.status_code == 400, (extra, response.text[:500])
        assert response.json()["error"]["type"] == "invalid_request_error"
        response_schema = extra.get("text", {}).get("format", {}).get("schema", {})
        if response_schema.get("type") == "SECRET_SENTINEL_INVALID_SCHEMA":
            assert response.json()["error"]["message"] == (
                "response_format.json_schema.schema must be a valid JSON Schema"
            )
            assert "SECRET_SENTINEL_INVALID_SCHEMA" not in response.text
    assert catalog_calls == []
    assert registry.calls == 0


def test_responses_absent_defaults_and_actual_booleans_are_accepted():
    client, _ = _client([
        "defaults accepted", "booleans accepted", '{"ok": true}',
        '{"ok": true}',
    ])
    absent = client.post("/v1/responses", json={"model": "alice-base", "input": "hi"})
    assert absent.status_code == 200, absent.text[:500]
    explicit = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi", "metadata": {"session_id": None},
        "stream": False, "store": True, "parallel_tool_calls": False,
        "tools": [], "tool_choice": "auto", "instructions": None,
        "vendor_extension": {"opaque": True},
    })
    assert explicit.status_code == 200, explicit.text[:500]
    for strict in (False, True):
        formatted = client.post("/v1/responses", json={
            "model": "alice-base", "input": "hi",
            "text": {"format": {
                "type": "json_schema", "schema": {"type": "object"},
                "strict": strict,
            }},
        })
        assert formatted.status_code == 200, formatted.text[:500]
