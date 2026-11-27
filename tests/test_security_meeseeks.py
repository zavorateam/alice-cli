"""Security: meeseeks не размножается вложенными spawn'ами сверх лимита (audit M4).

Без живых вызовов Алисы: bridge_factory подменяется, менеджер — заглушка.
"""
import asyncio
import contextvars

from meeseeks import MeeseeksPool, _meeseeks_depth


class _Ws:
    async def add_full_content(self, dialog_id):
        return None

    async def remove_full_content(self, dialog_id):
        return None


class _Rpc:
    async def delete_dialog(self, dialog_id):
        return None


class _Manager:
    ws = _Ws()
    rpc = _Rpc()


class _FakeTurn:
    thinking_logs = []
    thinking_steps = []
    sources = []
    error = None
    text = "готово"
    is_finished = True


class _FakeBridge:
    def __init__(self, gate):
        self.gate = gate

    async def send_with_tools(self, user_text=None, dialog_id=None, agent_id=None):
        yield _FakeTurn()
        if self.gate is not None:
            await self.gate.wait()


def _pool(gate, max_depth=3, max_concurrent=2, hold_count=2):
    counter = {"n": 0}

    def factory(sub_mgr, reg):
        counter["n"] += 1
        hold = gate if counter["n"] <= hold_count else None
        return _FakeBridge(hold)

    pool = MeeseeksPool(
        manager=_Manager(),
        tools=None,
        bridge_factory=factory,
        max_depth=max_depth,
        max_concurrent=max_concurrent,
    )
    # Без auto_discover реестр агентов пуст — подменяем резолв имени.
    pool._resolve_agent = lambda agent_id: (agent_id, None)
    return pool


def test_nested_spawns_respect_max_concurrent():
    gate = asyncio.Event()
    pool = _pool(gate, max_concurrent=2)

    async def scenario():
        # Уровень 1: два мисикса занимают весь лимит.
        first = asyncio.create_task(pool.spawn("a"))
        second = asyncio.create_task(pool.spawn("b"))
        await asyncio.sleep(0.05)
        assert pool._live_spawns == 2

        # Вложенный (depth=2) spawn того же пула — должен быть отклонён.
        token = _meeseeks_depth.set(1)
        try:
            nested = await pool.spawn("nested")
        finally:
            _meeseeks_depth.reset(token)

        assert nested.success is False
        assert "Перегрузка Meeseeks" in (nested.error or "")
        assert pool._live_spawns == 2

        gate.set()
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert pool._live_spawns == 0


def test_live_counter_returns_to_zero_on_failure():
    gate = asyncio.Event()
    gate.set()
    pool = _pool(gate, max_concurrent=3)

    async def scenario():
        results = await pool.spawn_batch(["a", "b", "c"])
        assert all(r.success for r in results)

    asyncio.run(scenario())
    assert pool._live_spawns == 0


def test_nested_under_limit_is_allowed():
    gate = asyncio.Event()
    # Держим только top-level (первый bridge); вложенный bridge завершится сам.
    pool = _pool(gate, max_concurrent=5, hold_count=1)

    async def scenario():
        top = asyncio.create_task(pool.spawn("top"))
        await asyncio.sleep(0.05)
        token = _meeseeks_depth.set(1)
        try:
            nested = await pool.spawn("nested-ok")
        finally:
            _meeseeks_depth.reset(token)
        assert nested.success is True
        gate.set()
        await top

    asyncio.run(scenario())
    assert pool._live_spawns == 0


def test_depth_limit_still_enforced():
    gate = asyncio.Event()
    gate.set()
    pool = _pool(gate, max_depth=1, max_concurrent=5)

    async def scenario():
        token = _meeseeks_depth.set(1)
        try:
            result = await pool.spawn("too-deep")
        finally:
            _meeseeks_depth.reset(token)
        return result

    result = asyncio.run(scenario())
    assert result.success is False
    assert "Предел вложенности" in (result.error or "")


def test_depth_contextvar_reset_between_tests():
    """contextvar не утекает: значение по умолчанию 0."""
    assert _meeseeks_depth.get() == 0
    assert contextvars.ContextVar is not None