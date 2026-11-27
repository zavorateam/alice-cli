#!/usr/bin/env python3
"""
Alice Auth & Healthcheck Module.

Поддерживает ОДНОВРЕМЕННО OAuth (Authorization) и cookies (Cookie header):
  - RPC + WebSocket требуют OAuth (Authorization: OAuth ...)
  - safeclick / get_source_file смотрят на cookies (Cookie: ...)

Фильтрация cookies:
  Отправляем только SEND_COOKIE_KEYS — иначе Cookie header раздувается
  до 3-4 KB и Yandex отвечает 413 Payload Too Large.
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

import aiohttp

logger = logging.getLogger("alice_auth")

COOKIE_THRESHOLD_BYTES = 300
DEFAULT_DEVICE_UUID_FILE = ".alice_device_uuid"
DEFAULT_TOKEN_CANDIDATES = ["token.txt", ".alice_token"]
DEFAULT_COOKIE_CANDIDATES = [".alice_cookies", "cookies.txt"]

PROBE_URL = "https://rpc.alice.yandex.ru/gproxy/get_alice_apps"
ORIGIN = "https://alice.yandex.ru"
REFERER = "https://alice.yandex.ru/"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:158.0) Gecko/20100101 Firefox/158.0"

# Cookies, которые РЕАЛЬНО нужны для RPC + safeclick.
SEND_COOKIE_KEYS = {
    "Session_id",
    "sessionid2",
    "_yasc",
    "i",
    "yandexuid",
    "yandex_login",
    "L",
    "yp",
    "ys",
    "spravka",
    "alice_uuid",
    "alice_reqids",
}

DEFAULT_EXPERIMENTS = [
    "dont_skip_cancel_requests",
    "enable_parallel_requests_to_chats",
    "read_dialogs_for_unauthorized_users",
    "mm_allow_anonymous_request",
    "enable_external_skills_for_webdesktop_and_webtouch",
    "send_show_view_directive_on_supports_show_view_layer_content_interface",
    "standalone_alice_2_0",
    "mm_enable_protocol_scenario=WebAliceControls",
    "exp_flag_chat_dialog_history",
    "exp_flag_chat_dialog_history_main_context_save",
    "div2cards_in_external_skills_for_web_standalone",
    "enable_find_poi_standalone",
    "use_server_pings",
    "enable_onboarding_adaptive_size",
    "standalone_show_fullscreen_image_gallery_directive",
    "draw_picture_enable_controls",
    "alice_has_borders_div_paddings",
    "enable_new_colors_for_alice_chat",
    "erase_serialized_response_from_json_deferred_alice_response",
    "skills_standalone_use_div_render",
    "standalone_skill_card_cloud_ui",
]

DEFAULT_SUPPORTED_FEATURES = [
    "background_response_streaming_for_dialog_controls",
    "background_response_streaming_in_read_dialog",
    "background_response_streaming",
    "background_response_streaming_anon",
    "supports_bso_answer",
    "open_link",
    "server_action",
    "show_promo",
    "reminders_and_todos",
    "div2_cards",
    "player_pause_directive",
    "can_open_dialogs_in_tabs",
    "supports_streaming_response",
    "supports_rich_json_cards",
    "builtin_reaction",
    "open_link_by_button",
    "supports_origin_in_separate_card",
    "supports_new_sources_cards",
    "supports_markdown_response",
    "supported_save_chathistory",
    "supported_load_chathistory",
    "supports_unlimited_dialogs_creation",
    "supports_multi_model_dialogs",
    "print_text_in_message_view",
    "show_loader_directive",
    "supports_stringbody_in_div2_card",
    "supports_default_dialog_as_dedicated",
    "whisper",
]


@dataclass
class AliceCredentials:
    auth_type: str  # "token" | "cookies" | "both"
    token: Optional[str] = None
    cookie_header: Optional[str] = None
    cookie_dict: Dict[str, str] = field(default_factory=dict)
    device_uuid: str = field(default_factory=lambda: uuid.uuid4().hex)
    icookie: str = ""

    def build_rpc_headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Origin": ORIGIN,
            "Referer": REFERER,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-ya-app-id": "ru.yandex.webstandalone.desktop",
            "x-ya-app-type": "other",
            "x-ya-device-id": self.device_uuid,
            "x-ya-uuid": self.device_uuid,
            "x-ya-language": "ru",
            "x-ya-supported-features": ",".join(DEFAULT_SUPPORTED_FEATURES),
            "x-ya-experiments": json.dumps(DEFAULT_EXPERIMENTS),
            "x-ya-application": json.dumps({
                "app_id": "ru.yandex.webstandalone.desktop",
                "uuid": self.device_uuid,
                "device_id": self.device_uuid,
                "lang": "ru",
                "timezone": "Europe/Moscow",
            }),
        }
        if self.token:
            headers["Authorization"] = f"OAuth {self.token}"
        if self.cookie_header:
            headers["Cookie"] = self.cookie_header
        return headers

    def build_ws_headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Origin": ORIGIN,
            "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
            "x-ya-app-id": "ru.yandex.webstandalone.desktop",
            "x-ya-app-type": "other",
            "X-Ya-Uuid": self.device_uuid,
            "X-Ya-Device-Id": self.device_uuid,
        }
        if self.token:
            headers["Authorization"] = f"OAuth {self.token}"
        if self.cookie_header:
            headers["Cookie"] = self.cookie_header
        return headers

    def apply_to_http_headers(self, headers: Dict[str, str]) -> None:
        headers.update(self.build_rpc_headers())

    def apply_to_ws_headers(self, headers: Dict[str, str]) -> None:
        headers.update(self.build_ws_headers())

    def get_ws_auth_token(self) -> str:
        if self.token:
            return self.token
        return str(uuid.uuid4())


def _safe_read_file(filepath: str) -> Optional[str]:
    try:
        if os.path.exists(filepath):
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                return f.read().strip()
    except Exception:
        pass
    return None


def _safe_write_file(filepath: str, content: str, mode: int = 0o600) -> bool:
    """Атомарная запись с правами только для владельца."""
    try:
        parent = os.path.dirname(os.path.abspath(filepath)) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".tmp-w-", suffix="-" + os.path.basename(filepath))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
            os.replace(tmp, filepath)
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except (OSError, PermissionError) as e:
        logger.warning(f"Файл {filepath} недоступен для записи ({e}).")
        return False
def _tighten_private_perms(filepath: str, mode: int = 0o600) -> None:
    """Убирает group/world-доступ у существующих файлов с секретами (M3)."""
    if not filepath:
        return
    try:
        st = os.stat(filepath)
    except OSError:
        return
    if not os.path.isfile(filepath):
        return
    if st.st_mode & 0o077:
        try:
            os.chmod(filepath, mode)
        except OSError:
            pass


def get_or_create_device_uuid(custom_token_file: Optional[str] = None) -> str:
    if custom_token_file:
        content = _safe_read_file(custom_token_file)
        if content:
            for line in content.splitlines()[1:]:
                clean = line.strip().removeprefix("device_uuid=").strip()
                if len(clean) >= 16:
                    return clean
    saved_uuid = _safe_read_file(DEFAULT_DEVICE_UUID_FILE)
    if saved_uuid and len(saved_uuid) >= 16:
        return saved_uuid
    new_uuid = uuid.uuid4().hex
    _safe_write_file(DEFAULT_DEVICE_UUID_FILE, new_uuid)
    return new_uuid


def save_token_and_uuid(token: str, device_uuid: str, filepath: str = "token.txt") -> None:
    content = f"{token}\ndevice_uuid={device_uuid}\n"
    if not _safe_write_file(filepath, content):
        _safe_write_file(DEFAULT_DEVICE_UUID_FILE, device_uuid)


# --- Парсер cookies (с фильтрацией) ---

def parse_cookies_content(content: str) -> Tuple[str, Dict[str, str]]:
    """
    Парсит cookies в любом формате:
      - Netscape (из 'Get cookies.txt LOCALLY')
      - `K=V; K=V; ...` (из DevTools)
      - Построчно

    Возвращает:
      cookie_header — только SEND_COOKIE_KEYS (для отправки, без мусора)
      cookie_dict   — полный набор (для отладки и alice_uuid/i/icookie)
    """
    cookie_dict: Dict[str, str] = {}
    lines = content.strip().splitlines()
    is_netscape = any(l.startswith("# Netscape") or "\t" in l for l in lines)

    if is_netscape:
        for line in lines:
            line = line.strip()
            if not line or line.startswith("# HTTP") or line.startswith("# Netscape"):
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            parts = line.split("\t")
            if len(parts) >= 7:
                cookie_dict[parts[5].strip()] = parts[6].strip()
    else:
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for item in line.split(";"):
                if "=" in item:
                    k, v = item.split("=", 1)
                    cookie_dict[k.strip()] = v.strip()

    sent = {k: v for k, v in cookie_dict.items() if k in SEND_COOKIE_KEYS}
    dropped = len(cookie_dict) - len(sent)
    if dropped:
        logger.debug(
            f"cookies: отправляю {len(sent)}/{len(cookie_dict)} "
            f"(dropped {dropped} для экономии headers)"
        )

    cookie_header = "; ".join(f"{k}={v}" for k, v in sent.items())
    return cookie_header, cookie_dict


def resolve_auth_source(source: str, explicit_uuid: Optional[str] = None) -> Optional[AliceCredentials]:
    clean_src = source.strip().strip("'\"")

    if os.path.exists(clean_src):
        size = os.path.getsize(clean_src)
        content = _safe_read_file(clean_src) or ""
        dev_uuid = explicit_uuid or get_or_create_device_uuid(clean_src)

        if size > COOKIE_THRESHOLD_BYTES or "Session_id" in content or "\t" in content:
            c_hdr, c_dict = parse_cookies_content(content)
            if "alice_uuid" in c_dict:
                u_id = c_dict["alice_uuid"]
            elif "yandexuid" in c_dict:
                u_id = c_dict["yandexuid"].zfill(32)
            else:
                u_id = dev_uuid
            return AliceCredentials(
                auth_type="cookies",
                cookie_header=c_hdr,
                cookie_dict=c_dict,
                device_uuid=u_id,
                icookie=c_dict.get("i", ""),
            )
        else:
            lines = [l.strip() for l in content.splitlines() if l.strip()]
            tok = lines[0] if lines else ""
            if tok.startswith("y0_"):
                return AliceCredentials(auth_type="token", token=tok, device_uuid=dev_uuid)
            return None

    dev_uuid = explicit_uuid or get_or_create_device_uuid()

    if clean_src.startswith("y0_"):
        return AliceCredentials(auth_type="token", token=clean_src, device_uuid=dev_uuid)

    if "Session_id=" in clean_src:
        c_hdr, c_dict = parse_cookies_content(clean_src)
        u_id = c_dict.get("alice_uuid") or (
            c_dict["yandexuid"].zfill(32) if "yandexuid" in c_dict else dev_uuid
        )
        return AliceCredentials(
            auth_type="cookies",
            cookie_header=c_hdr,
            cookie_dict=c_dict,
            device_uuid=u_id,
            icookie=c_dict.get("i", ""),
        )

    return None


def load_credentials_with_cookies(
    token_source: Optional[str] = None,
    cookies_source: Optional[str] = None,
    allow_interactive: bool = True,
    strict_explicit: bool = False,
) -> Optional[AliceCredentials]:
    """
    Загружает ОБА источника: OAuth (для RPC/WS) + cookies (для safeclick).
    Если только один — использует его.
    """
    token_creds: Optional[AliceCredentials] = None
    cookies_creds: Optional[AliceCredentials] = None
    explicit_attempted = bool(token_source or cookies_source)

    # Ранее сохранённые файлы могли остаться 0644 — ужесточаем при загрузке.
    for _p in (
        token_source, cookies_source,
        *DEFAULT_TOKEN_CANDIDATES, *DEFAULT_COOKIE_CANDIDATES,
        DEFAULT_DEVICE_UUID_FILE,
    ):
        if _p and os.path.isfile(_p):
            _tighten_private_perms(_p)

    # 1. Явный token source
    if token_source:
        c = resolve_auth_source(token_source)
        if c and c.auth_type == "token":
            token_creds = c
        elif c and c.auth_type == "cookies" and not cookies_creds:
            cookies_creds = c

    # 2. Явный cookies source
    if cookies_source:
        c = resolve_auth_source(cookies_source)
        if c and c.auth_type == "cookies":
            cookies_creds = c
        elif c and c.auth_type == "token" and not token_creds:
            token_creds = c

    if strict_explicit:
        # Если пользователь явно передал источник, но он не разобрался —
        # отказ. Если ничего явно не передано — обычный fallback (env/файлы),
        # НЕ блокируем.
        if token_source and not token_creds:
            logger.error("Явно заданный token не удалось разобрать; "
                         "fallback на env/файлы отключён.")
            return None
        if cookies_source and not cookies_creds:
            logger.error("Явно заданные cookies не удалось разобрать; "
                         "fallback на env/файлы отключён.")
            return None

    # 3. Env
    if token_creds is None:
        for env_var in ("ALICE_TOKEN", "YANDEX_TOKEN"):
            val = os.environ.get(env_var)
            if val:
                c = resolve_auth_source(val)
                if c and c.auth_type == "token":
                    token_creds = c
                    break
    if cookies_creds is None:
        val = os.environ.get("ALICE_COOKIES")
        if val:
            c = resolve_auth_source(val)
            if c and c.auth_type == "cookies":
                cookies_creds = c

    # 4. Файлы по умолчанию
    if token_creds is None:
        for tf in DEFAULT_TOKEN_CANDIDATES:
            if os.path.exists(tf):
                c = resolve_auth_source(tf)
                if c and c.auth_type == "token":
                    token_creds = c
                    break
    if cookies_creds is None:
        for cf in DEFAULT_COOKIE_CANDIDATES:
            if os.path.exists(cf):
                c = resolve_auth_source(cf)
                if c and c.auth_type == "cookies":
                    cookies_creds = c
                    break

    # 5. Interactive fallback — только если ничего нет
    if token_creds is None and cookies_creds is None:
        if not allow_interactive or not sys.stdin.isatty():
            return None
        show_auth_instructions()
        try:
            user_input = input(
                "\033[1;36m>>> Введите OAuth токен (y0_...) или путь к cookies: \033[0m"
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nВыход.", file=sys.stderr)
            sys.exit(1)
        c = resolve_auth_source(user_input)
        if c is None:
            print("\n\033[31m[Ошибка]: не удалось распознать токен/куки.\033[0m", file=sys.stderr)
            sys.exit(1)
        if c.auth_type == "token":
            save_token_and_uuid(c.token or "", c.device_uuid, "token.txt")
            token_creds = c
        else:
            cookies_creds = c

    # 6. Merge — ФИКС: device_uuid берём из cookies (alice_uuid/yandexuid),
    #    чтобы совпадал с браузерным. Иначе диалоги создаются "под другим
    #    устройством" и не видны в веб-сайдбаре.
    if token_creds and cookies_creds:
        token_creds.cookie_header = cookies_creds.cookie_header
        token_creds.cookie_dict = cookies_creds.cookie_dict
        token_creds.icookie = cookies_creds.icookie or token_creds.icookie
        if cookies_creds.device_uuid:
            token_creds.device_uuid = cookies_creds.device_uuid
        token_creds.auth_type = "both"
        import hashlib
        fp = hashlib.sha256(
            (token_creds.device_uuid or "").encode("utf-8")
        ).hexdigest()[:10]
        logger.info(
            f"Auth: OAuth + cookies "
            f"(device_fp={fp}, "
            f"cookies {len(token_creds.cookie_header.split(';')) if token_creds.cookie_header else 0}"
            f"/{len(cookies_creds.cookie_dict)})"
        )
        return token_creds

    if token_creds:
        logger.info("Auth: только OAuth (cookies нет)")
        return token_creds

    if cookies_creds:
        logger.warning("Auth: только cookies — RPC может не работать (нужен OAuth)")
        return cookies_creds

    return None


def load_or_request_credentials(
    explicit_source: Optional[str] = None,
    allow_interactive: bool = True,
) -> Optional[AliceCredentials]:
    """Обратная совместимость со старым API."""
    return load_credentials_with_cookies(
        token_source=explicit_source,
        cookies_source=None,
        allow_interactive=allow_interactive,
    )


def show_auth_instructions():
    print(
        """
