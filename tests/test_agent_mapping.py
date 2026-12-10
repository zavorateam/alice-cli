"""Тесты [agents.mapping], [agents.overrides] и приоритетов разрешения (§3).

Покрывают §7 (Agent mapping): встроенный агент, динамическое приложение,
пользовательский alias, совпадение имени Яндекса и пользовательского имени,
приоритет TOML, повторное обнаружение, исчезновение приложения, обновление
имени, конфликт aliases, невалидный ответ RPC, HTTP error, timeout,
неизвестный агент.

Все RPC-вызовы идут через fake transport: реальный аккаунт не затрагивается.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from agents.base import AliceAgent
from agents.discovery import AgentDiscovery
from agents.errors import (
    AgentAliasConflictError,
    AgentAmbiguousError,
    AgentConfigError,
    AgentDiscoveryError,
    AgentNotFoundError,
)
from agents.registry import AgentRegistry
from config import ConfigLoader
from config.model import AgentOverride


class _Agent(AliceAgent):
    """Минимальный агент для тестов реестра."""

    def __init__(self, agent_id: str, name: str, aliases: Tuple[str, ...] = (),
                 description: str = "") -> None:
        self.id = agent_id
        self.name = name
        self.aliases = list(aliases)
        self.description = description


class _FakeRpc:
    """Fake AliceRpcClient: только get_alice_apps."""

    def __init__(self, status: int = 200, apps: List[Dict[str, Any]] | None = None,
                 message: str = "OK", *, raises: Exception | None = None) -> None:
        self._status = status
        self._apps = apps or []
        self._message = message
        self._raises = raises

    async def get_alice_apps(self) -> Tuple[int, List[Dict[str, Any]], str]:
        if self._raises is not None:
            raise self._raises
        return self._status, self._apps, self._message


def _registry() -> AgentRegistry:
    reg = AgentRegistry()
    reg.register(_Agent("pro", "Pro", ("про", "умный")))
    return reg


# ---------------------------------------------------------------------------
# TOML: [agents.mapping] и [agents.overrides]
# ---------------------------------------------------------------------------

def _load(tmp_path: Path, text: str, name: str = "alice.toml"):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return ConfigLoader().load(tmp_path / name)


def test_mapping_parsed(tmp_path: Path):
    model = _load(tmp_path, '[agents.mapping]\nweather = "uuid-123"\n')
    assert dict(model.agent_mapping) == {"weather": "uuid-123"}


def test_mapping_multiple_entries(tmp_path: Path):
    model = _load(tmp_path, (
        '[agents.mapping]\n'
        'weather = "uuid-1"\n'
        'research = "uuid-2"\n'
    ))
    assert model.agent_mapping == {"weather": "uuid-1", "research": "uuid-2"}


def test_mapping_lookup_is_case_insensitive(tmp_path: Path):
    model = _load(tmp_path, '[agents.mapping]\nweather = "uuid-1"\n')
    assert model.mapped_agent_id("Weather") == "uuid-1"
    assert model.mapped_agent_id("WEATHER") == "uuid-1"


def test_mapping_unknown_alias_returns_none(tmp_path: Path):
    model = _load(tmp_path, '[agents.mapping]\nweather = "uuid-1"\n')
    assert model.mapped_agent_id("нет-такого") is None


def test_mapping_empty_target_rejected(tmp_path: Path):
    from config.errors import ConfigValidationError

    with pytest.raises(ConfigValidationError, match="непустой id"):
        _load(tmp_path, '[agents.mapping]\nweather = ""\n')


def test_mapping_duplicate_alias_case_rejected(tmp_path: Path):
    from config.errors import ConfigValidationError

    with pytest.raises(ConfigValidationError, match="объявлен дважды"):
        _load(tmp_path, '[agents.mapping]\nweather = "a"\nWeather = "b"\n')


def test_overrides_table_sets_name_and_aliases(tmp_path: Path):
    model = _load(tmp_path, (
        '[agents.overrides."uuid-123"]\n'
        'name = "My Service"\n'
        'aliases = ["service", "мой сервис"]\n'
    ))
    override = model.agent_override("uuid-123")
    assert override is not None
    assert override.name == "My Service"
    assert override.aliases == ("service", "мой сервис")


def test_plain_agent_table_still_works(tmp_path: Path):
    model = _load(tmp_path, '[agents.pro]\nmode = "Base"\n')
    assert model.agent_override("pro").mode == "Base"


def test_mapping_key_is_not_an_agent(tmp_path: Path):
    """`[agents.mapping]` не должен превращаться в агента с id 'mapping'."""
    model = _load(tmp_path, '[agents.mapping]\nweather = "uuid-1"\n')
    assert "mapping" not in model.agents


def test_overrides_key_is_not_an_agent(tmp_path: Path):
    model = _load(tmp_path, '[agents.overrides."uuid-1"]\nname = "X"\n')
    assert "overrides" not in model.agents
    assert "uuid-1" in model.agents


def test_double_declaration_rejected(tmp_path: Path):
    from config.errors import ConfigValidationError

    with pytest.raises(ConfigValidationError, match="оставьте одно объявление"):
        _load(tmp_path, '[agents.pro]\nmode = "Base"\n[agents.overrides.pro]\nname = "X"\n')


# ---------------------------------------------------------------------------
# Разрешение: приоритет §3.3
# ---------------------------------------------------------------------------

def test_builtin_agent_resolves():
    reg = _registry()
    assert reg.resolve("pro").id == "pro"
    assert reg.resolve("умный").id == "pro"


def test_dynamic_app_resolves_by_id():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-123", "Погода")])
    assert reg.resolve("uuid-123").id == "uuid-123"


def test_dynamic_app_resolves_by_yandex_name():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-123", "Погода")])
    assert reg.resolve("Погода").id == "uuid-123"


def test_user_mapping_resolves():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-123", "Погода")])
    reg.set_mapping({"weather": "uuid-123"})
    assert reg.resolve("weather").id == "uuid-123"


def test_all_three_forms_resolve_to_one_id():
    """§3.2: alias, UUID и имя Яндекса — один и тот же агент."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-123", "Погода")])
    reg.set_mapping({"weather": "uuid-123"})
    for probe in ("weather", "uuid-123", "Погода", "Weather", "ПОГОДА"):
        assert reg.resolve(probe).id == "uuid-123", probe


