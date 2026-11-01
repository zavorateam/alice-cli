"""§3: Chat streaming — turn.error не превращается в finish_reason=stop/[DONE].

Регрессия: при turn.error в /v1/chat/completions stream отправлялся
успешный chunk с finish_reason="stop" и data: [DONE]. SDK видел
завершённый ответ и не бросал ошибку.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tools.gateway import ModelCatalog, attach_openai_routes


class _ErrorFirstSession:
    """Первый turn — error, без finish."""
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="", is_finished=True,
                                error="upstream exploded")
    async def cancel_current(self):
        return None


class _ErrorAfterChunksSession:
    """Сначала успешный delta, потом error turn."""
    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        from agents.base import AliceTurnResponse
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="Hello", is_finished=False)
        yield AliceTurnResponse(dialog_id="d", request_id="r",
                                text="", is_finished=True,
                                error="upstream exploded mid-stream")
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


def _post_stream(client):
    return client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })


def _parse_sse(text):
    """Возвращает список dict-объектов из data:-строк, кроме [DONE]."""
    out = []
    for line in text.split("\n\n"):
        line = line.strip()
        if line.startswith("data: "):
            payload = line[len("data: "):].strip()
            if payload == "[DONE]":
                out.append("[DONE]")
            else:
                import json as _json
                out.append(_json.loads(payload))
    return out


def test_stream_turn_error_first_sends_error_no_done():
    client = _client(_ErrorFirstSession())
    r = _post_stream(client)
    assert r.status_code == 200
    events = _parse_sse(r.text)
    errs = [e for e in events if isinstance(e, dict) and "error" in e]
    assert len(errs) >= 1, f"нет error-события: {events}"
    assert errs[0]["error"]["type"] == "upstream_error"
    # finish_reason: "stop" не должно быть
    for e in events:
        if not isinstance(e, dict):
            continue
        for ch in (e.get("choices") or []):
            assert ch.get("finish_reason") != "stop", (
                f"ложный finish_reason=stop при upstream error: {e}"
            )
    # [DONE] не должно быть
    assert "[DONE]" not in events, (
        f"после upstream error отправлен [DONE]: {events}"
    )


def test_stream_turn_error_after_chunks_no_done():
    client = _client(_ErrorAfterChunksSession())
    r = _post_stream(client)
    assert r.status_code == 200
    events = _parse_sse(r.text)
    # дельта Hello пришла
    contents = []
    for e in events:
        if not isinstance(e, dict):
            continue
        for ch in (e.get("choices") or []):
            d = ch.get("delta") or {}
            if d.get("content"):
                contents.append(d["content"])
    assert "".join(contents) == "Hello"
    # после delta — ошибка, без stop и без [DONE]
    errs = [e for e in events if isinstance(e, dict) and "error" in e]
    assert errs, f"нет error-события после успешного delta: {events}"
    for e in events:
        if not isinstance(e, dict):
            continue
        for ch in (e.get("choices") or []):
            assert ch.get("finish_reason") != "stop"
    assert "[DONE]" not in events


def test_stream_success_still_emits_done():
    """Регрессия: успешный поток по-прежнему заканчивается finish_reason=stop и [DONE]."""
    class _OkSession:
        async def send_message(self, prompt, agent_id="pro", is_suggest=False):
            from agents.base import AliceTurnResponse
            yield AliceTurnResponse(dialog_id="d", request_id="r",
                                    text="ok", is_finished=True)
        async def cancel_current(self):
            return None
    client = _client(_OkSession())
    r = _post_stream(client)
    assert r.status_code == 200
    events = _parse_sse(r.text)
    assert "[DONE]" in events
    finishes = []
    for e in events:
        if not isinstance(e, dict):
            continue
        for ch in (e.get("choices") or []):
            fr = ch.get("finish_reason")
            if fr:
                finishes.append(fr)
    assert finishes == ["stop"]
