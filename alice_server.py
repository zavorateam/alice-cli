#!/usr/bin/env python3

# Re-exports из tools/ (Phase B1)
from tools.constants import (
    WEBSOCKET_URI, RPC_BASE_URL, ORIGIN, USER_AGENT, TEXTINPUT_UA,
    DEFAULT_EXPERIMENTS, DEFAULT_SUPPORTED_FEATURES, _FRAME_SEQ,
    uuid7,
)
from tools.parser import _parse_nsb_card, compute_delta
from tools.transport import AliceRpcClient, AliceWsEngine

"""
Alice AI Unified Server.
"""

import argparse
import asyncio
import inspect
import json
import logging
import mimetypes
import os
import sys
import time
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional, Set, Tuple
from datetime import datetime

import aiohttp
import websockets

from websockets.exceptions import ConnectionClosed
from agents import (
    AgentWidget, AliceAgent, AliceTurnResponse, SuggestionAction,
    ThinkingStep, ensure_agents_registered, registry,
)
from tools.effective import EffectiveMode, normalize_effective_mode
from agents.expert import ExpertAgent
from alice_auth import (
    AliceCredentials,
    load_or_request_credentials,
    resolve_auth_source,
    verify_credentials,
    load_credentials_with_cookies,
)

from tools.manager import (
    GenericAppAgent,
    AliceAgentManager,
    AliceMcpServer,
    ChatSession,
    SessionRegistry,
)







logger = logging.getLogger("alice_server")

class RequestBodyTooLargeError(ValueError):
    """An HTTP request body exceeded the configured in-memory limit."""


class RequestBodyTimeoutError(TimeoutError):
    """An HTTP request body was not fully received before its read deadline."""


async def _read_request_body_limited(
    request, max_bytes: int, timeout_seconds: float = 30.0,
) -> bytes:
    """Read an ASGI request body without buffering more than ``max_bytes``."""
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        try:
            declared_length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid Content-Length") from exc
        if declared_length < 0:
            raise ValueError("invalid Content-Length")
        if declared_length > max_bytes:
            raise RequestBodyTooLargeError

    body = bytearray()
    try:
        async with asyncio.timeout(timeout_seconds):
            async for chunk in request.stream():
                if len(body) + len(chunk) > max_bytes:
                    raise RequestBodyTooLargeError
                body.extend(chunk)
    except TimeoutError as exc:
        raise RequestBodyTimeoutError from exc
    return bytes(body)
