def test_toml_override_name_beats_yandex_name():
    """§3.3 п.2: переопределение имени из TOML приоритетнее имени Яндекса."""
    reg = _registry()
    reg.apply_discovery(
        [_Agent("uuid-123", "Погода")],
        {"uuid-123": AgentOverride(name="Моя погода")},
    )
    assert reg.resolve("Моя погода").id == "uuid-123"


def test_toml_override_alias_works():
    reg = _registry()
    reg.apply_discovery(
        [_Agent("uuid-123", "Погода")],
        {"uuid-123": AgentOverride(aliases=("погодка",))},
    )
    assert reg.resolve("погодка").id == "uuid-123"


def test_mapping_priority_over_builtin_alias():
    """§3.3 п.1: явное соответствие TOML выше встроенных aliases."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-9", "Сервис")])
    # 'pro' — встроенный id; явное соответствие не должно его перебивать,
    # если оно указывает на другой агент (это конфликт).
    with pytest.raises(AgentAliasConflictError):
        reg.set_mapping({"pro": "uuid-9"})


def test_mapping_to_missing_agent_fails_fast():
    """§0.5: настроенное соответствие без агента — ошибка, не подмена."""
    reg = _registry()
    reg.set_mapping({"weather": "uuid-нет"})
    with pytest.raises(AgentNotFoundError):
        reg.resolve("weather")


def test_unknown_agent_raises_not_fallback():
    reg = _registry()
    with pytest.raises(AgentNotFoundError):
        reg.resolve("совершенно-неизвестный")


def test_ambiguous_alias_raises():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода Москва"), _Agent("uuid-2", "Погода СПб")])
    with pytest.raises(AgentAmbiguousError):
        reg.resolve("Погода")


def test_mapping_conflict_is_atomic():
    """Конфликт не должен оставлять частично применённый mapping.

    Затенение id ('pro') — единственный оставшийся реальный конфликт:
    затенять alias/имя mapping теперь ВПРАВЕ (приоритет 1), а id — нет.
    """
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.set_mapping({"weather": "uuid-1"})
    with pytest.raises(AgentAliasConflictError):
        reg.set_mapping({"weather": "uuid-1", "pro": "uuid-1"})
    # Прежнее состояние сохранено.
    assert reg.resolve("weather").id == "uuid-1"
    assert reg.resolve("pro").id == "pro"


def test_mapping_visible_in_alias_map():
    """Autocomplete и gateway читают alias-карту — mapping должен быть в ней."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.set_mapping({"weather": "uuid-1"})
    assert "weather" in reg.all_aliases()