\033[1;33m[!] Авторизация не найдена.\033[0m
Варианты:
  \033[1m1. OAuth-токен (ya-token.site):\033[0m
     • \033[36mhttps://ya-token.site/\033[0m (начинается с \033[32my0_\033[0m)
     • Сохраните в \033[33mtoken.txt\033[0m или \033[33m--token y0_...\033[0m
  \033[1m2. Cookies (опционально, для файлов):\033[0m
     • DevTools → Network → Cookie header → \033[33m.alice_cookies\033[0m
  \033[1m3. Рекомендуется ОБА:\033[0m
     • \033[33m--token y0_... --cookies .alice_cookies\033[0m
     • OAuth для RPC/WS, cookies для safeclick
""",
        file=sys.stderr,
    )


async def verify_credentials(creds: AliceCredentials, timeout_sec: float = 7.0) -> Tuple[bool, str]:
    headers = creds.build_rpc_headers()
    total = sum(len(k) + len(v) + 4 for k, v in headers.items())
    cookie_len = len(headers.get("Cookie", ""))
    if cookie_len > 2000:
        logger.warning(
            f"Cookie header ≈{cookie_len}B — риск 413. "
            f"Урежьте SEND_COOKIE_KEYS."
        )
    logger.debug(f"RPC headers ≈{total}B, Cookie ≈{cookie_len}B")

    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.post(
                PROBE_URL,
                json={},
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                status = resp.status
                body = await resp.text()

                if status == 200:
                    parts = []
                    if creds.token:
                        parts.append("OAuth")
                    if creds.cookie_header:
                        parts.append(f"cookies({len(creds.cookie_dict)})")
                    mode = " + ".join(parts) or "unknown"
                    return True, f"Авторизация подтверждена (HTTP 200 OK, {mode})"
                elif status in (401, 403):
                    return False, f"Токен или куки недействительны (HTTP {status})"
                elif status == 413:
                    return False, (
                        f"413 Payload Too Large — заголовки не влезают. "
                        f"Cookie ≈{cookie_len}B."
                    )
                else:
                    return False, f"Ошибка RPC {status}: {body[:150]}"
    except asyncio.TimeoutError:
        return False, "Таймаут подключения к серверам Яндекса"
    except Exception as e:
        return False, f"Сетевая ошибка: {e}"