def create_curl_http_app(manager: Optional[AliceAgentManager]):
    from fastapi import FastAPI, Request
    from fastapi.responses import PlainTextResponse
    from starlette.datastructures import URL
    from tools.gateway import (
        MAX_GATEWAY_BODY_READ_SECONDS,
        MAX_GATEWAY_REQUEST_BODY_BYTES,
        _check_api_key,
    )

    app = FastAPI(title="Alice HTTP API")

    # Deployment hardening: reject DNS-rebinding Hosts and browser origins.
    # По умолчанию разрешён только loopback; для нестандартного host задайте
    # ALICE_TRUSTED_HOSTS, для браузерного UI — ALICE_ALLOWED_ORIGINS.
    # TrustedHostMiddleware не используем: Starlette режет IPv6 `[::1]` в "[",
    # поэтому проверяем hostname через URL(scope).hostname.
    _hosts_env = (os.environ.get("ALICE_TRUSTED_HOSTS") or "").strip()
    _trusted_hosts = (
        [h.strip().lower().strip("[]") for h in _hosts_env.split(",") if h.strip()]
        if _hosts_env else
        ["127.0.0.1", "localhost", "::1", "ip6-localhost"]
    )
    if (os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("ALICE_TEST_MODE") == "1"):
        _trusted_hosts.append("testserver")

    _origins_env = (os.environ.get("ALICE_ALLOWED_ORIGINS") or "").strip()
    _allowed_origins = {
        o.strip() for o in _origins_env.split(",") if o.strip()
    }

    @app.middleware("http")
    async def _host_origin_guard(request, call_next):
        hostname = (URL(scope=request.scope).hostname or "").lower().rstrip(".")
        if hostname not in _trusted_hosts:
            return PlainTextResponse("Invalid host header\n", status_code=400)
        origin = request.headers.get("origin")
        if origin and origin not in _allowed_origins:
            return PlainTextResponse(
                "Origin not allowed\n", status_code=403,
                headers={"Vary": "Origin"},
            )
        return await call_next(request)

    @app.post("/chat")
    async def chat_post(request: Request):
        # Gateway auth (middleware handles this too; handler checks
        # as defense-in-depth for standalone create_curl_http_app usage).
        err = _check_api_key(request)
        if err is not None:
            return err

        try:
            raw_body = await _read_request_body_limited(
                request, MAX_GATEWAY_REQUEST_BODY_BYTES,
                MAX_GATEWAY_BODY_READ_SECONDS,
            )
        except RequestBodyTimeoutError:
            return PlainTextResponse("Request body read timed out\n", status_code=408)
        except RequestBodyTooLargeError:
            return PlainTextResponse("Request body too large\n", status_code=413)
        except ValueError:
            return PlainTextResponse("Invalid Content-Length\n", status_code=400)
        try:
            text = raw_body.decode("utf-8").strip()
        except UnicodeDecodeError:
            return PlainTextResponse("Request body must be UTF-8\n", status_code=400)

        # Разделяем роли заголовков:
        #   - ALICE_API_KEY задан  -> Authorization: Bearer <key> это gateway-аутентификация,
        #                             алисовские creds — только X-Alice-Auth
        #   - ALICE_API_KEY не задан -> Authorization — legacy alice creds (loopback)
        api_key_set = bool((os.environ.get("ALICE_API_KEY") or "").strip())
        alice_auth_header = request.headers.get("X-Alice-Auth")
        if api_key_set:
            alice_creds_source = alice_auth_header
        else:
            alice_creds_source = alice_auth_header or request.headers.get("Authorization")

        mgr = manager
        transient_mgr = None
        try:
            if alice_creds_source:
                custom_creds = resolve_auth_source(alice_creds_source)
                if not custom_creds:
                    return PlainTextResponse("Auth Error: не удалось разобрать credentials\n", status_code=401)
                ok, msg = await verify_credentials(custom_creds)
                if not ok:
                    return PlainTextResponse("Auth Error: credentials отклонены\n", status_code=401)
                transient_mgr = AliceAgentManager(custom_creds, verbose=False)
                await transient_mgr.initialize()
                mgr = transient_mgr

            if not mgr:
                return PlainTextResponse("Auth Error\n", status_code=401)

            final_turn = None
            async for turn in mgr.send_message(text):
                final_turn = turn

            if not final_turn or final_turn.error:
                logger.warning("legacy /chat received an upstream error response")
                return PlainTextResponse("Ошибка обработки запроса\n", status_code=500)
            return PlainTextResponse(final_turn.text + "\n")
        finally:
            if transient_mgr:
                try:
                    await transient_mgr.shutdown()
                except Exception:
                    pass

    return app


def _log_session_hint(creds: AliceCredentials):
    """Не логирует секреты. Использует только факты наличия и fingerprint UUID."""
    import hashlib
    cookie_dict = getattr(creds, "cookie_dict", None) or {}
    has_session = isinstance(cookie_dict, dict) and bool(cookie_dict.get("Session_id"))
    has_yuid = isinstance(cookie_dict, dict) and bool(cookie_dict.get("yandexuid"))
    device_uuid = getattr(creds, "device_uuid", "") or ""
    fingerprint = hashlib.sha256(device_uuid.encode("utf-8")).hexdigest()[:10] if device_uuid else "none"

    logger.info(
        "session_hint: Session_id=%s yandexuid=%s device_fp=%s auth_type=%s",
        "present" if has_session else "absent",
        "present" if has_yuid else "absent",
        fingerprint,
        getattr(creds, "auth_type", "unknown"),
    )
async def _build_gateway(manager: Optional[AliceAgentManager]):
    """Собрать FastAPI-приложение gateway'я и связанные с ним ресурсы.

    Возвращает (app, session_registry). Используется и в HTTP-режиме, и в
    режиме ``--with-mcp``.
    """
    from tools.gateway import ModelCatalog, attach_openai_routes

    async def _shared_factory():
        return manager

    app = create_curl_http_app(manager)
    catalog = ModelCatalog(manager_provider=lambda: manager)
    session_registry = SessionRegistry(manager_factory=_shared_factory)
    if manager is not None:
        try:
            manager.ws.enable_api_mode()
        except Exception as e:  # noqa: BLE001 - API-режим не критичен для старта
            logger.warning("enable_api_mode failed: %r", e, exc_info=True)
        try:
            await catalog.warm_up()
            logger.info("catalog.warm_up: base + pro проверены")
        except Exception as e:  # noqa: BLE001 - каталог деградирует, сервер поднимаем
            logger.warning("catalog.warm_up failed: %r", e, exc_info=True)
    attach_openai_routes(app, catalog, session_registry)
    return app, session_registry