# ---------------------------------------------------------------------------
# B3: [agents.mapping] выигрывает у имён Яндекса и встроенных aliases (§3.3 п.1)
# ---------------------------------------------------------------------------

def test_mapping_beats_yandex_name():
    """Явное соответствие TOML вытесняет имя Яндекса без исключения."""
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода"), _Agent("u2", "Новости")])
    assert reg.set_mapping({"погода": "u2"}) == 1
    assert reg.resolve("погода").id == "u2"
    # Исходный агент не потерян: канонический id по-прежнему его.
    assert reg.resolve("u1").id == "u1"
    # Вытесненный ключ не показывается как alias исходного агента: карта и
    # resolve() не должны расходиться.
    assert reg.all_aliases()["погода"].id == "u2"


def test_mapping_beats_yandex_name_via_config():
    """Тот же сценарий через ConfigModel: mapping применяется до discovery."""
    reg = _registry()
    reg.set_mapping({"погода": "u2"})
    reg.apply_discovery([_Agent("u1", "Погода"), _Agent("u2", "Новости")])
    assert reg.resolve("погода").id == "u2"
    assert reg.resolve("u1").id == "u1"


def test_mapping_beats_builtin_alias():
    """Встроенный alias ('умный' у pro) вытесняется явным mapping'ом."""
    reg = _registry()
    reg.apply_discovery([_Agent("u2", "Новости")])
    reg.set_mapping({"умный": "u2"})
    assert reg.resolve("умный").id == "u2"
    # Агент pro доступен по id и по остальным своим ключам.
    assert reg.resolve("pro").id == "pro"
    assert reg.resolve("про").id == "pro"


def test_mapping_still_rejects_id_shadowing():
    """Затенение id другого агента остаётся конфликтом (id — канонический)."""
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода")])
    with pytest.raises(AgentAliasConflictError) as excinfo:
        reg.set_mapping({"u1": "pro"})
    assert excinfo.value.key == "u1"
    assert reg.explicit_mapping == {}


def test_mapping_cleared_restores_yandex_name():
    """Снятие mapping возвращает прежнее владение ключом."""
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода"), _Agent("u2", "Новости")])
    reg.set_mapping({"погода": "u2"})
    assert reg.resolve("погода").id == "u2"
    reg.set_mapping({})
    assert reg.resolve("погода").id == "u1"


# ---------------------------------------------------------------------------
# B4: override не может молча затеняться mapping'ом (§0.5)
# ---------------------------------------------------------------------------

def test_override_alias_conflicting_with_mapping_raises():
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода")])
    reg.set_mapping({"weather": "u1"})
    with pytest.raises(AgentAliasConflictError) as excinfo:
        reg.apply_overrides({"pro": AgentOverride(aliases=("weather",))})
    assert excinfo.value.key == "weather"
    # Никакой подмены: alias не появился у pro.
    assert "weather" not in reg.resolve("pro").aliases
    assert reg.resolve("weather").id == "u1"


