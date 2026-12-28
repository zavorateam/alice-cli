"""Gateway principal namespace and Responses ownership contract tests."""

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

import tools.gateway as gateway
from tools.gateway import (
    ResponseStore,
    _gateway_principal_id,
    _principal_session_id,
    _read_bounded_json,
)


def test_gateway_request_body_limit_is_exported_as_eight_mib():
    assert gateway.MAX_GATEWAY_REQUEST_BODY_BYTES == 8 * 1024 * 1024


def _request(bearer):
    return SimpleNamespace(headers={"Authorization": f"Bearer {bearer}"})


def test_same_principal_keeps_explicit_session_continuity(monkeypatch):
    monkeypatch.setenv("ALICE_API_KEY", "configured-high-entropy-key")

    principal_a = _gateway_principal_id(_request("configured-high-entropy-key"))
    principal_a_again = _gateway_principal_id(_request("configured-high-entropy-key"))

    assert principal_a == principal_a_again
    assert _principal_session_id(principal_a, "client-session-1") == (
        _principal_session_id(principal_a_again, "client-session-1")
    )


def test_session_ids_are_scoped_to_principal_and_do_not_disclose_key(monkeypatch):
    secret_a = "configured-high-entropy-key"
    secret_b = "another-high-entropy-key"
    monkeypatch.setenv("ALICE_API_KEY", secret_a)

    principal_a = _gateway_principal_id(_request(secret_a))
    principal_b = _gateway_principal_id(_request(secret_b))
    session_a = _principal_session_id(principal_a, "shared-client-id")
    session_b = _principal_session_id(principal_b, "shared-client-id")

    assert principal_a != principal_b
    assert session_a != session_b
    assert secret_a not in principal_a and secret_a not in session_a
    assert secret_b not in principal_b and secret_b not in session_b


def test_previous_response_store_enforces_principal_ownership():
    store = ResponseStore()
    store.put("resp_1", "dialog-1", "alice-base", "session-a", "principal-a")

    assert store.get("resp_1", "principal-a")["session_id"] == "session-a"
    assert store.get("resp_1", "principal-b") is None


def test_auth_disabled_uses_single_local_principal(monkeypatch):
    monkeypatch.delenv("ALICE_API_KEY", raising=False)

    assert _gateway_principal_id(_request("ignored-client-header")) == "local-loopback"
    assert _principal_session_id("local-loopback", "same-id") == (
        _principal_session_id("local-loopback", "same-id")
    )


def test_auth_disabled_server_bind_remains_loopback_only(monkeypatch):
    import pytest

    from alice_server import _validate_http_host

    monkeypatch.delenv("ALICE_API_KEY", raising=False)
    assert _validate_http_host("127.0.0.1") == "127.0.0.1"
    with pytest.raises(SystemExit) as exc:
        _validate_http_host("0.0.0.0")
    assert exc.value.code == 2


class _ChunkedRequest:
    def __init__(self, chunks, headers=None):
        self.headers = headers or {}
        self.chunks = list(chunks)
        self.stream_started = False

    async def stream(self):
        self.stream_started = True
        for chunk in self.chunks:
            yield chunk


def test_bounded_json_reads_chunked_body_without_content_length(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_GATEWAY_REQUEST_BODY_BYTES", 17)
    request = _ChunkedRequest([b'{"model":', b'"alice"}'])

    body, error = asyncio.run(_read_bounded_json(request))

    assert error is None
    assert body == {"model": "alice"}
    assert request.stream_started


def test_bounded_json_rejects_chunked_body_over_limit(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_GATEWAY_REQUEST_BODY_BYTES", 8)
    request = _ChunkedRequest([b"12345", b"67890"])

    body, error = asyncio.run(_read_bounded_json(request))

    assert body is None
    assert error.status_code == 413
    assert error.body == (
        b'{"error":{"message":"request body exceeds the 8-byte limit",'
        b'"type":"request_body_too_large"}}'
    )


def test_bounded_json_rejects_oversized_content_length_before_read(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_GATEWAY_REQUEST_BODY_BYTES", 8)
    request = _ChunkedRequest([b"ignored"], headers={"content-length": "9"})

    body, error = asyncio.run(_read_bounded_json(request))

    assert body is None
    assert error.status_code == 413
    assert not request.stream_started


def test_bounded_json_rejects_malformed_content_length_before_read():
    request = _ChunkedRequest([b"{}"], headers={"content-length": "not-a-number"})

    body, error = asyncio.run(_read_bounded_json(request))

    assert body is None
    assert error.status_code == 400
    assert error.body == (
        b'{"error":{"message":"invalid Content-Length",'
        b'"type":"invalid_request_error"}}'
    )
    assert not request.stream_started


def test_chat_completions_rejects_valid_json_array_body():
    app = FastAPI()
    catalog = gateway.ModelCatalog(manager_provider=lambda: None)
    gateway.attach_openai_routes(app, catalog, object())
    client = TestClient(app)

    response = client.post(
        "/v1/chat/completions",
        content=b"[]",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": {
            "message": "request body must be a JSON object",
            "type": "invalid_request_error",
        }
    }


def test_both_v1_post_routes_enforce_request_body_limit(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_GATEWAY_REQUEST_BODY_BYTES", 8)
    app = FastAPI()
    catalog = gateway.ModelCatalog(manager_provider=lambda: None)
    gateway.attach_openai_routes(app, catalog, object())
    client = TestClient(app)
    oversized = b'{"model":"alice-base"}'

    for path in ("/v1/chat/completions", "/v1/responses"):
        response = client.post(
            path, content=oversized,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json()["error"]["type"] == "request_body_too_large"
