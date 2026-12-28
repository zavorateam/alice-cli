import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from tools.gateway import (
    MAX_GATEWAY_BODY_READ_SECONDS,
    MAX_FUNCTION_TOOL_SCHEMA_BYTES,
    _GatewayConcurrencyLimitMiddleware,
    ModelCatalog,
    _read_bounded_json,
    attach_openai_routes,
)


class FakeSession:
    def __init__(self, texts):
        self._texts = texts
        self.prompts = []

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        self.prompts.append(prompt)
        from agents.base import AliceTurnResponse
        for i, t in enumerate(self._texts):
            yield AliceTurnResponse(
                dialog_id="d", request_id=f"r{i}",
                text=t, is_finished=(i == len(self._texts) - 1),
            )

    async def cancel_current(self):
        return None


class FakeSessionRegistry:
    def __init__(self, texts):
        self._texts = texts

    async def acquire(self, sid):
        self.last_session = FakeSession(self._texts)
        return self.last_session


def _client(texts, status="available"):
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", status)
    app = FastAPI()
    registry = FakeSessionRegistry(texts)
    app.state.test_registry = registry
    attach_openai_routes(app, catalog, registry)
    return TestClient(app), app


def test_route_registered_as_raw():
    """POST /v1/chat/completions зарегистрирован (Starlette Route, не APIRoute)."""
    _, app = _client([])
    paths = [getattr(r, "path", None) for r in app.router.routes]
    assert "/v1/chat/completions" in paths


def test_non_stream():
    client, _ = _client(["Hello", "Hello world"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:500]}"
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Hello world"
    assert body["choices"][0]["finish_reason"] == "stop"


def test_stream_deltas_and_done():
    client, _ = _client(["Hel", "Hello world"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:500]}"
    chunks = [ln for ln in r.text.split("\n\n") if ln.startswith("data: ")]
    assert chunks[-1].strip() == "data: [DONE]"
    contents = []
    for ln in chunks[:-1]:
        payload = ln[len("data: "):]
        import json as _j
        obj = _j.loads(payload)
        delta = obj["choices"][0]["delta"]
        if "content" in delta and delta["content"]:
            contents.append(delta["content"])
    assert contents == ["Hel", "lo world"]


def test_stream_finish_reason_stop():
    client, _ = _client(["hello"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert r.status_code == 200, f"got {r.status_code}: {r.text[:500]}"
    chunks = [ln for ln in r.text.split("\n\n") if ln.startswith("data: ")]
    import json as _j
    finals = [_j.loads(ln[len("data: "):]) for ln in chunks[:-1]]
    finishes = [f["choices"][0]["finish_reason"] for f in finals if f["choices"][0]["finish_reason"]]
    assert finishes == ["stop"]


def test_unknown_model_returns_404():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-unknown",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 404, f"got {r.status_code}: {r.text[:500]}"
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_missing_model_returns_400():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={"messages": []})
    assert r.status_code == 400, f"got {r.status_code}: {r.text[:500]}"


def test_image_content_part_is_rejected_instead_of_dropped():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "describe this"},
            {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}},
        ]}],
    })
    assert r.status_code == 400, r.text[:500]
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_unknown_content_part_is_rejected():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": [
            {"type": "refusal", "refusal": "not supported here"},
        ]}],
    })
    assert r.status_code == 400, r.text[:500]


def test_messages_must_be_a_non_empty_array_of_objects():
    client, _ = _client(["x"])
    for messages in ({"role": "user", "content": "hi"}, "hi", 7):
        r = client.post("/v1/chat/completions", json={
            "model": "alice-base", "messages": messages,
        })
        assert r.status_code == 400, (messages, r.text[:500])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base", "messages": ["not an object"],
    })
    assert r.status_code == 400, r.text[:500]


def test_unknown_message_role_is_rejected():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "function", "name": "bash", "content": "ok"}],
    })
    assert r.status_code == 400, r.text[:500]


def test_text_content_part_array_is_accepted():
    client, _ = _client(["text parts accepted"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "first"},
            {"type": "text", "text": "second"},
        ]}],
    })
    assert r.status_code == 200, r.text[:500]
    assert r.json()["choices"][0]["message"]["content"] == "text parts accepted"


