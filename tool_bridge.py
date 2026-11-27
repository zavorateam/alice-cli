#!/usr/bin/env python3
"""
Tool-calling bridge. Пропускает thinking_steps/sources от Alice.
"""
import json
import logging
import re
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Optional

from agents.base import AliceTurnResponse
from alice_server import AliceAgentManager
from local_tools import LocalToolRegistry
from tool_contract import (
    DANGEROUS_TOOLS,
    READ_ONLY_TOOLS,
    TOOL_CONTRACT_VERSION,
    build_contract,
    parse_tool_calls,
)

logger = logging.getLogger("tool_bridge")

TOOL_CALL_STRIP_RE = re.compile(r"<tool_call>.*?(?:</tool_call>|$)", re.DOTALL | re.IGNORECASE)

MAX_TOOL_RESULT_CHARS = 4000
CLI_RESULT_PREVIEW_CHARS = 800

# audit H3: approve_callback=None больше не означает «разрешить всё».
# Опасные tools требуют явного allow_without_approval=True (yolo/embedder opt-in).
APPROVAL_UNAVAILABLE = (
    '<tool_result tool="{name}" denied="approval_unavailable">'
    "Инструмент {name} недоступен: канал подтверждения не настроен</tool_result>"
)

CONTRACT_HEADER = "[SYSTEM — Локальные инструменты, "


REMINDER = (
    "\n\n[Напоминание: только <tool_call>…</tool_call>. "
    "Если инструмент вернул ошибку — не выдумывай.]"
)


