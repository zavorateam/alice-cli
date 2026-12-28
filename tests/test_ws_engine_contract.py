"""§4: контракт AliceWsEngine.

Все тесты — unit + fake WS, без реальной сети. Проверяют:
  - delta-нормализация в _listen_loop (compute_delta используется внутри);
  - start() идемпотентен;
  - провал _synchronize_state закрывает ws;
  - backoff на повторных ошибках recv;
  - API-режим держит full-content для всех активных диалогов;
  - run_stdio использует get_running_loop.
"""
import asyncio
import inspect
import json
import time
from pathlib import Path
from typing import Optional

import pytest
import websockets

from websockets.exceptions import ConnectionClosed
from alice_auth import AliceCredentials
from agents.base import AliceTurnResponse
from alice_server import AliceWsEngine
from tools.constants import uuid7


class _FakeWS:
    def __init__(self, recv_script):
        self._script = list(recv_script)
        self.sent = []
    async def recv(self):
        if not self._script:
            raise ConnectionClosed(None, None)
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
    async def send(self, data):
        self.sent.append(data)
    async def close(self):
        return None


def _creds():
    return AliceCredentials(auth_type="token", token="y0_test")


def _deferred_frame(ref: str, text: str, is_last: bool = False) -> str:
    return json.dumps({
        "directive": {
            "header": {"name": "DeferredAliceResponse",
                       "refMessageId": ref, "messageId": uuid7()},
            "payload": {
                "json_response": {
                    "is_last": is_last,
                    "base_response": {
                        "cards": [{"neuro_structured_blocks_card": {"plain_text": text}}]
                    },
                }
            },
        }
    })


def _error_frame(ref: str, message: str = "request failed") -> str:
    return json.dumps({"directive": {
        "header": {"name": "ErrorMessage", "refMessageId": ref},
        "payload": {"message": message},
    }})


def _seed_accumulator(eng: AliceWsEngine, ref: str, text: str) -> None:
    eng._accumulated_turns[ref] = AliceTurnResponse(dialog_id="", request_id=ref)
    eng._accumulated_text[ref] = text


