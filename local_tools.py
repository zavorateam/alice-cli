#!/usr/bin/env python3
"""
Local Tool Registry: shell, файлы (expanduser, root-jail), MCP stdio, WriteFile.
"""
import asyncio
import fnmatch
import json
import logging
import os
import re
import shlex
import signal
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger("local_tools")
MAX_OUTPUT_BYTES = 8192
MCP_STDIO_MAX_LINE_BYTES = 64 * 1024
SHELL_META = [";", "|", "&", "`", "$(", ">", "<", "\n"]

# --- security: env shell-процесса (audit H5) ---
# Не пробрасываем дочернему shell'у переменные, значения которых модель может
# прочитать через `env`/`printenv` и отправить на серверы Яндекса.
_SECRET_ENV_MARKERS = (
    "ALICE_", "YANDEX", "TOKEN", "SECRET", "COOKIE", "PASSWORD", "PASSWD",
    "API_KEY", "APIKEY", "CREDENTIAL", "AWS_", "PRIVATE_KEY",
    "SSH_AUTH_SOCK", "GPG_AGENT", "DSH_",
    # `*_PASS` (DB_PASS, MYSQL_PASS), `*_AUTH` (MY_AUTH, AUTH_HEADER) и
    # `*_SESSION*` (SESSION_ID, SESSION_TOKEN) — такие же секреты, но
    # прежний список их пропускал в дочерний процесс.
    "PASS", "AUTH", "SESSION", "BEARER", "JWT", "SIGNATURE", "SALT",
)


