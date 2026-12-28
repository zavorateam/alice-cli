"""Deterministic ASGI tests for the gateway's fail-fast concurrency cap."""
import asyncio

from tools.gateway import (
    MAX_CONCURRENT_GATEWAY_REQUESTS,
    _GatewayConcurrencyLimitMiddleware,
)


def _scope(path="/v1/chat/completions", method="POST"):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }


async def _invoke(middleware, path="/v1/chat/completions"):
    messages = []

    async def send(message):
        messages.append(message)

    await middleware(_scope(path), lambda: None, send)
    return messages


def test_ninth_request_rejected_and_stream_holds_slot_until_final_body():
    async def scenario():
        started = asyncio.Event()
        finish_streams = asyncio.Event()
        entered = 0

        async def downstream(scope, receive, send):
            nonlocal entered
            entered += 1
            await send({"type": "http.response.start", "status": 200,
                        "headers": []})
            if entered == MAX_CONCURRENT_GATEWAY_REQUESTS:
                started.set()
            await finish_streams.wait()
            await send({"type": "http.response.body", "body": b"done",
                        "more_body": False})

        middleware = _GatewayConcurrencyLimitMiddleware(downstream)
        tasks = [asyncio.create_task(_invoke(middleware))
                 for _ in range(MAX_CONCURRENT_GATEWAY_REQUESTS)]
        await asyncio.wait_for(started.wait(), timeout=2)

        rejected = await _invoke(middleware, path="/v1/responses")
        assert rejected[0]["status"] == 503
        headers = dict(rejected[0]["headers"])
        assert headers[b"retry-after"] == b"1"
        assert rejected[1]["body"]
        assert entered == MAX_CONCURRENT_GATEWAY_REQUESTS

        finish_streams.set()
        results = await asyncio.gather(*tasks)
        assert all(result[0]["status"] == 200 for result in results)

        accepted = await _invoke(middleware, path="/chat")
        assert accepted[0]["status"] == 200
        assert entered == MAX_CONCURRENT_GATEWAY_REQUESTS + 1

    asyncio.run(scenario())


def test_cancelled_request_releases_capacity_slot():
    async def scenario():
        entered = asyncio.Event()

        async def downstream(scope, receive, send):
            entered.set()
            await asyncio.Event().wait()

        middleware = _GatewayConcurrencyLimitMiddleware(downstream, limit=1)
        task = asyncio.create_task(_invoke(middleware))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("request cancellation was not propagated")

        async def healthy(scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware.app = healthy
        accepted = await _invoke(middleware)
        assert accepted[0]["status"] == 200

    asyncio.run(scenario())


def test_downstream_error_releases_capacity_slot():
    async def scenario():
        calls = 0

        async def downstream(scope, receive, send):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("synthetic downstream failure")
            await send({"type": "http.response.start", "status": 200,
                        "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware = _GatewayConcurrencyLimitMiddleware(downstream, limit=1)
        try:
            await _invoke(middleware)
        except RuntimeError as exc:
            assert str(exc) == "synthetic downstream failure"
        else:
            raise AssertionError("downstream exception was not propagated")

        accepted = await _invoke(middleware)
        assert accepted[0]["status"] == 200
        assert calls == 2

    asyncio.run(scenario())
