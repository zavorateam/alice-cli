"""Live-тест Expert в реальном веб-интерфейсе (Playwright).

Сценарий:
  1) открыть alice.yandex.ru, выбрать «Интеллект: Экспертный»;
  2) отправить pre-agreement («Давай заранее договоримся…» + контракт);
  3) дождаться ответа-согласия;
  4) отправить задачу на код/генерацию файла (Python + PNG);
  5) сохранить ответ, скачанные файлы, скриншот, page.txt и WS-дамп.

Запуск (после сброса лимита Expert):
    .venv/bin/python tools/browser_expert_test.py \
        --out /tmp/expert_ui_test.jsonl --handshake-seconds 150 --task-seconds 300
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from playwright.async_api import async_playwright

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from alice_auth import load_credentials_with_cookies  # noqa: E402
from tools.browser_tap import UA, frame_record  # noqa: E402


def load_original_prompt(path: str = "prompts/expert_preagreement.txt"):
    """Твой исходный промпт «Давай сразу договоримся…» (восстановлен из trace)."""
    f = Path(path)
    if f.is_file():
        return f.read_text(encoding="utf-8")
    return None


async def build_exact_expert_handshake() -> str:
    """БАЙТ-В-БАЙТ тот же текст, что ExpertBridge._build_contract() в CLI.

    Загружаем настоящий alice_tools.json (shell/files + mcp fetch), как это
    делает CLI, и вызываем реальный метод ExpertBridge. Никаких своих текстов.
    """
    from local_tools import load_tools_from_config_async
    from expert_bridge import ExpertBridge

    reg = await load_tools_from_config_async("alice_tools.json")
    bridge = ExpertBridge(manager=None, tools=reg, agent_id="expert",
                          download_dir="~/Downloads", auto_download=False)
    return bridge._build_contract()

TASK = """ЗАДАЧА. Выполняй строго по шагам, ничего не пропускай.

ШАГ 1. Напиши Python-код ровно такой (можно скопировать):
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
x = np.linspace(0, 2*np.pi, 400)
y = np.sin(x)
plt.figure(figsize=(6, 4))
plt.plot(x, y)
plt.title("y = sin(x)")
plt.grid(True)
plt.savefig("/tmp/sin_plot.png", dpi=120)
print("SAVED /tmp/sin_plot.png")

ШАГ 2. ЗАПУСТИ этот код у себя:
- если есть Python-инструмент — выполни его;
- иначе сохрани код в /tmp/sin_plot.py и выполни командой: python3 /tmp/sin_plot.py.
Не придумывай результат: нужен реальный вывод "SAVED /tmp/sin_plot.png".

ШАГ 3. Приложи файл /tmp/sin_plot.png к своему ответу (кнопка «прикрепить файл/фото»),
чтобы в сообщении было превью картинки. Без приложенного файла задача не выполнена.

