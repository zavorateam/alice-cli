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
    assert not is_gproxy_url("https://rpc.alice.yandex.ru:8443/gproxy/x")
    assert not is_gproxy_url("https://rpc.alice.yandex.ru/gproxy-evil/x")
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
    assert expert_bridge._ip_is_public("100.64.0.1") is False  # CGNAT
    assert expert_bridge._ip_is_public("198.18.0.1") is False  # benchmarking
    assert expert_bridge._ip_is_public("192.0.0.8") is False  # special-purpose
    assert expert_bridge._ip_is_public("::ffff:127.0.0.1") is False
    assert expert_bridge._ip_is_public("::ffff:8.8.8.8") is True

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


def test_host_is_public_rejects_mixed_public_and_private_dns_answers(monkeypatch):
    import expert_bridge

    monkeypatch.setattr(
        expert_bridge,
        "_resolve_host",
        lambda host: [
            (2, 1, 6, "", ("93.184.216.34", 0)),
            (2, 1, 6, "", ("fd00::1", 0, 0, 0)),
        ],
    )

    assert expert_bridge.host_is_public("mixed.example") is False


def test_validate_download_url_rejects_http_and_private(monkeypatch):
    import expert_bridge

    monkeypatch.setattr(
        expert_bridge, "_resolve_host",
        lambda host: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    ok, _ = expert_bridge.validate_download_url(
        "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"
    )
    assert ok is True

    ok, why = expert_bridge.validate_download_url("http://example.com/x")
    assert ok is False and "https" in why

    monkeypatch.setattr(expert_bridge, "host_is_public", lambda host: False)
    ok, why = expert_bridge.validate_download_url("https://internal.example/x")
    assert ok is False and "private" in why


def test_download_pins_first_validated_dns_answer_against_rebinding(monkeypatch):
    """The connector receives the checked IP even if DNS changes immediately."""
    import asyncio
    from types import SimpleNamespace

    import expert_bridge

    resolutions = []

    def rebinding_dns(host):
        resolutions.append(host)
        address = "93.184.216.34" if len(resolutions) == 1 else "127.0.0.1"
        return [(2, 1, 6, "", (address, 0))]

    monkeypatch.setattr(expert_bridge, "_resolve_host", rebinding_dns)

    class _Connector:
        def __init__(self):
            self._resolver = expert_bridge._PinnedResolver()
            self.connected = []
            self.server_names = []

        async def connect(self, host):
            answers = await self._resolver.resolve(host, 443, expert_bridge.socket.AF_UNSPEC)
            self.connected.extend(answer["host"] for answer in answers)
            self.server_names.extend(answer["hostname"] for answer in answers)

    class _Response:
        status = 200
        headers = {"Content-Type": "application/octet-stream"}
        content = None

        def __init__(self, connector, host):
            self.connector = connector
            self.host = host
            self.content = self

        async def __aenter__(self):
            await self.connector.connect(self.host)
            return self

        async def __aexit__(self, *exc):
            return False

        async def iter_chunked(self, _size):
            yield b"safe"

    class _Session:
        def __init__(self):
            self.connector = _Connector()

        def get(self, url, **kwargs):
            return _Response(self.connector, expert_bridge.urlsplit(url).hostname)

    bridge = expert_bridge.ExpertBridge(
        manager=SimpleNamespace(creds=SimpleNamespace()),
        tools=SimpleNamespace(tools={}, register=lambda tool: None),
    )
    session = _Session()
    status, data, _headers, _final = asyncio.run(
        bridge._fetch_limited(session, "https://rebind.example/file")
    )

    assert status == 200 and data == b"safe"
    assert resolutions == ["rebind.example"]
    assert session.connector.connected == ["93.184.216.34"]
    assert session.connector.server_names == ["rebind.example"]
    assert session.connector._resolver._pins == {"rebind.example": ["93.184.216.34"]}


def test_pinned_resolver_fails_closed_without_a_pin():
    import asyncio

    import expert_bridge

    resolver = expert_bridge._PinnedResolver()
    try:
        asyncio.run(resolver.resolve("unvalidated.example", 443, expert_bridge.socket.AF_UNSPEC))
    except OSError as exc:
        assert "validated DNS pin" in str(exc)
    else:
        raise AssertionError("unpinned hostname was resolved")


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
        def __init__(self, status, headers, chunks, connector, url):
            self.status = status
            self.headers = headers
            self.content = self
            self._chunks = chunks
            self.connector = connector
            self.url = url

        async def __aenter__(self):
            await self.connector.connect(self.url)
            return self

        async def __aexit__(self, *exc):
            return False

        async def iter_chunked(self, n):
            for chunk in self._chunks:
                yield chunk

    class _Connector:
        def __init__(self, resolver):
            self._resolver = resolver
            self.connected = []

        async def connect(self, url):
            host = expert_bridge.urlsplit(url).hostname
            resolved = await self._resolver.resolve(host, 443, expert_bridge.socket.AF_UNSPEC)
            self.connected.extend(item["host"] for item in resolved)

    class _Session:
        def __init__(self, resolver):
            self.hops = []
            self.connector = _Connector(resolver)

        def get(self, url, headers=None, allow_redirects=False, timeout=None):
            self.hops.append((url, dict(headers or {})))
            if len(self.hops) == 1:
                return _Resp(302, {"Location": "https://evil.example/file"}, [], self.connector, url)
            return _Resp(200, {"Content-Type": "text/plain"}, [b"data"], self.connector, url)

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
    monkeypatch.setattr(
        expert_bridge, "_resolve_host",
        lambda host: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )

    session = _Session(expert_bridge._PinnedResolver())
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
    assert session.connector.connected == ["93.184.216.34", "93.184.216.34"]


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


def test_oversized_http_download_never_falls_back_to_browser(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace

    import expert_bridge

    bridge = expert_bridge.ExpertBridge(
        manager=SimpleNamespace(creds=SimpleNamespace()),
        tools=SimpleNamespace(tools={}, register=lambda tool: None),
        download_dir=str(tmp_path),
    )

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def too_large(*args, **kwargs):
        raise expert_bridge.DownloadSizeLimitError("too large")

    monkeypatch.setattr(expert_bridge.aiohttp, "ClientSession", _Session)
    monkeypatch.setattr(bridge, "_fetch_limited", too_large)

    result = asyncio.run(bridge._download(
        "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc",
        "large.bin",
    ))
    assert result is None
    assert list(tmp_path.iterdir()) == []


def test_fetch_limited_enforces_declared_and_streamed_size(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace

    import expert_bridge

    monkeypatch.setattr(expert_bridge, "MAX_DOWNLOAD_BYTES", 4)
    bridge = expert_bridge.ExpertBridge(
        manager=SimpleNamespace(creds=SimpleNamespace(build_rpc_headers=lambda: {})),
        tools=SimpleNamespace(tools={}, register=lambda tool: None),
        download_dir=str(tmp_path),
    )

    class _Response:
        status = 200
        def __init__(self, headers, chunks):
            self.headers = headers
            self.content = self
            self.chunks = chunks
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def iter_chunked(self, _size):
            for chunk in self.chunks:
                yield chunk

    class _Session:
        def __init__(self, response):
            self.response = response
            self.connector = SimpleNamespace(_resolver=expert_bridge._PinnedResolver())
        def get(self, *args, **kwargs):
            return self.response

    url = "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"
    for response in (
        _Response({"Content-Length": "5"}, [b"x"]),
        _Response({}, [b"xxx", b"xx"]),
    ):
        monkeypatch.setattr(
            expert_bridge, "_resolve_host",
            lambda host: [(2, 1, 6, "", ("93.184.216.34", 0))],
        )
        try:
            asyncio.run(bridge._fetch_limited(_Session(response), url))
        except expert_bridge.DownloadSizeLimitError:
            continue
        raise AssertionError("oversized response was accepted")


def test_auth_http_statuses_do_not_use_unpinned_browser_fallback(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace

    import expert_bridge

    session_instances = []

    class _Session:
        def __init__(self, **kwargs):
            self.constructor_kwargs = kwargs
            self.connector = kwargs["connector"]
            session_instances.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(expert_bridge.aiohttp, "ClientSession", _Session)
    bridge = expert_bridge.ExpertBridge(
        manager=SimpleNamespace(creds=SimpleNamespace()),
        tools=SimpleNamespace(tools={}, register=lambda tool: None),
        download_dir=str(tmp_path),
    )
    async def fetch(_session, url):
        return current_status[0], b"", {}, url

    current_status = [401]
    monkeypatch.setattr(bridge, "_fetch_limited", fetch)
    url = "https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=abc"

    for status in (401, 403):
        current_status[0] = status
        assert asyncio.run(bridge._download(url, f"status-{status}.bin")) is None
        session_kwargs = session_instances[-1].constructor_kwargs
        assert session_kwargs["trust_env"] is False
        assert isinstance(
            session_instances[-1].connector._resolver,
            expert_bridge._PinnedResolver,
        )


def test_direct_download_ignores_preexisting_part_symlink(tmp_path):
    import expert_bridge

    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    destination = download_dir / "report.bin"
    (download_dir / "report.bin.part").symlink_to(outside)

    published = expert_bridge._publish_download(
        str(download_dir), str(destination), lambda stream: stream.write(b"safe")
    )
    assert published == str(destination)
    assert destination.read_bytes() == b"safe"
    assert outside.read_bytes() == b"keep"
    assert (download_dir / "report.bin.part").is_symlink()


def test_failed_download_write_removes_temporary_file(tmp_path):
    import expert_bridge

    download_dir = tmp_path / "downloads"
    download_dir.mkdir()

    def fail_write(stream):
        stream.write(b"partial")
        raise OSError("simulated write failure")

    try:
        expert_bridge._publish_download(
            str(download_dir), str(download_dir / "report.bin"), fail_write
        )
    except OSError:
        pass
    else:
        raise AssertionError("simulated write failure was swallowed")
    assert list(download_dir.iterdir()) == []


def test_download_destination_traversal_is_confined_to_download_dir(tmp_path):
    import expert_bridge

    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    outside = tmp_path / "outside.bin"
    destination = expert_bridge.safe_dest_path(str(download_dir), "../../outside.bin")
    assert os.path.commonpath((str(download_dir.resolve()), destination)) == str(download_dir.resolve())
    published = expert_bridge._publish_download(
        str(download_dir), destination, lambda stream: stream.write(b"inside")
    )
    assert os.path.dirname(published) == str(download_dir.resolve())
    assert not outside.exists()
