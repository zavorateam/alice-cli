"""LIVE E2E: настоящий OpenAI-совместимый gateway против настоящей Алисы.

Не моки: поднимаем РЕАЛЬНЫЙ процесс ``alice_server.py --http --host 127.0.0.1
--port <free>`` (тот самый путь, что и в продакшене: загрузка credentials,
verify, AliceAgentManager.initialize, catalog.warm_up,
create_curl_http_app + attach_openai_routes) и ходим в него по HTTP.

Запуск:
    ALICE_LIVE=1 .venv/bin/python -m pytest tests/test_live_gateway.py -q

Без ALICE_LIVE=1 тесты SKIPируются с явной причиной (skip != pass).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.live_support import free_port, require_live

ROOT = Path(__file__).resolve().parent.parent

# Живая Алиса может быть медленной/деградированной: таймауты щедрые.
STARTUP_TIMEOUT_S = 120.0
REQUEST_TIMEOUT_S = 180.0

pytestmark = [
    pytest.mark.live,
    pytest.mark.e2e,
]


# ---------------------------------------------------------------- helpers

def _wait_http_ready(base_url: str, proc: subprocess.Popen,
                     timeout: float = STARTUP_TIMEOUT_S) -> None:
    """Ждём, пока uvicorn начнёт отвечать на /v1/models кодом 200.

    Учитываем, что /v1/models сам ждёт ``catalog.ensure_primed()`` (сетевой
    вызов). Поэтому готовностью считаем именно 200, а не просто открытый порт.
    """
    deadline = time.time() + timeout
    last_err: str = "no attempt"
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(
                f"gateway process exited early (rc={proc.returncode}); "
                f"stderr={_tail_stderr(proc)!r}"
            )
        remaining = max(1.0, deadline - time.time())
        try:
            # Сам /v1/models может ждать prime (сетевой вызов) — таймаут не 10s.
            r = httpx.get(f"{base_url}/v1/models", timeout=min(60.0, remaining))
            if r.status_code == 200:
                return
            last_err = f"HTTP {r.status_code}: {r.text[:200]}"
        except (httpx.HTTPError, httpx.TimeoutException) as e:
            last_err = f"{type(e).__name__}: {e}"
        if proc.poll() is not None:
            raise AssertionError(
                f"gateway process exited early (rc={proc.returncode}); "
                f"stderr={_tail_stderr(proc)!r}"
            )
        time.sleep(0.5)
    raise AssertionError(
        f"gateway not ready at {base_url} in {timeout}s; last={last_err}; "
        f"stderr={_tail_stderr(proc)!r}"
    )


def _tail_stderr(proc: subprocess.Popen) -> str:
    """Достать хвост stderr не блокируясь (для сообщений об ошибке)."""
    try:
        raw = proc.stderr.read() if proc.stderr is not None else b""
    except (OSError, ValueError):
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return (raw or "")[-1500:]


def _terminate(proc: subprocess.Popen) -> None:
    """Корректно погасить subprocess: SIGTERM -> wait -> SIGKILL."""
    if proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=15.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10.0)
    except subprocess.TimeoutExpired:
        pass


def _sse_events(text: str) -> list[dict]:
    """Распарсить SSE-тело в список JSON-объектов (без [DONE])."""
    events: list[dict] = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        for line in block.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if payload == "[DONE]":
                continue
            events.append(json.loads(payload))
    return events


@pytest.fixture(scope="module")
def live_gateway():
    """Поднять РЕАЛЬНЫЙ gateway-процесс на свободном порту; вернуть base_url.

    Credentials ищутся относительно cwd процесса (token.txt, .alice_cookies),
    поэтому запускаем с cwd=ROOT.
    """
    require_live()

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("PYTHONPATH", str(ROOT))

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py"),
         "--http", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_http_ready(base_url, proc)
        yield base_url
    finally:
        _terminate(proc)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


# ---------------------------------------------------------------- tests

def test_models_lists_alice_pro_and_expert_with_status(live_gateway):
    r = httpx.get(f"{live_gateway}/v1/models", timeout=REQUEST_TIMEOUT_S)
    assert r.status_code == 200, f"GET /v1/models -> {r.status_code}: {r.text[:500]}"

    body = r.json()
    assert isinstance(body.get("data"), list), f"no data list: {body!r}"[:500]

    by_id = {m["id"]: m for m in body["data"]}
    for model_id in ("alice-pro", "alice-expert"):
        assert model_id in by_id, f"{model_id} missing; got ids={list(by_id)[:20]}"
        model = by_id[model_id]
        alice = model.get("alice")
        assert isinstance(alice, dict), f"{model_id}: no alice meta: {model!r}"[:500]
        assert "status" in alice, f"{model_id}: alice meta has no status: {alice!r}"
        assert isinstance(alice["status"], str) and alice["status"], \
            f"{model_id}: empty alice.status: {alice!r}"


def test_chat_completion_live_non_stream(live_gateway):
    payload = {
        "model": "alice-pro",
        "messages": [{"role": "user", "content": "Скажи ровно одно слово: привет"}],
    }
    r = httpx.post(
        f"{live_gateway}/v1/chat/completions",
        json=payload,
        timeout=REQUEST_TIMEOUT_S,
    )
    assert r.status_code == 200, f"chat -> {r.status_code}: {r.text[:800]}"

    body = r.json()
    content = body["choices"][0]["message"]["content"]
    assert isinstance(content, str) and content.strip(), \
        f"empty content: {content!r}; body={json.dumps(body, ensure_ascii=False)[:800]}"

    alice = body.get("alice")
    assert isinstance(alice, dict), f"no alice object: {body!r}"[:800]
    assert alice.get("dialog_id") or alice.get("agent_id"), \
        f"alice meta has neither dialog_id nor agent_id: {alice!r}"


def test_chat_completion_live_stream(live_gateway):
    payload = {
        "model": "alice-pro",
        "messages": [{"role": "user", "content": "Скажи ровно одно слово: привет"}],
        "stream": True,
    }
    # Разные тесты не должны делить одну session: gateway создаёт новую
    # ephemeral-сессию на запрос без X-Alice-Session-ID, поэтому здесь
    # достаточно отдельного HTTP-запроса.
    with httpx.stream(
        "POST",
        f"{live_gateway}/v1/chat/completions",
        json=payload,
        timeout=REQUEST_TIMEOUT_S,
    ) as resp:
        assert resp.status_code == 200, f"stream -> {resp.status_code}: {resp.read()[:800]}"
        chunks = []
        for line in resp.iter_lines():
            if line:
                chunks.append(line)
        text = "\n".join(chunks)

    events = _sse_events(text)
    assert events, f"no SSE data events: {text[:800]!r}"

    content_deltas = [
        ev["choices"][0]["delta"]["content"]
        for ev in events
        if ev.get("choices") and ev["choices"][0].get("delta", {}).get("content")
    ]
    assert content_deltas, f"no content deltas in stream: {text[:800]!r}"
    assert "".join(content_deltas).strip(), f"accumulated content empty: {content_deltas!r}"

    finish_reasons = [
        ev["choices"][0].get("finish_reason")
        for ev in events
        if ev.get("choices") and ev["choices"][0].get("finish_reason")
    ]
    assert finish_reasons, f"stream did not terminate with finish_reason: {text[:800]!r}"