async def _build_observer_only_gateway(manager: AliceAgentManager):
    """Build a loopback app exposing only the dedicated observer API routes."""
    from starlette.routing import Route
    from tools.gateway import ModelCatalog, attach_openai_routes

    async def _shared_factory():
        return manager

    app = create_curl_http_app(manager)
    catalog = ModelCatalog(manager_provider=lambda: manager)
    session_registry = SessionRegistry(manager_factory=_shared_factory)
    try:
        manager.ws.enable_api_mode()
    except Exception as exc:
        logger.warning("observer-only enable_api_mode failed: %s", type(exc).__name__)
    attach_openai_routes(app, catalog, session_registry)

    # Reuse the exact tested observer route implementation, then remove every
    # general chat/model/API route. Host and Bearer-auth middleware remain.
    allowed = {"/v1/observer/health", "/v1/observer/review"}
    app.router.routes = [
        route for route in app.router.routes
        if isinstance(route, Route) and getattr(route, "path", None) in allowed
    ]
    actual = {getattr(route, "path", None) for route in app.router.routes}
    if actual != allowed:
        await session_registry.close()
        raise RuntimeError("observer-only route filtering did not produce the exact allowlist")
    return app, session_registry


def _validate_http_host(host: str) -> str:
    """Проверить, что bind на host безопасен. Возвращает нормализованный host.

    Не-loopback host без ALICE_API_KEY запрещён (иначе gateway открыт наружу).
    """
    clean = (host or "127.0.0.1").strip()
    _loopback = {"127.0.0.1", "::1", "localhost", "ip6-localhost"}
    if clean not in _loopback and not (os.environ.get("ALICE_API_KEY") or "").strip():
        logger.error(
            f"Отказ: bind на {clean!r} без ALICE_API_KEY. "
            f"Установите ALICE_API_KEY=<секрет> или используйте --host 127.0.0.1."
        )
        sys.exit(2)
    return clean


def _uvicorn_config(app, host: str, port: int):
    """uvicorn.Config с едиными настройками для обоих HTTP-режимов."""
    import uvicorn

    return uvicorn.Config(app, host=host, port=port, log_level="warning")


def _make_server(config):
    """uvicorn.Server для готового конфига."""
    import uvicorn

    return uvicorn.Server(config)


async def main_async(args):
    is_mcp = not args.http
    with_mcp = bool(getattr(args, "with_mcp", False))
    observer_only = bool(getattr(args, "observer_only", False))
    if observer_only and (not args.http or with_mcp):
        raise RuntimeError("--observer-only requires --http and cannot be combined with --with-mcp")
    allow_interactive = not is_mcp and sys.stdin.isatty()

    creds = load_credentials_with_cookies(
        token_source=args.auth or args.token,
        cookies_source=args.cookies,
        allow_interactive=allow_interactive,
        strict_explicit=True,
    )

    manager = None
    if creds:
        logger.info(f"Healthcheck [{creds.auth_type.upper()}]")
        is_ok, msg = await verify_credentials(creds)
        if not is_ok:
            logger.error(f"[Healthcheck failed]: {msg}")
            # Только --http (чистый gateway) обязан падать: он не умеет
            # работать без проверенных кредов. MCP-режим (в т.ч. --with-mcp)
            # продолжает в динамическом режиме, как и раньше.
            if not is_mcp and not with_mcp:
                sys.exit(1)
        else:
            logger.info(f"✓ {msg}")
            _log_session_hint(creds)
            manager = AliceAgentManager(
                creds, verbose=args.verbose,
                show_thinking=getattr(args, "thinking", False),
            )
            await manager.initialize()
    else:
        # Чистый --http без кредов работать не может. MCP-режим (и --with-mcp
        # в MCP-режиме) стартует динамически: менеджер появится на первом
        # вызове инструмента с переданным auth.
        if is_mcp:
            logger.info("MCP в динамическом режиме.")
        else:
            logger.error("Учетные данные не найдены.")
            sys.exit(1)

    # Режим: только HTTP gateway.
    if args.http and observer_only:
        _host = _validate_http_host(args.host)
        app, session_registry = await _build_observer_only_gateway(manager)
        config = _uvicorn_config(app, _host, args.port)
        server = _make_server(config)
        try:
            await server.serve()
        finally:
            await session_registry.close()
            if manager:
                await manager.shutdown()
        return

    if args.http and not with_mcp:
        _host = _validate_http_host(args.host)
        app, session_registry = await _build_gateway(manager)
        config = _uvicorn_config(app, _host, args.port)
        server = _make_server(config)
        try:
            await server.serve()
        finally:
            await session_registry.close()
            if manager:
                await manager.shutdown()
        return

    # Режим: только MCP stdio.
    if is_mcp and not with_mcp:
        mcp = AliceMcpServer(manager)
        try:
            await mcp.run_stdio()
        finally:
            if manager:
                await manager.shutdown()
        return

    # ---- Совместный режим: MCP stdio + HTTP gateway в одном процессе. ----
    # --http --with-mcp  -> и HTTP, и MCP
    # --with-mcp         -> MCP + HTTP на 127.0.0.1:8000 (запуск из DSH)
    _host = _validate_http_host(args.host)
    app, session_registry = await _build_gateway(manager)
    config = _uvicorn_config(app, _host, args.port)
    server = _make_server(config)
    mcp = AliceMcpServer(manager)

    async def _serve_http() -> None:
        # uvicorn при занятом порте делает sys.exit(STARTUP_FAILURE) внутри
        # startup(). В фоновой задаче SystemExit — BaseException, который
        # отменяет весь asyncio.run (и MCP умирает с невнятным CancelledError).
        # Перехватываем здесь и превращаем в RuntimeError; _wait_http_ready
        # поднимет его до запуска run_stdio.
        try:
            await server.serve()
        except SystemExit as e:
            raise RuntimeError(
                f"HTTP gateway не поднялся на {_host}:{args.port} (bind занят?)"
            ) from e

    http_task = asyncio.create_task(_serve_http())
    try:
        try:
            await _wait_http_ready(server, http_task)
        except RuntimeError as e:
            # Занятый порт: в MCP-режиме DSH (--with-mcp без --http) gateway
            # не критичен — MCP-инструменты должны работать даже если старый
            # процесс ещё держит порт. Иначе рестарт DSH ломает MCP целиком
            # ("Request timed out" на initialize). В чистом HTTP-режиме
            # (--http --with-mcp) по-прежнему падаем: там gateway обязателен.
            if is_mcp:
                logger.warning(
                    "HTTP gateway не поднялся (%s) — продолжаю только MCP. "
                    "Порт %s, вероятно, занят другим процессом.",
                    e, args.port,
                )
                await _stop_http_task(http_task)
                http_task = None
            else:
                raise
        await mcp.run_stdio()
    finally:
        # MCP-поток закрылся (DSH остановился / stdin EOF) -> гасим gateway.
        if http_task is not None:
            server.should_exit = True
            await _stop_http_task(http_task)
        try:
            await session_registry.close()
        finally:
            if manager:
                await manager.shutdown()


