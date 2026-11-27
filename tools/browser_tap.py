"""Перехват WS-трафика настоящего веб-клиента Алисы (Playwright).

Зачем: наш прямой клиент не знает, какие capability/directive реально
использует браузер (в т.ч. Jeeves tool-calls). Этот скрипт открывает
alice.yandex.ru с cookies пользователя, шлёт сообщение и пишет КАЖДЫЙ
websocket-кадр в обе стороны в JSONL:

    {"ts", "dir": "sent"|"recv", "name", "ref", "keys", "data"}

Запуск:
    .venv/bin/python tools/browser_tap.py --prompt "Сколько будет 17*19?" \
        --seconds 45 --out /tmp/alice_web_tap.jsonl [--headed]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict

from playwright.async_api import async_playwright

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from alice_auth import load_credentials_with_cookies  # noqa: E402

UA = ("Mozilla/5.0 (X11; Linux x86_64; rv:158.0) Gecko/20100101 Firefox/158.0")
SECRET = {"authorization", "token", "icookie", "cookie", "cookies", "device_id",
          "uuid", "session_id", "client_secret", "api_key"}


def redact(v: Any, key: str = "") -> Any:
    if isinstance(v, dict):
        return {k: redact(x, k) for k, x in v.items()}
    if isinstance(v, list):
        return [redact(x, key) for x in v]
    if key.lower() in SECRET and isinstance(v, str) and v:
        return f"<redacted:{len(v)}>"
    return v


def frame_record(direction: str, text: str) -> Dict[str, Any]:
    rec: Dict[str, Any] = {"ts": datetime.now().isoformat(timespec="milliseconds"),
                           "dir": direction}
    try:
        obj = json.loads(text)
    except Exception:
        rec.update({"name": None, "ref": None, "keys": [], "data": text[:1000]})
        return rec
    d = obj.get("directive", {}) if isinstance(obj, dict) else {}
    ev = obj.get("event", {}) if isinstance(obj, dict) else {}
    dh = d.get("header", {}) if isinstance(d, dict) else {}
    eh = ev.get("header", {}) if isinstance(ev, dict) else {}
    rec["name"] = dh.get("name") or eh.get("name")
    rec["ref"] = dh.get("refMessageId") or dh.get("ref_message_id") or eh.get("messageId")
    payload = d.get("payload", {}) if isinstance(d, dict) else {}
    rec["keys"] = sorted(payload.keys()) if isinstance(payload, dict) else []
    rec["data"] = redact(obj)
    return rec


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", default="Сколько будет 17*19?")
    ap.add_argument("--seconds", type=float, default=45.0)
    ap.add_argument("--out", default="/tmp/alice_web_tap.jsonl")
    ap.add_argument("--url", default="https://alice.yandex.ru/")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--intel", choices=["auto", "expert"], default=None,
                    help="Переключить режим «Интеллект» перед отправкой")
    ap.add_argument("--profile", default="/tmp/alice-pw-profile")
    args = ap.parse_args()

    creds = load_credentials_with_cookies(allow_interactive=False)
    if not creds or not getattr(creds, "cookie_dict", None):
        print("Нет cookies — нужен .alice_cookies", file=sys.stderr)
        return 2
    cookies = []
    for k, v in creds.cookie_dict.items():
        cookies.append({"name": k, "value": v, "domain": ".yandex.ru", "path": "/"})

    os.makedirs(args.profile, exist_ok=True)
    out = open(args.out, "w", encoding="utf-8")
    counts = {"sent": 0, "recv": 0}

    def on_frame(direction: str, payload: Any) -> None:
        try:
            text = payload if isinstance(payload, str) else payload.decode("utf-8", "replace")
        except Exception:
            return
        rec = frame_record(direction, text)
        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
        out.flush()
        counts[direction] += 1

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            args.profile, headless=not args.headed,
            user_agent=UA,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            locale="ru-RU", timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
        )
        await ctx.add_cookies(cookies)
        page = await ctx.new_page()
        page.on("websocket", lambda ws: (
            ws.on("framesent", lambda f: on_frame("sent", f)),
            ws.on("framereceived", lambda f: on_frame("recv", f)),
        ))
        page.on("console", lambda m: print("[console]", m.type, m.text[:200]))
        dl_dir = "/tmp/alice_downloads"
        os.makedirs(dl_dir, exist_ok=True)
        downloads = []

        def _on_download(d):
            try:
                name = d.suggested_filename or "download.bin"
                path = os.path.join(dl_dir, name)
                d.save_as(path)
                downloads.append(path)
                print("DOWNLOAD:", path)
            except Exception as e:
                print("download failed:", e)

        page.on("download", _on_download)
        print("goto", args.url)
        await page.goto(args.url, wait_until="domcontentloaded", timeout=90000)
        await page.wait_for_timeout(6000)
        print("title:", await page.title())
        # Закрыть баннеры cookies, если есть.
        for sel in ('button:has-text("Принять")', 'button:has-text("Хорошо")',
                    'button:has-text("Продолжить")'):
            try:
                if await page.locator(sel).count():
                    await page.locator(sel).first.click(timeout=2000)
                    break
            except Exception:
                pass
        if args.intel:
            label = {"auto": "Интеллект: Авто", "expert": "Интеллект: Эксперт"}[args.intel]
            try:
                loc = page.get_by_text("Интеллект:", exact=False).first
                await loc.click(timeout=4000)
                await page.wait_for_timeout(800)
                opt = page.get_by_text("Авто" if args.intel == "auto" else "Экспертный",
                                       exact=False).first
                await opt.click(timeout=4000)
                print("intel switched to", args.intel)
            except Exception as e:
                print("intel switch failed:", e)
        # Найти поле ввода.
        box = None
        for sel in ('textarea', '[contenteditable="true"]', 'div[role="textbox"]',
                    'input[type="text"]'):
            loc = page.locator(sel).first
            try:
                if await loc.count() and await loc.is_visible(timeout=1000):
                    box = loc
                    break
            except Exception:
                continue
        if box is None:
            print("Поле ввода не найдено; сохраняю скриншот", file=sys.stderr)
            await page.screenshot(path="/tmp/alice_web_tap.png")
            await page.wait_for_timeout(3000)
        else:
            await box.click()
            await box.fill(args.prompt) if hasattr(box, "fill") else await box.type(args.prompt)
            await page.keyboard.press("Enter")
            print("sent prompt:", args.prompt)
        await page.wait_for_timeout(int(args.seconds * 1000))
        await page.screenshot(path="/tmp/alice_web_tap.png", full_page=True)
        try:
            body_text = await page.inner_text("body")
            with open(args.out + ".page.txt", "w", encoding="utf-8") as f:
                f.write(body_text)
            tail = body_text[-4000:]
            print("PAGE_TAIL:", tail.replace("\n", " | ")[:3500])
        except Exception as e:
            print("page text failed:", e)
        print("downloads:", downloads)
        await ctx.close()
    out.close()

    print("frames:", counts, "→", args.out)
    # Краткий разбор: capabilities из TextInput и директивы send_jeeves_request.
    jeeves_caps = []
    jeeves_requests = []
    with open(args.out, encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            data = rec.get("data")
            if not isinstance(data, dict):
                continue
            text = json.dumps(data, ensure_ascii=False)
            if "TJeevesCapability" in text and rec["dir"] == "sent":
                jeeves_caps.append(data)
            if rec.get("name") == "send_jeeves_request":
                jeeves_requests.append(rec)
    print("TJeevesCapability frames:", len(jeeves_caps))
    print("send_jeeves_request directives:", len(jeeves_requests))
    for r in jeeves_requests[:5]:
        print(json.dumps(r, ensure_ascii=False)[:1200])

    # Сводка для сравнения с нашим клиентом.
    summary = {"out_path": args.out, "frames": counts,
               "text_input_capabilities": None, "jeeves_capability": None,
               "directive_names": sorted({json.loads(l).get("name") for l in open(args.out, encoding="utf-8")
                                          if json.loads(l).get("dir") == "recv"} - {None}),
               "send_jeeves_requests": jeeves_requests[:10]}
    with open(args.out, encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("dir") == "sent" and rec.get("name") == "TextInput":
                data = rec.get("data", {})
                caps = (data.get("event", {}).get("payload", {})
                        .get("request", {}).get("environment_state", {})
                        .get("endpoints", [{}])[0].get("capabilities", []))
                summary["text_input_capabilities"] = [c.get("@type") for c in caps]
                for c in caps:
                    if "Jeeves" in c.get("@type", ""):
                        summary["jeeves_capability"] = c
                break
    summary_path = args.out + ".summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print("summary:", summary_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
