"""Санитизация трасс: UUID устройства не должен попадать в events.jsonl.

A5 payload содержал uuid в event.payload.application.uuid — этот ключ
не покрывался _SECRET_KEY (были device_uuid/device_id, но не uuid).
"""
import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


@pytest.fixture
def hook(tmp_path, monkeypatch):
    """Загружает SITE_CUSTOMIZE (из collect_alice_traces) как модуль."""
    monkeypatch.setenv("ALICE_TRACE_DIR", str(tmp_path))
    secret_env = {
        "ALICE_API_KEY": "collector-api-key-test-value",
        "DSH_SESSION_KEY": "dsh-session-key-test-value",
        "ALICE_TOKEN": "alice-token-test-value",
        "ALICE_CLI_TOKEN": "alice-cli-token-test-value",
        "ALICE_AUTH": "alice-auth-test-value",
        "YANDEX_TOKEN": "yandex-token-test-value",
        "ALICE_COOKIES": "alice-cookie-test-value",
    }
    for name in (
        "ALICE_API_KEY", "DSH_SESSION_KEY", "ALICE_TOKEN", "ALICE_CLI_TOKEN",
        "ALICE_AUTH", "YANDEX_TOKEN", "ALICE_COOKIES", "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in secret_env.items():
        monkeypatch.setenv(name, value)
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("ALICE_TRACE_ROOT", str(repo_root))
    monkeypatch.setenv("ALICE_TRACE_TOOLS_CONFIG", str(tmp_path / "no-user-config.json"))
    from collect_alice_traces import SITE_CUSTOMIZE

    hook_path = tmp_path / "hook.py"
    hook_path.write_text(SITE_CUSTOMIZE, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("_hook_under_test", hook_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from collect_alice_traces import AUTONOMOUS_DRIVER

    driver_path = tmp_path / "driver.py"
    driver_path.write_text(AUTONOMOUS_DRIVER, encoding="utf-8")
    driver_spec = importlib.util.spec_from_file_location("_driver_under_test", driver_path)
    driver = importlib.util.module_from_spec(driver_spec)
    driver_spec.loader.exec_module(driver)
    mod.driver = driver
    mod.secret_env = secret_env
    return mod


REAL_UUID = "deadbeefdeadbeefdeadbeefdeadbeef"


def test_uuid_in_nested_application_redacted(hook):
    frame = json.dumps({
        "event": {
            "header": {"namespace": "Vins", "name": "TextInput"},
            "payload": {
                "application": {
                    "uuid": REAL_UUID,
                    "device_id": REAL_UUID,
                    "app_id": "ru.yandex.webstandalone.desktop",
                }
            },
        }
    })
    out = hook._safe_frame(frame)
    assert REAL_UUID not in out["payload"], out["payload"][:400]
    parsed = json.loads(out["payload"])
    app = parsed["event"]["payload"]["application"]
    assert app["uuid"] == "[REDACTED]"
    assert app["device_id"] == "[REDACTED]"
    assert app["app_id"] == "ru.yandex.webstandalone.desktop"


def test_uuid_in_synchronize_state_redacted(hook):
    frame = json.dumps({
        "event": {
            "header": {"namespace": "System", "name": "SynchronizeState"},
            "payload": {
                "auth_token": "y0_fake",
                "uuid": REAL_UUID,
                "vins": {"application": {"device_id": REAL_UUID}},
            },
        }
    })
    out = hook._safe_frame(frame)
    assert REAL_UUID not in out["payload"]


def test_uuid_in_client_analytics_redacted(hook):
    frame = json.dumps({
        "event": {
            "header": {"namespace": "Vins", "name": "TextInput"},
            "payload": {
                "application": {"uuid": REAL_UUID},
                "client_analytics_info": {"client_url": "https://alice.yandex.ru/"},
            },
        }
    })
    out = hook._safe_frame(frame)
    assert REAL_UUID not in out["payload"]


def test_non_secret_fields_preserved(hook):
    frame = json.dumps({"name": "keep", "mode": "Base", "value": 42})
    out = hook._safe_frame(frame)
    parsed = json.loads(out["payload"])
    assert parsed == {"name": "keep", "mode": "Base", "value": 42}


def test_redact_for_archive_uuid(hook):
    """redact_for_archive (collector-сторона) тоже должен резать uuid."""
    from collect_alice_traces import redact_for_archive
    out = redact_for_archive({"uuid": REAL_UUID, "keep": "ok"})
    assert out["uuid"] == "[REDACTED]"
    assert out["keep"] == "ok"


def test_nested_secrets_and_sensitive_url_query_are_redacted(hook):
    token = "y0_nested_secret_value"
    cookie = "session-cookie-value"
    frame = json.dumps({
        "event": {
            "payload": {
                "items": [
                    {"authorization": f"OAuth {token}"},
                    {"cookie": f"Session_id={cookie}"},
                    {
                        "url": (
                            "https://example.test/download"
                            "?fileGuid=private-guid&api_key=private-key&name=report"
                        )
                    },
                ]
            }
        }
    })

    out = hook._safe_frame(frame)
    assert token not in out["payload"]
    assert cookie not in out["payload"]
    assert "private-guid" not in out["payload"]
    assert "private-key" not in out["payload"]
    assert "report" in out["payload"]


def test_plain_text_trace_redacts_auth_and_cookie_headers(hook):
    text = (
        "Authorization: Bearer y0_plaintext_secret "
        "Cookie: Session_id=plaintext-cookie; Path=/"
    )

    out = hook._safe_frame(text)

    assert "y0_plaintext_secret" not in out["payload"]
    assert "plaintext-cookie" not in out["payload"]
    assert "[REDACTED]" in out["payload"]


def test_explicit_environment_secret_values_are_redacted_from_safe_text(hook):
    raw = "before " + " | ".join(hook.secret_env.values()) + " after"

    outputs = (hook._safe_text(raw), hook.driver.safe_text(raw))

    for safe in outputs:
        for secret in hook.secret_env.values():
            assert secret not in safe
        assert safe.startswith("before ")
        assert safe.endswith(" after")
        assert "before" in safe and "after" in safe


def test_free_text_secret_key_values_are_masked_without_rewriting_prose(hook):
    raw = (
        "api_key=alpha-key apikey:beta-key password='gamma pass' "
        "secret:delta-secret access_token=epsilon-token "
        "refresh_token:zeta-token session_id=eta-session "
        "session_key=theta-session session_token=iota-session "
        "password=punctuation-secret. Keep this sentence. "
        "The password reset flow keeps the secretary informed; "
        "api_keynote=ordinary prose and session overview remain."
    )
    outputs = (hook._safe_text(raw), hook.driver.safe_text(raw))

    for safe in outputs:
        for secret in (
            "alpha-key", "beta-key", "gamma pass", "delta-secret",
            "epsilon-token", "zeta-token", "eta-session", "theta-session",
            "iota-session", "punctuation-secret",
        ):
            assert secret not in safe
        assert "The password reset flow keeps the secretary informed" in safe
        assert ". Keep this sentence." in safe
        assert "api_keynote=ordinary prose" in safe
        assert "session overview remain" in safe


def test_safe_url_keeps_structure_and_non_secret_query_values(hook):
    raw = (
        "https://example.test/download/path"
        "?api_key=url-secret&session_id=session-secret&name=report&page=3"
    )

    safe = hook._safe_url(raw)
    parsed = urlsplit(safe)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "https"
    assert parsed.netloc == "example.test"
    assert parsed.path == "/download/path"
    assert query["api_key"] == ["[REDACTED]"]
    assert query["session_id"] == ["[REDACTED]"]
    assert query["name"] == ["report"]
    assert query["page"] == ["3"]
    assert "url-secret" not in safe
    assert "session-secret" not in safe


def test_archive_redaction_masks_explicit_environment_values(hook):
    from collect_alice_traces import redact_for_archive

    safe = redact_for_archive("before " + " | ".join(hook.secret_env.values()) + " after")

    for secret in hook.secret_env.values():
        assert secret not in safe
    assert safe.startswith("before ")
    assert safe.endswith(" after")