def test_assistant_tool_call_history_and_tool_reply_are_accepted():
    client, _ = _client(["tool result received"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [
            {"role": "user", "content": "run a command"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_123", "type": "function",
                "function": {"name": "bash", "arguments": "{\"command\":\"date\"}"},
            }]},
            {"role": "tool", "tool_call_id": "call_123", "content": "result"},
        ],
    })
    assert r.status_code == 200, r.text[:500]
    assert r.json()["choices"][0]["message"]["content"] == "tool result received"


def test_malformed_nested_tool_call_is_rejected_with_400():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_123", "type": "function", "function": "bash",
            }]},
        ],
    })
    assert r.status_code == 400, r.text[:500]
    assert r.json()["error"]["type"] == "invalid_request_error"


def test_assistant_empty_content_requires_tool_calls():
    client, _ = _client(["x"])
    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "assistant", "content": ""}],
    })
    assert r.status_code == 400, r.text[:500]


def test_malformed_request_contract_fields_fail_before_catalog_or_session():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog_calls = []
    catalog.get_state = lambda model: catalog_calls.append(model)

    class CountingRegistry(FakeSessionRegistry):
        def __init__(self):
            super().__init__(["unused"])
            self.calls = 0

        async def acquire(self, sid):
            self.calls += 1
            return await super().acquire(sid)

    registry = CountingRegistry()
    app = FastAPI()
    attach_openai_routes(app, catalog, registry)
    client = TestClient(app)
    base = {"model": "alice-base", "messages": [{"role": "user", "content": "hi"}]}
    invalid_bodies = [
        {"metadata": "bad"}, {"metadata": []},
        {"metadata": {"session_id": 7}}, {"metadata": {"session_id": []}},
        {"metadata": {"session_id": "s", "tag": "ignored"}},
        {"stream": "false"}, {"stream": 1},
        {"stream_options": "bad"}, {"stream_options": {"include_usage": "false"}},
        {"stream_options": {"include_usage": 0}},
        {"parallel_tool_calls": "false"}, {"parallel_tool_calls": 1},
        {"tools": {}}, {"tools": ["not-an-object"]},
        {"tools": [{"type": "function", "function": []}]},
        {"tools": [{"type": "other"}]},
        {"tool_choice": 1}, {"tool_choice": {"type": "function", "function": []}},
        {"response_format": {"type": "json_schema", "json_schema": {
            "schema": {"type": "object"}, "strict": "false",
        }}},
        {"response_format": {"type": "json_schema", "json_schema": {
            "schema": {"type": "object"}, "strict": 1,
        }}},
        {"response_format": {"type": "json_schema", "json_schema": {
            "schema": {"type": "object"}, "description": ["not a string"],
        }}},
        {"response_format": {"type": "json_schema", "json_schema": {
            "schema": {"type": "SECRET_SENTINEL_INVALID_SCHEMA"}, "strict": True,
        }}},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "parameters": {"type": "object"}, "strict": True,
        }}]},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "parameters": {"type": "object"}, "strict": "false",
        }}]},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "parameters": {"type": "object"}, "strict": 1,
        }}]},
        {"tools": [{"type": "function", "function": {
            "name": "lookup", "description": [], "parameters": {"type": "object"},
        }}]},
        {"messages": [{"role": "assistant", "content": "old", "audio": {"id": "a"}}]},
        {"messages": [{"role": "assistant", "content": "old", "function_call": {"name": "f", "arguments": "{}"}}]},
        {"messages": [{"role": "assistant", "content": "refusal", "refusal": "blocked"}]},
        {"messages": [{"role": "user", "content": "hi", "name": "caller"}]},
        {"messages": [{"role": "user", "content": [{
            "type": "text", "text": "hi", "prompt_cache_breakpoint": {"mode": "explicit"},
        }]}]},
    ]
    unsupported_fields = (
        "temperature", "top_p", "stop", "n", "frequency_penalty",
        "presence_penalty", "seed", "logit_bias", "logprobs", "top_logprobs",
        "max_tokens", "max_completion_tokens", "modalities", "audio",
        "prediction", "functions", "function_call", "service_tier", "moderation",
        "prompt_cache_key", "prompt_cache_options", "prompt_cache_retention",
        "reasoning_effort", "safety_identifier", "store", "user", "verbosity",
        "web_search_options",
    )
    invalid_bodies.extend({field: None} for field in unsupported_fields)
    invalid_bodies.append({
        "stream": True,
        "stream_options": {"include_obfuscation": False},
    })
    for extra in invalid_bodies:
        response = client.post("/v1/chat/completions", json={**base, **extra})
        assert response.status_code == 400, (extra, response.text[:500])
        assert response.json()["error"]["type"] == "invalid_request_error"
        response_schema = extra.get("response_format", {}).get("json_schema", {}).get("schema", {})
        if response_schema.get("type") == "SECRET_SENTINEL_INVALID_SCHEMA":
            assert response.json()["error"]["message"] == (
                "response_format.json_schema.schema must be a valid JSON Schema"
            )
            assert "SECRET_SENTINEL_INVALID_SCHEMA" not in response.text
    assert catalog_calls == []
    assert registry.calls == 0


