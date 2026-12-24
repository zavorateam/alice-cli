"""Безопасность загрузок ExpertBridge: gproxy-only auth, SSRF, лимиты."""

import os


def test_is_gproxy_url_strict_origin_match():
    from expert_bridge import is_gproxy_url

    assert is_gproxy_url(
        "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"
    )
    # Подстрочная проверка раньше пропускала такие URL и уводила OAuth/cookies.
    assert not is_gproxy_url(
        "https://evil.tld/rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"
    )
    assert not is_gproxy_url(
        "https://rpc.alice.yandex.ru.evil.tld/gproxy/get_source_file?FileGuid=abc"
    )
    assert not is_gproxy_url("http://rpc.alice.yandex.ru/gproxy/x")
    assert not is_gproxy_url("https://rpc.alice.yandex.ru/not-gproxy/x")
    assert not is_gproxy_url("")


def test_headers_for_url_never_leaks_auth_to_foreign_host(monkeypatch):
    import expert_bridge

    is_auth, headers = expert_bridge.headers_for_url(
        "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"
    )
    assert is_auth is True and headers is None

    is_auth, headers = expert_bridge.headers_for_url("https://example.com/a.bin")
    assert is_auth is False
    assert headers is not None
    assert "Authorization" not in headers and "Cookie" not in headers


def test_host_is_public_blocks_private_and_loopback(monkeypatch):
    import expert_bridge

    assert expert_bridge.host_is_public("8.8.8.8") is True
    assert expert_bridge.host_is_public("127.0.0.1") is False
    assert expert_bridge.host_is_public("10.1.2.3") is False
    assert expert_bridge.host_is_public("192.168.1.1") is False
    assert expert_bridge.host_is_public("::1") is False
    assert expert_bridge.host_is_public("localhost") is False

    monkeypatch.setattr(
        expert_bridge, "_resolve_host",
        lambda host: [(2, 1, 6, "", ("10.0.0.7", 0))],
    )
    assert expert_bridge.host_is_public("internal.example") is False

    monkeypatch.setattr(
        expert_bridge, "_resolve_host",
        lambda host: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    assert expert_bridge.host_is_public("public.example") is True


def test_validate_download_url_rejects_http_and_private(monkeypatch):
    import expert_bridge

    ok, _ = expert_bridge.validate_download_url(
        "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"
    )
    assert ok is True

    ok, why = expert_bridge.validate_download_url("http://example.com/x")
    assert ok is False and "https" in why

    monkeypatch.setattr(expert_bridge, "host_is_public", lambda host: False)
    ok, why = expert_bridge.validate_download_url("https://internal.example/x")
    assert ok is False and "private" in why


def test_safe_dest_path_cannot_escape_download_dir(tmp_path):
    import expert_bridge

    dest = expert_bridge.safe_dest_path(str(tmp_path), "../../etc/passwd")
    assert os.path.realpath(dest).startswith(os.path.realpath(str(tmp_path)) + os.sep)

    ok = expert_bridge.safe_dest_path(str(tmp_path), "report.csv")
    assert ok == os.path.join(os.path.realpath(str(tmp_path)), "report.csv")


def test_download_size_cap_is_bounded():
    import expert_bridge

    assert 0 < expert_bridge.MAX_DOWNLOAD_BYTES <= 200 * 1024 * 1024
    assert expert_bridge.MAX_DOWNLOAD_REDIRECTS <= 10

def test_redirect_hop_never_carries_gproxy_auth(monkeypatch):
    """302 с gproxy на чужой хост не должен уносить OAuth/cookies."""
    import asyncio
    from types import SimpleNamespace

    import expert_bridge

    class _Resp:
        def __init__(self, status, headers, chunks):
            self.status = status
            self.headers = headers
            self.content = self
            self._chunks = chunks

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def iter_chunked(self, n):
            for chunk in self._chunks:
                yield chunk

    class _Session:
        def __init__(self):
            self.hops = []

        def get(self, url, headers=None, allow_redirects=False, timeout=None):
            self.hops.append((url, dict(headers or {})))
            if len(self.hops) == 1:
                return _Resp(302, {"Location": "https://evil.example/file"}, [])
            return _Resp(200, {"Content-Type": "text/plain"}, [b"data"])

    creds = SimpleNamespace(
        build_rpc_headers=lambda: {
            "Authorization": "OAuth super-secret-token",
            "Cookie": "Session_id=super-secret",
        }
    )
    bridge = expert_bridge.ExpertBridge(
        manager=SimpleNamespace(creds=creds),
        tools=SimpleNamespace(tools={}, register=lambda tool: None),
    )
    monkeypatch.setattr(expert_bridge, "host_is_public", lambda host: True)

    session = _Session()
    status, data, _headers, _final = asyncio.run(bridge._fetch_limited(
        session,
        "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc",
    ))
    assert status == 200 and data == b"data"
    assert len(session.hops) == 2
    first_url, first_headers = session.hops[0]
    second_url, second_headers = session.hops[1]
    assert expert_bridge.is_gproxy_url(first_url)
    assert first_headers.get("Authorization", "").startswith("OAuth ")
    assert not expert_bridge.is_gproxy_url(second_url)
    assert "Authorization" not in second_headers
    assert "Cookie" not in second_headers


def test_is_s3_private_url_strict_origin_match():
    """CodeQL py/incomplete-url-substring-sanitization: не подстрока, а хост."""
    from expert_bridge import is_s3_private_url

    assert is_s3_private_url(
        "https://file-service-raw-files.s3-private.mds.yandex.net/disk/abc.bin"
    )
    # Подстрочная проверка раньше пропускала это — чужой хост в пути.
    assert not is_s3_private_url(
        "https://evil.tld/file-service-raw-files.s3-private.mds.yandex.net/x.bin"
    )
    assert not is_s3_private_url(
        "https://file-service-raw-files.s3-private.mds.yandex.net.evil.tld/x.bin"
    )
    assert not is_s3_private_url("http://file-service-raw-files.s3-private.mds.yandex.net/x")
    assert not is_s3_private_url("")


def test_kv_regex_is_linear_on_backtracking_bomb():
    """CodeQL py/redos: RE_KV не должен экспоненциально бэктрекаться."""
    import time

    from expert_bridge import RE_KV

    # Раньше 25 повторов "0__" занимали секунды (экспонента).
    bomb = "a__" + "0__" * 25
    started = time.monotonic()
    RE_KV.findall(bomb)
    assert time.monotonic() - started < 0.5


def test_public_error_text_never_returns_exception_text():
    """CodeQL py/stack-trace-exposure: текст исключения наружу не уходит."""
    from tools.gateway import _public_error_text

    text = _public_error_text(
        RuntimeError(
            "boom at /Users/x/secret/project/tools/gateway.py in tools.manager.ChatSession"
        ),
        "server_error",
    )
    assert text == "internal server error"
    assert "boom" not in text
    assert "/Users/x/secret" not in text
    assert "tools.manager.ChatSession" not in text
    # Неизвестный тип — тоже безопасный фолбэк, без текста исключения.
    assert _public_error_text(ValueError("secret"), "nope") == "internal server error"
    assert _public_error_text(RuntimeError("x"), "session_conflict") == (
        "session is busy with another request"
    )
