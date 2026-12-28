"""Regression tests for Alice manager and per-auth MCP manager lifecycles."""

import asyncio
from types import SimpleNamespace

import pytest

import tools.manager as manager_module
from tools.manager import AliceAgentManager, AliceMcpServer


class _FakeWs:
    def __init__(self, *, connect_error=None, subscription_error=None, disconnect_error=None):
        self.connect_error = connect_error
        self.subscription_error = subscription_error
        self.disconnect_error = disconnect_error
        self.connect_calls = 0
        self.subscription_calls = 0
        self.disconnect_calls = 0

    async def connect(self):
        self.connect_calls += 1
        if self.connect_error:
            raise self.connect_error

    async def update_subscriptions(self, _active_dialog_id, _known_dialogs):
        self.subscription_calls += 1
        if self.subscription_error:
            raise self.subscription_error

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_error:
            raise self.disconnect_error


class _FakeRpc:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    async def list_dialogs(self, limit):
        self.calls += 1
        if self.error:
            raise self.error
        return None, [], None


def _manager_for_initialize(monkeypatch, *, ws=None, rpc=None):
    manager = AliceAgentManager.__new__(AliceAgentManager)
    manager.config = None
    manager.ws = ws or _FakeWs()
    manager.rpc = rpc or _FakeRpc()
    manager.active_dialog_id = None
    manager.active_agent_id = "expert"
    manager.dialog_prev_req_ids = {}
    manager.known_dialogs = set()
    manager.ephemeral_dialogs = set()
    manager._shutdown_lock = asyncio.Lock()
    manager._shutdown_disconnected = False
    manager._shutdown_cleanup_complete = False
    manager.refresh_discovered_apps = _refresh_noop

    monkeypatch.setattr(manager_module, "ensure_agents_registered", lambda: None)
    monkeypatch.setattr(manager_module.registry, "known_ids", lambda: {"expert"})
    monkeypatch.setattr(manager_module.registry, "set_default", lambda _value: None)
    monkeypatch.setattr(manager_module.registry, "get_default", lambda: SimpleNamespace(id="expert"))
    monkeypatch.setattr(manager_module.registry, "list_all", lambda: [])
    monkeypatch.setattr(manager_module, "uuid7", lambda: "generated-dialog")
    return manager


async def _refresh_noop():
    return 0


@pytest.mark.parametrize("failure_stage", ["connect", "list_dialogs", "subscription"])
def test_initialize_disconnects_after_each_startup_failure(monkeypatch, failure_stage):
    failure = RuntimeError(f"{failure_stage} failed")
    ws = _FakeWs(
        connect_error=failure if failure_stage == "connect" else None,
        subscription_error=failure if failure_stage == "subscription" else None,
    )
    rpc = _FakeRpc(error=failure if failure_stage == "list_dialogs" else None)
    manager = _manager_for_initialize(monkeypatch, ws=ws, rpc=rpc)

    with pytest.raises(RuntimeError, match=f"{failure_stage} failed") as raised:
        asyncio.run(manager.initialize())

    assert raised.value is failure
    assert ws.disconnect_calls == 1
    if failure_stage == "connect":
        assert rpc.calls == 0
    elif failure_stage == "list_dialogs":
        assert rpc.calls == 1
    else:
        assert ws.subscription_calls == 1


def test_initialize_preserves_startup_error_when_disconnect_also_fails(monkeypatch):
    startup_error = RuntimeError("subscription failed")
    ws = _FakeWs(
        subscription_error=startup_error,
        disconnect_error=RuntimeError("disconnect failed"),
    )
    manager = _manager_for_initialize(monkeypatch, ws=ws)

    with pytest.raises(RuntimeError, match="subscription failed") as raised:
        asyncio.run(manager.initialize())

    assert raised.value is startup_error
    assert ws.disconnect_calls == 1


def test_shutdown_disconnects_when_ephemeral_cleanup_fails():
    ws = _FakeWs()
    manager = AliceAgentManager.__new__(AliceAgentManager)
    manager.ws = ws
    manager._shutdown_lock = asyncio.Lock()
    manager._shutdown_disconnected = False
    manager._shutdown_cleanup_complete = False
    cleanup_error = RuntimeError("delete dialog failed")
    cleanup_calls = 0

    async def fail_cleanup():
        nonlocal cleanup_calls
        cleanup_calls += 1
        raise cleanup_error

    manager.cleanup_ephemeral_dialogs = fail_cleanup

    with pytest.raises(RuntimeError, match="delete dialog failed") as raised:
        asyncio.run(manager.shutdown())

    assert raised.value is cleanup_error
    assert cleanup_calls == 1
    assert ws.disconnect_calls == 1