def sanitize_shell_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Минимальное окружение для shell: без токенов, куки и ключей (H5).

    По умолчанию берётся os.environ и из него выкидываются «секретные»
    переменные; PATH/HOME/LANG и т.п. остаются, чтобы обычные команды работали.
    """
    source = dict(os.environ if env is None else env)
    cleaned: Dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if any(marker in upper for marker in _SECRET_ENV_MARKERS):
            continue
        cleaned[key] = value
    return cleaned


# --- security: sensitive path denylist (audit C3/H6) ---
# Даже внутри files.root модель не должна читать/отправлять известные места
# хранения секретов. Override — только files.allow_sensitive_paths=true.
SENSITIVE_DIR_NAMES = frozenset({
    ".ssh", ".aws", ".gnupg", ".dsh", ".kube", ".password-store",
})
SENSITIVE_PATH_MARKERS = (
    ".config/gcloud",
    ".config/google-chrome",
    ".config/chromium",
    ".config/brave-browser",
    ".config/microsoft-edge",
    ".config/gh",
    ".mozilla",
    "library/keychains",
    "library/application support/google/chrome",
    "library/application support/firefox",
    "library/application support/brave",
    "library/safari",
    "library/cookies",
    "appdata/local/google/chrome/user data",
    "appdata/roaming/mozilla",
)
SENSITIVE_FILE_NAMES = frozenset({
    "token.txt", ".alice_cookies", ".alice_token", ".alice_device_uuid",
    "cookies.txt", ".netrc", ".env",
})
SENSITIVE_FILE_GLOBS = (
    "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    ".env.*", "*.env",
)

SENSITIVE_PATH_DENIED = (
    "Доступ к чувствительному пути запрещён: {path}. "
    "Override: files.allow_sensitive_paths=true в alice_tools.json"
)


def is_sensitive_path(path: str) -> bool:
    """True, если путь после realpath указывает на место хранения секретов.

    Ошибки нормализации трактуются как «запрещено» (fail-closed).
    """
    if not path:
        return False
    try:
        real = os.path.realpath(os.path.expanduser(path))
    except (OSError, ValueError):
        return True
    base = os.path.basename(real.rstrip(os.sep)).lower()
    if base in SENSITIVE_FILE_NAMES:
        return True
    if any(fnmatch.fnmatchcase(base, pattern) for pattern in SENSITIVE_FILE_GLOBS):
        return True
    normalized = real.replace(os.sep, "/").lower()
    parts = [p for p in normalized.split("/") if p]
    if any(part in SENSITIVE_DIR_NAMES for part in parts):
        return True
    padded = "/" + normalized.strip("/") + "/"
    if any(f"/{marker}/" in padded for marker in SENSITIVE_PATH_MARKERS):
        return True
    return False


@dataclass
class ToolResult:
    success: bool
    output: str
    error: Optional[str] = None
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    exit_code: Optional[int] = None
    stderr_suppressed: bool = False


class LocalTool:
    name: str = ""
    description: str = ""
    arg_schema: Dict[str, Any] = {}

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        raise NotImplementedError

    def describe(self) -> str:
        props = self.arg_schema.get("properties", {})
        required = set(self.arg_schema.get("required", []))
        parts = [f"{n}{'*' if n in required else ''}:{d.get('type', 'any')}"
                 for n, d in props.items()]
        args_str = ", ".join(parts) if parts else "—"
        return f"- {self.name}({args_str}): {self.description}"


class ShellTool(LocalTool):
    """
    strict=True  → shell=False, exec, whitelist + запрет метасимволов.
    strict=False → shell=True, shell syntax разрешён; blocklist проверяет первые
                   токены команд, разделённых ;, |, &&, || и newline. Это
                   удобный фильтр, не полноценный parser/security boundary.
    """
    name = "shell"
    description = "Выполнить shell-команду на машине пользователя. Возвращает stdout+stderr."
    arg_schema = {
        "type": "object",
        "properties": {"cmd": {"type": "string"}},
        "required": ["cmd"],
    }

    def __init__(
        self,
        allowed: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        timeout: float = 15.0,
        strict: bool = True,
        blocklist: Optional[List[str]] = None,
    ):
        self.allowed = allowed
        self.cwd = os.path.expanduser(cwd) if cwd else os.getcwd()
        self.timeout = timeout
        self.strict = strict
        self.blocklist = blocklist or []
        self._forbidden_chars = SHELL_META

    @staticmethod
    def _split_shell_commands(cmd: str) -> List[str]:
        """Split shell command lists without treating quoted text/heredocs as code.

        Newlines are shell command separators outside quotes. A simple splitlines()
        would misclassify multiline quoted arguments and here-document contents.
        This scanner tracks quoting/escapes and skips each here-document body.
        """
        parts: List[str] = []
        current: List[str] = []
        heredocs: List[Tuple[str, bool]] = []
        quote: Optional[str] = None
        escaped = False
        i = 0

        def heredoc_at(pos: int) -> Tuple[Optional[Tuple[str, bool]], int]:
            j = pos + 2
            strip_tabs = j < len(cmd) and cmd[j] == "-"
            if strip_tabs:
                j += 1
            while j < len(cmd) and cmd[j] in " \t":
                j += 1
            start = j
            delimiter_quote: Optional[str] = None
            delimiter_escaped = False
            while j < len(cmd):
                char = cmd[j]
                if delimiter_escaped:
                    delimiter_escaped = False
                elif char == "\\" and delimiter_quote != "'":
                    delimiter_escaped = True
                elif delimiter_quote:
                    if char == delimiter_quote:
                        delimiter_quote = None
                elif char in ("'", '"'):
                    delimiter_quote = char
                elif char.isspace() or char in ";|&<>():":
                    break
                j += 1
            raw = cmd[start:j]
            if not raw or delimiter_quote:
                return None, j
            try:
                words = shlex.split(raw)
            except ValueError:
                return None, j
            return ((words[0], strip_tabs) if words else None), j

        while i < len(cmd):
            char = cmd[i]
            if escaped:
                current.append(char)
                escaped = False
                i += 1
                continue
            if quote:
                current.append(char)
                if char == "\\" and quote == '"':
                    escaped = True
                elif char == quote:
                    quote = None
                i += 1
                continue
            if char == "\\":
                current.append(char)
                escaped = True
                i += 1
                continue
            if char in ("'", '"'):
                quote = char
                current.append(char)
                i += 1
                continue
            if cmd.startswith("<<<", i):
                current.append("<<<")
                i += 3
                continue
            if cmd.startswith("<<", i):
                heredoc, end = heredoc_at(i)
                current.append(cmd[i:end])
                if heredoc:
                    heredocs.append(heredoc)
                i = max(end, i + 2)
                continue
            if char in "\n;|" or cmd.startswith("&&", i) or cmd.startswith("||", i):
                parts.append("".join(current))
                current = []
                if char == "\n":
                    i += 1
                    # Here-document bodies begin after the complete command line.
                    for delimiter, strip_tabs in heredocs:
                        while i < len(cmd):
                            line_end = cmd.find("\n", i)
                            if line_end < 0:
                                line = cmd[i:]
                                i = len(cmd)
                            else:
                                line = cmd[i:line_end]
                                i = line_end + 1
                            # CRLF is a single line ending; strip its CR before
                            # matching the here-document delimiter.
                            line = line.removesuffix("\r")
                            compare = line.lstrip("\t") if strip_tabs else line
                            if compare == delimiter:
                                break
                    heredocs = []
                    continue
                if cmd.startswith(("&&", "||"), i):
                    i += 2
                else:
                    i += 1
                continue
            current.append(char)
            i += 1

        parts.append("".join(current))
        return parts

    @staticmethod
    def _extract_command_heads(cmd: str) -> List[str]:
        parts = ShellTool._split_shell_commands(cmd)
        heads: List[str] = []
        for part in parts:
            part = part.strip()
            if not part:
                continue
            try:
                tokens = shlex.split(part)
            except ValueError:
                tokens = part.split()
            if tokens:
                head = os.path.basename(tokens[0].strip())
                heads.append(head)
        return heads

    def _check_blocklist(self, cmd: str) -> Optional[str]:
        if not self.blocklist:
            return None
        heads = self._extract_command_heads(cmd)
        blocked = set(self.blocklist)
        for head in heads:
            if head in blocked:
                return f"Команда {head!r} заблокирована (blocklist)"
        return None

    def _check_strict(self, cmd: str) -> Optional[str]:
        if not self.strict:
            return None
        for ch in self._forbidden_chars:
            if ch in cmd:
                return f"Запрещённый символ {ch!r} (strict mode)"
        return None

    async def execute(self, args: Dict[str, Any]) -> ToolResult:
        cmd = (args.get("cmd") or "").strip()
        if not cmd:
            return ToolResult(False, "", "Пустая команда")

        block_err = self._check_blocklist(cmd)
        if block_err:
            return ToolResult(False, "", block_err)

        strict_err = self._check_strict(cmd)
        if strict_err:
            return ToolResult(False, "", strict_err)

        # H5: дочерний shell не должен видеть ALICE_TOKEN/YANDEX*/COOKIE/и т.п.
        child_env = sanitize_shell_env()
        # H6/M: отдельная сессия → killpg на таймауте убьёт и потомков.
        spawn_kwargs: Dict[str, Any] = {
            "cwd": self.cwd,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": child_env,
        }
        if os.name != "nt":
            spawn_kwargs["start_new_session"] = True

        tokens: Optional[List[str]] = None
        if self.strict and self.allowed:
            try:
                tokens = shlex.split(cmd)
            except ValueError as e:
                return ToolResult(False, "", f"Ошибка разбора: {e}")
            if not tokens:
                return ToolResult(False, "", "Пустая команда")
            if tokens[0] not in self.allowed:
                return ToolResult(False, "", f"Команда {tokens[0]!r} не в whitelist")

        if self.strict:
            if tokens is None:
                tokens = shlex.split(cmd)
            tokens = [os.path.expanduser(t) if t.startswith("~") else t for t in tokens]
            proc = await asyncio.create_subprocess_exec(*tokens, **spawn_kwargs)
        else:
            proc = await asyncio.create_subprocess_shell(cmd, **spawn_kwargs)

        process_group_id = (
            proc.pid if os.name == "posix" and isinstance(proc.pid, int) and proc.pid > 1
            else None
        )
        if not hasattr(proc, "stdout") or not hasattr(proc, "stderr"):
            # Compatibility for lightweight legacy test doubles. Real asyncio
            # subprocesses always expose both PIPE-backed StreamReaders below.
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=self.timeout,
                )
            except asyncio.TimeoutError:
                self._kill_process_group(proc, process_group_id)
                await proc.wait()
                return self._build_result(
                    cmd, {"stdout": b"", "stderr": b""},
                    {"stdout": 0, "stderr": 0}, proc.returncode, timeout=self.timeout,
                )
            except asyncio.CancelledError:
                self._kill_process_group(proc, process_group_id)
                raise
            captured_stdout = stdout[:MAX_OUTPUT_BYTES]
            captured_stderr = stderr[:max(0, MAX_OUTPUT_BYTES - len(captured_stdout))]
            return self._build_result(
                cmd,
                {"stdout": captured_stdout, "stderr": captured_stderr},
                {"stdout": len(stdout), "stderr": len(stderr)},
                proc.returncode,
            )

        captured = {"stdout": bytearray(), "stderr": bytearray()}
        totals = {"stdout": 0, "stderr": 0}
        capture_state = {"bytes": 0}
        stdout_task = asyncio.create_task(self._drain_bounded_stream(
            proc.stdout, "stdout", captured, totals, capture_state,
        ))
        stderr_task = asyncio.create_task(self._drain_bounded_stream(
            proc.stderr, "stderr", captured, totals, capture_state,
        ))
        wait_task = asyncio.create_task(proc.wait())
        reader_tasks = (stdout_task, stderr_task)
        all_tasks = (*reader_tasks, wait_task)
        timed_out = False
        try:
            _done, pending = await asyncio.wait(all_tasks, timeout=self.timeout)
            if pending:
                timed_out = True
                raise asyncio.TimeoutError
            await asyncio.gather(*all_tasks)
        except asyncio.TimeoutError:
            await asyncio.shield(self._abort_process_tree(
                proc, process_group_id, wait_task, reader_tasks,
            ))
        except asyncio.CancelledError:
            await asyncio.shield(self._abort_process_tree(
                proc, process_group_id, wait_task, reader_tasks,
            ))
            raise
        except BaseException:
            await asyncio.shield(self._abort_process_tree(
                proc, process_group_id, wait_task, reader_tasks,
            ))
            raise

        return self._build_result(
            cmd, captured, totals, proc.returncode,
            timeout=self.timeout if timed_out else None,
        )

    @staticmethod
    def _build_result(cmd, captured, totals, returncode, timeout=None) -> ToolResult:
        out = bytes(captured["stdout"]).decode("utf-8", errors="replace")
        err = bytes(captured["stderr"]).decode("utf-8", errors="replace")
        captured_bytes = len(captured["stdout"]) + len(captured["stderr"])
        total_bytes = totals["stdout"] + totals["stderr"]
        combined = out + (f"\n[stderr]\n{err}" if err else "")
        if total_bytes > captured_bytes:
            combined += (
                f"\n... [truncated: captured {captured_bytes} of {total_bytes} bytes; "
                f"stdout={totals['stdout']} bytes, stderr={totals['stderr']} bytes]"
            )
        # Не считаем подавлением упоминание в кавычках/аргументах.
        cmd_for_detect = re.sub(r"'[^']*'|\"[^\"]*\"", "", cmd)
        suppressed = (totals["stderr"] == 0) and bool(
            re.search(r"(?:2\s*>>?\s*|&>\s*)/dev/null", cmd_for_detect)
        )
        return ToolResult(
            timeout is None and returncode == 0,
            combined,
            f"Таймаут {timeout}s" if timeout is not None else (
                None if returncode == 0 else f"exit {returncode}"
            ),
            stdout=out, stderr=err, exit_code=returncode,
            stderr_suppressed=suppressed,
        )

    @staticmethod
    async def _drain_bounded_stream(stream, name, captured, totals, capture_state):
        """Drain fully; the first bytes read across both pipes share one cap."""
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                return
            totals[name] += len(chunk)
            remaining = MAX_OUTPUT_BYTES - capture_state["bytes"]
            if remaining > 0:
                kept = chunk[:remaining]
                captured[name].extend(kept)
                capture_state["bytes"] += len(kept)

    @staticmethod
    def _kill_process_group(proc, process_group_id: Optional[int] = None) -> None:
        """Kill the isolated POSIX group; non-POSIX fallback owns only the leader."""
        pgid = process_group_id
        if pgid is None and os.name == "posix":
            # Compatibility for direct helper callers; production captures the
            # PID/PGID at spawn so this lookup is not needed after leader exit.
            try:
                pgid = os.getpgid(proc.pid)
            except (ProcessLookupError, PermissionError, OSError):
                pgid = None
        if os.name == "posix" and isinstance(pgid, int) and pgid > 1 and pgid == proc.pid:
            try:
                os.killpg(pgid, signal.SIGKILL)
                return
            except ProcessLookupError:
                pass
            except (PermissionError, OSError):
                logger.warning("Shell process-group kill failed: pgid=%s", pgid)
        # asyncio's portable Windows Process API exposes only the direct
        # process handle here, not a Job Object for descendant-tree termination.
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass

    @staticmethod
    def _close_process_pipes(proc) -> None:
        """Close parent pipe transports if an escaped descendant keeps them open."""
        transport = getattr(proc, "_transport", None)
        get_pipe_transport = getattr(transport, "get_pipe_transport", None)
        if not callable(get_pipe_transport):
            return
        for fd in (1, 2):
            try:
                pipe_transport = get_pipe_transport(fd)
                if pipe_transport is not None:
                    pipe_transport.close()
            except (AttributeError, OSError):
                pass

    @classmethod
    async def _abort_process_tree(cls, proc, process_group_id, wait_task, reader_tasks):
        """Kill the owned group and bound all process/pipe cleanup waits."""
        cls._kill_process_group(proc, process_group_id)
        try:
            await asyncio.wait_for(asyncio.shield(wait_task), timeout=1.0)
        except (asyncio.TimeoutError, ProcessLookupError):
            pass

        _done, pending = await asyncio.wait(reader_tasks, timeout=0.5)
        if pending:
            cls._close_process_pipes(proc)
            for task in pending:
                task.cancel()
        await asyncio.gather(*reader_tasks, return_exceptions=True)
        if not wait_task.done():
            wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)


class ReadFileTool(LocalTool):
    name = "read_file"
    description = "Прочитать текстовый файл (UTF-8)."
    arg_schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

    def __init__(self, root: str = "/", max_bytes: int = MAX_OUTPUT_BYTES,
                 allow_sensitive: bool = False):
        self.root = os.path.realpath(os.path.expanduser(root))
        self.max_bytes = max_bytes
        self.allow_sensitive = allow_sensitive

    async def execute(self, args):
        path = (args.get("path") or "").strip()
        if not path:
            return ToolResult(False, "", "Пустой path")
        real = os.path.realpath(os.path.expanduser(path))
        if not (real == self.root or real.startswith(self.root + os.sep)):
            return ToolResult(False, "", f"Путь вне {self.root} (задайте files.root в конфиге)")
        if not self.allow_sensitive and is_sensitive_path(real):
            return ToolResult(False, "", SENSITIVE_PATH_DENIED.format(path=real))
        try:
            with open(real, "rb") as f:
                data = f.read(self.max_bytes + 1)
            truncated = len(data) > self.max_bytes
            text = data[:self.max_bytes].decode("utf-8", errors="replace")
            if truncated:
                text += "\n... [truncated]"
            return ToolResult(True, text)
        except Exception as e:
            return ToolResult(False, "", str(e))


class ListDirTool(LocalTool):
    name = "list_dir"
    description = "Список файлов в директории."
    arg_schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

    def __init__(self, root: str = "/", allow_sensitive: bool = False):
        self.root = os.path.realpath(os.path.expanduser(root))
        self.allow_sensitive = allow_sensitive

    async def execute(self, args):
        path = (args.get("path") or "").strip()
        if not path:
            return ToolResult(False, "", "Пустой path")
        real = os.path.realpath(os.path.expanduser(path))
        if not (real == self.root or real.startswith(self.root + os.sep)):
            return ToolResult(
                False, "",
                f"Путь вне {self.root}. Текущий root — задайте files.root в alice_tools.json"
            )
        if not self.allow_sensitive and is_sensitive_path(real):
            return ToolResult(False, "", SENSITIVE_PATH_DENIED.format(path=real))
        try:
            entries = []
            for name in sorted(os.listdir(real)):
                full = os.path.join(real, name)
                # Не рекламируем модели имена секретных файлов/каталогов.
                if not self.allow_sensitive and is_sensitive_path(full):
                    continue
                kind = "DIR " if os.path.isdir(full) else "FILE"
                size = os.path.getsize(full) if os.path.isfile(full) else 0
                entries.append(f"{kind} {size:>8} {name}")
            return ToolResult(True, "\n".join(entries) or "(пусто)")
        except Exception as e:
            return ToolResult(False, "", str(e))


class AttachFileTool(LocalTool):
    name = "attach_file"
    description = (
        "Прикрепить локальный файл к чату — Алиса сможет его увидеть "
        "(OCR, изображения, документы, PDF, DOCX). Файл прикрепляется к следующему сообщению."
    )
    arg_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "title": {"type": "string"},
        },
        "required": ["path"],
    }

    def __init__(self, root: str = "/", max_bytes: int = 20 * 1024 * 1024,
                 allow_sensitive: bool = False):
        self.root = os.path.realpath(os.path.expanduser(root))
        self.max_bytes = max_bytes
        self.allow_sensitive = allow_sensitive

    async def execute(self, args):
        path = (args.get("path") or "").strip()
        if not path:
            return ToolResult(False, "", "Пустой path")
        real = os.path.realpath(os.path.expanduser(path))
        if not (real == self.root or real.startswith(self.root + os.sep)):
            return ToolResult(False, "", f"Путь вне {self.root}")
        if not self.allow_sensitive and is_sensitive_path(real):
            return ToolResult(False, "", SENSITIVE_PATH_DENIED.format(path=real))
        if not os.path.isfile(real):
            return ToolResult(False, "", f"Файл не найден: {real}")
        size = os.path.getsize(real)
        if size > self.max_bytes:
            return ToolResult(False, "", f"Файл слишком большой: {size} > {self.max_bytes}")

        title = args.get("title") or os.path.basename(real)
        return ToolResult(
            success=True,
            output=f"Файл {title} ({size} байт) подготовлен к прикреплению.",
            attachments=[{"path": real, "title": title}],
        )


class WriteFileTool(LocalTool):
    name = "write_file"
    description = (
        "Сохранить текст в файл на диске пользователя. "
        "Создаёт директории. Используй для .txt, .csv, .md, .py, .json, .html, .yaml."
    )
    arg_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Абсолютный путь или относительно write_root"},
            "content": {"type": "string", "description": "Содержимое файла"},
            "mode": {"type": "string", "enum": ["w", "a"], "default": "w",
                     "description": "w = перезаписать, a = дозаписать"},
            "encoding": {"type": "string", "default": "utf-8"},
        },
        "required": ["path", "content"],
    }

    def __init__(self, root: str = "~/Downloads", max_bytes: int = 10 * 1024 * 1024,
                 allow_sensitive: bool = False):
        self.root = os.path.realpath(os.path.expanduser(root))
        self.max_bytes = max_bytes
        self.allow_sensitive = allow_sensitive

    @staticmethod
    def _atomic_write(real: str, data: bytes, file_mode: int = 0o600) -> None:
        """Запись через temp-файл в той же директории + os.replace (атомарно).

        Гарантирует: файл не остаётся частично записанным при сбое, права 0600.
        """
        directory = os.path.dirname(real) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".alice_write_", dir=directory)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, file_mode)
            os.replace(tmp, real)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    async def execute(self, args):
        path = (args.get("path") or "").strip()
        content = args.get("content", "")
        mode = args.get("mode", "w")
        encoding = args.get("encoding", "utf-8")

        if not path:
            return ToolResult(False, "", "Пустой path")
        if mode not in ("w", "a"):
            return ToolResult(False, "", f"Неверный mode: {mode}")

        expanded = os.path.expanduser(path)
        if not os.path.isabs(expanded):
            expanded = os.path.join(self.root, expanded)
        real = os.path.realpath(expanded)

        if not (real == self.root or real.startswith(self.root + os.sep)):
            return ToolResult(
                False, "",
                f"Путь вне write_root ({self.root}). Используй путь внутри {self.root}"
            )
        if not self.allow_sensitive and is_sensitive_path(real):
            return ToolResult(False, "", SENSITIVE_PATH_DENIED.format(path=real))

        content_bytes = content.encode(encoding, errors="replace")
        size = len(content_bytes)
        if size > self.max_bytes:
            return ToolResult(False, "", f"Содержимое слишком большое: {size} > {self.max_bytes}")

        data = content_bytes
        if mode == "a":
            try:
                with open(real, "rb") as f:
                    data = f.read() + content_bytes
            except FileNotFoundError:
                data = content_bytes

        try:
            self._atomic_write(real, data)
            verb = "дописан" if mode == "a" else "сохранён"
            return ToolResult(True, f"Файл {verb}: {real} ({size} байт)")
        except Exception as e:
            return ToolResult(False, "", f"Ошибка записи: {e}")


class McpStdioClient:
    PROTOCOL_VERSION = "2024-11-05"

    def __init__(self, name: str, command: List[str], env: Optional[Dict[str, str]] = None):
        self.name = name
        self.command = command
        # MCP-серверы тоже не должны видеть credentials из окружения
        # (ALICE_TOKEN/YANDEX_TOKEN/cookies); явный env конфига разрешён.
        self.env = sanitize_shell_env()
        self.env.update(env or {})
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._req_id = 0
        self._pending: Dict[Any, asyncio.Future] = {}
        self._tasks: List[asyncio.Task] = []
        self.tools: List[Dict[str, Any]] = []
        self._closed = False
        # POSIX children are started as session leaders, so their PID is the
        # private process-group ID. Keep that identity even after the leader
        # exits: MCP servers may leave descendants behind.
        self._process_group_id: Optional[int] = None

    async def start(self):
        if self.proc is not None or self._closed:
            raise RuntimeError("MCP client can only be started once")
        spawn_options = {}
        if os.name == "posix":
            # A fresh session prevents signals from reaching the caller's
            # process group and gives this client an isolated descendant tree.
            spawn_options["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self.env,
            limit=MCP_STDIO_MAX_LINE_BYTES,
            **spawn_options,
        )
        if os.name == "posix":
            pid = self.proc.pid
            # Never signal a process group that could be the caller's group
            # (or a special/system group). start_new_session guarantees PGID=PID.
            if isinstance(pid, int) and pid > 1:
                self._process_group_id = pid
        self._tasks.append(asyncio.create_task(self._reader_loop()))
        self._tasks.append(asyncio.create_task(self._stderr_loop()))
        try:
            init_result = await self._request("initialize", {
                "protocolVersion": self.PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "alice-tools-bridge", "version": "1.2.0"},
            })
            negotiated = init_result.get("protocolVersion") if isinstance(init_result, dict) else None
            if negotiated != self.PROTOCOL_VERSION:
                raise RuntimeError(
                    f"MCP server negotiated unsupported protocol version: {negotiated!r}"
                )
            await self._notify("notifications/initialized", {})
            resp = await self._request("tools/list", {})
            tools = resp.get("tools") if isinstance(resp, dict) else None
            if not isinstance(tools, list):
                raise RuntimeError("MCP server returned invalid tools/list result")
            self.tools = tools
        except BaseException:
            await asyncio.shield(self.close())
            raise

    async def _reader_loop(self):
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                # Validate the JSON-RPC response envelope before using its ID
                # as a dictionary key. In particular, list/dict IDs are
                # unhashable, while bool/float compare equal to integer IDs in
                # Python and could otherwise resolve the wrong request.
                if msg.get("jsonrpc") != "2.0" or "id" not in msg:
                    continue
                rid = msg["id"]
                if type(rid) not in (int, str):
                    continue
                if "method" in msg:
                    continue
                has_result = "result" in msg
                has_error = "error" in msg
                if has_result == has_error:
                    continue
                if has_error and (
                    not isinstance(msg["error"], dict)
                    or type(msg["error"].get("code")) is not int
                    or not isinstance(msg["error"].get("message"), str)
                ):
                    continue
                fut = self._pending.pop(rid, None)
                if fut is not None:
                    if fut.done():
                        continue
                    if has_error:
                        fut.set_exception(RuntimeError(str(msg["error"])))
                    else:
                        fut.set_result(msg["result"])
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("MCP server closed stdout"))

    async def _stderr_loop(self):
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                break
            logger.debug(f"[{self.name}] {line.decode(errors='replace').rstrip()}")

    async def _request(self, method: str, params: Dict) -> Dict:
        self._req_id += 1
        rid = self._req_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            assert self.proc and self.proc.stdin
            self.proc.stdin.write((json.dumps(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            ) + "\n").encode())
            await self.proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout=30.0)
        finally:
            self._pending.pop(rid, None)

    async def _notify(self, method: str, params: Dict):
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params}
        ) + "\n").encode())
        await self.proc.stdin.drain()

    async def call_tool(self, name: str, args: Dict) -> Dict:
        return await self._request("tools/call", {"name": name, "arguments": args})

    async def close(self):
        if self._closed:
            return
        self._closed = True
        proc = self.proc
        if proc and proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
                await proc.stdin.wait_closed()
            except Exception:
                pass
        if proc:
            # stdin EOF is the graceful MCP shutdown signal. Give the server
            # a short opportunity to exit before terminating its process tree.
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.25)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass

            pgid = self._process_group_id
            if pgid is not None:
                # Do not gate this on proc.returncode: the group can outlive
                # its leader. PGID is the PID assigned to our isolated session.
                self._signal_process_group(pgid, signal.SIGTERM)
                if not await self._wait_for_process_group_exit(pgid, timeout=0.5):
                    self._signal_process_group(pgid, signal.SIGKILL)
                    await self._wait_for_process_group_exit(pgid, timeout=0.5)
                self._process_group_id = None
            elif proc.returncode is None:
                # Windows has no portable asyncio process-group equivalent.
                # This fallback owns only the direct process handle; descendants
                # may survive and must be contained by a Windows Job Object or
                # an external supervisor if tree-wide cleanup is required.
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except (asyncio.TimeoutError, ProcessLookupError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
        if self._tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*self._tasks, return_exceptions=True), timeout=1.0)
            except asyncio.TimeoutError:
                for task in self._tasks:
                    task.cancel()
                await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RuntimeError("MCP client closed"))
        self._pending.clear()

    @staticmethod
    def _signal_process_group(pgid: int, sig: int) -> bool:
        """Signal only a validated, isolated POSIX process group.

        ProcessLookupError is an expected race: the leader or the entire group
        may have exited between the previous wait/probe and this syscall.
        """
        if os.name != "posix" or pgid <= 1:
            return False
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            logger.warning("MCP process-group signal denied: pgid=%s signal=%s", pgid, sig)
            return False

    @staticmethod
    async def _wait_for_process_group_exit(pgid: int, timeout: float) -> bool:
        """Return true when the isolated process group no longer exists."""
        if os.name != "posix" or pgid <= 1:
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                # It exists, but this process cannot inspect/signal it.
                return False
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.025)


class McpProxyTool(LocalTool):
    def __init__(self, server: str, tool_def: Dict, client: McpStdioClient):
        self.server = server
        self.client = client
        self.remote_name = tool_def["name"]
        self.name = f"mcp__{server}__{self.remote_name}"
        self.description = tool_def.get("description", "") or f"MCP {server}/{self.remote_name}"
        self.arg_schema = tool_def.get("inputSchema", {"type": "object", "properties": {}})

    async def execute(self, args):
        try:
            result = await self.client.call_tool(self.remote_name, args)
        except Exception as e:
            return ToolResult(False, "", str(e))
        parts = []
        for c in result.get("content", []):
            if c.get("type") == "text":
                parts.append(c.get("text", ""))
            else:
                parts.append(json.dumps(c, ensure_ascii=False))
        combined = "\n".join(parts)
        if len(combined) > MAX_OUTPUT_BYTES:
            combined = combined[:MAX_OUTPUT_BYTES] + "\n... [truncated]"
        is_err = bool(result.get("isError"))
        return ToolResult(not is_err, combined, combined if is_err else None)


class LocalToolRegistry:
    def __init__(self):
        self.tools: Dict[str, LocalTool] = {}
        self._clients: List[McpStdioClient] = []

    def register(self, tool: LocalTool):
        self.tools[tool.name] = tool

    async def add_mcp_server(self, name: str, command: List[str],
                             env: Optional[Dict[str, str]] = None) -> int:
        client = McpStdioClient(name, command, env)
        await client.start()
        self._clients.append(client)
        for td in client.tools:
            self.register(McpProxyTool(name, td, client))
        logger.info(f"MCP '{name}': {len(client.tools)} инструментов")
        return len(client.tools)

    def describe_for_prompt(self, max_chars: int = 4000) -> str:
        parts: List[str] = []
        total = 0
        for tool in self.tools.values():
            line = tool.describe()
            if total + len(line) > max_chars:
                parts.append(f"- ... (ещё {len(self.tools) - len(parts)} опущено)")
                break
            parts.append(line)
            total += len(line)
        return "\n".join(parts) if parts else "(нет инструментов)"

    async def execute(self, name: str, args: Dict[str, Any]) -> ToolResult:
        tool = self.tools.get(name)
        if not tool:
            return ToolResult(False, "", f"Неизвестный инструмент: {name}")
        try:
            return await tool.execute(args or {})
        except Exception as e:
            return ToolResult(False, "", f"Ошибка: {e}")

    async def close(self):
        for c in self._clients:
            await c.close()


if TYPE_CHECKING:  # pragma: no cover - только для аннотаций
    from config.model import ConfigModel

_TOML_TOOL_SECTIONS: Tuple[str, ...] = ("shell", "files")


def _merge_toml_sections(cfg: Dict[str, Any],
                         config: Optional["ConfigModel"]) -> Dict[str, Any]:
    """Наложить секции ``[shell]``/``[files]`` из TOML поверх JSON-конфига.

    TOML — основной формат, JSON — legacy, поэтому при совпадении ключа
    побеждает TOML. Секция сливается, только если она непуста в TOML: пустой
    ``[files]`` не должен включать файловые инструменты сам по себе — их
    включает наличие хотя бы одного ключа в секции.

    Args:
        cfg: JSON-конфиг (не мутируется; возвращается новая копия).
        config: ``ConfigModel`` или ``None``.

    Returns:
        Новый dict с наложенными TOML-секциями.
    """
    from config.model import merge_toml_over_legacy

    merged: Dict[str, Any] = dict(cfg)
    if config is None:
        return merged
    for section in _TOML_TOOL_SECTIONS:
        base = merged.get(section)
        legacy = base if isinstance(base, Mapping) else {}
        # Единое правило «TOML поверх JSON» — в config.model, чтобы не
        # держать вторую копию в этом модуле (§0.1 DRY).
        merged[section] = merge_toml_over_legacy(legacy, config, section)
    return merged


async def load_tools_from_config_async(config_path: str,
                                       config=None) -> LocalToolRegistry:
    """Загрузить локальные инструменты из JSON-конфига и TOML ConfigModel.

    Args:
        config_path: путь к `alice_tools.json` (может отсутствовать).
        config: необязательный `ConfigModel` (TOML). Его `[mcp_servers]`
            добавляются к MCP-серверам — иначе секция TOML молча игнорировалась.
    """
    reg = LocalToolRegistry()
    cfg: Dict[str, Any] = {}
    if config_path and os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

    # TOML — основной формат, JSON — legacy. Секции [shell]/[files] из
    # ConfigModel накладываются поверх JSON по ключам (TOML побеждает),
    # иначе пользователь пишет конфигурацию, а она молча игнорируется.
    cfg = _merge_toml_sections(cfg, config)

    sc = cfg.get("shell") or {}
    if sc.get("enabled", True):
        if not sc.get("strict", True):
            logger.warning(
                "shell.strict=false: пайпы и && разрешены. blocklist по первым "
                "токенам не является security boundary — команда с обфускацией "
                "или подобранным путём может обойти его. Используйте только "
                "для доверенных агентов/пользователей."
            )
        reg.register(ShellTool(
            allowed=sc.get("allowed_commands"),
            cwd=sc.get("working_directory"),
            timeout=float(sc.get("timeout_sec", 15.0)),
            strict=bool(sc.get("strict", True)),
            blocklist=sc.get("blocked_commands"),
        ))

    fc = cfg.get("files") or {}
    if fc:
        # Безопасные дефолты: НЕ "/" (открывает всю ФС). Если пользователь
        # явно хочет "/", пусть пишет "root": "/" и получает warning в логе.
        read_root = fc.get("root", "~")
        write_root = fc.get("write_root", "~/Downloads")
        # Защита от случайного root="/" (или пустой строки, которая в
        # os.path.expanduser → "" → realpath("") → cwd, что ещё хуже)
        if read_root in ("", "/"):
            logger.warning(
                f"files.root={read_root!r} открывает широкий доступ к ФС; "
                f"используем '~' как безопасный дефолт. Если нужен именно "
                f"'/' — задайте явно в конфиге и понимайте риск."
            )
            read_root = "~"
        if write_root in ("", "/"):
            logger.warning(f"files.write_root={write_root!r} заменён на '~/Downloads'")
            write_root = "~/Downloads"
        allow_sensitive = bool(fc.get("allow_sensitive_paths", False))
        if allow_sensitive:
            logger.warning(
                "files.allow_sensitive_paths=true: read/list/attach/write могут "
                "обращаться к ~/.ssh, ~/.aws, token.txt, .alice_cookies и т.п. "
                "Это отключает защиту от эксфильтрации секретов (audit C3)."
            )
        if fc.get("read_enabled", True):
            reg.register(ReadFileTool(root=read_root, allow_sensitive=allow_sensitive))
        if fc.get("list_enabled", True):
            reg.register(ListDirTool(root=read_root, allow_sensitive=allow_sensitive))
        if fc.get("attach_enabled", True):
            reg.register(AttachFileTool(
                root=read_root,
                max_bytes=int(fc.get("attach_max_bytes", 20 * 1024 * 1024)),
                allow_sensitive=allow_sensitive,
            ))
        if fc.get("write_enabled", True):
            reg.register(WriteFileTool(
                root=write_root,
                max_bytes=int(fc.get("write_max_bytes", 10 * 1024 * 1024)),
                allow_sensitive=allow_sensitive,
            ))

    # MCP-серверы: JSON-конфиг + TOML [mcp_servers]. TOML имеет приоритет
    # (пользовательские overrides не теряются), затем JSON.
    servers: Dict[str, Any] = dict(cfg.get("mcpServers") or {})
    if config is not None:
        for name, server in (config.mcp_servers or {}).items():
            servers[name] = dict(server)

    for name, server in servers.items():
        command = server.get("command")
        if not command:
            logger.warning(f"MCP '{name}': не задан command — пропущен")
            continue
        cmd = [command] + list(server.get("args", []))
        try:
            await reg.add_mcp_server(name, cmd, server.get("env"))
        except Exception as e:
            logger.warning(f"MCP '{name}' не запустился: {e}")

    return reg

class DownloadAttachmentTool(LocalTool):
    """
    Скачать файл, созданный агентом в чате (xlsx, pdf, png, ...),
    на диск пользователя. В отличие от blind-scan — только по явному
    вызову агента: {"tool": "download_attachment", "args": {...}}.

    Регистрируется ExpertBridge с downloader'ом, привязанным к _download().
    Загрузчик использует HTTPS с проверкой адресов и закреплённым DNS resolver.
    """
    name = "download_attachment"
    description = (
        "Скачать файл, созданный агентом в чате, на диск пользователя. "
        "Передай file_guid (uuid из ссылки get_source_file) или полный url. "
        "Файл сохранится в ~/Downloads (или download_dir ExpertBridge). "
        "После вызова вернётся путь и размер — можешь сказать пользователю, что файл сохранён."
    )
    arg_schema = {
        "type": "object",
        "properties": {
            "file_guid": {
                "type": "string",
                "description": "uuid из https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid=<uuid>",
            },
            "url": {
                "type": "string",
                "description": "Полный URL файла (альтернатива file_guid)",
            },
            "filename": {
                "type": "string",
                "description": "Имя файла на диске (опционально; иначе из Content-Disposition)",
            },
        },
    }

    def __init__(self, downloader):
        """
        downloader: async callable(url: str, filename: Optional[str]) -> Optional[str]
        Возвращает путь к сохранённому файлу или None при ошибке.
        """
        self._downloader = downloader

    async def execute(self, args):
        file_guid = (args.get("file_guid") or "").strip()
        url = (args.get("url") or "").strip()
        filename = args.get("filename")

        if file_guid:
            url = f"https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid={file_guid}"
        if not url:
            return ToolResult(False, "", "Нужен file_guid или url")

        try:
            path = await self._downloader(url, filename)
        except Exception as e:
            return ToolResult(False, "", f"download error: {e}")

        if not path:
            return ToolResult(False, "", "Не удалось скачать файл через защищённый HTTPS downloader")

        size = 0
        try:
            size = os.path.getsize(path)
        except Exception:
            pass
        return ToolResult(True, f"Сохранено: {path} ({size} байт)")
