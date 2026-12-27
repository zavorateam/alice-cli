"""MCP stdio: настоящий subprocess alice_server.py и JSON-RPC через pipe.

Проверяется контракт, который видит MCP-клиент:
  - initialize / ping / tools/list / unknown method по протоколу;
  - tools/call в no-creds режиме возвращает СТРУКТУРИРОВАННУЮ ошибку
    (result.isError=true + читаемый content[0].text), а не падение,
    не JSON-RPC error и не зависание;
  - tools/call с битым auth-параметром — то же самое, но про auth;
  - ни один ответ на запрос с валидным id не имеет id:null
    (id:null — признак того, что исключение вылетело из run_stdio мимо
    обработчика и клиент не может сопоставить ответ);
  - stdout — только JSON-RPC, логи — только в stderr.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        sys.platform == "win32",
        reason="select on text pipes requires POSIX",
    ),
]

_AUTH_ENV = ("ALICE_TOKEN", "YANDEX_TOKEN", "ALICE_COOKIES", "ALICE_API_KEY")


@pytest.fixture
def mcp_proc(tmp_path):
    env = os.environ.copy()
    for k in _AUTH_ENV:
        env.pop(k, None)
    env["PYTHONPATH"] = str(ROOT)
    env["HOME"] = str(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "alice_server.py")],
        cwd=str(tmp_path),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        yield proc
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _peek_stderr(proc, limit=2000):
    """Неблокирующее чтение stderr — не должно висеть при живом subprocess."""
    import fcntl
    fd = proc.stderr.fileno()
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
    try:
        if select.select([proc.stderr], [], [], 0.2)[0]:
            try:
                return (proc.stderr.read(limit) or "")[:limit]
            except (BlockingIOError, OSError):
                return ""
        return ""
    finally:
        fcntl.fcntl(fd, fcntl.F_SETFL, fl)


def _readline(proc, timeout=15.0):
    ready, _, _ = select.select([proc.stdout], [], [], timeout)
    if not ready:
        err = _peek_stderr(proc)
        raise AssertionError(f"no response in {timeout}s; stderr={err[:500]!r}")
    line = proc.stdout.readline()
    if not line:
        err = _peek_stderr(proc)
        raise AssertionError(f"EOF from MCP; stderr={err[:800]!r}")
    return line


def _send_raw(proc, msg, timeout=15.0):
    """Отправить JSON-RPC и вернуть (response, raw_line)."""
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    line = _readline(proc, timeout)
    return json.loads(line), line


def _send(proc, method, params=None, req_id=1, timeout=15.0):
    msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    resp, _line = _send_raw(proc, msg, timeout)
    # Контракт: на валидный запрос с id НИКОГДА не отвечаем id:null.
    assert resp.get("id") == req_id, (
        f"ответ не сопоставляется с запросом id={req_id}: {resp!r}"
    )
    assert resp.get("jsonrpc") == "2.0", resp
    return resp


def _init(proc, req_id=1):
    return _send(proc, "initialize", {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0.1"},
    }, req_id=req_id)


def test_initialize_returns_server_info(mcp_proc):
    resp = _init(mcp_proc)
    assert "result" in resp, resp
    info = resp["result"]["serverInfo"]
    assert info["name"] == "yandex-alice-server"
    assert "tools" in resp["result"]["capabilities"]


def test_ping(mcp_proc):
    _init(mcp_proc)
    resp = _send(mcp_proc, "ping", req_id=2)
    assert resp.get("result") == {}


def test_tools_list_not_empty_in_dynamic_mode(mcp_proc):
    """В no-creds режиме registry ДОЛЖЕН быть заполнен, иначе клиенту нечего вызывать."""
    _init(mcp_proc)
    resp = _send(mcp_proc, "tools/list", req_id=2)
    tools = resp["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names, "tools/list пуст в dynamic mode — registry не заполнен"
    # базовые model-агенты должны быть в списке
    assert "alice_ask_pro" in names
    assert "alice_ask_base" in names
    assert "alice_ask_expert" in names
    pro = next(t for t in tools if t["name"] == "alice_ask_pro")
    assert pro["inputSchema"]["type"] == "object"
    assert "message" in pro["inputSchema"]["properties"]


def test_unknown_method_returns_method_not_found(mcp_proc):
    _init(mcp_proc)
    resp = _send(mcp_proc, "nonexistent/method", req_id=2)
    assert "error" in resp
    assert resp["error"]["code"] == -32601


def test_tools_call_without_creds_returns_structured_auth_error(mcp_proc):
    """tools/call в no-creds: result.isError=true + читаемый текст, без зависания.

    Это контракт для MCP-клиента: ошибка авторизации приходит как
    результат инструмента (клиент покажет текст), а не как JSON-RPC error
    и не как молчаливый обрыв. Ответ обязан быть с тем же id.
    """
    _init(mcp_proc)
    resp, raw = _send_raw(mcp_proc, {
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "alice_ask_pro", "arguments": {"message": "привет"}},
    }, timeout=15.0)
    assert resp["id"] == 7, f"id:null/чужой id при tools/call: {raw[:300]!r}"
    assert "error" not in resp, f"ожидался result.isError, а не JSON-RPC error: {resp!r}"
    result = resp["result"]
    assert result.get("isError") is True, f"нет isError: {result!r}"
    content = result.get("content")
    assert isinstance(content, list) and content, result
    text = content[0].get("text", "")
    assert content[0].get("type") == "text"
    assert "авторизац" in text.lower(), f"текст ошибки не про авторизацию: {text!r}"
    assert "Traceback" not in text
    # subprocess жив после ошибочного tools/call — протокол продолжается.
    pong = _send(mcp_proc, "ping", req_id=8)
    assert pong.get("result") == {}


def test_tools_call_with_unparseable_auth_reports_auth_param_error(mcp_proc):
    """Явный битый auth в arguments — тоже structured isError, но про auth-параметр."""
    _init(mcp_proc)
    resp, raw = _send_raw(mcp_proc, {
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "alice_ask_pro",
                   "arguments": {"message": "hi", "auth": "garbage-not-a-token"}},
    }, timeout=15.0)
    assert resp["id"] == 9, raw[:300]
    assert "error" not in resp, resp
    result = resp["result"]
    assert result.get("isError") is True, result
    text = result["content"][0]["text"]
    assert "auth-параметр" in text, f"неожиданный текст: {text!r}"


def test_tools_call_unknown_tool_is_structured_error(mcp_proc):
    """Неизвестный инструмент в no-creds: структурированный isError и тот же id.

    В no-creds менеджер не создаётся, поэтому первым отказом может быть
    авторизация (она проверяется до диспетчеризации инструмента) — главное,
    что это result.isError с читаемым текстом, а не JSON-RPC error/id:null.
    """
    _init(mcp_proc)
    resp, raw = _send_raw(mcp_proc, {
        "jsonrpc": "2.0", "id": 11, "method": "tools/call",
        "params": {"name": "definitely_not_a_tool", "arguments": {}},
    })
    assert resp["id"] == 11, raw[:300]
    assert "error" not in resp, resp
    result = resp["result"]
    assert result.get("isError") is True, result
    text = result["content"][0]["text"]
    assert text and "Traceback" not in text, text


def test_every_response_echoes_request_id(mcp_proc):
    """Ни один ответ на валидный запрос не имеет id:null и не теряет id."""
    _init(mcp_proc, req_id=100)
    ids = [101, 102, 103, 104]
    requests = [
        {"jsonrpc": "2.0", "id": ids[0], "method": "ping"},
        {"jsonrpc": "2.0", "id": ids[1], "method": "tools/list"},
        {"jsonrpc": "2.0", "id": ids[2], "method": "tools/call",
         "params": {"name": "alice_ask_pro", "arguments": {"message": "x"}}},
        {"jsonrpc": "2.0", "id": ids[3], "method": "bogus/method"},
    ]
    for msg in requests:
        resp, raw = _send_raw(mcp_proc, msg)
        assert resp.get("id") == msg["id"], (
            f"id не совпал для {msg['method']}: ожидался {msg['id']}, "
            f"получено {resp.get('id')!r}: {raw[:300]!r}"
        )
        assert resp.get("id") is not None


def test_notifications_initialized_has_no_response(mcp_proc):
    """An initialized notification has no response; the next response is ping."""
    _init(mcp_proc)
    mcp_proc.stdin.write(json.dumps({
        "jsonrpc": "2.0", "method": "notifications/initialized",
    }) + "\n")
    mcp_proc.stdin.flush()

    ready, _, _ = select.select([mcp_proc.stdout], [], [], 0.25)
    assert not ready, "notifications/initialized must not produce a JSON-RPC response"

    pong = _send(mcp_proc, "ping", req_id=2)
    assert pong.get("result") == {}
    ready, _, _ = select.select([mcp_proc.stdout], [], [], 0.15)
    assert not ready, "unexpected extra JSON-RPC response after ping"


def test_stdout_is_pure_json_stderr_has_logs(mcp_proc):
    _init(mcp_proc)
    _send(mcp_proc, "ping", req_id=2)
    mcp_proc.stdin.close()
    try:
        mcp_proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        mcp_proc.kill()
        mcp_proc.wait()

    stdout = mcp_proc.stdout.read()
    stderr = mcp_proc.stderr.read()
    for line in stdout.splitlines():
        if line.strip():
            assert line.strip().startswith("{"), f"non-JSON in stdout: {line[:200]!r}"
    assert stderr.strip(), "stderr пуст — а должен содержать логи"
    # в stderr должны быть info-логи из logging
    assert any(kw in stderr for kw in ("MCP", "Healthcheck", "INFO", "Учетные"))