async def _stop_http_task(http_task, timeout: float = 10.0) -> None:
    """Погасить фоновую задачу uvicorn, не давая её исключению всплыть.

    Задача могла упасть раньше (bind занят -> SystemExit) или ещё работать.
    В любом случае cleanup обязан дойти до конца: закрытие реестра и
    менеджера важнее проброса уже обработанной ошибки.
    """
    if http_task.done():
        # Забираем исключение, чтобы не было "never retrieved".
        try:
            http_task.exception()
        except BaseException:
            pass
        return
    try:
        await asyncio.wait_for(asyncio.shield(http_task), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        http_task.cancel()
        try:
            await http_task
        except BaseException:
            pass


async def _wait_http_ready(server, http_task, timeout: float = 30.0) -> None:
    """Дождаться старта uvicorn; при ошибке bind/старта — поднять ошибку.

    uvicorn выставляет ``server.started = True`` после успешного bind. Если
    задача ``http_task`` завершилась раньше (bind занят, исключение в
    startup), достаём причину и падаем с понятным сообщением.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while not getattr(server, "started", False):
        if http_task.done():
            exc = None
            if not http_task.cancelled():
                try:
                    exc = http_task.exception()
                except SystemExit as se:  # uvicorn: bind занят -> sys.exit(3)
                    exc = se
            raise RuntimeError(
                f"HTTP gateway не поднялся на {server.config.host}:{server.config.port}: {exc!r}"
            ) from exc
        if asyncio.get_running_loop().time() > deadline:
            raise RuntimeError(
                f"HTTP gateway не стартовал за {timeout} с на {server.config.host}:{server.config.port}"
            )
        await asyncio.sleep(0.05)


def main():
    parser = argparse.ArgumentParser(description="Yandex Alice AI Unified Server")
    parser.add_argument("--auth")
    parser.add_argument("--token")
    parser.add_argument("--cookies")
    parser.add_argument("--http", action="store_true")
    parser.add_argument(
        "--observer-only", action="store_true",
        help="Expose only /v1/observer/health and /v1/observer/review; requires --http.",
    )
    parser.add_argument(
        "--with-mcp", action="store_true",
        help=(
            "Поднять MCP stdio вместе с HTTP gateway в одном процессе. "
            "Без --http: MCP + gateway на --host/--port (режим запуска из DSH). "
            "С --http: HTTP gateway + MCP stdio."
        ),
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--thinking", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stderr)
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
