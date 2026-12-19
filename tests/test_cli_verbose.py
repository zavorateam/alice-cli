"""CLI --verbose: logging.basicConfig -> INFO-логи WS-транспорта.

Уровни:
- AST-инвариант: basicConfig живёт в async_main под args.verbose, не в main().
- Реальный subprocess ``alice_cli.py -v`` в чистом cwd без creds:
  async_main доходит до выхода по отсутствию creds (SystemExit(1)) и при
  этом root logger реально становится INFO со StreamHandler; без -v — WARNING.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parent.parent
_AUTH_ENV = ("ALICE_TOKEN", "YANDEX_TOKEN", "ALICE_COOKIES", "ALICE_API_KEY")


def _clean_env(home: str) -> dict:
    env = os.environ.copy()
    for k in _AUTH_ENV:
        env.pop(k, None)
    env["HOME"] = home
    env["PYTHONPATH"] = str(ROOT)
    return env


def _clean_tmp(tmp_path):
    """Свежий cwd без token.txt/.alice_cookies — иначе CLI подхватит creds репо."""
    return tmp_path, _clean_env(str(tmp_path))


def _find_funcs():
    src = (ROOT / "alice_cli.py").read_text()
    tree = ast.parse(src)
    async_main = next(
        (n for n in ast.walk(tree)
         if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_main"),
        None,
    )
    main = next(
        (n for n in tree.body
         if isinstance(n, ast.FunctionDef) and n.name == "main"),
        None,
    )
    assert async_main is not None, "async_main не найден"
    assert main is not None, "main не найден"
    return src, async_main, main


def test_verbose_basicconfig_lives_in_async_main_only():
    src, async_main, main = _find_funcs()
    body = ast.get_source_segment(src, async_main) or ""
    assert "logging.basicConfig" in body, "async_main не вызывает logging.basicConfig"
    assert "args.verbose" in body, "basicConfig не привязан к args.verbose"
    main_body = ast.get_source_segment(src, main) or ""
    assert "logging.basicConfig" not in main_body, (
        "basicConfig в main() — должно быть в async_main под args.verbose"
    )


def _run_async_main(tmp_path, extra_args: list[str]) -> subprocess.CompletedProcess:
    """Реальный async_main в свежем процессе; печатает EXIT/LEVEL/HANDLERS."""
    code = """
import asyncio, logging, sys
sys.path.insert(0, %r)
import alice_cli
sys.argv = ["alice_cli.py", *%r]
try:
    asyncio.run(alice_cli.async_main())
except SystemExit as e:
    code = e.code
else:
    code = 0
root = logging.getLogger()
handlers = [h for h in root.handlers if isinstance(h, logging.StreamHandler)]
print("EXIT=%%s LEVEL=%%s HANDLERS=%%d" %% (code, logging.getLevelName(root.level), len(handlers)))
""" % (str(ROOT), list(extra_args))
    cwd, env = _clean_tmp(tmp_path)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=30,
    )


def test_verbose_flag_sets_root_logger_to_info(tmp_path):
    """-v включает INFO на root logger до выхода по отсутствию creds."""
    r = _run_async_main(tmp_path, ["-v", "--no-tools", "--no-meeseeks"])
    assert r.returncode == 0, r.stderr[-800:]
    assert "EXIT=1" in r.stdout, r.stdout
    assert "LEVEL=INFO" in r.stdout, (
        f"-v не включил INFO на root logger: {r.stdout!r} stderr={r.stderr[-400:]!r}"
    )
    assert "HANDLERS=1" in r.stdout, r.stdout


def test_verbose_off_keeps_warning_level(tmp_path):
    """Контраст: без -v root logger остаётся WARNING (не INFO)."""
    r = _run_async_main(tmp_path, ["--no-tools", "--no-meeseeks"])
    assert r.returncode == 0, r.stderr[-800:]
    assert "EXIT=1" in r.stdout, r.stdout
    assert "LEVEL=WARNING" in r.stdout, r.stdout


def test_cli_help_still_works():
    r = subprocess.run(
        [sys.executable, str(ROOT / "alice_cli.py"), "--help"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=20,
    )
    assert r.returncode == 0
    assert "--verbose" in r.stdout
    assert "--thinking" in r.stdout