def test_override_alias_conflict_with_mapping_is_atomic():
    """При конфликте apply_overrides не мутирует ни одного агента."""
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода")])
    reg.set_mapping({"weather": "u1"})
    before_agents = {aid: (a.name, list(a.aliases)) for aid, a in
                     ((a.id, a) for a in reg.list_all())}
    before_map = {k: v.id for k, v in reg.all_aliases().items()}
    with pytest.raises(AgentAliasConflictError):
        reg.apply_overrides({
            "pro": AgentOverride(aliases=("weather",)),
            # Второй агент тоже в плане: он не должен остаться мутированным.
            "u1": AgentOverride(name="Погода!", aliases=("погодка",)),
        })
    after_agents = {aid: (a.name, list(a.aliases)) for aid, a in
                    ((a.id, a) for a in reg.list_all())}
    assert after_agents == before_agents
    assert {k: v.id for k, v in reg.all_aliases().items()} == before_map
    assert reg.resolve("погода").id == "u1"
    with pytest.raises(AgentNotFoundError):
        reg.resolve("погодка")


def test_override_alias_equal_to_own_mapping_is_allowed():
    """Alias override'а, совпадающий со СВОИМ же mapping'ом, — не конфликт."""
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода")])
    reg.set_mapping({"weather": "u1"})
    assert reg.apply_overrides({"u1": AgentOverride(aliases=("weather",))}) == 1
    assert reg.resolve("weather").id == "u1"
    assert "weather" in reg.resolve("u1").aliases


# ---------------------------------------------------------------------------
# Инвариант: карта ключей и resolve() согласованы
# ---------------------------------------------------------------------------

def test_every_alias_key_resolves_to_its_agent():
    """Для каждого ключа из all_aliases() resolve(key) возвращает владельца.

    Единственное исключение — явное переопределение mapping'ом, но вытесненные
    ключи в карту не попадают, поэтому инвариант держится без оговорок.
    """
    reg = _registry()
    reg.apply_discovery([_Agent("u1", "Погода"), _Agent("u2", "Новости")])
    reg.set_mapping({"погода": "u2", "новости": "u1", "weather": "u1"})
    reg.apply_overrides({
        "u2": AgentOverride(name="Мои новости", aliases=("новостята",)),
        "pro": AgentOverride(aliases=("мозг",)),
    })
    keys = dict(reg.all_aliases())
    assert keys, "alias-карта пуста — проверять нечего"
    for key, agent in keys.items():
        resolved = reg.resolve(key)
        assert resolved.id == agent.id, key
        # Ключ из карты обязан входить в resolve_keys() своего агента.
        assert key in reg.resolve_keys(resolved), key
    # Вытесненное mapping'ом имя Яндекса принадлежит цели mapping'а.
    assert reg.resolve("погода").id == "u2"
    assert reg.resolve("u1").id == "u1"


# ---------------------------------------------------------------------------
# Повторное обнаружение (§3.4)
# ---------------------------------------------------------------------------

def test_rediscovery_updates_name():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_discovery([_Agent("uuid-1", "Погода Обновлённая")])
    assert reg.resolve("uuid-1").name == "Погода Обновлённая"
    assert reg.resolve("Погода Обновлённая").id == "uuid-1"


def test_rediscovery_is_idempotent():
    reg = _registry()
    apps = [_Agent("uuid-1", "Погода"), _Agent("uuid-2", "Новости")]
    reg.apply_discovery(apps)
    first = sorted(reg.known_ids())
    reg.apply_discovery([_Agent("uuid-1", "Погода"), _Agent("uuid-2", "Новости")])
    assert sorted(reg.known_ids()) == first