def test_shutdown_retries_failed_ephemeral_cleanup_without_reclosing_ws():
    ws = _FakeWs()
    manager = AliceAgentManager.__new__(AliceAgentManager)
    manager.ws = ws
    manager._shutdown_lock = asyncio.Lock()
    manager._shutdown_disconnected = False
    manager._shutdown_cleanup_complete = False
    cleanup_calls = 0

    async def fail_once():
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            raise RuntimeError("temporary delete failure")

    manager.cleanup_ephemeral_dialogs = fail_once

    async def run():
        with pytest.raises(RuntimeError, match="temporary delete failure"):
            await manager.shutdown()
        await manager.shutdown()

    asyncio.run(run())

    assert cleanup_calls == 2
    assert ws.disconnect_calls == 1


def test_shutdown_attempts_all_ephemeral_deletes_and_retries_only_failed_id():
    class _OrderedSet(set):
        def __iter__(self):
            return (
                dialog_id
                for dialog_id in ("first", "middle", "third")
                if set.__contains__(self, dialog_id)
            )

    class _DeleteRpc:
        def __init__(self):
            self.calls = []
            self.fail_middle = True
            self.failure = RuntimeError("middle delete failed")

        async def delete_dialog(self, dialog_id):
            self.calls.append(dialog_id)
            if dialog_id == "middle" and self.fail_middle:
                raise self.failure

    ws = _FakeWs()
    rpc = _DeleteRpc()
    manager = AliceAgentManager.__new__(AliceAgentManager)
    manager.ws = ws
    manager.rpc = rpc
    manager.known_dialogs = {"first", "middle", "third"}
    manager.ephemeral_dialogs = _OrderedSet(("first", "middle", "third"))
    manager._shutdown_lock = asyncio.Lock()
    manager._shutdown_disconnected = False
    manager._shutdown_cleanup_complete = False

    async def run():
        with pytest.raises(RuntimeError, match="middle delete failed") as raised:
            await manager.shutdown()
        assert raised.value is rpc.failure
        assert rpc.calls == ["first", "middle", "third"]
        assert manager.ephemeral_dialogs == {"middle"}
        assert manager.known_dialogs == {"middle"}
        assert ws.disconnect_calls == 1

        rpc.fail_middle = False
        await manager.shutdown()

    asyncio.run(run())

    assert rpc.calls == ["first", "middle", "third", "middle"]
    assert manager.ephemeral_dialogs == set()
    assert manager.known_dialogs == set()
    assert ws.disconnect_calls == 1


def test_shutdown_is_idempotent_and_serializes_concurrent_calls():
    ws = _FakeWs()
    manager = AliceAgentManager.__new__(AliceAgentManager)
    manager.ws = ws
    manager._shutdown_lock = asyncio.Lock()
    manager._shutdown_disconnected = False
    manager._shutdown_cleanup_complete = False
    cleanup_calls = 0

    async def cleanup():
        nonlocal cleanup_calls
        cleanup_calls += 1

    manager.cleanup_ephemeral_dialogs = cleanup

    async def run():
        await asyncio.gather(manager.shutdown(), manager.shutdown())
        await manager.shutdown()

    asyncio.run(run())

    assert cleanup_calls == 1
    assert ws.disconnect_calls == 1