async def _drain_queue(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def _run_listener(recv_script, ref="r1"):
    eng = AliceWsEngine(_creds())
    q = asyncio.Queue()
    eng._pending_responses[ref] = q
    from agents import registry, ensure_agents_registered
    ensure_agents_registered()
    eng._active_agents_by_req[ref] = registry.get("pro")
    eng.ws = _FakeWS(recv_script + [ConnectionClosed(None, None)])
    eng.is_connected = True
    await eng._listen_loop()
    return await _drain_queue(q), eng


# ---------- delta normalisation ----------

def test_listener_accumulates_snapshot():
    """Накопительные снимки → потребитель видит накопительный текст."""
    async def run():
        turns, _ = await _run_listener([
            _deferred_frame("r1", "Hel", is_last=False),
            _deferred_frame("r1", "Hello", is_last=False),
            _deferred_frame("r1", "Hello world", is_last=True),
        ])
        assert [t.text for t in turns] == ["Hel", "Hello", "Hello world"]
        assert turns[-1].is_finished is True
    asyncio.run(run())


def test_listener_accumulates_delta():
    """Настоящие дельты → потребитель всё равно видит накопительный текст."""
    async def run():
        turns, _ = await _run_listener([
            _deferred_frame("r1", "Hel", is_last=False),
            _deferred_frame("r1", "lo", is_last=False),
            _deferred_frame("r1", " world", is_last=True),
        ])
        assert [t.text for t in turns] == ["Hel", "Hello", "Hello world"], (
            f"listener не нормализует дельты: {[t.text for t in turns]}"
        )
    asyncio.run(run())


def test_listener_handles_regress_length():
    """Регресс: новый кадр короче предыдущего — не теряем уже собранное."""
    async def run():
        turns, _ = await _run_listener([
            _deferred_frame("r1", "Hello world", is_last=False),
            _deferred_frame("r1", "Hello", is_last=True),
        ])
        assert turns[0].text == "Hello world"
        assert turns[-1].text == "Hello world", (
            f"регресс текста не обработан: {turns[-1].text!r}"
        )
        assert turns[-1].is_finished is True
    asyncio.run(run())


def test_listener_isolates_refs():
    """Два ref параллельно — разные аккумуляторы."""
    async def run():
        eng = AliceWsEngine(_creds())
        qa, qb = asyncio.Queue(), asyncio.Queue()
        eng._pending_responses["A"] = qa
        eng._pending_responses["B"] = qb
        from agents import registry
        eng._active_agents_by_req["A"] = registry.get("pro")
        eng._active_agents_by_req["B"] = registry.get("pro")
        eng.ws = _FakeWS([
            _deferred_frame("A", "A1", is_last=False),
            _deferred_frame("B", "B1", is_last=False),
            _deferred_frame("A", "A2", is_last=False),
            _deferred_frame("B", "B2", is_last=True),
            _deferred_frame("A", "A3", is_last=True),
            ConnectionClosed(None, None),
        ])
        eng.is_connected = True
        await eng._listen_loop()
        a_turns = await _drain_queue(qa)
        b_turns = await _drain_queue(qb)
        assert [t.text for t in a_turns] == ["A1", "A1A2", "A1A2A3"]
        assert [t.text for t in b_turns] == ["B1", "B1B2"]
    asyncio.run(run())


def test_terminal_response_ignores_duplicate_and_late_frames():
    async def run():
        eng = AliceWsEngine(_creds())
        queue = asyncio.Queue()
        eng._pending_responses["r1"] = queue
        from agents import registry, ensure_agents_registered
        ensure_agents_registered()
        eng._active_agents_by_req["r1"] = registry.get("pro")
        vins = json.dumps({"directive": {
            "header": {"name": "VinsResponse", "refMessageId": "r1"},
            "payload": {"effective_alice_2_settings": {"mode": "Base"}},
        }})
        eng.ws = _FakeWS([
            _deferred_frame("r1", "done", is_last=True),
            _deferred_frame("r1", "duplicate", is_last=True),
            vins,
            ConnectionClosed(None, None),
        ])
        eng.is_connected = True
        await eng._listen_loop()
        turns = await _drain_queue(queue)
        assert len(turns) == 1
        assert turns[0].text == "done"
        assert turns[0].is_finished is True
        assert eng.effective_by_req == {}
    asyncio.run(run())


def test_send_failure_cleans_all_request_state(monkeypatch):
    async def run():
        eng = AliceWsEngine(_creds())
        from agents import registry, ensure_agents_registered
        ensure_agents_registered()
        agent = registry.get("pro")

        async def fail_send(_payload):
            raise ConnectionError("synthetic send failure")

        monkeypatch.setattr(eng, "_send_json", fail_send)
        with pytest.raises(ConnectionError, match="synthetic send failure"):
            async for _ in eng.send_text_input("hello", "dialog", agent):
                pass
        assert eng._pending_responses == {}
        assert eng._active_agents_by_req == {}
        assert eng.requested_mode_by_req == {}
        assert eng.effective_by_req == {}
        assert eng._accumulated_turns == {}
        assert eng._accumulated_text == {}
        assert eng._terminal_requests == set()
    asyncio.run(run())


def test_error_message_cleans_only_its_request_accumulators():
    async def run():
        eng = AliceWsEngine(_creds())
        qa, qb = asyncio.Queue(), asyncio.Queue()
        from agents import registry, ensure_agents_registered
        ensure_agents_registered()
        agent = registry.get("pro")
        eng._pending_responses.update({"A": qa, "B": qb})
        eng._active_agents_by_req.update({"A": agent, "B": agent})
        _seed_accumulator(eng, "A", "partial A")
        _seed_accumulator(eng, "B", "partial B")
        eng.ws = _FakeWS([
            _deferred_frame("A", "partial A"),
            _deferred_frame("B", "partial B"),
            _error_frame("A"),
            ConnectionClosed(None, None),
        ])
        eng.is_connected = True
        await eng._listen_loop()

        error_turns = await _drain_queue(qa)
        assert len(error_turns) == 2
        assert error_turns[-1].error == "request failed"
        assert "A" not in eng._accumulated_turns
        assert "A" not in eng._accumulated_text
        assert eng._accumulated_turns["B"].request_id == "B"
        assert eng._accumulated_text["B"] == "partial B"

    asyncio.run(run())


def test_timeout_cleans_only_timed_out_request_accumulators(monkeypatch):
    async def run():
        from agents import ensure_agents_registered, registry
        ensure_agents_registered()
        eng = AliceWsEngine(_creds())
        agent = registry.get("pro")
        original_timeout = agent.timeout
        agent.timeout = 0.01
        # Extraction tests evict/re-import tools.transport after this module
        # has captured AliceWsEngine from alice_server at collection time.
        # Patch the globals actually used by that captured method, not a
        # potentially newer tools.transport module object.
        monkeypatch.setitem(
            AliceWsEngine.send_text_input.__globals__, "uuid7", lambda: "timed-out"
        )
        _seed_accumulator(eng, "timed-out", "timed out partial")
        _seed_accumulator(eng, "other", "other partial")

        async def noop_send(_payload):
            return None

        monkeypatch.setattr(eng, "_send_json", noop_send)
        try:
            turns = [turn async for turn in eng.send_text_input("hello", "dialog", agent)]
        finally:
            agent.timeout = original_timeout

        assert len(turns) == 1 and turns[0].is_finished
        assert "Таймаут" in (turns[0].error or "")
        assert "timed-out" not in eng._accumulated_turns
        assert "timed-out" not in eng._accumulated_text
        assert eng._accumulated_turns["other"].request_id == "other"
        assert eng._accumulated_text["other"] == "other partial"

    asyncio.run(run())


def test_cancelled_request_cleans_only_its_accumulators(monkeypatch):
    async def run():
        from agents import ensure_agents_registered, registry
        ensure_agents_registered()
        eng = AliceWsEngine(_creds())
        agent = registry.get("pro")
        # See the timeout test: module re-imports can split class and module
        # identities, so patch the function's real global namespace.
        monkeypatch.setitem(
            AliceWsEngine.send_text_input.__globals__, "uuid7", lambda: "cancelled"
        )
        _seed_accumulator(eng, "cancelled", "cancelled partial")
        _seed_accumulator(eng, "other", "other partial")
        send_started = asyncio.Event()

        async def noop_send(_payload):
            send_started.set()

        monkeypatch.setattr(eng, "_send_json", noop_send)

        async def consume():
            async for _ in eng.send_text_input("hello", "dialog", agent):
                pass

        task = asyncio.create_task(consume())
        await asyncio.wait_for(send_started.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert "cancelled" not in eng._accumulated_turns
        assert "cancelled" not in eng._accumulated_text
        assert eng._accumulated_turns["other"].request_id == "other"
        assert eng._accumulated_text["other"] == "other partial"

    asyncio.run(run())


def test_listener_skips_malformed_frames_and_continues():
    async def run():
        turns, _ = await _run_listener([
            json.dumps([]),
            json.dumps({"directive": {"header": []}}),
            _deferred_frame("r1", "valid", is_last=True),
        ])
        assert [turn.text for turn in turns] == ["valid"]
    asyncio.run(run())


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_raw_debug_frame_dump_restricts_permissions_and_caps_size(tmp_path, monkeypatch):
    from tools import transport

    dump = tmp_path / "alice.raw.jsonl"
    dump.write_text("", encoding="utf-8")
    dump.chmod(0o644)
    monkeypatch.setattr(transport, "MAX_DEBUG_FRAME_DUMP_BYTES", 40)

    transport._append_raw_debug_frame(str(dump), {"frame": "first"})
    assert dump.stat().st_mode & 0o777 == 0o600
    first_size = dump.stat().st_size
    assert first_size > 0

    transport._append_raw_debug_frame(str(dump), {"frame": "second"})
    second_size = dump.stat().st_size
    assert first_size < second_size <= 40

    transport._append_raw_debug_frame(str(dump), {"frame": "third"})
    assert dump.stat().st_size == second_size
    assert [json.loads(line)["frame"] for line in dump.read_text().splitlines()] == [
        "first", "second",
    ]


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_raw_debug_frame_dump_refuses_symlink_target(tmp_path):
    from tools import transport

    target = tmp_path / "target.jsonl"
    target.write_text("do not modify", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)

    transport._append_raw_debug_frame(str(link), {"frame": "private"})

    assert target.read_text(encoding="utf-8") == "do not modify"


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_raw_debug_frame_dump_refuses_hardlink_target(tmp_path):
    from tools import transport

    target = tmp_path / "target.raw.jsonl"
    target.write_text("preserve", encoding="utf-8")
    target.chmod(0o644)
    hardlink = tmp_path / "hardlink.raw.jsonl"
    hardlink.hardlink_to(target)

    transport._append_raw_debug_frame(str(hardlink), {"frame": "must not append"})

    assert target.read_text(encoding="utf-8") == "preserve"
    assert target.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_raw_debug_frame_dump_does_not_truncate_preexisting_oversized_file(tmp_path, monkeypatch):
    from tools import transport

    dump = tmp_path / "existing.raw.jsonl"
    original = b"existing user data beyond cap"
    dump.write_bytes(original)
    dump.chmod(0o644)
    monkeypatch.setattr(transport, "MAX_DEBUG_FRAME_DUMP_BYTES", 8)

    transport._append_raw_debug_frame(str(dump), {"frame": "new"})

    assert dump.read_bytes() == original
    assert dump.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX flock unavailable")
def test_debug_capture_skips_when_another_process_holds_file_lock(tmp_path, monkeypatch):
    import fcntl
    import os
    import time

    from tools import transport

    tap_path = tmp_path / "busy.tap.jsonl"
    raw_path = tmp_path / "busy.raw.jsonl"
    tap_fd = os.open(tap_path, os.O_CREAT | os.O_RDWR, 0o600)
    raw_fd = os.open(raw_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(tap_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(raw_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        monkeypatch.setenv("ALICE_DEBUG_TAP", str(tap_path))
        transport._tap("in", {"text": "tap"})
        transport._append_raw_debug_frame(str(raw_path), {"text": "raw"})
        assert time.monotonic() - started < 0.5
        assert tap_path.read_bytes() == b""
        assert raw_path.read_bytes() == b""
    finally:
        fcntl.flock(tap_fd, fcntl.LOCK_UN)
        fcntl.flock(raw_fd, fcntl.LOCK_UN)
        os.close(tap_fd)
        os.close(raw_fd)


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_debug_tap_restricts_permissions_redacts_known_fields_and_caps_size(
        tmp_path, monkeypatch):
    from tools import transport

    dump = tmp_path / "alice.tap.jsonl"
    dump.write_text("", encoding="utf-8")
    dump.chmod(0o644)
    monkeypatch.setenv("ALICE_DEBUG_TAP", str(dump))
    monkeypatch.setattr(transport, "MAX_DEBUG_TAP_BYTES", 1024)

    transport._tap("in", {"directive": {"header": {"name": "Test"},
                                         "payload": {"token": "known-secret",
                                                     "auth_token": "auth-secret",
                                                     "authToken": "camel-auth-secret",
                                                     "device_uuid": "device-secret",
                                                     "deviceUuid": "camel-device-uuid-secret",
                                                     "deviceUUID": "upper-device-uuid-secret",
                                                     "deviceId": "camel-device-id-secret",
                                                     "client_uuid": "client-uuid-secret",
                                                     "clientUuid": "camel-client-uuid-secret",
                                                     "sessionid": "session-id-secret",
                                                     "sessionId": "camel-session-id-secret",
                                                     "sid": "sid-secret",
                                                     "apiKey": "camel-api-key-secret",
                                                     "clientSecret": "camel-client-secret",
                                                     "password": "password-secret",
                                                     "text": "private conversation"}}})
    assert dump.stat().st_mode & 0o777 == 0o600
    content = dump.read_text(encoding="utf-8")
    assert "known-secret" not in content
    assert "auth-secret" not in content
    assert "camel-auth-secret" not in content
    assert "device-secret" not in content
    assert "camel-device-uuid-secret" not in content
    assert "upper-device-uuid-secret" not in content
    assert "camel-device-id-secret" not in content
    assert "client-uuid-secret" not in content
    assert "camel-client-uuid-secret" not in content
    assert "session-id-secret" not in content
    assert "camel-session-id-secret" not in content
    assert "sid-secret" not in content
    assert "camel-api-key-secret" not in content
    assert "camel-client-secret" not in content
    assert "password-secret" not in content
    assert "private conversation" in content
    first_size = dump.stat().st_size
    assert 0 < first_size <= 1024

    transport._tap("in", {"directive": {"header": {"name": "Second"},
                                         "payload": {"text": "x" * 2000}}})
    assert dump.stat().st_size == first_size


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_debug_tap_refuses_symlink_and_hardlink_targets(tmp_path, monkeypatch):
    from tools import transport

    target = tmp_path / "target.jsonl"
    target.write_text("preserve", encoding="utf-8")
    symlink = tmp_path / "symlink.jsonl"
    symlink.symlink_to(target)
    hardlink = tmp_path / "hardlink.jsonl"
    hardlink.hardlink_to(target)
    monkeypatch.setenv("ALICE_DEBUG_TAP", str(symlink))
    transport._tap("in", {"text": "must not append"})
    monkeypatch.setenv("ALICE_DEBUG_TAP", str(hardlink))
    transport._tap("in", {"text": "must not append"})

    assert target.read_text(encoding="utf-8") == "preserve"


@pytest.mark.skipif(__import__("os").name != "posix" or
                    not hasattr(__import__("os"), "O_NOFOLLOW"),
                    reason="POSIX O_NOFOLLOW unavailable")
def test_debug_tap_does_not_truncate_or_extend_preexisting_oversized_file(
        tmp_path, monkeypatch):
    from tools import transport

    dump = tmp_path / "existing.tap.jsonl"
    original = b"existing user data beyond cap"
    dump.write_bytes(original)
    monkeypatch.setattr(transport, "MAX_DEBUG_TAP_BYTES", 8)
    monkeypatch.setenv("ALICE_DEBUG_TAP", str(dump))

    transport._tap("in", {"text": "new"})

    assert dump.read_bytes() == original
    assert dump.stat().st_mode & 0o777 == 0o600


# ---------- start() idempotency ----------

def test_ws_start_idempotent():
    async def run():
        eng = AliceWsEngine(_creds())
        open_calls = {"n": 0}
        sync_calls = {"n": 0}

        async def fake_open(self):
            open_calls["n"] += 1
            self.is_connected = True
            self.ws = _FakeWS([])
        async def fake_sync(self):
            sync_calls["n"] += 1
            self._sync_event.set()
        async def fake_listener(self):
            while self.is_connected:
                await asyncio.sleep(0.02)
        async def fake_supervise(self):
            while self._should_run:
                await asyncio.sleep(0.02)

        orig = (AliceWsEngine._open, AliceWsEngine._synchronize_state,
                AliceWsEngine._listen_loop, AliceWsEngine._supervise)
        AliceWsEngine._open = fake_open
        AliceWsEngine._synchronize_state = fake_sync
        AliceWsEngine._listen_loop = fake_listener
        AliceWsEngine._supervise = fake_supervise
        try:
            await eng.start()
            await eng.start()   # повторный вызов не должен повторно открывать
            await eng.disconnect()
        finally:
            (AliceWsEngine._open, AliceWsEngine._synchronize_state,
             AliceWsEngine._listen_loop, AliceWsEngine._supervise) = orig

        assert open_calls["n"] == 1, f"start() не идемпотентен: _open вызван {open_calls['n']} раз"
        assert sync_calls["n"] == 1
    asyncio.run(run())


def test_ws_sync_failure_closes_connection():
    """Если _synchronize_state бросает — is_connected=False, ws=None."""
    async def run():
        eng = AliceWsEngine(_creds())

        async def fake_open(self):
            self.is_connected = True
            self.ws = _FakeWS([])
        async def fake_sync(self):
            raise RuntimeError("sync failed")
        async def fake_listener(self):
            while self.is_connected:
                await asyncio.sleep(0.02)
        async def fake_supervise(self):
            while self._should_run:
                await asyncio.sleep(0.02)

        orig = (AliceWsEngine._open, AliceWsEngine._synchronize_state,
                AliceWsEngine._listen_loop, AliceWsEngine._supervise)
        AliceWsEngine._open = fake_open
        AliceWsEngine._synchronize_state = fake_sync
        AliceWsEngine._listen_loop = fake_listener
        AliceWsEngine._supervise = fake_supervise
        try:
            with pytest.raises(RuntimeError):
                await eng.start()
            assert eng.is_connected is False, "sync failure не закрывает is_connected"
            assert eng.ws is None, "sync failure не сбрасывает ws"
        finally:
            (AliceWsEngine._open, AliceWsEngine._synchronize_state,
             AliceWsEngine._listen_loop, AliceWsEngine._supervise) = orig
            try:
                await eng.disconnect()
            except Exception:
                pass
    asyncio.run(run())


# ---------- error backoff ----------

def test_listener_backoff_on_repeated_errors(monkeypatch):
    """Неожиданные ошибки recv не должны крутиться busy-loop; нужен sleep."""
    sleeps = []
    orig_sleep = asyncio.sleep

    async def fake_sleep(d, *a, **kw):
        sleeps.append(d)
        await orig_sleep(0)

    async def run():
        eng = AliceWsEngine(_creds())
        q = asyncio.Queue()
        eng._pending_responses["r1"] = q
        from agents import registry
        eng._active_agents_by_req["r1"] = registry.get("pro")
        eng.ws = _FakeWS([
            RuntimeError("bad frame 1"),
            RuntimeError("bad frame 2"),
            RuntimeError("bad frame 3"),
            ConnectionClosed(None, None),
        ])
        eng.is_connected = True
        await eng._listen_loop()

    import alice_server as srv
    monkeypatch.setattr(srv.asyncio, "sleep", fake_sleep)
    asyncio.run(run())
    assert len(sleeps) >= 3, (
        f"_listen_loop не делает backoff при ошибках (sleeps={sleeps}). "
        f"busy-loop при персистентной ошибке recv."
    )


# ---------- subscriptions in API mode ----------

def test_api_mode_keeps_all_dialogs_full_content():
    """В API-режиме все активные диалоги получают full-content, не только активный."""
    async def run():
        eng = AliceWsEngine(_creds())
        eng.enable_api_mode()  # метод, который надо ввести
        eng._sync_event.set()
        # подписки отправляются в WS; подменим _send_json чтобы поймать payload
        sent = []
        async def fake_send(self, data):
            sent.append(data)
        orig_send = AliceWsEngine._send_json
        AliceWsEngine._send_json = fake_send
        try:
            await eng.update_subscriptions("d1", {"d1", "d2", "d3"})
        finally:
            AliceWsEngine._send_json = orig_send
        assert "d1" in eng._full_content_dialogs
        assert "d2" in eng._full_content_dialogs, (
            f"API-режим: d2 не в full_content ({eng._full_content_dialogs})"
        )
        assert "d3" in eng._full_content_dialogs
    asyncio.run(run())


# ---------- run_stdio event loop ----------

def test_run_stdio_uses_get_running_loop():
    """Не должно быть asyncio.get_event_loop() в run_stdio — deprecated в 3.14.

    run_stdio физически в tools/manager.py (AliceMcpServer переехал).
    Проверяем через AST для надёжности.
    """
    import ast

    # Найти файл, где физически определён AliceMcpServer
    from tools import manager as mgr_mod
    file_path = Path(mgr_mod.__file__)
    text = file_path.read_text()

    tree = ast.parse(text)
    target = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "AliceMcpServer":
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == "run_stdio":
                    target = sub
                    break
            break

    assert target is not None, f"run_stdio не найден в {file_path}"
    body_src = ast.get_source_segment(text, target) or ""
    assert "get_event_loop()" not in body_src, (
        f"run_stdio в {file_path} использует asyncio.get_event_loop() — "
        f"Python 3.14 deprecation, надо get_running_loop()"
    )