def test_rediscovery_keeps_user_overrides():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")], {"uuid-1": AgentOverride(name="Моя")})
    reg.apply_discovery([_Agent("uuid-1", "Погода")], {"uuid-1": AgentOverride(name="Моя")})
    assert reg.resolve("Моя").id == "uuid-1"


def test_rediscovery_keeps_mapping():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.set_mapping({"weather": "uuid-1"})
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    assert reg.resolve("weather").id == "uuid-1"


def test_disappeared_app_is_removed():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_discovery([])
    assert "uuid-1" not in reg.known_ids()
    assert reg.resolve("pro").id == "pro"


def test_disappeared_app_does_not_break_builtin():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_discovery([])
    with pytest.raises(AgentNotFoundError):
        reg.resolve("uuid-1")


def test_builtin_survives_discovery_with_same_id():
    """Встроенный агент авторитетнее записи Яндекса с тем же id."""
    reg = _registry()
    reg.apply_discovery([_Agent("pro", "Не Pro")])
    assert reg.resolve("pro").name == "Pro"


def test_source_of_reports_layer():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    assert reg.source_of("pro") == "builtin"
    assert reg.source_of("uuid-1") == "discovered"
    assert reg.is_discovered("uuid-1") is True
    assert reg.is_discovered("pro") is False


# ---------------------------------------------------------------------------
# Discovery: ошибки RPC (§3.1, §0.5)
# ---------------------------------------------------------------------------

def _discover(rpc: _FakeRpc):
    return asyncio.run(AgentDiscovery(rpc).discover())


def test_discovery_ok_returns_agents():
    apps = _discover(_FakeRpc(200, [{"app_id": "uuid-1", "name": "Погода"}]))
    assert [a.id for a in apps] == ["uuid-1"]


def test_discovery_http_error_raises():
    with pytest.raises(AgentDiscoveryError) as excinfo:
        _discover(_FakeRpc(500, [], "boom"))
    assert excinfo.value.status == 500


def test_discovery_status_zero_raises():
    """status=0 (сеть недоступна) не должен превращаться в пустой успех."""
    with pytest.raises(AgentDiscoveryError):
        _discover(_FakeRpc(0, [], "timeout"))


def test_discovery_timeout_raises():
    with pytest.raises(AgentDiscoveryError):
        _discover(_FakeRpc(raises=asyncio.TimeoutError("timed out")))


def test_discovery_invalid_payload_raises():
    """Невалидный ответ (не список) — ошибка, а не молчаливый пустой результат."""
    with pytest.raises(AgentDiscoveryError):
        _discover(_FakeRpc(200, "не-список"))  # type: ignore[arg-type]


def test_discovery_skips_apps_without_id():
    apps = _discover(_FakeRpc(200, [
        {"app_id": "uuid-1", "name": "Погода"},
        {"name": "Без id"},
    ]))
    assert [a.id for a in apps] == ["uuid-1"]


def test_discovery_error_does_not_touch_registry():
    reg = _registry()
    before = sorted(reg.known_ids())
    with pytest.raises(AgentDiscoveryError):
        apps = _discover(_FakeRpc(500, [], "boom"))
        reg.apply_discovery(apps)
    assert sorted(reg.known_ids()) == before


# ---------------------------------------------------------------------------
# Регрессии: override name и обновление runtime-слоя
# ---------------------------------------------------------------------------

