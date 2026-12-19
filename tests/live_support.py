"""Общие помощники для live/integration/e2e тестов.

Маркеры:
  - ``integration`` — реальные компоненты без сети и без credentials;
  - ``e2e``         — сквозной сценарий через реальный HTTP/stdio слой;
  - ``live``        — реальные запросы к Яндекс Алисе (нужен ALICE_LIVE=1).

Правило: пропущенный тест (skip) НЕ равен PASS. Поэтому ``require_live``
всегда завершается явным ``pytest.skip`` с причиной, а не тихим ``return``.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

import pytest

LIVE_ENV = "ALICE_LIVE"
_TRUTHY = {"1", "true", "yes", "on"}

# Repository root: the directory containing alice_server.py / tools/.
# Credential files are resolved relative to it because alice_auth reads
# DEFAULT_TOKEN_CANDIDATES / DEFAULT_COOKIE_CANDIDATES from the cwd.
REPO_ROOT = Path(__file__).resolve().parent.parent

# Same default file names as alice_auth.DEFAULT_TOKEN_CANDIDATES and
# alice_auth.DEFAULT_COOKIE_CANDIDATES (token files are preferred).
TOKEN_FILENAMES = ("token.txt", ".alice_token")
COOKIE_FILENAMES = (".alice_cookies", "cookies.txt")


def live_enabled() -> bool:
    """True, когда включён live-режим (ALICE_LIVE=1/true/yes/on)."""
    return os.environ.get(LIVE_ENV, "").strip().lower() in _TRUTHY


def require_live() -> None:
    """Пропустить тест с явной причиной, если live-режим выключен."""
    if not live_enabled():
        pytest.skip(
            f"live tests disabled: set {LIVE_ENV}=1 to run against real Alice"
        )


def _first_existing(names: tuple[str, ...], root: Path) -> Optional[Path]:
    for name in names:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def find_credentials_path(root: Optional[Path] = None) -> Optional[Path]:
    """Путь к первому найденному файлу credentials, или None.

    Проверяет те же имена по умолчанию, что читает ``alice_auth`` из cwd:
    ``token.txt`` / ``.alice_token`` (приоритет) и
    ``.alice_cookies`` / ``cookies.txt``. ``root`` по умолчанию — корень репо.
    """
    base = REPO_ROOT if root is None else Path(root)
    return _first_existing(TOKEN_FILENAMES, base) or _first_existing(
        COOKIE_FILENAMES, base
    )


def require_credentials(root: Optional[Path] = None) -> Path:
    """Вернуть путь к credentials или skip с явной причиной, если их нет.

    Skip, а не тихий return: отсутствие credentials — это «не запускалось»,
    а не PASS. Для env-only варианта (ALICE_TOKEN/ALICE_COOKIES) путь не
    нужен — вызывайте ``require_live()`` напрямую.
    """
    path = find_credentials_path(root)
    if path is None:
        pytest.skip(
            "no Alice credentials found: expected one of "
            f"{', '.join(TOKEN_FILENAMES + COOKIE_FILENAMES)} in "
            f"{REPO_ROOT} (run `alice_cli.py login` or set ALICE_TOKEN)"
        )
    return path


def free_port() -> int:
    """Вернуть свободный TCP-порт на 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(port: int, timeout: float = 90.0, proc=None) -> None:
    """Дождаться готовности gateway (200 на /v1/models).

    Если передан ``proc`` — следим, что процесс не упал: иначе жаловаться
    будем не «timeout», а реальным кодом возврата и хвостом stderr.
    """
    import urllib.error
    import urllib.request

    deadline = time.time() + timeout
    last_err: Optional[Exception] = None
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            stderr = ""
            try:
                raw = proc.stderr.read() if proc.stderr is not None else b""
                stderr = (
                    raw.decode("utf-8", "replace")
                    if isinstance(raw, bytes) else str(raw)
                )
            except Exception:  # noqa: BLE001 - диагностика не должна падать
                pass
            raise RuntimeError(
                f"gateway process exited early (rc={proc.returncode}); "
                f"stderr tail={stderr[-1200:]!r}"
            )
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/v1/models", timeout=2.0
            ) as r:
                if r.status == 200:
                    return
        except (OSError, urllib.error.URLError) as e:
            last_err = e
        time.sleep(0.3)
    raise TimeoutError(
        f"gateway on 127.0.0.1:{port} not ready in {timeout}s: {last_err!r}"
    )


def _terminate(proc) -> None:
    """Погасить subprocess: SIGTERM → wait → SIGKILL; закрыть pipe'ы."""
    import signal

    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=15.0)
            except Exception:  # noqa: BLE001 - пробуем SIGKILL ниже
                try:
                    proc.kill()
                    proc.wait(timeout=10.0)
                except Exception:  # noqa: BLE001 - последний шанс, молча не выйдет
                    pass
    except (OSError, ProcessLookupError):
        pass
    finally:
        for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


@contextlib.contextmanager
def gateway_server(port: Optional[int] = None) -> Iterator[str]:
    """Поднять НАСТОЯЩИЙ gateway отдельным процессом на 127.0.0.1.

    Запускает ``alice_server.py --http`` как subprocess — ровно тот же
    путь, что в продакшене (credentials → verify → AliceAgentManager →
    catalog.warm_up → attach_openai_routes → uvicorn). In-process вариант
    не годится: AliceAgentManager привязывает WS к event loop, созданному
    при initialize, а uvicorn поднимает свой loop — соединение умирает и
    /v1/chat/completions отвечает 502.

    Возвращает base_url вида ``http://127.0.0.1:PORT``. Гарантирует
    корректное завершение процесса в finally.
    """
    import subprocess
    import sys

    chosen = port if port is not None else free_port()
    base_url = f"http://127.0.0.1:{chosen}"
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("PYTHONPATH", str(REPO_ROOT))

    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "alice_server.py"),
         "--http", "--host", "127.0.0.1", "--port", str(chosen)],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_ready(chosen, proc=proc)
        yield base_url
    finally:
        _terminate(proc)
