"""Конкурентные сценарии реестра.

Реестр не заявлен потокобезопасным как API, но `refresh_discovered_apps`
может вызываться из фоновой задачи, пока интерактивный CLI читает агентов
для autocomplete. Проверяются инварианты, которые обязаны держаться в любом
случае: alias-карта никогда не ссылается на агента, которого нет в реестре,
и `resolve()` не бросает посторонних исключений.
"""

from __future__ import annotations

import threading

import pytest

from agents.base import AliceAgent
from agents.registry import AgentRegistry
from config.model import AgentOverride


class _Agent(AliceAgent):
    def __init__(self, agent_id: str, name: str, aliases=()):
        self.id = agent_id
        self.name = name
        self.aliases = list(aliases)


def _run_readers_writers(reader, writer, readers: int = 3, iterations: int = 200):
    """Крутит читателей, пока писатель не закончит; возвращает находки."""
    stop = threading.Event()
    findings: list = []

    def loop():
        while not stop.is_set():
            try:
                reader(findings)
            except Exception as exc:  # pragma: no cover - диагностика
                findings.append(("exc", type(exc).__name__, str(exc)[:80]))

    reader_threads = [threading.Thread(target=loop) for _ in range(readers)]
    writer_thread = threading.Thread(target=writer)
    for t in reader_threads:
        t.start()
    writer_thread.start()
    writer_thread.join()
    stop.set()
    for t in reader_threads:
        t.join()
    return findings


def test_snapshot_has_no_dangling_aliases():
    """`snapshot()` — согласованный срез: каждый ключ карты имеет живого владельца."""
    reg = AgentRegistry()
    reg.register(_Agent("pro", "Pro", ("про",)))

    def reader(findings):
        ids, alias_map = reg.snapshot()
        known = set(ids)
        for key, owner in alias_map.items():
            if owner.id not in known:
                findings.append((key, owner.id))

    def writer():
        for i in range(200):
            reg.apply_discovery([_Agent(f"u{i % 5}", "X", ("w",))])

    assert _run_readers_writers(reader, writer) == []


def test_resolve_never_raises_unexpected_under_concurrency():
    """Во время публикации слоя `resolve()` отдаёт агента или доменную ошибку."""
    reg = AgentRegistry()
    reg.register(_Agent("pro", "Pro", ("про",)))

    def reader(findings):
        for key in ("pro", "про", "w", "u4", "u0"):
            try:
                reg.resolve(key)
            except Exception as exc:
                if type(exc).__name__ not in (
                    "AgentNotFoundError", "AgentAmbiguousError",
                ):
                    findings.append((key, type(exc).__name__))

    def writer():
        for i in range(200):
            reg.apply_discovery([_Agent(f"u{i % 5}", "X", ("w",))])

    assert _run_readers_writers(reader, writer) == []


def test_overrides_and_discovery_interleaved():
    """Одновременные apply_overrides и apply_discovery не ломают инварианты."""
    reg = AgentRegistry()
    reg.register(_Agent("pro", "Pro", ("про",)))

    def reader(findings):
        ids, alias_map = reg.snapshot()
        known = set(ids)
        for key, owner in alias_map.items():
            if owner.id not in known:
                findings.append((key, owner.id))

    def writer():
        for i in range(100):
            reg.apply_discovery([_Agent(f"u{i % 3}", "X", ("w",))])
            reg.apply_overrides({"pro": AgentOverride(name=f"N{i % 2}")})

    assert _run_readers_writers(reader, writer) == []


def test_all_aliases_returns_copy_not_live_dict():
    """`all_aliases()` отдаёт копию: иначе вызывающий итерировал бы живой dict."""
    reg = AgentRegistry()
    reg.register(_Agent("pro", "Pro", ("про",)))
    snapshot = reg.all_aliases()
    reg.apply_discovery([_Agent("u1", "X")])
    assert "u1" not in snapshot
    assert "u1" in reg.all_aliases()


def test_reverse_key_map_stays_consistent_with_alias_map():
    """`resolve_keys` (обратная карта) не расходится с `all_aliases()`."""
    reg = AgentRegistry()
    reg.register(_Agent("a1", "A1", ("x", "y")))

    for step in (
        lambda: reg.set_mapping({"x": "a1"}),
        lambda: reg.apply_overrides({"a1": AgentOverride(aliases=("z",))}),
        lambda: reg.apply_discovery([_Agent("u1", "Погода", ("w",))]),
        lambda: reg.apply_discovery([_Agent("u1", "Погода", ("w",))], {}),
        lambda: reg.apply_overrides({"a1": AgentOverride(enabled=False)}),
    ):
        step()
        alias_map = reg.all_aliases()
        for agent_id, agent in list(reg._agents.items()):
            expected = {k for k, owner in alias_map.items() if owner.id == agent_id}
            assert set(reg.resolve_keys(agent)) == expected
