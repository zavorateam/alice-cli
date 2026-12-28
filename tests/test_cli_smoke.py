"""CLI: реальный запуск, реальные ветки выхода, без сетевых вызовов.

Каждый тест гоняет настоящий процесс ``alice_cli.py`` (или настоящий
``main()`` в свежем процессе) в tmp cwd, где нет ``token.txt``/cookies и
переменные окружения авторизации вычищены. Никаких подмен
``load_credentials_with_cookies`` или ``async_main``.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.live_support import free_port

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parent.parent

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_AUTH_ENV = (
    "ALICE_TOKEN", "YANDEX_TOKEN", "ALICE_COOKIES", "ALICE_API_KEY",
    "ALICE_AUTH", "ALICE_CLI_TOKEN",
)


def _clean_env(tmp_path: Path) -> dict:
    env = os.environ.copy()
    for k in _AUTH_ENV:
        env.pop(k, None)
    env["HOME"] = str(tmp_path)
    env["PYTHONPATH"] = str(ROOT)
    # Гарантируем, что CLI не полезет в интерактивный ввод даже если
    # stdin оказался tty (мы и так подаём DEVNULL).
    env["TERM"] = "dumb"
    return env


def _run_cli(tmp_path: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "alice_cli.py"), *args],
        cwd=str(tmp_path),
        env=_clean_env(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_alice_cli_help():
    r = _run_cli(Path.cwd(), "--help")
    assert r.returncode == 0, r.stderr[:500]
    out = _ANSI.sub("", r.stdout)
    assert "Alice" in out
    for flag in ("--token", "--yolo", "--thinking", "--tools-config",
                 "--no-tools", "--no-meeseeks", "--cookies", "--agent",
                 "--config", "--dialog-id", "-e", "-v"):
        assert flag in out, f"в --help отсутствует {flag}"


def test_alice_cli_no_credentials_exits_with_readable_error(tmp_path):
    """Реальный запуск без creds: не висит, код 1, читаемое сообщение."""
    started = time.monotonic()
    r = _run_cli(tmp_path, "--no-tools", "--no-meeseeks")
    elapsed = time.monotonic() - started
    out = _ANSI.sub("", r.stdout)
    assert r.returncode == 1, f"rc={r.returncode} stdout={out[:300]!r} stderr={r.stderr[:300]!r}"
    assert "Авторизация не настроена" in out
    # Никакого traceback и никакого Healthcheck-запроса в сеть.
    assert "Traceback" not in (r.stderr + out)
    assert "Healthcheck" not in out
    assert elapsed < 20, f"CLI без creds должен падать сразу, а не висеть ({elapsed:.1f}s)"
    # Ничего не создано в cwd и не записан token.txt.
    assert not (tmp_path / "token.txt").exists()


def test_alice_cli_explicit_invalid_token_is_rejected_without_fallback(tmp_path):
    """Явный --token: strict_explicit отключает fallback и падает с понятной причиной."""
    r = _run_cli(tmp_path, "--token", "not-a-real-token", "--no-tools")
    out = _ANSI.sub("", r.stdout)
    assert r.returncode == 1, f"rc={r.returncode} stderr={r.stderr[:300]!r}"
    assert "Авторизация не настроена" in out
    assert "явно заданный token" in r.stderr.lower(), r.stderr[:500]
    assert "Traceback" not in r.stderr


def test_alice_cli_invalid_config_fails_before_authentication(tmp_path):
    """Локальная ошибка TOML должна обнаруживаться до credential healthcheck."""
    missing = tmp_path / "missing-alice.toml"
    r = _run_cli(tmp_path, "--config", str(missing), "--no-tools")
    out = _ANSI.sub("", r.stdout)

    assert r.returncode == 1
    assert "файл не найден" in out
    assert str(missing) in out
    assert "Авторизация не настроена" not in out
    assert "Healthcheck" not in out
    assert "Traceback" not in (r.stdout + r.stderr)


@pytest.mark.live
def test_alice_cli_fake_token_gets_rejected_by_real_healthcheck(tmp_path):
    """Формально валидный (y0_...) но поддельный токен: CLI разбирает creds,
    идёт в настоящий verify_credentials и выходит с понятной ошибкой
    Healthcheck (код 1), а не трейсбеком и не интерактивным вводом.

    Это единственный сетевой, но офлайново-детерминированный шаг: и отказ
    Яндекса, и отсутствие сети дают одинаковый контракт (Healthcheck + rc 1).
    """
    from tests.live_support import require_live

    require_live()
    r = _run_cli(tmp_path, "--token", "y0_fake_token_for_contract_test",
                 "--no-tools", "--no-meeseeks", timeout=60.0)
    out = _ANSI.sub("", r.stdout)
    assert r.returncode == 1, f"rc={r.returncode} stdout={out[:300]!r} stderr={r.stderr[:300]!r}"
    assert "Traceback" not in (r.stdout + r.stderr)
    # Дошли до реального healthcheck (значит креды распарсились), и он отказал.
    assert "Healthcheck" in out, out[:500]
    assert "Авторизация подтверждена" not in out
    assert not (tmp_path / "token.txt").exists(), "не-интерактивный запуск не должен писать token.txt"


def test_alice_cli_import_and_main_callable_in_fresh_process(tmp_path):
    """Модуль импортируется без TTY; main()/async_main/build_arg_parser доступны.

    Импорт не должен иметь side effects (сеть, запись файлов) — проверяем,
    что в tmp cwd ничего не появилось.
    """
    code = (
        "import sys; sys.path.insert(0, %r);"
        "import alice_cli;"
        "p = alice_cli.build_arg_parser();"
        "ns = p.parse_args(['-v', '--thinking', '--yolo', '--no-tools', '--no-meeseeks']);"
        "assert callable(alice_cli.async_main) and callable(alice_cli.main);"
        "assert ns.verbose and ns.thinking and ns.yolo and ns.no_tools and ns.no_meeseeks;"
        "print('OK')"
    ) % str(ROOT)
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path), env=_clean_env(tmp_path),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0, r.stderr[:800]
    assert "OK" in r.stdout
    assert list(tmp_path.iterdir()) == [], "импорт alice_cli оставил файлы в cwd"


def test_alice_server_help():
    r = subprocess.run(
        [sys.executable, str(ROOT / "alice_server.py"), "--help"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=20,
    )
    assert r.returncode == 0, r.stderr[:500]
    for flag in ("--http", "--host", "--port", "--auth", "--token", "--cookies"):
        assert flag in r.stdout, f"в --help сервера отсутствует {flag}"


def test_alice_server_http_without_credentials_exits_1(tmp_path):
    """alice_server --http без creds: явная ошибка и код 1, сокет не открывается."""
    r = subprocess.run(
        [sys.executable, str(ROOT / "alice_server.py"), "--http", "--host", "127.0.0.1",
         "--port", str(free_port())],
        cwd=str(tmp_path), env=_clean_env(tmp_path),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 1, f"rc={r.returncode} stderr={r.stderr[-400:]!r}"
    assert "Учетные данные не найдены" in r.stderr