ШАГ 4. В ответе покажи: код, точную команду запуска, реальный вывод и подтверждение,
что PNG приложен к сообщению."""


async def find_box(page):
    for sel in ('textarea', '[contenteditable="true"]', 'div[role="textbox"]',
                'input[type="text"]'):
        loc = page.locator(sel).first
        try:
            if await loc.count() and await loc.is_visible(timeout=1000):
                return loc
        except Exception:
            continue
    return None


async def close_modals(page) -> None:
    """Закрыть paywall/оверлеи, которые перехватывают клики."""
    for _ in range(3):
        try:
            if await page.locator('[role="dialog"]').count():
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(500)
                for sel in ('button[aria-label="Закрыть"]', 'button:has-text("Закрыть")',
                            'button:has-text("Позже")', 'button:has-text("Не сейчас")',
                            '[role="dialog"] button[aria-label]'):
                    loc = page.locator(sel).first
                    try:
                        if await loc.count() and await loc.is_visible(timeout=500):
                            await loc.click(timeout=1000)
                            break
                    except Exception:
                        pass
                await page.wait_for_timeout(500)
            else:
                break
        except Exception:
            break


async def wait_answer(page, timeout_s: float, quiet_s: float = 8.0) -> str:
    """Ждём завершения ответа: текст перестал меняться и нет кнопки «Остановить»."""
    import time as _t
    last = ""
    last_change = _t.time()
    deadline = _t.time() + timeout_s
    while _t.time() < deadline:
        try:
            body = await page.inner_text("body")
        except Exception:
            body = last
        if body != last:
            last = body
            last_change = _t.time()
        stopping = False
        for txt in ("Остановить", "Стоп", "Остановить генерацию"):
            try:
                if await page.get_by_text(txt, exact=False).count():
                    loc = page.get_by_text(txt, exact=False).first
                    if await loc.is_visible(timeout=300):
                        stopping = True
                        break
            except Exception:
                pass
        if not stopping and _t.time() - last_change >= quiet_s:
            return body
        await page.wait_for_timeout(1500)
    return last


async def send_text(page, text: str) -> bool:
    box = await find_box(page)
    if box is None:
        return False
    await box.click()
    try:
        await box.fill(text)
    except Exception:
        await box.type(text)
    await page.keyboard.press("Enter")
    return True


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/expert_ui_test.jsonl")
    ap.add_argument("--handshake-seconds", type=float, default=150)
    ap.add_argument("--task-seconds", type=float, default=300)
    ap.add_argument("--skip-handshake", action="store_true")
    ap.add_argument("--handshake-file", default="prompts/expert_preagreement.txt")
    ap.add_argument("--intel", choices=["auto", "expert"], default="auto",
                    help="auto — оставить Авто (роутер может сам выбрать Expert); "
                         "expert — принудительно Экспертный (нужен доступ/лимит)")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--profile", default="/tmp/alice-pw-profile")
    args = ap.parse_args()

    creds = load_credentials_with_cookies(allow_interactive=False)
    if not creds or not getattr(creds, "cookie_dict", None):
        print("Нет cookies", file=sys.stderr)
        return 2
    cookies = [{"name": k, "value": v, "domain": ".yandex.ru", "path": "/"}
               for k, v in creds.cookie_dict.items()]

    handshake = await build_exact_expert_handshake()
    print(f"HANDSHAKE_BYTES={len(handshake.encode())} sha256="
          + __import__("hashlib").sha256(handshake.encode()).hexdigest()[:16]
          + " (edited prompt + dynamic tools)")

    os.makedirs(args.profile, exist_ok=True)
    os.makedirs("/tmp/alice_downloads", exist_ok=True)
    out = open(args.out, "w", encoding="utf-8")
    summary: Dict[str, Any] = {"started": datetime.now().isoformat(timespec="seconds"),
                               "frames": {"sent": 0, "recv": 0},
                               "downloads": [], "handshake_reply": None,
                               "task_reply": None}

    def on_frame(direction: str, payload: Any) -> None:
        try:
            text = payload if isinstance(payload, str) else payload.decode("utf-8", "replace")
        except Exception:
            return
        out.write(json.dumps(frame_record(direction, text), ensure_ascii=False) + "\n")
        out.flush()
        summary["frames"][direction] += 1

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            args.profile, headless=not args.headed, user_agent=UA,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            locale="ru-RU", timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 1000},
            accept_downloads=True,
        )
        await ctx.add_cookies(cookies)
        page = await ctx.new_page()
        page.on("websocket", lambda ws: (
            ws.on("framesent", lambda f: on_frame("sent", f)),
            ws.on("framereceived", lambda f: on_frame("recv", f)),
        ))

        def on_download(d):
            try:
                name = d.suggested_filename or "download.bin"
                path = os.path.join("/tmp/alice_downloads", name)
                d.save_as(path)
                summary["downloads"].append(path)
                print("DOWNLOAD:", path)
            except Exception as e:
                print("download failed:", e)

        page.on("download", on_download)
        await page.goto("https://alice.yandex.ru/", wait_until="domcontentloaded", timeout=90000)
        await page.wait_for_timeout(6000)
        if args.intel == "expert":
            try:
                await page.get_by_text("Интеллект:", exact=False).first.click(timeout=4000)
                await page.wait_for_timeout(800)
                await page.get_by_text("Экспертный", exact=False).first.click(timeout=4000)
                print("intel=expert selected")
            except Exception as e:
                print("intel switch failed:", e)
            await close_modals(page)
        else:
            print("intel=auto (router decides; Expert can be chosen by router)")

        await close_modals(page)

        if not args.skip_handshake:
            print("send handshake...")
            assert await send_text(page, handshake), "input not found for handshake"
            summary["handshake_reply"] = (await wait_answer(page, args.handshake_seconds))[-4000:]
            print("HANDSHAKE_REPLY_TAIL:", summary["handshake_reply"][-700:].replace("\n", " | "))
            await page.screenshot(path="/tmp/expert_ui_handshake.png", full_page=True)
            await close_modals(page)

        print("send task...")
        assert await send_text(page, TASK), "input not found for task"
        summary["task_reply"] = (await wait_answer(page, args.task_seconds))[-6000:]
        await page.screenshot(path="/tmp/expert_ui_task.png", full_page=True)
        # Прикреплённые картинки (gproxy preview) — сохраняем в файлы.
        try:
            srcs = await page.evaluate(
                "() => Array.from(document.images).map(i => i.currentSrc || i.src)")
            summary["image_srcs"] = [x for x in srcs if x]
            for i, u in enumerate(summary["image_srcs"]):
                if "gproxy" not in u:
                    continue
                resp = await ctx.request.get(u)
                if resp.ok:
                    data = await resp.body()
                    path = os.path.join("/tmp/alice_downloads", f"attachment_{i}.png")
                    with open(path, "wb") as f:
                        f.write(data)
                    summary["downloads"].append(path)
                    print("ATTACHMENT:", path, len(data), "bytes")
        except Exception as e:
            print("attachment capture failed:", e)
        with open(args.out + ".page.txt", "w", encoding="utf-8") as f:
            f.write(summary["task_reply"] or "")
        await ctx.close()
    out.close()
    summary["finished"] = datetime.now().isoformat(timespec="seconds")
    with open(args.out + ".summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print("frames:", summary["frames"], "downloads:", summary["downloads"])
    print("page tail:", (summary["task_reply"] or "")[-1500:].replace("\n", " | "))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
