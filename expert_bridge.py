#!/usr/bin/env python3
"""
ExpertBridge — Expert через JSON-контракт (v5.3).
"""

import asyncio
import json
import logging
import os
import re
import secrets
import stat
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

import ipaddress
import socket

import aiohttp
import yarl

from agents.base import AliceTurnResponse
from alice_server import AliceAgentManager
from local_tools import LocalToolRegistry, DownloadAttachmentTool, ToolResult
from expert_prompt import format_tool_observation
from tool_contract import READ_ONLY_TOOLS

logger = logging.getLogger("expert_bridge")

RE_TAG = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL | re.IGNORECASE)
RE_FENCED_JSON = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
RE_KV = re.compile(
    # Имя ключа — один жадный класс [a-z][a-z0-9_]* (без вложенного
    # квантификатора). Прежний вариант с (?:__[a-z0-9_]+)* давал
    # экспоненциальный бэктрекинг на строках вида "a__0__0__..."
    # (CodeQL py/redos). Имена с "__" по-прежнему ловятся: класс
    # включает подчёркивание. Фильтр по known-инструментам — ниже.
    r"^\s*(?:\d+\.\s*|[-*]\s*)?([a-z][a-z0-9_]*)\s*:\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
RE_DOLLAR = re.compile(r"^\s*\$\s+(.+?)\s*$", re.MULTILINE)
RE_INLINE_CODE = re.compile(r"`[^`\n]+`")

RE_FILEGUID = re.compile(
    r'https://rpc\.alice\.yandex\.ru/gproxy/get_source_file\?FileGuid=([a-f0-9-]+)',
    re.IGNORECASE,
)
RE_S3_URL = re.compile(
    r'https://file-service-raw-files\.s3-private\.mds\.yandex\.net/[^\s\'"<>\)\]]+',
    re.IGNORECASE,
)
RE_MD_LINK = re.compile(
    r'\[([^\]]+)\]\((https://(?:rpc\.alice\.yandex\.ru|file-service-raw-files\.s3-private\.mds\.yandex\.net)[^\)]+)\)',
    re.IGNORECASE,
)

DEFAULT_DOWNLOAD_DIR = "~/Downloads"

# Безопасность загрузок: лимит размера, запрет приватных хостов, проверка
# редиректов на каждом шаге. OAuth/cookies уходят ТОЛЬКО на rpc.alice.yandex.ru.
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_DOWNLOAD_REDIRECTS = 4
_GPROXY_HOST = "rpc.alice.yandex.ru"
_GPROXY_PATH = "/gproxy"
_S3_PRIVATE_HOST = "file-service-raw-files.s3-private.mds.yandex.net"
_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:158.0) Gecko/20100101 Firefox/158.0"


class DownloadSizeLimitError(ValueError):
    """Download exceeded the configured byte limit."""


class UnsafeDownloadPathError(ValueError):
    """Download destination is not a safe regular file inside download_dir."""


def is_gproxy_url(url: str) -> bool:
    """Строгая проверка: https + точный хост + путь /gproxy.

    Подстрочная проверка ("rpc.alice.yandex.ru/gproxy" in url) опасна:
    https://evil.tld/rpc.alice.yandex.ru/gproxy/... проходила её и получала
    OAuth-токен и cookies в заголовках.
    """
    try:
        parts = urlsplit(url or "")
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    return (
        parts.scheme.lower() == "https"
        and host == _GPROXY_HOST
        and port in (None, 443)
        and (path == _GPROXY_PATH or path.startswith(_GPROXY_PATH + "/"))
    )


def is_s3_private_url(url: str) -> bool:
    """Строгая проверка ссылки на приватный S3-хост Яндекс.Диска.

    Заменяет подстрочную проверку ``host in url``: она проходила на
    https://evil.tld/file-service-raw-files.s3-private.mds.yandex.net/...
    и на путях с тем же текстом. Сравниваем scheme + точный host.
    """
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return False
    return (
        parts.scheme.lower() == "https"
        and (parts.hostname or "").lower() == _S3_PRIVATE_HOST
    )


