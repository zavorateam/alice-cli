"""Разбор ответов Alice + дельта-логика DeferredAliceResponse."""

from __future__ import annotations
import json
import logging
from typing import Any, Dict, List, Tuple

from agents.base import ThinkingStep

logger = logging.getLogger("alice_parser")


def _parse_nsb_card(card: Dict[str, Any]) -> Tuple[str, List[ThinkingStep], List[Dict[str, Any]]]:
    if not isinstance(card, dict):
        return "", [], []
    nsb = card.get("neuro_structured_blocks_card")
    if not isinstance(nsb, dict):
        return "", [], []
    structured = nsb.get("json_structured_data")
    if not structured:
        return "", [], []
    try:
        data = json.loads(structured) if isinstance(structured, str) else structured
    except (json.JSONDecodeError, TypeError):
        return "", [], []
    if not isinstance(data, dict):
        return "", [], []
    blocks_data = data.get("BlocksData", [])
    tree_repr = data.get("TreeHierarchyRepresentation", {})
    if not isinstance(blocks_data, list) or not isinstance(tree_repr, dict):
        return "", [], []
    blocks_map = {
        b["Id"]: b for b in blocks_data
        if isinstance(b, dict) and isinstance(b.get("Id"), str) and b["Id"]
    }
    answer_parts: List[str] = []
    thinking_steps: List[ThinkingStep] = []

    # Iterative traversal avoids recursion overflow on malformed/cyclic trees.
    pending = [tree_repr.get("Id")]
    visited = set()
    while pending:
        block_id = pending.pop()
        if not isinstance(block_id, str) or block_id in visited:
            continue
        visited.add(block_id)
        block = blocks_map.get(block_id)
        if block is None:
            continue
        ct = block.get("ContentType", "")
        if ct == "VerticalComposition":
            composition = block.get("CompositionInfo", {})
            child_ids = composition.get("ChildIds", []) if isinstance(composition, dict) else []
            if isinstance(child_ids, list):
                pending.extend(reversed(child_ids))
            continue
        if ct == "ReasoningSummary":
            rs = block.get("ReasoningSummary", {})
            if not isinstance(rs, dict):
                continue
            title = rs.get("Title")
            content = rs.get("Content")
            tool_title = rs.get("ToolTitle")
            tool_type = rs.get("ToolType")
            if tool_title and tool_type:
                thinking_steps.append(ThinkingStep(kind="tool", title=tool_title, tool=tool_type))
            elif title and not content:
                thinking_steps.append(ThinkingStep(kind="reasoning_title", title=title))
            elif content:
                thinking_steps.append(ThinkingStep(kind="reasoning_content", content=content))
            continue
        if ct == "Markdown":
            md = block.get("Markdown", {})
            if not isinstance(md, dict):
                continue
            text = (md.get("TargetMarkdownText") or "").strip()
            if text:
                answer_parts.append(text)
            continue
    sources: List[Dict[str, Any]] = []
    src_json = nsb.get("json_source_data")
    if src_json:
        try:
            parsed = json.loads(src_json) if isinstance(src_json, str) else src_json
            if isinstance(parsed, list):
                sources = [item for item in parsed if isinstance(item, dict)]
        except (json.JSONDecodeError, TypeError):
            pass
    return "\n\n".join(answer_parts), thinking_steps, sources


def parse_nsb_card(card):
    """Возвращает (text, thinking_steps, sources)."""
    return _parse_nsb_card(card)


def parse_rich_uicard(card, agent, turn, text_blocks):
    """Dispatch rich_uicard через agent.parse_card (только для sync-агентов).

    Для async-агентов (LavkaAgent) — вызывать через AliceWsEngine._listen_loop.
    """
    if agent is None:
        return False
    try:
        result = agent.parse_card(card, turn, text_blocks)
        if hasattr(result, "__await__"):
            return False
        return bool(result)
    except Exception:
        return False


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def compute_delta(prev, current):
    """Нормализует кадр DeferredAliceResponse в (delta, accumulated).

    Протокол Алисы присылает кадры в двух режимах:
      * snapshot — каждый кадр это полный текущий текст ответа;
      * true-delta — каждый кадр это новый кусок текста.

    Snapshot-кадры приложений (АЗС, Лавка, ...) уточняются по ходу стрима:
    тот же ответ перерисовывается, и новый снимок может не продолжаться
    предыдущим (переформулировка/перестановка блоков). Старое поведение
    ``prev + current`` в этом случае склеивало ответ с самим собой
    (наблюдалось на live-ответе «Найти АЗС»: 2-3 копии текста). Поэтому
    при расхождении с большим общим префиксом считаем более длинный кадр
    новым снимком и отдаём только хвост после общего префикса. При
    lcp == 0 это по-прежнему настоящая дельта — склеиваем.
    """
    prev = prev or ""
    current = current or ""
    if not current:
        return "", prev
    if not prev:
        return current, current
    if current == prev:
        return "", prev
    if current.startswith(prev):
        return current[len(prev):], current
    if prev.startswith(current):
        return "", prev

    lcp = _common_prefix_len(prev, current)
    # Обновлённый снимок узнаём по двум признакам: кадр заметно длиннее и
    # заметная часть старого текста сохранилась. Порог не даёт спутать это
    # с настоящей дельтой, которая просто начинается с тех же символов
    # (например, «A1» → «A2» — это две дельты, а не перерисовка снимка).
    if lcp > 0 and len(current) > len(prev) + 8 and lcp >= max(24, int(len(prev) * 0.5)):
        return current[lcp:], current

    # Настоящая дельта без общего префикса — накапливаем.
    return current, prev + current


# Шумные поля источника, которые раздувают MCP-ответ (ysclid-домены
# занимают десятки килобайт) и не нужны модели.
_SOURCE_KEEP_KEYS = ("DocumentTitle", "Description", "ForcedShortUrl", "FullUrl")


def normalize_sources(sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Чистит и дедуплицирует источники по URL.

    Оставляет только содержательные поля и одну запись на URL: Алиса
    присылает одни и те же источники в разных кадрах с разными
    счётчиками сносок и служебными блоками (UrlMenu, ysclid_domains_data).
    """
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for src in sources or []:
        if not isinstance(src, dict):
            continue
        raw_url = src.get("FullUrl")
        url = raw_url.strip() if isinstance(raw_url, str) else ""
        key = url.lower() or json.dumps(src, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        clean = {k: src[k] for k in _SOURCE_KEEP_KEYS if src.get(k)}
        if clean:
            out.append(clean)
    return out