def test_override_name_reaches_agent():
    """`name` из [agents.overrides] должен попасть в агента, а не только в модель."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")],
                        {"uuid-1": AgentOverride(name="Моя погода")})
    assert reg.resolve("uuid-1").name == "Моя погода"


def test_override_name_resolves():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")],
                        {"uuid-1": AgentOverride(name="Моя погода")})
    assert reg.resolve("Моя погода").id == "uuid-1"


def test_override_name_reverts_when_removed():
    """Снятие override возвращает имя Яндекса, а не оставляет пользовательское.

    Важно: повторный discovery приносит НОВЫЙ объект агента, поэтому проверка
    «имя == Погода» проходит и без восстановления из baseline. Чтобы тест
    ловил именно сброс имени, применяем overrides повторно к тому же реестру
    через apply_overrides (агент тот же объект).
    """
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_overrides({"uuid-1": AgentOverride(name="Моя погода")})
    assert reg.resolve("uuid-1").name == "Моя погода"
    # Пустой override снимает пользовательское имя.
    reg.apply_overrides({"uuid-1": AgentOverride()})
    assert reg.resolve("uuid-1").name == "Погода"


def test_discovery_replaces_stale_runtime_record():
    """Обновлённое имя приложения из Яндекса обязано доехать до реестра."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_discovery([_Agent("uuid-1", "Погода Обновлённая")])
    assert reg.resolve("uuid-1").name == "Погода Обновлённая"


def test_discovery_never_overrides_builtin_with_same_id():
    """Встроенный агент авторитетнее записи Яндекса с тем же id."""
    reg = _registry()
    reg.apply_discovery([_Agent("pro", "Чужой Pro")])
    assert reg.resolve("pro").name == "Pro"


# ---------------------------------------------------------------------------
# Невалидный ответ RPC не должен утекать как TypeError
# ---------------------------------------------------------------------------

class _RawRpc:
    """RPC, возвращающий произвольный объект вместо кортежа."""

    def __init__(self, value: Any) -> None:
        self._value = value

    async def get_alice_apps(self) -> Any:
        return self._value


@pytest.mark.parametrize("value", [None, (200, []), {"apps": []}, "строка", 42])
def test_invalid_rpc_shape_raises_discovery_error(value):
    """§0.5: любая неожиданная форма ответа — AgentDiscoveryError, не TypeError."""
    with pytest.raises(AgentDiscoveryError):
        _discover(_RawRpc(value))


def test_valid_rpc_shape_still_works():
    apps = _discover(_RawRpc((200, [{"app_id": "u1", "name": "Погода"}], "OK")))
    assert [a.id for a in apps] == ["u1"]


# ---------------------------------------------------------------------------
# Атомарность отката apply_discovery (мутационно не покрывалась)
# ---------------------------------------------------------------------------

def test_discovery_rollback_restores_all_layers():
    """При конфликте aliases в новом слое реестр возвращается к прежнему виду.

    Проверяются ВСЕ слои (агенты, alias-карта, discovered, overrides,
    baseline, builtin): иначе откат может «забыть» часть состояния.
    """
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")], {"uuid-1": AgentOverride(name="Моя")})
    before_agents = sorted(reg.known_ids())
    before_aliases = dict(reg.all_aliases())
    before_name = reg.resolve("uuid-1").name
    before_source = reg.source_of("uuid-1")

    # Новый слой: два приложения с одинаковым именем -> конфликт в карте.
    with pytest.raises(AgentAliasConflictError):
        reg.apply_discovery([_Agent("uuid-2", "Одинаково"), _Agent("uuid-3", "Одинаково")])

    assert sorted(reg.known_ids()) == before_agents
    assert dict(reg.all_aliases()) == before_aliases
    assert reg.resolve("uuid-1").name == before_name
    assert reg.source_of("uuid-1") == before_source


