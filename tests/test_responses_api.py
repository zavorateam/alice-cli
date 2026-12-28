"""§5.4 Responses API — минимальный рабочий адаптер."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import (
    MAX_FUNCTION_TOOL_SCHEMA_BYTES,
    ModelCatalog,
    attach_openai_routes,
)


TOOLS_CHAT = [
    {"type": "function", "function": {
        "name": "get_weather", "description": "w",
        "strict": False,
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    }},
]
TOOLS_RESP = [
    {"type": "function", "name": "get_weather", "description": "w",
     "strict": False,
     "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}},
]


class _ScriptedSession:
    def __init__(self, texts):
        self._texts = list(texts)
        self.prompts = []
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        self.prompts.append(prompt)
        text = self._texts.pop(0) if self._texts else ""
        yield AliceTurnResponse(dialog_id="d", request_id="r", text=text, is_finished=True)
    async def cancel_current(self):
        return None


class _Reg:
    def __init__(self, session):
        self._s = session
    async def acquire(self, sid):
        return self._s


def _client(texts, status="available"):
    s = _ScriptedSession(texts)
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", status)
    app = FastAPI()
    attach_openai_routes(app, catalog, _Reg(s))
    return TestClient(app), s


# ---------------- basic text ----------------

def test_responses_input_string():
    client, session = _client(["Привет"])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "hello",
    })
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body["object"] == "response"
    assert body["status"] == "completed"
    assert body["id"].startswith("resp_")
    # output: один message с output_text
    assert len(body["output"]) == 1
    item = body["output"][0]
    assert item["type"] == "message"
    assert item["role"] == "assistant"
    assert item["content"][0]["type"] == "output_text"
    assert item["content"][0]["text"] == "Привет"
    # prompt был ровно "hello"
    assert session.prompts[0] == "hello"


def test_responses_instructions_prepended():
    client, session = _client(["ok"])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "hello",
        "instructions": "Be brief",
    })
    assert r.status_code == 200
    assert session.prompts[0].startswith("[system] Be brief")
    assert "hello" in session.prompts[0]


def test_responses_input_items():
    client, session = _client(["ok"])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "hi"}]},
        ],
    })
    assert r.status_code == 200
    assert "hi" in session.prompts[0]


def test_responses_validation_errors_do_not_echo_internal_exception_details():
    client, _ = _client(["unused"])
    malformed_input = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [{"type": "SECRET_SENTINEL_INPUT"}],
    })
    assert malformed_input.status_code == 400
    assert malformed_input.json()["error"]["message"] == (
        "input contains an unsupported or malformed item"
    )
    assert "SECRET_SENTINEL_INPUT" not in malformed_input.text

    malformed_schema = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "tools": [{"type": "function", "name": "lookup", "strict": False,
                   "parameters": {"type": "SECRET_SENTINEL_SCHEMA"}}],
    })
    assert malformed_schema.status_code == 400
    assert malformed_schema.json()["error"]["message"] == (
        "tools[0].function.parameters must be a valid JSON Schema"
    )
    assert "SECRET_SENTINEL_SCHEMA" not in malformed_schema.text


def test_responses_message_mixed_text_content_preserves_order():
    client, session = _client(["ok"])
    response = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [{
            "type": "message", "role": "user",
            "content": [
                {"type": "input_text", "text": "first"},
                {"type": "output_text", "text": "second"},
                {"type": "text", "text": "third"},
            ],
        }],
    })
    assert response.status_code == 200, response.text[:300]
    assert session.prompts == ["first second third"]


@pytest.mark.parametrize("content_part", [
    {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
    {"type": "input_file", "file_id": "file_123"},
    {"type": "input_audio", "audio_url": "data:audio/wav;base64,AA=="},
    {"type": "input_video_reference", "execution": "client",
     "video_id": "video_123"},
])
def test_responses_message_rejects_unmapped_media_content(content_part):
    client, session = _client([])
    response = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [{
            "type": "message", "role": "user",
            "content": [content_part],
        }],
    })
    assert response.status_code == 400, response.text[:300]
    assert response.json()["error"]["message"] == (
        "input contains an unsupported or malformed item"
    )
    assert session.prompts == []


@pytest.mark.parametrize("content", [
    [{"type": "input_text", "text": 42}],
    [{"type": "input_text"}],
    [{"type": "input_text", "text": None}],
    ["not an object"],
    [42],
    [{"text": "missing type"}],
    None,
    42,
])
def test_responses_message_rejects_malformed_content(content):
    client, session = _client([])
    response = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [{
            "type": "message", "role": "user", "content": content,
        }],
    })
    assert response.status_code == 400, response.text[:300]
    assert response.json()["error"]["message"] == (
        "input contains an unsupported or malformed item"
    )
    assert session.prompts == []


def test_responses_function_call_output_item():
    client, session = _client(["after tool"])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "weather?"}]},
            {"type": "function_call_output", "call_id": "call_1",
             "output": '{"temp": 5}'},
        ],
    })
    assert r.status_code == 200, r.text[:300]
    assert "tool_output id=call_1" in session.prompts[0]
    assert "temp" in session.prompts[0]


def test_responses_function_call_output_accepts_text_content_array():
    from openai.types.responses.response_input_item_param import FunctionCallOutput

    sdk_item: FunctionCallOutput = {
        "type": "function_call_output", "call_id": "call_text",
        "output": [
            {"type": "input_text", "text": "first"},
            {"type": "input_text", "text": "second"},
        ],
    }
    client, session = _client(["after tool"])
    response = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [sdk_item],
    })
    assert response.status_code == 200, response.text[:300]
    assert "[tool_output id=call_text] first second" in session.prompts[0]


def test_responses_function_call_output_accepts_empty_string():
    client, session = _client(["after tool"])
    response = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [{
            "type": "function_call_output", "call_id": "call_empty",
            "output": "",
        }],
    })
    assert response.status_code == 200, response.text[:300]
    assert "[tool_output id=call_empty]" in session.prompts[0]


@pytest.mark.parametrize("item", [
    {"type": "function_call_output", "output": "result"},
    {"type": "function_call_output", "call_id": "", "output": "result"},
    {"type": "function_call_output", "call_id": None, "output": "result"},
    {"type": "function_call_output", "call_id": 42, "output": "result"},
    {"type": "function_call_output", "call_id": "call_1"},
    {"type": "function_call_output", "call_id": "call_1", "output": None},
    {"type": "function_call_output", "call_id": "call_1", "output": 42},
    {"type": "function_call_output", "call_id": "call_1", "output": [{"text": "missing type"}]},
    {"type": "function_call_output", "call_id": "call_1", "output": [{"type": "input_text"}]},
    {"type": "function_call_output", "call_id": "call_1", "output": [{"type": "input_image", "image_url": "data:image/png;base64,AA=="}]},
    {"type": "function_call_output", "call_id": "call_1", "output": ["plain string"]},
])
def test_responses_function_call_output_rejects_invalid_contract(item):
    client, _ = _client([])
    response = client.post("/v1/responses", json={
        "model": "alice-base", "input": [item],
    })
    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        "input contains an unsupported or malformed item"
    )


def test_responses_function_call_history_item_preserves_call_id_and_order():
    from openai.types.responses import ResponseInputItemParam

    # These TypedDict annotations are the installed official SDK's request
    # contract for the function-call / function-output continuation pair.
    call: ResponseInputItemParam = {
        "type": "function_call", "call_id": "call_weather_1",
        "name": "get_weather", "arguments": '{"city":"Moscow"}',
    }
    output: ResponseInputItemParam = {
        "type": "function_call_output", "call_id": "call_weather_1",
        "output": '{"temp": 5}',
    }
    client, session = _client(["continued"])
    response = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "weather?"}]},
            call,
            output,
        ],
    })
    assert response.status_code == 200, response.text[:400]
    prompt = session.prompts[0]
    assert prompt.index("weather?") < prompt.index(
        "[assistant_function_call id=call_weather_1 name=get_weather]"
    ) < prompt.index("[tool_output id=call_weather_1]")
    assert '{"city":"Moscow"}' in prompt
    assert '{"temp": 5}' in prompt


@pytest.mark.parametrize("item", [
    {"type": "function_call", "call_id": "call_1", "name": "f"},
    {"type": "function_call", "call_id": "call_1", "arguments": "{}"},
    {"type": "function_call", "name": "f", "arguments": "{}"},
    {"type": "function_call", "call_id": "", "name": "f", "arguments": "{}"},
])
def test_responses_function_call_requires_sdk_required_fields(item):
    client, _ = _client([])
    response = client.post("/v1/responses", json={
        "model": "alice-base", "input": [item],
    })
    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        "input contains an unsupported or malformed item"
    )


def test_responses_unsupported_input_type():
    client, _ = _client([])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": [{"type": "image", "url": "http://x"}],
    })
    assert r.status_code == 400
    assert r.json()["error"]["message"] == (
        "input contains an unsupported or malformed item"
    )


# ---------------- validation ----------------

def test_responses_missing_model():
    client, _ = _client([])
    r = client.post("/v1/responses", json={"input": "x"})
    assert r.status_code == 400
    assert "model is required" in r.text


def test_responses_unknown_model():
    client, _ = _client([])
    r = client.post("/v1/responses", json={
        "model": "alice-unknown", "input": "x",
    })
    assert r.status_code == 404


def test_responses_implemented_model_rejected():
    client, _ = _client([])
    from tools.gateway import ModelCatalog, attach_openai_routes
    catalog = ModelCatalog(manager_provider=lambda: None)
    # implemented by default
    app = FastAPI()
    attach_openai_routes(app, catalog, _Reg(_ScriptedSession(["x"])))
    client = TestClient(app)
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "x",
    })
    assert r.status_code == 503
    assert "verified" in r.text


def test_responses_invalid_json():
    client, _ = _client([])
    r = client.post("/v1/responses", content="not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert "invalid JSON" in r.text


# ---------------- function calling non-stream ----------------

def test_responses_function_call_output():
    client, _ = _client([
        '<tool_call>{"tool": "get_weather", "args": {"city": "M"}}</tool_call>',
    ])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "weather?",
        "tools": TOOLS_RESP,
    })
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    fc_items = [it for it in body["output"] if it["type"] == "function_call"]
    assert len(fc_items) == 1
    fc = fc_items[0]
    assert fc["name"] == "get_weather"
    assert fc["call_id"].startswith("call_")
    assert fc["id"].startswith("fc_")
    assert json.loads(fc["arguments"]) == {"city": "M"}


def test_responses_chat_style_tools_accepted():
    """Клиент передаёт tools в Chat-формате (function wrapper) — должно работать."""
    client, _ = _client([
        '<tool_call>{"tool": "get_weather", "args": {"city": "M"}}</tool_call>',
    ])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "weather?",
        "tools": TOOLS_CHAT,
    })
    assert r.status_code == 200, r.text[:400]
    fc = [it for it in r.json()["output"] if it["type"] == "function_call"]
    assert len(fc) == 1
    assert fc[0]["name"] == "get_weather"


def test_responses_function_tool_full_json_schema_is_preserved_in_prompt():
    client, session = _client(["tool response"])
    schema = {
        "type": "object",
        "properties": {
            "temperature": {
                "type": "number", "description": "Degrees Celsius",
                "minimum": -50, "maximum": 60,
            },
            "units": {"type": "string", "enum": ["celsius", "fahrenheit"]},
            "alerts": {"type": "array", "items": {
                "type": "object", "properties": {
                    "active": {"type": "boolean"},
                    "level": {"type": "integer", "minimum": 1, "maximum": 5},
                },
                "required": ["active"],
            }},
        },
        "required": ["temperature", "units"],
        "additionalProperties": False,
    }
    response = client.post("/v1/responses", json={
        "model": "alice-base", "input": "look up weather",
        "tools": [{"type": "function", "name": "get_weather",
                   "description": "Weather lookup", "strict": False,
                   "parameters": schema}],
    })
    assert response.status_code == 200, response.text[:500]
    prompt = session.prompts[0]
    for fragment in (
        '"type":"number"', '"description":"Degrees Celsius"',
        '"minimum":-50', '"maximum":60',
        '"enum":["celsius","fahrenheit"]',
        '"type":"array"', '"type":"boolean"',
        '"additionalProperties":false',
    ):
        assert fragment in prompt


def test_responses_function_tool_schema_budget_rejected_before_side_effects():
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
    response = client.post("/v1/responses", json={
        "model": "alice-base", "input": "hi",
        "tools": [{"type": "function", "name": "large", "strict": False,
                   "description": "x" * (MAX_FUNCTION_TOOL_SCHEMA_BYTES + 1),
                   "parameters": {"type": "object"}}],
    })
    assert response.status_code == 400
    assert "prompt limit" in response.json()["error"]["message"]
    assert catalog_calls == []
    assert registry.calls == 0


# ---------------- stream ----------------

def test_responses_stream_events():
    client, _ = _client(["Hello"])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "hi",
        "stream": True,
    })
    assert r.status_code == 200
    # SSE-события
    events = []
    for chunk in r.text.split("\n\n"):
        if not chunk.strip():
            continue
        lines = chunk.split("\n")
        evt_type = None
        data = None
        for line in lines:
            if line.startswith("event: "):
                evt_type = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if evt_type and data is not None:
            events.append((evt_type, data))

    types = [t for t, _ in events]
    assert "response.created" in types
    assert "response.output_item.added" in types
    assert "response.output_text.delta" in types
    assert "response.output_text.done" in types
    assert "response.completed" in types

    # delta содержит текст
    deltas = [d["delta"] for t, d in events if t == "response.output_text.delta"]
    assert "".join(deltas) == "Hello"

    # final completed
    done = [d for t, d in events if t == "response.completed"]
    assert done[-1]["response"]["status"] == "completed"


def test_responses_stream_function_call_events():
    client, _ = _client([
        '<tool_call>{"tool": "get_weather", "args": {"city": "M"}}</tool_call>',
    ])
    r = client.post("/v1/responses", json={
        "model": "alice-base",
        "input": "weather?",
        "tools": TOOLS_RESP,
        "stream": True,
    })
    assert r.status_code == 200
    body = r.text
    assert "response.function_call_arguments.done" in body
    # call_id в payload
    assert '"call_id": "call_' in body
    assert "response.completed" in body


def test_responses_stream_upstream_error():
    class _FailSession:
        async def send_message(self, *a, **kw):
            from agents.base import AliceTurnResponse
            yield AliceTurnResponse(dialog_id="d", request_id="r",
                                    error="boom", is_finished=True)
        async def cancel_current(self):
            return None
    class _FailReg:
        async def acquire(self, sid): return _FailSession()

    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, _FailReg())
    client = TestClient(app)
    r = client.post("/v1/responses", json={
        "model": "alice-base", "input": "x", "stream": True,
    })
    assert r.status_code == 200
    # Upstream error → response.failed (не completed/failed)
    assert "response.failed" in r.text
    assert "response.completed" not in r.text
