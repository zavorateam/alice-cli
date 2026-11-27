"""Контракт авторизации: main-совместимый explicit source + merge OAuth/cookies."""
from pathlib import Path


def _cookies_file(tmp_path: Path) -> Path:
    p = tmp_path / ".alice_cookies"
    p.write_text(
        "Session_id=test-session; yandexuid=1234567890123456789; "
        "alice_uuid=deadbeefdeadbeefdeadbeefdeadbeef; i=42\n",
        encoding="utf-8",
    )
    return p


def test_load_or_request_credentials_accepts_explicit_cookie_source(tmp_path, monkeypatch):
    """Главный контракт main: explicit_source может быть cookies-файлом."""
    monkeypatch.chdir(tmp_path)
    p = _cookies_file(tmp_path)
    from alice_auth import load_or_request_credentials

    creds = load_or_request_credentials(
        explicit_source=str(p), allow_interactive=False,
    )
    assert creds is not None
    assert creds.auth_type == "cookies"
    assert "Session_id=test-session" in creds.cookie_header


def test_both_oauth_and_cookies_merge(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cookies = _cookies_file(tmp_path)
    token = tmp_path / "token.txt"
    token.write_text("y0_test_oauth_token\n", encoding="utf-8")
    from alice_auth import load_credentials_with_cookies

    creds = load_credentials_with_cookies(
        token_source=str(token), cookies_source=str(cookies),
        allow_interactive=False,
    )
    assert creds is not None
    assert creds.auth_type == "both"
    assert creds.token == "y0_test_oauth_token"
    assert "Session_id=test-session" in creds.cookie_header