def test_discovery_failure_keeps_working_state():
    """После отката реестр по-прежнему полностью функционален."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    with pytest.raises(AgentAliasConflictError):
        reg.apply_discovery([_Agent("a", "X"), _Agent("b", "X")])
    # Все прежние ключи резолвятся в своих агентов.
    for key, agent in reg.all_aliases().items():
        assert reg.resolve(key).id == agent.id


# ---------------------------------------------------------------------------
# Приоритет mapping над ключами, добавленными override'ом
# ---------------------------------------------------------------------------

def test_mapping_beats_alias_added_by_override():
    """§3.3 п.1: mapping выше overrides даже если alias добавлен override'ом.

    Проверяются ОБА потребителя ключей: `resolve()` (переключение) и
    `all_aliases()` (autocomplete). Без второго мутант «mapping не попадает
    в карту» выживал: resolve идёт по mapping напрямую и не замечает поломки.
    """
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")],
                        {"pro": AgentOverride(aliases=("weather",))})
    reg.set_mapping({"weather": "uuid-1"})
    assert reg.resolve("weather").id == "uuid-1"
    # Autocomplete: ключ должен вести к цели mapping'а, а не к pro.
    assert reg.all_aliases()["weather"].id == "uuid-1"
    # И он не должен числиться за агентом, которому его добавил override.
    assert "weather" not in reg.resolve_keys(reg.resolve("pro"))


def test_mapping_key_removed_from_alias_map_on_clear():
    """Снятие mapping возвращает прежнего владельца ключа."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.set_mapping({"погода": "uuid-1"})
    assert reg.resolve("погода").id == "uuid-1"
    reg.set_mapping({})
    # Ключ снова принадлежит агенту по имени Яндекса.
    assert reg.resolve("погода").id == "uuid-1"


def test_set_mapping_rejects_non_string_values():
    """Внешние данные валидируются, а не коэрцируются в строку.

    Ошибка — `AgentConfigError` (невалидные данные), а НЕ конфликт alias:
    раньше сообщение утверждало «ключ уже занят агентом», что было ложью.
    """
    reg = _registry()
    for bad in ({"a": None}, {1: "pro"}, {"a": 5}, "строка", 42):
        with pytest.raises(AgentConfigError) as exc_info:
            reg.set_mapping(bad)  # type: ignore[arg-type]
        assert "Конфликт" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Диагностика mapping'ов и сохранение overrides между discovery
# ---------------------------------------------------------------------------

def test_unresolved_mappings_reports_missing_target():
    """Mapping на несуществующий id виден диагностике, а не молчит."""
    reg = _registry()
    reg.set_mapping({"weather": "uuid-нет", "pro": "pro"})
    assert reg.unresolved_mappings() == {"weather": "uuid-нет"}


def test_unresolved_mappings_empty_when_all_targets_exist():
    reg = _registry()
    reg.set_mapping({"pro": "pro"})
    assert reg.unresolved_mappings() == {}


def test_overrides_survive_rediscovery():
    """Overrides, применённые через apply_overrides, не теряются при discovery.

    `apply_discovery(overrides=None)` обязан переприменить последние
    сохранённые overrides: иначе заменённый новым объектом агент теряет
    пользовательское имя.
    """
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_overrides({"uuid-1": AgentOverride(name="Моя погода")})
    assert reg.resolve("uuid-1").name == "Моя погода"
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    assert reg.resolve("uuid-1").name == "Моя погода"


def test_overrides_survive_rediscovery_aliases():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_overrides({"uuid-1": AgentOverride(aliases=("погодка",))})
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    assert reg.resolve("погодка").id == "uuid-1"


def test_config_error_is_not_conflict_error():
    """Невалидные данные mapping'а — AgentConfigError, не конфликт alias."""
    reg = _registry()
    with pytest.raises(AgentConfigError) as exc_info:
        reg.set_mapping("не таблица")  # type: ignore[arg-type]
    assert not isinstance(exc_info.value, AgentAliasConflictError)
    assert "уже занят агентом" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# Снятие overrides: удалённый из конфигурации override обязан исчезнуть
# ---------------------------------------------------------------------------

def test_apply_overrides_empty_clears_previous():
    """`apply_overrides({})` — это «снять все», а не «ничего не делать».

    Раньше был ранний `return 0`, и удалённый из конфигурации override
    оставался на агенте до перезапуска.
    """
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода", ("weather",))])
    reg.apply_overrides({"uuid-1": AgentOverride(name="Моя", aliases=("extra",))})
    assert reg.resolve("uuid-1").name == "Моя"

    assert reg.apply_overrides({}) == 0
    assert reg.resolve("uuid-1").name == "Погода"
    assert reg.resolve("uuid-1").aliases == ["weather"]
    with pytest.raises(AgentNotFoundError):
        reg.resolve("Моя")