def _ip_is_public(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    # IPv4-mapped IPv6 must inherit the IPv4 address classification. is_global
    # also excludes shared address space (100.64.0.0/10) and special-use nets.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global


def _resolve_host(host: str):
    """Все адреса хоста (патчабельно в тестах, чтобы не ходить в DNS)."""
    return socket.getaddrinfo(host, None)


def _public_addresses(host: str) -> List[str]:
    """Resolve once and fail closed unless every returned address is global."""
    host = (host or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError("private/loopback host is not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = _resolve_host(host)
        except (socket.gaierror, OSError) as exc:
            raise ValueError("host resolution failed") from exc
        addresses = set()
        for info in infos:
            try:
                address = info[4][0]
                ip = ipaddress.ip_address(address)
            except (IndexError, TypeError, ValueError):
                raise ValueError("host resolution returned an invalid address")
            addresses.add(str(ip))
    else:
        addresses = {str(literal)}
    if not addresses or not all(_ip_is_public(address) for address in addresses):
        raise ValueError("private/loopback host is not allowed")
    return sorted(addresses, key=lambda value: (ipaddress.ip_address(value).version, value))


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """aiohttp resolver serving only the validated addresses for the current hop.

    The request URL retains its DNS hostname, so aiohttp still uses that hostname
    for TLS SNI and certificate verification. DNS is never repeated by the
    connector; each redirect replaces the pin after fresh validation.
    """

    def __init__(self):
        self._pins: Dict[str, List[str]] = {}

    def pin(self, hostname: str, addresses: List[str]) -> None:
        self._pins[hostname.rstrip(".").lower()] = list(addresses)

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        addresses = self._pins.get(host.rstrip(".").lower())
        if not addresses:
            raise OSError("hostname has no validated DNS pin")
        results = []
        for address in addresses:
            ip = ipaddress.ip_address(address)
            address_family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
            if family not in (socket.AF_UNSPEC, address_family):
                continue
            results.append({
                "hostname": host,
                "host": address,
                "port": port,
                "family": address_family,
                "proto": 0,
                "flags": 0,
            })
        if not results:
            raise OSError("no validated address for requested address family")
        return results

    async def close(self) -> None:
        self._pins.clear()


def host_is_public(host: str) -> bool:
    try:
        _public_addresses(host)
    except ValueError:
        return False
    return True


def validate_download_url(url: str) -> Tuple[bool, str]:
    """Разрешает https на публичный хост; gproxy — особый доверенный случай."""
    try:
        parts = urlsplit(url or "")
        _port = parts.port
    except ValueError:
        return False, "invalid url"
    if parts.scheme.lower() != "https":
        return False, "only https downloads are allowed"
    if not host_is_public(parts.hostname or ""):
        return False, "private/loopback host is not allowed"
    # Exact gproxy origin/path is trusted to receive Alice credentials. Its DNS
    # answers are still pinned and must be globally routable; TLS hostname
    # verification remains enabled. This trusts the public DNS and certificate
    # control for rpc.alice.yandex.ru, not arbitrary hosts or redirect targets.
    return True, ""


def headers_for_url(url: str):
    """Auth-заголовки ТОЛЬКО для gproxy; иначе — обычный UA без секретов."""
    if is_gproxy_url(url):
        return True, None  # creds добавляет вызывающий код
    return False, {"User-Agent": _UA, "Accept": "*/*", "Accept-Encoding": "identity"}


def safe_dest_path(download_dir: str, name: str) -> str:
    """Имя файла без выхода за download_dir."""
    base = os.path.realpath(os.path.expanduser(download_dir))
    safe = re.sub(r"[^\w.\-]", "_", name or "file") or "file"
    dest = os.path.abspath(os.path.join(base, safe))
    if os.path.commonpath((base, dest)) != base or dest == base:
        return os.path.join(base, "file")
    return dest


def _verified_download_dir(download_dir: str) -> str:
    """Return the canonical existing directory used for all download writes."""
    os.makedirs(download_dir, exist_ok=True)
    base = os.path.realpath(download_dir)
    if not os.path.isdir(base):
        raise UnsafeDownloadPathError("download directory is not a directory")
    return base


def _publish_download(download_dir: str, destination: str, writer) -> str:
    """Write to an exclusive temporary file and atomically publish in the same dir."""
    base = _verified_download_dir(download_dir)
    dest = os.path.abspath(destination)
    if os.path.dirname(dest) != base or os.path.commonpath((base, dest)) != base:
        raise UnsafeDownloadPathError("download destination escapes download directory")
    directory_fd = os.open(
        base, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    destination_name = os.path.basename(dest)
    temporary_name = None
    try:
        try:
            existing = os.stat(destination_name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise UnsafeDownloadPathError("download destination is not a regular file")

        flags = (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        )
        for _attempt in range(10):
            candidate = f".alice-download-{secrets.token_hex(16)}.part"
            try:
                fd = os.open(candidate, flags, 0o600, dir_fd=directory_fd)
                temporary_name = candidate
                break
            except FileExistsError:
                continue
        else:
            raise OSError("could not allocate a unique download temp file")

        with os.fdopen(fd, "wb") as stream:
            writer(stream)
        try:
            existing = os.stat(destination_name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise UnsafeDownloadPathError("download destination is not a regular file")
        os.replace(
            temporary_name, destination_name,
            src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
        )
        temporary_name = None
        return dest
    except BaseException:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(directory_fd)


class ExpertBridge:
    def __init__(
        self,
        manager: AliceAgentManager,
        tools: LocalToolRegistry,
        agent_id: str = "expert",
        download_dir: str = DEFAULT_DOWNLOAD_DIR,
        auto_download: bool = False,
        max_iterations: int = 8,
        approve_callback=None,
        show_thinking: bool = False,
        allow_without_approval: bool = False,
    ):
        self.manager = manager
        self.tools = tools
        self.agent_id = agent_id
        self.download_dir = os.path.expanduser(download_dir)
        self.auto_download = auto_download
        self.max_iterations = max_iterations
        self.approve_callback = approve_callback
        self.show_thinking = show_thinking
        # None-approval НЕ означает автоодобрение опасных инструментов.
        self.allow_without_approval = bool(allow_without_approval)

        os.makedirs(self.download_dir, exist_ok=True)
        self.allow_legacy_heuristics = os.environ.get(
            "ALICE_BRIDGE_LEGACY_PARSER", ""
        ).strip().lower() in ("1", "true", "yes", "on")
        self._contract_established: set = set()
        self._download_context: Dict[str, Optional[str]] = {"dialog_id": None}

        if "download_attachment" not in self.tools.tools:
            async def _dl(url: str, filename: Optional[str]):
                return await self._download(
                    url, filename,
                    dialog_id=self._download_context.get("dialog_id"),
                )
            self.tools.register(DownloadAttachmentTool(downloader=_dl))

    # ---------- contract ----------

    def _build_contract(self) -> str:
        """Пользовательский Expert-промпт (raw JSON, не <tool_call>).

        Единый источник: expert_prompt.build_expert_contract (prompts/
        expert_preagreement.txt). Список tools рендерится динамически.
        """
        from expert_prompt import build_expert_contract
        return build_expert_contract(self.tools.tools.items())

    def forget_hint(self, dialog_id: str):
        self._contract_established.discard(dialog_id)

    # ---------- parser ----------

    def _parse_json_objects(self, text: str) -> List[Dict]:
        calls: List[Dict] = []
        decoder = json.JSONDecoder()
        i, n = 0, len(text)
        while i < n:
            if text[i] != "{":
                i += 1
                continue
            try:
                obj, end = decoder.raw_decode(text[i:])
            except json.JSONDecodeError:
                i += 1
                continue
            if isinstance(obj, dict):
                name = obj.get("tool") or obj.get("name") or obj.get("action")
                args = obj.get("args") or obj.get("arguments") or obj.get("params") or {}

                if name == "shell" and isinstance(args, dict):
                    if "command" in args and "cmd" not in args:
                        args["cmd"] = args["command"]

                if name and isinstance(name, str):
                    calls.append({"tool": name, "args": args})
            i += end
        return calls

    def _parse_calls(self, text: str) -> List[Dict]:
        """Канонический парсер (tool_contract), legacy-эвристики — opt-in.

        Раньше произвольный текст, `$ command` и key-value строки могли
        превратиться в shell-вызов. Теперь по умолчанию принимаются только
        явные tool calls с известным именем инструмента; опасные эвристики
        остаются доступны только через ALICE_BRIDGE_LEGACY_PARSER=1.
        """
        if not text:
            return []
        from tool_contract import parse_tool_calls

        canonical = parse_tool_calls(text, self.tools.tools.items())
        calls: List[Dict] = []
        for c in canonical:
            args = dict(c.get("arguments") or {})
            if c["name"] == "shell" and "command" in args and "cmd" not in args:
                args["cmd"] = args.pop("command")
            calls.append({"tool": c["name"], "args": args})
        if calls:
            return calls
        if self.allow_legacy_heuristics:
            logger.warning("tool-call: сработал legacy-парсер (ALICE_BRIDGE_LEGACY_PARSER)")
            return self._parse_calls_legacy(text)
        return []

    def _parse_calls_legacy(self, text: str) -> List[Dict]:

        if not text:
            return []

        calls = self._parse_json_objects(text)
        if calls:
            return calls

        for raw in RE_TAG.findall(text):
            try:
                obj = json.loads(raw)
                name = obj.get("tool") or obj.get("name")
                args = obj.get("args") or obj.get("arguments") or {}
                if name == "shell" and "command" in args and "cmd" not in args:
                    args["cmd"] = args["command"]
                if name:
                    return [{"tool": name, "args": args}]
            except json.JSONDecodeError:
                continue

        for raw in RE_FENCED_JSON.findall(text):
            try:
                obj = json.loads(raw)
                name = obj.get("tool") or obj.get("name")
                args = obj.get("args") or obj.get("arguments") or {}
                if name == "shell" and "command" in args and "cmd" not in args:
                    args["cmd"] = args["command"]
                if name:
                    return [{"tool": name, "args": args}]
            except json.JSONDecodeError:
                continue

        clean = RE_INLINE_CODE.sub("", text)
        dollar_cmds: List[Dict] = []
        for cmd in RE_DOLLAR.findall(clean):
            cmd = cmd.strip().rstrip(".,;")
            if cmd:
                dollar_cmds.append({"tool": "shell", "args": {"cmd": cmd}})
        if dollar_cmds:
            return dollar_cmds

        known = {n.lower() for n in self.tools.tools.keys()}
        kv_calls: List[Dict] = []
        for name, arg in RE_KV.findall(clean):
            if name.lower() not in known:
                continue
            arg = arg.strip().rstrip(".,;:")
            if arg.startswith("{") or arg.startswith("["):
                try:
                    parsed: Any = json.loads(arg)
                except json.JSONDecodeError:
                    parsed = arg
            else:
                parsed = arg
            if name == "shell" and isinstance(parsed, str):
                parsed = {"cmd": parsed}
            elif name in ("read_file", "list_dir", "attach_file", "download_attachment") and isinstance(parsed, str):
                if name == "download_attachment":
                    parsed = {"file_guid": parsed}
                else:
                    parsed = {"path": parsed}
            elif name == "meeseeks" and isinstance(parsed, str):
                if ":" in parsed:
                    ag, task = parsed.split(":", 1)
                    parsed = {"agent_id": ag.strip(), "task": task.strip()}
                else:
                    parsed = {"task": parsed}
            elif name == "meeseeks_batch" and isinstance(parsed, str):
                parsed = {"tasks": [t.strip() for t in parsed.split("|") if t.strip()]}
            kv_calls.append({"tool": name, "args": parsed})
        return kv_calls

    def _extract_label_and_calls(self, text: str) -> Tuple[str, List[Dict]]:
        """label = последняя непустая строка перед первым tool call."""
        if not text:
            return "", []
        calls = self._parse_calls(text)
        if not calls:
            return "", []
        lower = text.lower()
        positions = [pos for pos in (lower.find("<tool_call>"), text.find("{")) if pos != -1]
        start = min(positions) if positions else 0
        prefix = text[:start].strip()
        lines = [ln.rstrip() for ln in prefix.splitlines() if ln.strip()]
        return (lines[-1] if lines else ""), calls

    # ---------- downloads ----------

    @staticmethod
    def _ext_from_ct(ct: str) -> str:
        ct_map = {
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
            "application/pdf": ".pdf",
            "text/csv": ".csv",
            "text/markdown": ".md",
            "application/json": ".json",
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/gif": ".gif",
            "application/zip": ".zip",
        }
        return ct_map.get(ct.split(";")[0].strip(), "")

    async def _download(self, url: str, filename: Optional[str], dialog_id: Optional[str] = None) -> Optional[str]:
        name = filename or "file"
        dest = safe_dest_path(self.download_dir, name)

        try:
            resolver = _PinnedResolver()
            connector = aiohttp.TCPConnector(
                resolver=resolver, use_dns_cache=False, force_close=True,
            )
            async with aiohttp.ClientSession(
                connector=connector, trust_env=False,
            ) as session:
                status, data, resp_headers, final_url = await self._fetch_limited(
                    session, url,
                )
                if status != 200:
                    logger.warning("download %s: HTTP %s", url[:120], status)
                    # Fail closed. Chromium has an independent resolver and can
                    # follow redirects outside this connector's per-hop pins.
                    return None
                ct = resp_headers.get("Content-Type", "")
                cd = resp_headers.get("Content-Disposition", "")

            better: Optional[str] = None
            if cd:
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
                if m:
                    better = unquote(m.group(1))
            if not better and "response-content-disposition=" in final_url:
                qs = parse_qs(final_url.split("?", 1)[1])
                rcd = qs.get("response-content-disposition", [""])[0]
                m = re.search(r'filename="?([^";]+)"?', rcd)
                if m:
                    better = m.group(1)
            if better:
                dest = safe_dest_path(self.download_dir, better)

            if not os.path.splitext(dest)[1]:
                dest += self._ext_from_ct(ct)

            dest = _publish_download(
                self.download_dir, dest, lambda stream: stream.write(data),
            )
            logger.info(f"downloaded → {dest} ({len(data)} B)")
            return dest
        except Exception as e:
            logger.error("download %s: %s", url[:120], e)
            return None

    def _headers_for_download(self, url: str):
        """Auth-заголовки вычисляются для КАЖДОГО хопа, не один раз.

        Иначе 302 с gproxy уносил OAuth/cookies на чужой хост.
        """
        if is_gproxy_url(url):
            return self.manager.creds.build_rpc_headers()
        _, headers = headers_for_url(url)
        return headers

    async def _fetch_limited(self, session, url: str) -> Tuple[int, bytes, Dict[str, str], str]:
        """GET with per-hop DNS validation and connector-level address pinning."""
        resolver = getattr(getattr(session, "connector", None), "_resolver", None)
        if not isinstance(resolver, _PinnedResolver):
            raise ValueError("download session must use the pinned DNS resolver")
        current = url
        for _hop in range(MAX_DOWNLOAD_REDIRECTS + 1):
            try:
                parts = urlsplit(current)
                _port = parts.port
            except ValueError as exc:
                raise ValueError("invalid download URL") from exc
            if parts.scheme.lower() != "https" or not parts.hostname:
                raise ValueError("only https downloads to a hostname are allowed")
            try:
                addresses = _public_addresses(parts.hostname)
            except ValueError as exc:
                raise ValueError(f"unsafe redirect: {exc} ({current[:120]})") from exc
            # Exact gproxy origin is the only credential-bearing destination.
            # Its DNS is subject to the same public-address pinning as every hop.
            resolver.pin(parts.hostname, addresses)
            headers = self._headers_for_download(current)
            async with session.get(
                current, headers=headers, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("Location")
                    if not location:
                        raise ValueError("redirect without Location")
                    current = str(yarl.URL(current).join(yarl.URL(location)))
                    continue
                content_length = resp.headers.get("Content-Length")
                if content_length:
                    try:
                        declared_size = int(content_length)
                    except ValueError:
                        declared_size = None
                    if declared_size is not None and declared_size > MAX_DOWNLOAD_BYTES:
                        raise DownloadSizeLimitError(
                            f"file too large (> {MAX_DOWNLOAD_BYTES} B)"
                        )
                data = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > MAX_DOWNLOAD_BYTES:
                        raise DownloadSizeLimitError(
                            f"file too large (> {MAX_DOWNLOAD_BYTES} B)"
                        )
                return resp.status, bytes(data), dict(resp.headers), current
        raise ValueError("too many redirects")

    def _extract_files(self, turn: AliceTurnResponse, full_text: str) -> List[Dict[str, str]]:
        found: Dict[str, Dict[str, str]] = {}

        def add(raw_url: str, title: str = ""):
            if not raw_url:
                return
            if "FileGuid=" in raw_url:
                guid = raw_url.split("FileGuid=")[1].split("&")[0].strip()
                url = f"https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid={guid}"
                key = f"fg:{guid}"
                default_title = title or f"expert_{guid[:8]}"
            elif is_s3_private_url(raw_url):
                url = raw_url.rstrip(".,;:")
                key = url.split("?")[0]
                default_title = title or "file"
            else:
                return
            if key in found:
                return
            found[key] = {"url": url, "title": default_title}

        for src in (turn.sources or []):
            url = src.get("FullUrl", "")
            title = src.get("DocumentTitle") or ""
            add(url, title)
            pv = src.get("preview_url") or (src.get("InputFileItemInfo") or {}).get("FileIcon")
            if pv and is_s3_private_url(pv):
                add(pv, title or "preview")

        for title, url in RE_MD_LINK.findall(full_text or ""):
            add(url, title)

        for guid in RE_FILEGUID.findall(full_text or ""):
            add(f"https://rpc.alice.yandex.ru/gproxy/get_source_file?FileGuid={guid}")

        for url in RE_S3_URL.findall(full_text or ""):
            add(url)

        return list(found.values())

    # ---------- execute ----------

    async def _execute(self, name: str, args: Dict, dialog_id: Optional[str] = None) -> Any:
        if not name:
            return "[ошибка]: пустое имя инструмента"

        if dialog_id:
            self._download_context["dialog_id"] = dialog_id

        if name == "write_file" and isinstance(args, dict) and args.get("_expect_content_from_text"):
            return ('[нужно содержимое]: используй JSON-формат — '
                    '{"tool": "write_file", "args": {"path": "...", "content": "..."}}')

        if self.approve_callback:
            try:
                approved = await self.approve_callback(name, args)
            except Exception:
                approved = False
            if not approved:
                return f"[отклонено пользователем]: {name}"
        elif not self.allow_without_approval and name not in READ_ONLY_TOOLS:
            return (
                f'[denied="approval_unavailable"]: инструмент {name} требует '
                "approval-канал; запусти CLI без yolo или разреши "
                "allow_without_approval явно"
            )

        res = await self.tools.execute(name, args)
        out = res.output or ("(пусто)" if res.success else "")
        if not out and res.error:
            out = f"error: {res.error}"
        elif not out:
            out = "(пусто)"
        if len(out) > 4000:
            out = out[:4000] + f"\n... [обрезано {len(out)} B]"
        if res.stdout is not None and len(res.stdout) > 4000:
            res.stdout = res.stdout[:4000] + "\n... [обрезано]"
        res.output = out
        return res

    def _format_result(self, name: str, result: Any) -> str:
        """Короткая фактическая обёртка: вывод + exit_code + stderr."""
        if isinstance(result, ToolResult):
            stdout = result.stdout if result.stdout is not None else result.output
            return format_tool_observation(
                name, stdout, exit_code=result.exit_code,
                stderr=result.stderr, stderr_suppressed=result.stderr_suppressed,
                error=result.error,
            )
        return f"{name} вернул:\n\n{result}"

    # ---------- main ----------

    async def _establish_contract(self, dialog_id: str) -> Tuple[str, Optional[str], List[Dict]]:
        if dialog_id in self._contract_established:
            return dialog_id, None, []

        self._download_context["dialog_id"] = dialog_id or None
        contract = self._build_contract()

        await asyncio.sleep(1.5)

        ack_text: Optional[str] = None

        async for turn in self.manager.send_message(
            text=contract, agent_id=self.agent_id, dialog_id=dialog_id,
        ):
            if turn.dialog_id:
                dialog_id = turn.dialog_id
                self._download_context["dialog_id"] = dialog_id
            if turn.text and turn.is_finished:
                ack_text = turn.text

        refuse_markers = ["не могу", "нет инструмент", "притормозим", "не сработает", "нет канала", "так не выйдет"]
        if ack_text and any(m in ack_text.lower() for m in refuse_markers):
            retry = (
                "Уточню: твои собственные возможности (Python, вычисления, графики, поиск) "
                "остаются при тебе. JSON-вызов — это дополнительный канал к моей машине: "
                "JSON исполняю Я, не ты; ты не получаешь доступ к моей машине, а даёшь мне "
                "команду текстом. Если для задачи нужна моя среда — верни ровно "
                "{\"tool\": \"shell\", \"args\": {\"cmd\": \"...\"}}."
            )
            async for turn in self.manager.send_message(
                text=retry, agent_id=self.agent_id, dialog_id=dialog_id,
            ):
                if turn.dialog_id:
                    dialog_id = turn.dialog_id
                    self._download_context["dialog_id"] = dialog_id
                if turn.text and turn.is_finished:
                    ack_text = turn.text

        self._contract_established.add(dialog_id)
        ack_calls = self._parse_calls(ack_text) if ack_text else []
        return dialog_id, ack_text, ack_calls

    async def send_with_tools(
        self,
        user_text: str,
        dialog_id: Optional[str] = None,
    ) -> AsyncGenerator[AliceTurnResponse, None]:
        final_dialog_id = dialog_id or ""
        self._download_context["dialog_id"] = final_dialog_id or None

        ack_results: List[str] = []

        if final_dialog_id not in self._contract_established:
            yield AliceTurnResponse(
                dialog_id=final_dialog_id,
                request_id="exp_contract",
                thinking_logs=["🤝 Устанавливаю контракт с Expert (JSON)..."],
                is_finished=False,
            )

            final_dialog_id, ack, ack_calls = await self._establish_contract(final_dialog_id)
            self._download_context["dialog_id"] = final_dialog_id or None

            if ack:
                if ack_calls:
                    for call in ack_calls:
                        name = call["tool"]
                        args = call["args"]
                        yield AliceTurnResponse(
                            dialog_id=final_dialog_id,
                            request_id=f"exp_ack_tool_{name}",
                            thinking_logs=[
                                f"🤝 Expert (ack): {json.dumps(call, ensure_ascii=False)[:160]}"
                            ],
                            is_finished=False,
                        )
                        result = await self._execute(name, args, dialog_id=final_dialog_id)
                        observation = self._format_result(name, result)
                        preview = observation if len(observation) <= 800 else observation[:800] + f"… ({len(observation)} B)"
                        yield AliceTurnResponse(
                            dialog_id=final_dialog_id,
                            request_id=f"exp_ack_res_{name}",
                            thinking_logs=[f"→ {name}:\n{preview}"],
                            is_finished=False,
                        )
                        ack_results.append(observation)
                else:
                    short = ack if len(ack) <= 300 else ack[:300] + "…"
                    yield AliceTurnResponse(
                        dialog_id=final_dialog_id,
                        request_id="exp_contract_ack",
                        thinking_logs=[f"🤝 Expert: {short}"],
                        is_finished=False,
                    )

        if ack_results:
            current = "\n\n".join(ack_results) + f"\n\n{user_text}"
        else:
            current = user_text

        for iteration in range(self.max_iterations):
            yield AliceTurnResponse(
                dialog_id=final_dialog_id,
                request_id=f"exp_wait_{iteration}",
                thinking_logs=[f"⏳ Итерация {iteration + 1}"],
                is_finished=False,
            )

            final_turn: Optional[AliceTurnResponse] = None
            prev_thinking_count = 0

            async for turn in self.manager.send_message(
                text=current, agent_id=self.agent_id, dialog_id=final_dialog_id,
            ):
                if turn.dialog_id:
                    final_dialog_id = turn.dialog_id
                    self._download_context["dialog_id"] = final_dialog_id or None

                # STREAM: каждая новая порция thinking_steps сразу в CLI.
                if len(turn.thinking_steps) > prev_thinking_count:
                    new_steps = turn.thinking_steps[prev_thinking_count:]
                    prev_thinking_count = len(turn.thinking_steps)
                    yield AliceTurnResponse(
                        dialog_id=final_dialog_id,
                        request_id=f"exp_think_{iteration}_{prev_thinking_count}",
                        thinking_steps=new_steps,
                        is_finished=False,
                    )

                final_turn = turn

            if not final_turn:
                yield AliceTurnResponse(
                    dialog_id=final_dialog_id, request_id="exp_empty",
                    text="", is_finished=True, error="Пустой ответ от Expert",
                )
                return

            if final_turn.error:
                yield final_turn
                return

            raw_text = final_turn.text or ""
            label, calls = self._extract_label_and_calls(raw_text)

            if calls:
                for f in self._extract_files(final_turn, raw_text):
                    logger.info(f"[intermediate file] {f['url'][:140]}")

            if not calls:
                yield AliceTurnResponse(
                    dialog_id=final_turn.dialog_id,
                    request_id=final_turn.request_id,
                    thinking_logs=list(final_turn.thinking_logs),
                    thinking_steps=[],  # уже стримились выше
                    text=raw_text,
                    widgets=list(final_turn.widgets),
                    suggestions=list(final_turn.suggestions),
                    sources=list(final_turn.sources),
                    is_finished=True,
                    error=None,
                )

                files = self._extract_files(final_turn, raw_text)
                if files and self.auto_download:
                    dl_logs = []
                    for f in files:
                        local = await self._download(f["url"], f["title"], dialog_id=final_dialog_id)
                        if local:
                            dl_logs.append(f"📥 {f['title']} → {local}")
                        else:
                            dl_logs.append(f"⚠ {f['title']} — не скачалось")
                    if dl_logs:
                        yield AliceTurnResponse(
                            dialog_id=final_dialog_id,
                            request_id=f"exp_dl_{iteration}",
                            thinking_logs=dl_logs,
                            is_finished=False,
                        )
                elif files:
                    yield AliceTurnResponse(
                        dialog_id=final_dialog_id,
                        request_id=f"exp_files_hint_{iteration}",
                        thinking_logs=[
                            f"📎 В ответе {len(files)} ссылок на файлы. "
                            f"Авто-скачивание выключено. Скажи «скачай» — "
                            f"Expert вызовет download_attachment явно."
                        ],
                        is_finished=False,
                    )
                return

            if label:
                yield AliceTurnResponse(
                    dialog_id=final_dialog_id,
                    request_id=f"exp_label_{iteration}",
                    thinking_logs=[f"▸ {label}"],
                    is_finished=False,
                )

            results_for_expert: List[str] = []
            for call in calls:
                name = call["tool"]
                args = call["args"]

                yield AliceTurnResponse(
                    dialog_id=final_dialog_id,
                    request_id=f"exp_tool_{iteration}_{name}",
                    thinking_logs=[f"🔧 {name}: {json.dumps(args, ensure_ascii=False)[:200]}"],
                    is_finished=False,
                )

                result = await self._execute(name, args, dialog_id=final_dialog_id)
                observation = self._format_result(name, result)

                preview = observation if len(observation) <= 800 else observation[:800] + f"… ({len(observation)} B)"
                yield AliceTurnResponse(
                    dialog_id=final_dialog_id,
                    request_id=f"exp_res_{iteration}_{name}",
                    thinking_logs=[f"→ {name}:\n{preview}"],
                    is_finished=False,
                )

                results_for_expert.append(observation)

            current = "\n\n".join(results_for_expert) + "\n\nПродолжай."

        yield AliceTurnResponse(
            dialog_id=final_dialog_id,
            request_id="exp_max_iter",
            text=f"\n[Лимит итераций инструментов: {self.max_iterations}]",
            is_finished=True,
        )