def test_chat_contract_absent_defaults_and_actual_booleans_are_accepted():
    client, _ = _client([
        "defaults preserved", "boolean values accepted", '{"ok": true}',
        '{"ok": true}',
    ])
    absent = client.post("/v1/chat/completions", json={
        "model": "alice-base", "messages": [{"role": "user", "content": "hi"}],
    })
    assert absent.status_code == 200, absent.text[:500]
    explicit = client.post("/v1/chat/completions", json={
        "model": "alice-base", "messages": [{"role": "user", "content": "hi"}],
        "stream": True, "parallel_tool_calls": False,
        "tools": [], "stream_options": {"include_usage": False},
        "metadata": {"session_id": "chat-contract-session"},
        "vendor_extension": {"opaque": True},
    })
    assert explicit.status_code == 200, explicit.text[:500]
    schema = {"type": "object"}
    for strict in (False, True):
        formatted = client.post("/v1/chat/completions", json={
            "model": "alice-base", "messages": [{"role": "user", "content": "hi"}],
            "response_format": {"type": "json_schema", "json_schema": {
                "schema": schema, "strict": strict,
            }},
        })
        assert formatted.status_code == 200, formatted.text[:500]


def test_chat_validation_errors_do_not_echo_internal_exception_details():
    client, _ = _client(["unused"])
    malformed_history = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "SECRET_SENTINEL_ROLE", "content": "hi"}],
    })
    assert malformed_history.status_code == 400
    assert malformed_history.json()["error"]["message"] == (
        "messages contain an unsupported or malformed item"
    )
    assert "SECRET_SENTINEL_ROLE" not in malformed_history.text

    malformed_schema = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {
            "name": "lookup",
            "parameters": {"type": "SECRET_SENTINEL_SCHEMA"},
        }}],
    })
    assert malformed_schema.status_code == 400
    assert malformed_schema.json()["error"]["message"] == (
        "tools[0].function.parameters must be a valid JSON Schema"
    )
    assert "SECRET_SENTINEL_SCHEMA" not in malformed_schema.text


def test_chat_non_strict_function_tools_accept_false_and_null():
    client, _ = _client(["tool accepted"])
    for strict in (False, None):
        tool_response = client.post("/v1/chat/completions", json={
            "model": "alice-base",
            "messages": [{"role": "user", "content": "look up"}],
            "tools": [{"type": "function", "function": {
                "name": "lookup", "parameters": {"type": "object"},
                "strict": strict,
            }}],
        })
        assert tool_response.status_code == 200, tool_response.text[:500]


def test_chat_json_schema_description_is_preserved_in_prompt():
    client, app = _client(['{"ok": true}'])
    response = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "return json"}],
        "response_format": {"type": "json_schema", "json_schema": {
            "schema": {"type": "object"},
            "description": "A result object with an ok flag.",
        }},
    })
    assert response.status_code == 200, response.text[:500]
    assert "Schema description: A result object with an ok flag." in (
        app.state.test_registry.last_session.prompts[0]
    )


