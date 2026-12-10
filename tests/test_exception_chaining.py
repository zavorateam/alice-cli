"""Python Hardened §4: при преобразовании исключений сохраняется причина.

Доменная ошибка (`AgentDiscoveryError` и т.п.) — не самостоятельное событие,
а результат сбоя ниже: RPC, таймаута, неверного формата ответа. Если причина
не прицеплена через `raise ... from exc`, traceback обрывается на доменной
ошибке, и разобраться, что именно упало, можно только по тексту сообщения.

Проверяем `__cause__ is not None` (а не `__context__`): `from exc` выставляет
именно явную причину, а `__context__` появился бы и при неявной цепочке —
то есть тест на `__context__` ничего бы не доказывал.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Tuple

import pytest

from agents.discovery import AgentDiscovery
from agents.errors import AgentDiscoveryError


class _FakeRpc:
    """Fake AliceRpcClient: только get_alice_apps, с подменой ответа/сбоя."""

    def __init__(self, result: Any = None, *, raises: BaseException | None = None) -> None:
        self._result = result
        self._raises = raises

    async def get_alice_apps(self) -> Tuple[int, List[Dict[str, Any]], str]:
        if self._raises is not None:
            raise self._raises
        return self._result


def _discover(rpc: _FakeRpc) -> List[Any]:
    return asyncio.run(AgentDiscovery(rpc).discover())


# ---------------------------------------------------------------------------
# Ошибка RPC → AgentDiscoveryError: причина обязана сохраниться
# ---------------------------------------------------------------------------

def test_rpc_oserror_keeps_cause():
    """`get_alice_apps` упал с OSError — причина видна через __cause__."""
    rpc = _FakeRpc(raises=OSError("соединение сброшено"))
    with pytest.raises(AgentDiscoveryError) as excinfo:
        _discover(rpc)
    assert excinfo.value.__cause__ is not None
    assert isinstance(excinfo.value.__cause__, OSError)


def test_rpc_timeout_keeps_cause():
    """Таймаут RPC — причина это исходный TimeoutError, а не его копия."""
    rpc = _FakeRpc(raises=asyncio.TimeoutError("timed out"))
    with pytest.raises(AgentDiscoveryError) as excinfo:
        _discover(rpc)
    assert excinfo.value.__cause__ is not None
    assert isinstance(excinfo.value.__cause__, asyncio.TimeoutError)


# ---------------------------------------------------------------------------
# Невалидный ответ → AgentDiscoveryError: причина тоже обязана сохраниться
# ---------------------------------------------------------------------------

def test_bad_status_keeps_cause():
    """Не-200: причина — RuntimeError со статусом и деталями."""
    rpc = _FakeRpc((500, [], "boom"))
    with pytest.raises(AgentDiscoveryError) as excinfo:
        _discover(rpc)
    cause = excinfo.value.__cause__
    assert cause is not None
    assert isinstance(cause, RuntimeError)
    assert "500" in str(cause)


def test_bad_tuple_shape_keeps_cause():
    """Не кортеж из трёх элементов: причина — ValueError о форме ответа."""
    rpc = _FakeRpc(("только-строка",))
    with pytest.raises(AgentDiscoveryError) as excinfo:
        _discover(rpc)
    assert excinfo.value.__cause__ is not None
    assert isinstance(excinfo.value.__cause__, ValueError)


def test_non_list_apps_keeps_cause():
    """apps не список: причина — TypeError о типе списка приложений."""
    rpc = _FakeRpc((200, "не-список", "OK"))
    with pytest.raises(AgentDiscoveryError) as excinfo:
        _discover(rpc)
    assert excinfo.value.__cause__ is not None
    assert isinstance(excinfo.value.__cause__, TypeError)


def test_no_cause_does_not_leak_from_successful_path():
    """Контроль: успешный discovery не создаёт никаких доменных ошибок."""
    rpc = _FakeRpc((200, [{"app_id": "u1", "name": "Погода"}], "OK"))
    agents = _discover(rpc)
    assert [a.id for a in agents] == ["u1"]