def test_discovery_with_empty_overrides_removes_override():
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода", ("weather",))],
                        {"uuid-1": AgentOverride(name="Моя", aliases=("extra",))})
    assert reg.resolve("uuid-1").name == "Моя"
    reg.apply_discovery([_Agent("uuid-1", "Погода", ("weather",))], {})
    assert reg.resolve("uuid-1").name == "Погода"
    assert reg.resolve("uuid-1").aliases == ["weather"]


def test_override_lifecycle_full():
    """Полный цикл: наложить -> discovery(None) сохраняет -> {} снимает."""
    reg = _registry()
    reg.apply_discovery([_Agent("uuid-1", "Погода")])
    reg.apply_overrides({"uuid-1": AgentOverride(name="Моя")})
    reg.apply_discovery([_Agent("uuid-1", "Погода")], None)
    assert reg.resolve("uuid-1").name == "Моя"
    reg.apply_discovery([_Agent("uuid-1", "Погода")], {})
    assert reg.resolve("uuid-1").name == "Погода"


def test_builtin_override_removed_by_discovery():
    """Builtin-агенты переиспользуются между refresh'ами — override обязан сниматься.

    `apply_discovery` переиспользует объект builtin-агента (его не пересоздают
    из RPC), поэтому снятие наложенного имени должно происходить явно.
    Раньше `_restore_baseline` вызывался только для агентов, у которых override
    ещё есть, и удалённая из конфигурации секция `[agents.overrides.pro]`
    продолжала действовать до перезапуска.
    """
    reg = _registry()
    reg.apply_overrides({"pro": AgentOverride(name="Мой Pro")})
    assert reg.resolve("pro").name == "Мой Pro"

    reg.apply_discovery([], {})
    assert reg.resolve("pro").name == "Pro"
    assert "мой pro" not in reg.all_aliases()
    assert reg.resolve("умный").id == "pro"


def test_builtin_override_survives_refresh_with_overrides_none():
    """`apply_discovery(overrides=None)` переприменяет последние overrides."""
    reg = _registry()
    reg.apply_overrides({"pro": AgentOverride(name="Мой Pro")})
    reg.apply_discovery([], None)
    assert reg.resolve("pro").name == "Мой Pro"


# ---------------------------------------------------------------------------
# enabled в [agents.overrides.<id>] — §2.1
# ---------------------------------------------------------------------------

def test_disabled_agent_is_excluded_from_resolution():
    """`enabled = false` — явный отказ: ни id, ни aliases агента не резолвятся."""
    reg = _registry()
    reg.apply_overrides({"pro": AgentOverride(enabled=False)})

    with pytest.raises(AgentNotFoundError):
        reg.resolve("pro")
    with pytest.raises(AgentNotFoundError):
        reg.resolve("умный")
    assert "pro" not in reg.all_aliases()


def test_disabled_agent_stays_in_registry():
    """Запись остаётся видимой в диагностике — исключается только разрешение."""
    reg = _registry()
    reg.apply_overrides({"pro": AgentOverride(enabled=False)})
    assert "pro" in reg.known_ids()
    assert reg.source_of("pro") == "builtin"


def test_enabled_true_keeps_agent_resolvable():
    reg = _registry()
    reg.apply_overrides({"pro": AgentOverride(enabled=True)})
    assert reg.resolve("pro").id == "pro"
    assert reg.resolve("умный").id == "pro"


def test_disabled_agent_is_reenabled_by_new_override():
    """Снятие `enabled = false` возвращает агента в разрешение."""
    reg = _registry()
    reg.apply_overrides({"pro": AgentOverride(enabled=False)})
    assert "pro" not in reg.all_aliases()
    reg.apply_overrides({"pro": AgentOverride(enabled=True)})
    assert reg.resolve("pro").id == "pro"
    assert "pro" in reg.all_aliases()