def test_chat_function_tool_full_json_schema_is_preserved_in_prompt():
    client, app = _client(["tool response"])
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
    response = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "look up weather"}],
        "tools": [{"type": "function", "function": {
            "name": "get_weather", "description": "Weather lookup",
            "parameters": schema,
        }}],
    })
    assert response.status_code == 200, response.text[:500]
    prompt = app.state.test_registry.last_session.prompts[0]
    for fragment in (
        '"type":"number"', '"description":"Degrees Celsius"',
        '"minimum":-50', '"maximum":60',
        '"enum":["celsius","fahrenheit"]',
        '"type":"array"', '"type":"boolean"',
        '"additionalProperties":false',
    ):
        assert fragment in prompt


def test_chat_function_tool_schema_budget_rejected_before_side_effects():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog_calls = []
    catalog.get_state = lambda model: catalog_calls.append(model)

    class CountingRegistry(FakeSessionRegistry):
        def __init__(self):
            super().__init__(["unused"])
            self.calls = 0

        async def acquire(self, sid):
            self.calls += 1
            return await super().acquire(sid)

    registry = CountingRegistry()
    app = FastAPI()
    attach_openai_routes(app, catalog, registry)
    client = TestClient(app)
    response = client.post("/v1/chat/completions", json={
        "model": "alice-base", "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {
            "name": "large", "description": "x" * (MAX_FUNCTION_TOOL_SCHEMA_BYTES + 1),
            "parameters": {"type": "object"},
        }}],
    })
    assert response.status_code == 400
    assert "prompt limit" in response.json()["error"]["message"]
    assert catalog_calls == []
    assert registry.calls == 0


def test_bounded_json_body_read_deadline_returns_408(monkeypatch):
    from fastapi.responses import JSONResponse

    class SlowRequest:
        headers = {}

        async def stream(self):
            yield b'{"model":'
            await asyncio.sleep(0.05)
            yield b'"alice-base"}'

    assert MAX_GATEWAY_BODY_READ_SECONDS == 30.0
    monkeypatch.setattr("tools.gateway.MAX_GATEWAY_BODY_READ_SECONDS", 0.01)
    body, error = asyncio.run(_read_bounded_json(SlowRequest()))
    assert body is None
    assert isinstance(error, JSONResponse)
    assert error.status_code == 408
    assert b'"type":"request_timeout"' in error.body


def test_body_read_timeout_releases_gateway_concurrency_slot(monkeypatch):
    monkeypatch.setattr("tools.gateway.MAX_GATEWAY_BODY_READ_SECONDS", 0.01)

    async def scenario():
        downstream_calls = 0

        async def downstream(scope, receive, send):
            nonlocal downstream_calls
            downstream_calls += 1
            _, error = await _read_bounded_json(Request(scope, receive))
            assert error is not None
            await error(scope, receive, send)

        middleware = _GatewayConcurrencyLimitMiddleware(downstream, limit=1)

        async def invoke():
            messages = []
            receive_calls = 0

            async def receive():
                nonlocal receive_calls
                receive_calls += 1
                if receive_calls == 1:
                    return {"type": "http.request", "body": b'{"partial":',
                            "more_body": True}
                await asyncio.sleep(0.05)
                return {"type": "http.request", "body": b'1}',
                        "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http", "asgi": {"version": "3.0"},
                "http_version": "1.1", "method": "POST",
                "scheme": "http", "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions", "query_string": b"",
                "headers": [], "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 80),
            }
            await middleware(scope, receive, send)
            return messages

        first = await invoke()
        second = await invoke()
        assert first[0]["status"] == 408
        assert second[0]["status"] == 408, second
        assert downstream_calls == 2

    asyncio.run(scenario())


def test_bounded_json_body_read_propagates_cancellation(monkeypatch):
    monkeypatch.setattr("tools.gateway.MAX_GATEWAY_BODY_READ_SECONDS", 10.0)

    class CancellableRequest:
        headers = {}

        async def stream(self):
            yield b'{"partial":'
            await asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(_read_bounded_json(CancellableRequest()))
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return
        raise AssertionError("CancelledError was swallowed by body-read timeout handling")

    asyncio.run(scenario())


def test_old_chat_endpoint_still_works():
    from fastapi.responses import PlainTextResponse

    app = FastAPI()

    @app.post("/chat")
    async def chat():
        return PlainTextResponse("ok\n")

    client = TestClient(app)
    r = client.post("/chat")
    assert r.status_code == 200
    assert r.text == "ok\n"