class LocalToolBridge:
    def __init__(self, manager, tools, agent_id="pro", max_iterations=10,
                 approve_callback=None, show_thinking=False,
                 allow_without_approval: bool = False):
        self.manager = manager
        self.tools = tools
        self.agent_id = agent_id
        self.max_iterations = max_iterations
        self.approve_callback = approve_callback
        self.show_thinking = show_thinking
        self.allow_without_approval = allow_without_approval

    def _build_prompt(self, user_text: str) -> str:
        """Единый контракт tool_contract + обрамление CLI-обёртки."""
        contract = build_contract(
            list(self.tools.tools.items()),
            caller="CLI пользователя (LocalToolBridge)",
        )
        return (
            f"{CONTRACT_HEADER} контракт v{TOOL_CONTRACT_VERSION}]\n\n"
            f"{contract}\n\n[КОНЕЦ СИСТЕМЫ]\n\n{user_text}"
        )

    @staticmethod
    def _sanitize(text: str) -> str:
        if not text:
            return text
        return TOOL_CALL_STRIP_RE.sub("", text).strip()

    def _parse_calls(self, text: str) -> List[Dict[str, Any]]:
        """Канонический парсер tool_contract (тот же, что ExpertBridge/gateway).

        Allowlist строится из фактического реестра инструментов: имя вне реестра
        вызовом не считается. Здесь больше нет второй regex-копии парсера.
        """
        registry = getattr(self.tools, "tools", None) or {}
        parsed = parse_tool_calls(
            text or "", list(registry.items()), allow_bare_json=True
        )
        calls: List[Dict[str, Any]] = []
        for call in parsed:
            name = call.get("name")
            args = call.get("arguments")
            if not isinstance(args, dict):
                args = {}
            if name == "shell" and "command" in args and "cmd" not in args:
                cmd_value = args.pop("command")
                args = {**args, "cmd": cmd_value}
            calls.append({"tool": name, "args": args})
        return calls

    async def send_with_tools(
        self, user_text: str, dialog_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        initial_attachments: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncGenerator[AliceTurnResponse, None]:
        effective_agent = agent_id or self.agent_id
        current = self._build_prompt(user_text)
        final_dialog_id = dialog_id
        next_attachments = list(initial_attachments or [])

        for iteration in range(self.max_iterations):
            yield AliceTurnResponse(
                dialog_id=final_dialog_id or "",
                request_id=f"bridge_wait_{iteration}",
                thinking_logs=[f"⏳ Итерация {iteration + 1}"],
                is_finished=False,
            )

            final_turn: Optional[AliceTurnResponse] = None
            async for turn in self.manager.send_message(
                text=current, agent_id=effective_agent,
                dialog_id=final_dialog_id, attachments=next_attachments,
            ):
                if turn.dialog_id:
                    final_dialog_id = turn.dialog_id
                final_turn = turn

            next_attachments = []

            if not final_turn:
                yield AliceTurnResponse(
                    dialog_id=final_dialog_id or "",
                    request_id="bridge_empty",
                    text="", is_finished=True, error="Пустой ответ",
                )
                return
            if final_turn.error:
                yield final_turn
                return

            raw_text = final_turn.text or ""
            calls = self._parse_calls(raw_text)

            if not calls:
                clean = self._sanitize(raw_text)
                yield AliceTurnResponse(
                    dialog_id=final_turn.dialog_id,
                    request_id=final_turn.request_id,
                    thinking_logs=list(final_turn.thinking_logs),
                    thinking_steps=list(final_turn.thinking_steps),
                    text=clean,
                    widgets=list(final_turn.widgets),
                    suggestions=list(final_turn.suggestions),
                    sources=list(final_turn.sources),
                    is_finished=True,
                    error=None,
                )
                return

            results_text: List[str] = []
            pending_attachments: List[Dict[str, Any]] = []

            for call in calls:
                name = call.get("tool") or call.get("name")
                args = call.get("args") or {}
                if not name:
                    results_text.append('<tool_result error="no_tool">Missing "tool"</tool_result>')
                    continue

                yield AliceTurnResponse(
                    dialog_id=final_dialog_id or "",
                    request_id=f"bridge_tool_{iteration}_{name}",
                    thinking_logs=[f"🔧 {name}: {json.dumps(args, ensure_ascii=False)[:200]}"],
                    is_finished=False,
                )

                if not self.approve_callback and not self.allow_without_approval \
                        and name not in READ_ONLY_TOOLS:
                    results_text.append(APPROVAL_UNAVAILABLE.format(name=name))
                    yield AliceTurnResponse(
                        dialog_id=final_dialog_id or "",
                        request_id=f"bridge_noapproval_{iteration}_{name}",
                        thinking_logs=[f"⛔ {name}: канал подтверждения не настроен"],
                        is_finished=False,
                    )
                    continue

                if self.approve_callback:
                    try:
                        approved = await self.approve_callback(name, args)
                    except Exception:
                        approved = False
                    if not approved:
                        results_text.append(
                            f'<tool_result tool="{name}" denied="true">Отклонено</tool_result>'
                        )
                        yield AliceTurnResponse(
                            dialog_id=final_dialog_id or "",
                            request_id=f"bridge_denied_{iteration}_{name}",
                            thinking_logs=[f"✗ {name}: отклонено"],
                            is_finished=False,
                        )
                        continue

                res = await self.tools.execute(name, args)
                out = res.output if res.success else (res.error or res.output or "(пусто)")
                out_for_alice = out if len(out) <= MAX_TOOL_RESULT_CHARS else \
                    out[:MAX_TOOL_RESULT_CHARS] + f"\n... [обрезано {len(out)}B]"
                results_text.append(f'<tool_result tool="{name}">{out_for_alice}</tool_result>')

                display = out if len(out) <= CLI_RESULT_PREVIEW_CHARS else \
                    out[:CLI_RESULT_PREVIEW_CHARS] + f"… ({len(out)}B)"
                prefix = "→" if res.success else "✗"
                yield AliceTurnResponse(
                    dialog_id=final_dialog_id or "",
                    request_id=f"bridge_result_{iteration}_{name}",
                    thinking_logs=[f"{prefix} {name}:\n{display}"],
                    is_finished=False,
                )

                if res.success and res.attachments:
                    pending_attachments.extend(res.attachments)

            if pending_attachments:
                ws = getattr(self.manager, "ws", None)
                if ws is None:
                    results_text.append('<attachment_result ok="false">WS недоступен</attachment_result>')
                else:
                    for att in pending_attachments:
                        if "file_guid" in att:
                            next_attachments.append(att)
                            continue
                        path = att.get("path")
                        if not path:
                            continue
                        try:
                            upload = await ws.upload_file(path, title=att.get("title"))
                        except Exception as e:
                            logger.warning(f"upload_file: {e}")
                            upload = None
                        if not upload:
                            results_text.append(
                                f'<attachment_result ok="false" file="{att.get("title") or path}">upload failed</attachment_result>'
                            )
                            continue
                        next_attachments.append({
                            "file_guid": upload["file_guid"],
                            "title": upload.get("title"),
                            "mime_type": upload.get("mime_type"),
                        })
                        results_text.append(
                            f'<attachment_result ok="true" file="{upload.get("title")}">Прикреплён</attachment_result>'
                        )
                        yield AliceTurnResponse(
                            dialog_id=final_dialog_id or "",
                            request_id=f"bridge_att_{iteration}",
                            thinking_logs=[f"📎 {upload.get('title')}"],
                            is_finished=False,
                        )

            current = (
                "\n\n".join(results_text)
                + "\n\n[Задача пользователя]\n"
                + user_text
                + "\n\nЕсли в результатах выше уже есть ответ на задачу — дай "
                  "финальный ответ обычным текстом, без <tool_call>. Не вызывай тот "
                  "же инструмент повторно без необходимости."
            )

        yield AliceTurnResponse(
            dialog_id=final_dialog_id or "",
            request_id="bridge_max_iter",
            text=f"\n[Лимит итераций: {self.max_iterations}]",
            is_finished=True,
        )