def test_mcp_failed_initialize_shuts_down_manager_and_does_not_cache(monkeypatch):
    startup_error = RuntimeError("initialize failed")
    instances = []

    class _Credentials:
        def __init__(self, token):
            self.token = token

    class _FakeManager:
        def __init__(self, creds, verbose=False):
            self.creds = creds
            self.shutdown_calls = 0
            instances.append(self)

        async def initialize(self):
            raise startup_error

        async def shutdown(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(manager_module, "resolve_auth_source", lambda auth: _Credentials(auth))
    monkeypatch.setattr(manager_module, "verify_credentials", _verify_ok)
    monkeypatch.setattr(manager_module, "AliceAgentManager", _FakeManager)
    server = AliceMcpServer(manager=None)

    with pytest.raises(RuntimeError, match="initialize failed") as raised:
        asyncio.run(server._get_manager_for_call("token-A"))

    assert raised.value is startup_error
    assert server._managers_cache == {}
    assert server._last_used == {}
    assert len(instances) == 1
    assert instances[0].shutdown_calls == 1


def test_mcp_concurrent_same_auth_closes_only_the_losing_manager(monkeypatch):
    instances = []

    class _Credentials:
        def __init__(self, token):
            self.token = token

    class _FakeManager:
        def __init__(self, creds, verbose=False):
            self.creds = creds
            self.shutdown_calls = 0
            instances.append(self)

        async def initialize(self):
            await asyncio.sleep(0)

        async def shutdown(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(manager_module, "resolve_auth_source", lambda auth: _Credentials(auth))
    monkeypatch.setattr(manager_module, "verify_credentials", _verify_ok)
    monkeypatch.setattr(manager_module, "AliceAgentManager", _FakeManager)
    server = AliceMcpServer(manager=None)

    async def run():
        first, second = await asyncio.gather(
            server._get_manager_for_call("same-auth"),
            server._get_manager_for_call("same-auth"),
        )
        return first, second

    (first, first_error), (second, second_error) = asyncio.run(run())

    assert first_error is None and second_error is None
    assert first is second
    assert len(instances) == 2
    assert sorted(item.shutdown_calls for item in instances) == [0, 1]
    assert list(server._managers_cache.values()) == [first]


def test_mcp_shutdown_during_initialization_prevents_late_cache_insert(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    instances = []

    class _Credentials:
        def __init__(self, token):
            self.token = token

    class _FakeManager:
        def __init__(self, creds, verbose=False):
            self.creds = creds
            self.shutdown_calls = 0
            instances.append(self)

        async def initialize(self):
            started.set()
            await release.wait()

        async def shutdown(self):
            self.shutdown_calls += 1

    monkeypatch.setattr(manager_module, "resolve_auth_source", lambda auth: _Credentials(auth))
    monkeypatch.setattr(manager_module, "verify_credentials", _verify_ok)
    monkeypatch.setattr(manager_module, "AliceAgentManager", _FakeManager)
    server = AliceMcpServer(manager=None)

    async def run():
        pending = asyncio.create_task(server._get_manager_for_call("late-auth"))
        await started.wait()
        await server._shutdown_all()
        release.set()
        return await pending

    (manager, error) = asyncio.run(run())

    assert manager is None
    assert error == "MCP server is shutting down."
    assert server._managers_cache == {}
    assert len(instances) == 1
    assert instances[0].shutdown_calls == 1


def test_mcp_eviction_failure_retains_old_manager_and_retries_before_admission(monkeypatch):
    instances = []

    class _Credentials:
        def __init__(self, token):
            self.token = token

    class _FakeManager:
        def __init__(self, creds, verbose=False):
            self.creds = creds
            self.shutdown_calls = 0
            instances.append(self)

        async def initialize(self):
            return None

        async def shutdown(self):
            self.shutdown_calls += 1
            if self.creds.token == "old-auth" and self.shutdown_calls == 1:
                raise RuntimeError("old manager cleanup failed")

    monkeypatch.setattr(manager_module, "resolve_auth_source", lambda auth: _Credentials(auth))
    monkeypatch.setattr(manager_module, "verify_credentials", _verify_ok)
    monkeypatch.setattr(manager_module, "AliceAgentManager", _FakeManager)
    server = AliceMcpServer(manager=None, max_managers=1)

    async def run():
        old_manager, error = await server._get_manager_for_call("old-auth")
        assert error is None
        old_timestamp = server._last_used["old-auth"]

        with pytest.raises(RuntimeError, match="old manager cleanup failed"):
            await server._get_manager_for_call("new-auth")

        new_manager = instances[1]
        assert server._managers_cache == {"old-auth": old_manager}
        assert server._last_used == {"old-auth": old_timestamp}
        assert old_manager.shutdown_calls == 1
        assert new_manager.shutdown_calls == 1

        admitted_manager, error = await server._get_manager_for_call("new-auth")
        assert error is None
        assert admitted_manager is not new_manager
        assert admitted_manager is instances[2]
        assert server._managers_cache == {"new-auth": admitted_manager}
        assert "old-auth" not in server._last_used
        assert "new-auth" in server._last_used
        assert old_manager.shutdown_calls == 2
        assert new_manager.shutdown_calls == 1

    asyncio.run(run())

    assert len(instances) == 3
    assert [item.shutdown_calls for item in instances] == [2, 1, 0]


def test_mcp_close_failure_keeps_manager_cached_for_retry():
    class _FakeManager:
        def __init__(self):
            self.shutdown_calls = 0

        async def shutdown(self):
            self.shutdown_calls += 1
            if self.shutdown_calls == 1:
                raise RuntimeError("manager cleanup failed")

    server = AliceMcpServer(manager=None)
    manager = _FakeManager()
    server._managers_cache["auth"] = manager
    server._last_used["auth"] = 123.0

    async def run():
        with pytest.raises(RuntimeError, match="manager cleanup failed"):
            await server._close_one_locked("auth")
        assert server._managers_cache == {"auth": manager}
        assert server._last_used == {"auth": 123.0}

        await server._close_one_locked("auth")

    asyncio.run(run())

    assert manager.shutdown_calls == 2
    assert server._managers_cache == {}
    assert server._last_used == {}


async def _verify_ok(_credentials):
    return True, "ok"
