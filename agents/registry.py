#!/usr/bin/env python3
"""Динамический реестр агентов — единственная точка разрешения идентификаторов.

Контракт: docs/config-agent-architecture.md §6-7.

Слои реестра:
  - builtin  — агенты из пакета agents/ (auto_discover), не удаляются никогда;
  - runtime  — discovered apps (apply_discovery), заменяются атомарно.

`resolve()` (он же `get()`) реализует строгий алгоритм §6: явное
соответствие `[agents.mapping]` → точный id → точный alias/name → единственное
подстрочное совпадение → ошибка.
Явный неизвестный идентификатор больше не подменяется на "pro".
"""

from __future__ import annotations

import importlib
import inspect
import logging
import os
import pkgutil
import threading
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from agents.base import DEFAULT_AGENT_ID, AliceAgent
from agents.errors import (
    AgentAliasConflictError,
    AgentAmbiguousError,
    AgentConfigError,
    AgentError,
    AgentNotFoundError,
)

if TYPE_CHECKING:  # pragma: no cover - только для типов, без рантайм-зависимости
    from config.model import AgentOverride

logger = logging.getLogger("agents.registry")

# Поля агента, которые может переопределить пользовательский override
_OVERRIDABLE_FIELDS = ("preset", "mode", "timeout", "description")


def _snapshot_fields(agent: AliceAgent) -> Dict[str, Any]:
    """Снимок «сырых» значений агента для отката overrides.

    Включает `name`: пользовательское имя из TOML должно сниматься вместе с
    остальными полями, иначе оно оставалось бы навсегда после того, как
    override убрали из конфигурации.
    """
    snapshot: Dict[str, Any] = {f: getattr(agent, f) for f in _OVERRIDABLE_FIELDS}
    snapshot["name"] = _agent_name(agent)
    return snapshot


def _dedupe_keys(agent_id: str, name: Optional[str],
                 aliases: Sequence[str]) -> List[str]:
    """Ключи агента в нижнем регистре без повторов (id, имя, aliases).

    Единственная точка правды о том, какими ключами агент доступен в
    `resolve()`/autocomplete: `_keys_of` и `_projected_keys` обязаны совпадать
    по составу, иначе проверка конфликтов расходится с фактической картой.
    """
    keys: List[str] = [str(agent_id or "").lower(), str(name or "").lower()]
    keys.extend(str(a).lower() for a in aliases or ())
    seen: set = set()
    out: List[str] = []
    for key in keys:
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _agent_aliases(agent: Any) -> List[str]:
    """aliases агента как список строк (устойчиво к None/строкам)."""
    raw = getattr(agent, "aliases", None) or ()
    if isinstance(raw, str):
        return [raw]
    return [a for a in raw if isinstance(a, str) and a]


def _agent_name(agent: Any) -> str:
    return getattr(agent, "name", "") or ""


class AgentRegistry:
    """Реестр агентов: builtin-слой + атомарный runtime-слой discovered apps."""

    def __init__(self) -> None:
        # Реестр не потокобезопасен по дизайну (один цикл событий), но
        # публикация слоя меняет пять полей подряд, и читатель из другого
        # потока мог увидеть alias-карту нового слоя при старом `_agents`.
        # RLock делает группу изменений и группу чтений согласованными;
        # реентерабельность нужна, потому что публичный метод вызывает
        # внутренние, которые тоже берут блокировку.
        self._lock = threading.RLock()
        self._agents: Dict[str, AliceAgent] = {}
        self._alias_map: Dict[str, AliceAgent] = {}
        # Обратная карта id -> ключи. Держится в синхроне с `_alias_map`
        # (обе пересобираются в одном месте), нужна autocomplete'у.
        self._keys_by_id: Dict[str, List[str]] = {}
        # Слои: id агентов, пришедших из auto_discover / из apply_discovery
        self._builtin_ids: set = set()
        self._discovered_ids: set = set()
        # Последние применённые пользовательские overrides (для переприменения)
        self._overrides: Dict[str, "AgentOverride"] = {}
        # Отказы при регистрации (auto_discover не должен падать целиком)
        self._last_conflicts: List[str] = []
        # default_agent из ConfigModel (None — DEFAULT_AGENT_ID)
        self._default_agent_id: Optional[str] = None
        # Базовое ("сырое") состояние агента до overrides: id -> (aliases, поля)
        self._baseline: Dict[str, Tuple[List[str], Dict[str, Any]]] = {}
        # Явное пользовательское соответствие `[agents.mapping]` (alias -> id).
        # Приоритет 1 из §3.3: выше имён Яндекса, встроенных aliases и overrides.
        self._explicit_mapping: Dict[str, str] = {}

    # ------------------------------------------------------------------ #
    # Регистрация
    def _keys_of(self, agent: AliceAgent) -> List[str]:
        return _dedupe_keys(agent.id, _agent_name(agent), _agent_aliases(agent))

    def _expected_owner(self, key: str, agent: AliceAgent,
                        own_keys: Optional[Sequence[str]] = None) -> Optional[str]:
        """Чей id ожидается за ключом агента ``agent``.

        ``None`` — ключ не принадлежит ни одному агенту и существует только как
        явное соответствие `[agents.mapping]`. Собственный ключ агента
        (id/name/alias) ожидает самого агента; ключ из mapping — целевой id из
        TOML, потому что mapping ВЫИГРЫВАЕТ (приоритет 1, §3.3).

        ``own_keys`` — прогноз ключей агента ПОСЛЕ будущего override. Без него
        прогноз считался бы по текущим ключам, и alias, который override только
        собирается добавить, ошибочно выглядел бы «своим»: проверка против
        mapping'а пропускалась бы, а после мутации ключ становился бы
        собственным — ровно та молчаливая подмена, от которой защищаемся.
        """
        if key in (self._keys_of(agent) if own_keys is None else own_keys):
            return agent.id
        return self._explicit_mapping.get(key)

    def _check_mapping_id_shadowing(self, agents: Mapping[str, AliceAgent],
                                    mapping: Mapping[str, str]) -> None:
        """Запрещает mapping-ключу совпадать с id ДРУГОГО агента.

        Единственный конфликт, который остаётся реальным после приоритета 1:
        id — канонический идентификатор для RPC, и подмена id одного агента
        другим через alias сделала бы невозможным адресовать первого. Имя
        Яндекса или встроенный alias вытеснить можно (§3.3 п.1), id — нельзя.

        Принимает произвольный набор агентов: до публикации нового слоя
        (apply_discovery) применять mapping к `self._agents` нельзя.
        """
        for alias, target in mapping.items():
            owner = agents.get(alias) or next(
                (a for aid, a in agents.items() if aid.lower() == alias), None
            )
            if owner is not None and owner.id.lower() != target.lower():
                raise AgentAliasConflictError(alias, owner.id, target)

    def _check_conflicts(self, agent: AliceAgent) -> None:
        """Проверяет конфликты alias'ов ДО изменения состояния (fail fast).

        Ключ, который явный mapping отдаёт ДРУГОМУ агенту, занятым не считается:
        mapping выигрывает (приоритет 1), а `_build_alias_map` просто не внесёт ключ в карту
        этот ключ регистрируемому агенту.
        """
        own_id = agent.id
        for key in self._keys_of(agent):
            existing = self._alias_map.get(key)
            if existing is None or existing is agent:
                continue
            if existing.id == own_id:
                continue
            mapped = self._explicit_mapping.get(key)
            if mapped is not None and mapped.lower() != own_id.lower():
                continue
            raise AgentAliasConflictError(key, existing.id, own_id)

    def register(self, agent: AliceAgent, *, builtin: bool = True) -> None:
        """Зарегистрировать агента. Конфликт alias с другим id → AgentAliasConflictError."""
        if not agent.id:
            raise AgentError(f"У агента {agent.__class__.__name__} пустой id")
        self._check_conflicts(agent)

        old = self._agents.get(agent.id)
        if old is not None and old is not agent:
            # Убираем stale aliases от старого экземпляра
            stale = [k for k, v in self._alias_map.items() if v is old]
            for k in stale:
                del self._alias_map[k]
        self._agents[agent.id] = agent
        # Запоминаем "сырое" состояние агента: overrides можно снимать и
        # применять заново без накопления (idempotent re-apply).
        self._baseline[agent.id] = (
            list(_agent_aliases(agent)),
            _snapshot_fields(agent),
        )
        # Единая точка построения карты: тот же `_build_alias_map`, что и при
        # пересборке. Отдельный инкрементальный путь давал второй источник
        # правды о владении ключами и расходился с ним в порядке вытеснения.
        self._rebuild_alias_map()
        if builtin:
            self._builtin_ids.add(agent.id)
        else:
            self._discovered_ids.add(agent.id)

    # ------------------------------------------------------------------ #
    # Разрешение идентификаторов (§6)
    # ------------------------------------------------------------------ #
    def set_default(self, agent_id: Optional[str]) -> None:
        """Задать default_agent (из ConfigModel §6). None — сброс к DEFAULT_AGENT_ID."""
        self._default_agent_id = (agent_id or "").strip() or None

    @property
    def default_agent_id(self) -> str:
        """Настроенный default_agent либо DEFAULT_AGENT_ID."""
        return self._default_agent_id or DEFAULT_AGENT_ID

    def get_default(self) -> AliceAgent:
        """Вернуть доступный default: configured id > Pro > первый enabled.

        Явно настроенный, но отключённый агент — ошибка конфигурации выбора:
        молчаливый переход на другой профиль скрыл бы `enabled = false`.
        Для неявного встроенного default допускается переход к первому
        доступному агенту, если Pro отключён.
        """
        configured = self._default_agent_id
        if configured:
            agent = self._agents.get(configured)
            if agent is None:
                for aid, candidate in self._agents.items():
                    if aid.lower() == configured.lower():
                        agent = candidate
                        break
            if agent is not None and self._is_enabled(agent):
                return agent
            # Fail fast: явно настроенный, но отсутствующий default — ошибка,
            # как и явно настроенный отключённый default: не подменяем его
            # другим агентом (§0.5, §2.1).
            raise AgentNotFoundError(configured, self.known_ids())
        agent = self._agents.get(DEFAULT_AGENT_ID)
        if agent is not None and self._is_enabled(agent):
            return agent
        for agent in self._agents.values():
            if self._is_enabled(agent):
                return agent
        raise RuntimeError(
            "В реестре нет доступных агентов: все зарегистрированные агенты отключены "
            "или auto_discover ничего не зарегистрировал. "
            "Запусти с -v, чтобы увидеть причины."
        )

    def resolve(self, identifier: Optional[str]) -> AliceAgent:
        """Строгое разрешение идентификатора (§6).

        1. явное соответствие `[agents.mapping]` (§3.3 п.1) — приоритет 1;
        2. точный id (case-insensitive) — канонический идентификатор, поэтому
           выше alias/name (ключ mapping'а, совпадающий с чужим id, отвергается
           в `set_mapping`, иначе RPC получил бы не того агента);
        3. точный alias / name;
        4. единственное подстрочное совпадение;
        5. несколько → AgentAmbiguousError;
        6. ничего → AgentNotFoundError (явный id) / default (identifier is None).

        Инвариант «resolve(key) для ключа из `all_aliases()`/`resolve_keys()`
        возвращает именно владельца ключа» выполняется без исключений: ключ,
        вытесненный mapping'ом, в карту не попадает (см. `_build_alias_map`).
        Само переопределение видно через `explicit_mapping`.
        """
        if identifier is None or (isinstance(identifier, str) and not identifier.strip()):
            return self.get_default()
        if not isinstance(identifier, str):
            raise AgentNotFoundError(str(identifier), self.known_ids())

        ident = identifier.strip().lower()

        # 0. Явное пользовательское соответствие из `[agents.mapping]` (§3.3 п.1).
        #    Приоритет 1: ВЫШЕ имён Яндекса, встроенных aliases и даже id —
        #    пользователь явно указал, куда ведёт этот ключ. Разрешается в
        #    реальный id, поэтому RPC всегда получает настоящий UUID (§3.3).
        mapped = self._explicit_mapping.get(ident)
        if mapped is not None:
            target = self._agents.get(mapped) or next(
                (a for aid, a in self._agents.items() if aid.lower() == mapped.lower()),
                None,
            )
            if target is not None and self._is_enabled(target):
                return target
            # Соответствие задано, но агент не обнаружен — fail fast. Откат к
            # alias/id был бы молчаливой подменой: пользователь ждёт именно
            # целевого агента (§0.5).
            raise AgentNotFoundError(identifier, self.known_ids())

        # 1. точный id (отключённый агент id не отдаёт — см. `_is_enabled`)
        exact_id = self._agents.get(ident)
        if exact_id is not None and self._is_enabled(exact_id):
            return exact_id
        for agent_id, agent in self._agents.items():
            if agent_id.lower() == ident and self._is_enabled(agent):
                return agent

        # 2. точный alias / name
        exact_alias = self._alias_map.get(ident)
        if exact_alias is not None:
            return exact_alias

        # 3. подстрочное совпадение — допустимо только единственное
        matches: List[AliceAgent] = []
        seen_ids = set()
        for key, agent in self._alias_map.items():
            if ident in key and agent.id not in seen_ids:
                seen_ids.add(agent.id)
                matches.append(agent)

        if len(matches) == 1:
            logger.debug(f"resolve('{identifier}'): подстрочное совпадение → {matches[0].id}")
            return matches[0]
        if len(matches) > 1:
            raise AgentAmbiguousError(identifier, [a.id for a in matches])

        # 5. ничего не найдено — fail fast, без подмены на "pro"
        raise AgentNotFoundError(identifier, self.known_ids())

    def get(self, identifier: Optional[str]) -> AliceAgent:
        """Backward-compat alias `resolve()`. Явный неизвестный id → AgentNotFoundError."""
        return self.resolve(identifier)

    def unresolved_mappings(self) -> Dict[str, str]:
        """Ключи `[agents.mapping]`, чья цель отсутствует в реестре.

        Нужно диагностике: такой mapping принимается молча, а падает только
        при попытке использовать ключ, поэтому CLI обязан показать его явно.
        """
        known_lower = {aid.lower() for aid in self._agents}
        return {
            alias: target
            for alias, target in self._explicit_mapping.items()
            if target.lower() not in known_lower
        }

    def resolve_keys(self, agent: AliceAgent) -> Tuple[str, ...]:
        """Ключи, которыми агент реально доступен в `resolve()` (lower()).

        Берутся из фактической alias-карты, а не из полей агента: ключ,
        вытесненный явным mapping'ом (приоритет 1), `resolve()` отдаёт другому
        агенту, и показывать его здесь значило бы расходиться с поведением.
        """
        # Поиск по обратной карте id -> ключи, а не по всей alias-карте: этот
        # метод вызывается в autocomplete на каждое нажатие клавиши, и O(N)
        # по всем ключам реестра там лишний.
        return tuple(self._keys_by_id.get(agent.id, ()))

    # ------------------------------------------------------------------ #
    # Явные пользовательские соответствия ([agents.mapping])
    # ------------------------------------------------------------------ #
    def set_mapping(self, mapping: Optional[Mapping[str, str]]) -> int:
        """Заменить явное соответствие alias -> реальный id (§3.3 п.1).

        Приоритет 1: ключ mapping'а ВЫИГРЫВАЕТ у имени Яндекса, встроенного
        alias и имени из overrides — `resolve()` разрешает его первым, а
        вытесненный ключ не публикуется как alias исходного агента. Агент при
        этом остаётся доступен по своему id.

        Атомарно: сначала проверяется весь набор, публикация — одной операцией.
        Остаётся реальный конфликт — ключ, совпадающий с id другого агента
        (`_check_mapping_id_shadowing`): подмена канонического id недопустима.
        Ошибка поднимает ``AgentAliasConflictError`` и не меняет состояние.

        Returns:
            Число принятых соответствий.
        """
        if mapping is None:
            self._explicit_mapping = {}
            self._rebuild_alias_map()
            return 0
        if not isinstance(mapping, Mapping):
            # Доменная ошибка вместо TypeError: её ловит CLI и она понятна
            # пользователю (TypeError вылетал бы трейсбеком из get-agents).
            raise AgentConfigError(
                f"<agents.mapping> должен быть таблицей alias -> id, "
                f"получено {type(mapping).__name__}"
            )

        pending: Dict[str, str] = {}
        for raw_alias, raw_target in mapping.items():
            # Внешние данные валидируем, а не коэрцируем: `None` превращался
            # в строку "None" и давал невнятный AgentNotFoundError позже.
            if not isinstance(raw_alias, str) or not isinstance(raw_target, str):
                raise AgentConfigError(
                    f"<agents.mapping>: alias и id должны быть строками, "
                    f"получено {type(raw_alias).__name__} -> {type(raw_target).__name__}",
                    str(raw_alias),
                )
            alias = raw_alias.strip().lower()
            target = raw_target.strip()
            if not alias or not target:
                continue
            pending[alias] = target

        # Проверка ДО публикации: вытеснение не-явных ключей законно, затенение
        # канонического id — нет.
        self._check_mapping_id_shadowing(self._agents, pending)

        # Публикация только после полной проверки (build-then-publish).
        self._explicit_mapping = pending
        # Явные aliases обязаны быть видны всем потребителям alias-карты
        # (autocomplete, CLI, gateway), а не только resolve(): иначе alias
        # работает при вводе, но отсутствует в подсказках.
        self._rebuild_alias_map()
        return len(pending)

    @property
    def explicit_mapping(self) -> Dict[str, str]:
        """Копия текущего явного соответствия (для диагностики и CLI)."""
        return dict(self._explicit_mapping)

    # ------------------------------------------------------------------ #
    # Чтение
    # ------------------------------------------------------------------ #
    def list_all(self) -> List[AliceAgent]:
        return list(self._agents.values())

    def all_aliases(self) -> Dict[str, AliceAgent]:
        with self._lock:
            # Копия: иначе вызывающий итерировал бы живой dict, пока
            # публикация его заменяет.
            return dict(self._alias_map)

    def known_ids(self) -> List[str]:
        with self._lock:
            return list(self._agents.keys())

    def snapshot(self) -> Tuple[List[str], Dict[str, AliceAgent]]:
        """Согласованный срез (id, alias-карта) под одной блокировкой.

        Для читателей, которым нужны ОБА значения сразу: два отдельных вызова
        могли попасть по разные стороны публикации слоя.
        """
        with self._lock:
            return list(self._agents.keys()), dict(self._alias_map)

    def source_of(self, agent_id: str) -> Optional[str]:
        """Источник регистрации агента: ``builtin`` | ``discovered`` | ``None``.

        Единственная точка правды о происхождении записи — слои реестра, а не
        эвристики в вызывающем коде.

        ``None`` — агента с таким id в реестре нет. Раньше в этом случае
        возвращалось ``"override"``, хотя никакой записи не существовало:
        вызывающий код не мог отличить неизвестный id от реального источника.
        """
        key = str(agent_id or "")
        if key in self._builtin_ids:
            return "builtin"
        if key in self._discovered_ids:
            return "discovered"
        if key in self._agents:
            return "override"
        return None

    def is_discovered(self, agent_id: str) -> bool:
        """True, если агент пришёл из discovery Яндекса (а не встроенный)."""
        return str(agent_id or "") in self._discovered_ids

    @property
    def last_conflicts(self) -> List[str]:
        """Отказы регистрации, накопленные auto_discover (для диагностики)."""
        return list(self._last_conflicts)

    # ------------------------------------------------------------------ #
    # Overrides / discovery
    # ------------------------------------------------------------------ #
    def _apply_override(self, agent: AliceAgent, override: "AgentOverride",
                        baseline: Optional[Dict[str, Tuple[List[str], Dict[str, Any]]]] = None) -> None:
        """Накладывает пользовательский override на агента (aliases — union).

        База для union — "сырые" aliases агента (на момент регистрации), поэтому
        повторное применение не накапливает дубликаты и не теряет правки.
        `baseline` позволяет применить к кандидатному состоянию (apply_discovery).
        """
        source = self._baseline if baseline is None else baseline
        raw_aliases, _ = source.get(agent.id, (list(_agent_aliases(agent)), {}))
        aliases = list(raw_aliases)
        for extra in getattr(override, "aliases", ()) or ():
            if extra and extra not in aliases:
                aliases.append(extra)
        agent.aliases = aliases

        # `name` — не «оверрайд поля», а пользовательское display-имя (§3.3
        # п.2): оно должно попасть в агента, иначе resolve() по имени из TOML
        # не работает, хотя конфигурация его задаёт. При отсутствии name имя
        # восстанавливается из baseline — иначе прежнее пользовательское имя
        # осталось бы навсегда после повторного discovery без override.
        override_name = getattr(override, "name", None)
        if override_name:
            agent.name = override_name
        else:
            raw_name = source.get(agent.id, (None, {}))[1].get("name")
            if raw_name:
                agent.name = raw_name

        for field in _OVERRIDABLE_FIELDS:
            value = getattr(override, field, None)
            if value is not None:
                setattr(agent, field, value)

    @staticmethod
    def _is_enabled_for(agent: AliceAgent, override: Optional["AgentOverride"]) -> bool:
        """Доступен ли агент с учётом заданного override (без обращения к реестру).

        Отдельный предикат нужен `_build_alias_map`, который строит карту для
        КАНДИДАТНОГО состояния: там ещё нет `self._overrides`.
        """
        return getattr(override, "enabled", None) is not False

    def _is_enabled(self, agent: AliceAgent) -> bool:
        """Доступен ли агент для разрешения имён (§2.1 ``enabled``).

        ``enabled = false`` в `[agents.overrides.<id>]` — явный отказ от агента.
        Единственная реализация правила: и `resolve()`, и `_build_alias_map()`
        спрашивают здесь, иначе карта и разрешение разошлись бы.
        """
        return self._is_enabled_for(agent, self._overrides.get(agent.id.lower()))

    def _check_override_conflicts(
        self,
        plan: Mapping[str, Tuple[AliceAgent, "AgentOverride"]],
    ) -> None:
        """Единственная проверка конфликтов при наложении overrides (§0.5).

        Проверяет два класса конфликтов В ОДНОМ проходе:

        1. Два агента претендуют на один ключ после применения overrides.
           Ключ, который явный `[agents.mapping]` отдаёт ДРУГОМУ агенту, из
           прогноза исключается: агент его и не получит — вытеснение делает
           `_build_alias_map` по приоритету 1 (§3.3), и это законно.
        2. Override ДОБАВЛЯЕТ ключ, который mapping отдаёт другому агенту.
           Здесь наоборот — это ошибка: пользователь увидел бы alias в
           `get-agents`, а `resolve()` вёл бы на чужого агента. Наследованные
           (не добавленные override'ом) ключи, вытесненные mapping'ом, законны.

        Раньше это были два независимых расчёта (`projected` + `_expected_owner`
        и отдельный цикл по `plan`), из-за чего порядок проверок определял,
        какая ошибка выйдет при нескольких конфликтах сразу. Теперь порядок
        задан явно: сначала класс 2 (адресная проверка «override добавил
        ключ»), затем класс 1 — так диагностика указывает на настоящую причину,
        а не на следствие.

        Args:
            plan: id агента -> (агент, применяемый override).

        Raises:
            AgentAliasConflictError: при любом из двух классов конфликта.
        """
        # Класс 2: override добавил ключ, принадлежащий mapping'у другого агента.
        for agent, override in plan.values():
            own_before = set(self._keys_of(agent))
            for key in self._effective_keys(agent, override):
                if key in own_before:
                    continue
                mapped_id = self._explicit_mapping.get(key)
                if mapped_id is None:
                    continue
                mapped_agent = self._agents.get(mapped_id) or next(
                    (a for aid, a in self._agents.items()
                     if aid.lower() == mapped_id.lower()),
                    None,
                )
                if mapped_agent is not None and mapped_agent.id != agent.id:
                    raise AgentAliasConflictError(key, mapped_agent.id, agent.id)

        # Класс 1: два агента за один ключ. Владелец считается тем же
        # `_expected_owner`, что и раньше, — единая точка правды о том, чей
        # ключ ожидается.
        projected: Dict[str, str] = {}
        for agent in self._agents.values():
            pair = plan.get(agent.id)
            keys = self._effective_keys(agent, pair[1] if pair else None)
            for key in keys:
                owner_id = self._expected_owner(key, agent, keys)
                if owner_id is not None and owner_id != agent.id:
                    continue
                owner = projected.get(key)
                if owner is not None and owner != agent.id:
                    raise AgentAliasConflictError(key, owner, agent.id)
                projected[key] = agent.id

    def _restore_baseline(self, agent: AliceAgent,
                          baseline_map: Optional[Dict[str, Tuple[List[str], Dict[str, Any]]]] = None) -> None:
        """Снимает ранее применённые overrides, возвращая "сырое" состояние."""
        baseline = (self._baseline if baseline_map is None else baseline_map).get(agent.id)
        if baseline is None:
            return
        raw_aliases, fields = baseline
        agent.aliases = list(raw_aliases)
        for field, value in fields.items():
            setattr(agent, field, value)

    def apply_overrides(self, overrides: Mapping[str, "AgentOverride"]) -> int:
        """(Пере)применяет overrides ко всем зарегистрированным агентам.

        Ключ — канонический agent id (регистронезависимо). Идемпотентно:
        перед применением снимаются ранее наложенные overrides (baseline).
        Вызывается заново после каждого discovery — настройки не теряются.
        Возвращает число затронутых агентов.
        """
        # Пустой набор — это не «ничего не делать», а «снять все overrides»:
        # иначе удалённый из конфигурации override оставался бы на агенте до
        # перезапуска (и навсегда, если имя попало в baseline).
        normalized: Dict[str, "AgentOverride"] = {}
        for key, raw_override in overrides.items():
            if raw_override is None:
                continue
            normalized[str(key).lower()] = raw_override

        # Атомарность: сначала ВЫЧИСЛЯЕМ итоговые ключи для каждого агента и
        # проверяем конфликты, и только потом мутируем самих агентов.
        # Иначе при AgentAliasConflictError агенты остаются с наложенным
        # override, хотя реестр «не изменился».
        plan: Dict[str, Tuple[AliceAgent, "AgentOverride"]] = {}
        for agent in list(self._agents.values()):
            matched = normalized.get(agent.id.lower())
            if matched is None:
                continue
            plan[agent.id] = (agent, matched)


        # Конфликты проверяются ОДНИМ проходом через единый помощник
        # `_check_override_conflicts` (§0.1 DRY): раньше здесь было два
        # независимых расчёта — `projected`/`_expected_owner` для «два агента
        # за один ключ» и отдельный цикл для «override добавляет ключ
        # mapping'а другому». Два источника правды о приоритете могли
        # разойтись, а порядок проверок определял, какая ошибка выйдет.
        self._check_override_conflicts(plan)

        # Снимаем baseline у ВСЕХ агентов, а не только у попавших в plan:
        # override, которого больше нет в конфигурации, обязан исчезнуть.
        for agent in list(self._agents.values()):
            self._restore_baseline(agent)
        for agent, override in plan.values():
            self._apply_override(agent, override)
        # Запоминаем применённые overrides: `apply_discovery(overrides=None)`
        # переприменяет именно их, иначе заменённые новым слоем объекты
        # теряли бы пользовательские имена и aliases.
        self._overrides = normalized
        self._rebuild_alias_map()
        return len(plan)

    def _effective_keys(self, agent: AliceAgent, override: Optional["AgentOverride"] = None,
                        baseline: Optional[Dict[str, Tuple[List[str], Dict[str, Any]]]] = None) -> List[str]:
        """Ключи, какими агент будет доступен после применения ``override``.

        Единственный прогноз «будущих ключей»: и `apply_overrides`, и
        `_build_alias_map` считают по нему, иначе проверка конфликтов
        расходится с фактической картой (§0.5). ``override=None`` — ключи
        текущего состояния агента.
        """
        if override is None:
            return self._keys_of(agent)
        return self._projected_keys(agent, override, baseline)

    def _projected_keys(self, agent: AliceAgent, override: "AgentOverride",
                        baseline: Optional[Dict[str, Tuple[List[str], Dict[str, Any]]]] = None) -> List[str]:
        """Ключи агента, какими они станут после применения override."""
        source = self._baseline if baseline is None else baseline
        raw_aliases, _ = source.get(agent.id, (list(_agent_aliases(agent)), {}))
        aliases = list(raw_aliases)
        for extra in getattr(override, "aliases", ()) or ():
            if extra and extra not in aliases:
                aliases.append(extra)
        name = getattr(override, "name", None) or _agent_name(agent)
        return _dedupe_keys(agent.id, name, aliases)

    def _build_alias_map(
        self,
        agents: Mapping[str, AliceAgent],
        plan: Optional[Mapping[str, "AgentOverride"]] = None,
        baseline: Optional[Dict[str, Tuple[List[str], Dict[str, Any]]]] = None,
    ) -> Dict[str, AliceAgent]:
        """Единственная реализация инварианта alias-конфликта (fail fast).

        Ключи считаются по прогнозу `_effective_keys` с учётом ``plan``
        (id -> override), поэтому карта строится сразу в «после-overrides»
        виде, а конфликт ловится ДО мутации агентов (атомарность).

        Приоритет 1 (`[agents.mapping]`) реализован единственным способом:
        ключи агентов вносятся первыми, явный mapping — последним, поэтому
        одноимённый не-явный ключ вытесняется без отдельной проверки владения.
        Так карта не может разойтись с `resolve()`, который тоже смотрит в
        mapping первым шагом.
        """
        overrides = plan or {}
        new_map: Dict[str, AliceAgent] = {}
        by_lower = {aid.lower(): a for aid, a in agents.items()}
        for agent in agents.values():
            plan_override = overrides.get(agent.id)
            # `enabled = false` — явный отказ пользователя от агента: он остаётся
            # в реестре (id виден в get-agents), но ни один его ключ не попадает
            # в карту, поэтому `agent <имя>` его не выберет (fail fast вместо
            # тихого переключения).
            if not self._is_enabled_for(agent, plan_override):
                continue
            keys = self._effective_keys(agent, plan_override, baseline)
            for key in keys:
                existing = new_map.get(key)
                if existing is not None and existing.id != agent.id:
                    raise AgentAliasConflictError(key, existing.id, agent.id)
                new_map[key] = agent
        # Приоритет 1: ключ mapping'а ВСЕГДА принадлежит его цели. Здесь же
        # попадают ключи, которых нет ни у одного агента (mapping на имя,
        # отсутствующее у приложения) — `_expected_owner` их не покрывает.
        for alias, target in self._explicit_mapping.items():
            mapped = by_lower.get(target.lower())
            if mapped is None:
                # Агент ещё не обнаружен: resolve() бросит AgentNotFoundError
                # (fail fast), карту не засоряем.
                continue
            # Явный mapping задаёт владельца ключа, но не отменяет запрет
            # enabled=false. Иначе alias попадал бы в карту, а resolve(alias)
            # возвращал отключённый агент через ветку точного alias.
            if not self._is_enabled_for(mapped, overrides.get(mapped.id)):
                # Mapping имеет приоритет над исходным alias другого агента:
                # не оставляем старого владельца видимым в autocomplete.
                new_map.pop(alias, None)
                continue
            existing = new_map.get(alias)
            if existing is not None and existing.id != mapped.id:
                logger.info(
                    f"mapping '{alias}' переопределяет ключ агента "
                    f"'{existing.id}' → '{mapped.id}' (приоритет 1)"
                )
            new_map[alias] = mapped
        return new_map

    def _publish_alias_map(self, new_map: Dict[str, AliceAgent]) -> None:
        """Единственное место записи alias-карты: прямая + обратная.

        Обе карты пересобираются вместе, поэтому `resolve_keys` не может
        разойтись с фактическим `resolve()`. Раньше `apply_discovery`
        присваивал `_alias_map` напрямую, и обратную карту пришлось бы
        обновлять вторым, легко забываемым шагом.
        """
        self._alias_map = new_map
        by_id: Dict[str, List[str]] = {}
        for key, owner in new_map.items():
            by_id.setdefault(owner.id, []).append(key)
        self._keys_by_id = by_id

    def _rebuild_alias_map(self) -> None:
        """Пересобирает alias-карту из текущего состояния агентов.

        ``self._overrides`` передаётся как plan: без него карта строилась бы по
        фактическим aliases агентов, и `enabled = false` (а также любой другой
        прогноз) не применялся бы — карта и `resolve()` разошлись бы.
        """
        self._publish_alias_map(self._build_alias_map(self._agents, self._overrides))

    def apply_discovery(
        self,
        agents: Iterable[AliceAgent],
        overrides: Optional[Mapping[str, "AgentOverride"]] = None,
    ) -> int:
        """Атомарно заменяет runtime-слой discovered apps (§7).

        - builtin-агенты не удаляются никогда;
        - пользовательские overrides применяются заново после каждого discovery;
        - при конфликте aliases состояние реестра не меняется (откат).

        Реализация через построение новой карты в локальных переменных и
        единственное присваивание в конце: реестр либо полностью обновлён,
        либо не тронут.

        Возвращает количество агентов в runtime-слое.
        """
        incoming = [a for a in agents if getattr(a, "id", None)]

        # overrides: None → берём последние сохранённые; dict → новые значения
        effective_overrides = (
            dict(self._overrides)
            if overrides is None
            else {str(k).lower(): v for k, v in overrides.items() if v is not None}
        )

        # Снимок состояния для отката
        saved_agents = dict(self._agents)
        saved_aliases = dict(self._alias_map)
        saved_discovered = set(self._discovered_ids)
        saved_overrides = dict(self._overrides)
        saved_baseline = dict(self._baseline)
        saved_builtin = set(self._builtin_ids)

        try:
            # 1. Строим будущий слой: builtin остаются как есть, runtime
            #    пересоздаётся из incoming.
            new_agents: Dict[str, AliceAgent] = {}
            new_baseline: Dict[str, Tuple[List[str], Dict[str, Any]]] = {}
            new_builtin_ids = set(self._builtin_ids)
            new_discovered_ids: set = set()

            for aid, agent in saved_agents.items():
                if aid in self._builtin_ids:
                    new_agents[aid] = agent
                    new_baseline[aid] = saved_baseline.get(
                        aid, (list(_agent_aliases(agent)), {})
                    )

            for agent in incoming:
                # Встроенный агент авторитетнее записи Яндекса с тем же id:
                # его поведение задано кодом, а не сервером.
                if agent.id in new_builtin_ids:
                    logger.debug(
                        f"apply_discovery: '{agent.id}' — builtin, "
                        f"запись Яндекса не применяется"
                    )
                    continue
                # Остальные совпадения ЗАМЕНЯЮТСЯ: иначе обновлённое имя или
                # описание приложения никогда не доедет до реестра, и
                # get-agents будет вечно показывать устаревшие данные.
                if agent.id in new_agents:
                    logger.debug(
                        f"apply_discovery: '{agent.id}' — обновление "
                        f"runtime-записи ({new_agents[agent.id].name!r} -> "
                        f"{agent.name!r})"
                    )
                new_agents[agent.id] = agent
                new_baseline[agent.id] = (
                    list(_agent_aliases(agent)),
                    _snapshot_fields(agent),
                )
                new_discovered_ids.add(agent.id)

            # 2. mapping из TOML не должен затенять id из нового слоя: id —
            #    канонический идентификатор RPC. Mapping применялся ДО
            #    discovery, поэтому новому агенту с таким id проверку больше
            #    никто не сделает — иначе молчаливая подмена (§0.5).
            self._check_mapping_id_shadowing(new_agents, self._explicit_mapping)

            # 3. Собираем alias-карту «после overrides» ДО мутации агентов:
            #    конфликт (в том числе с явным mapping'ом) обнаруживается, пока
            #    состояние ещё нетронуто, — откат гарантирован на любом пути.
            #    Переприменение overrides идёт через те же helpers, что и
            #    apply_overrides (единая реализация правила).
            #
            #    Сначала снимаем baseline у ВСЕХ агентов, а не только у попавших
            #    в effective_overrides: override, которого больше нет в
            #    конфигурации, обязан исчезнуть. Иначе удалённая из alice.toml
            #    секция `[agents.overrides.<id>]` продолжала бы действовать до
            #    перезапуска (builtin-агенты переиспользуются между refresh'ами,
            #    и их мутированное имя/aliases «залипало» навсегда).
            #
            #    Порядок важен: снятие идёт ДО `_build_alias_map`, иначе карта
            #    строится по мутированным именам и в ней остаётся ключ
            #    «мой pro» от уже снятого override.
            for agent in new_agents.values():
                self._restore_baseline(agent, new_baseline)
            new_aliases = self._build_alias_map(new_agents, effective_overrides, new_baseline)
            for agent in new_agents.values():
                override = effective_overrides.get(agent.id.lower())
                if override is None:
                    continue
                self._apply_override(agent, override, new_baseline)

            # 4. Публикуем — единственное место изменения состояния.
            #
            # Порядок важен для конкурентного ЧИТАТЕЛЯ: сначала всё, по чему
            # `resolve()` проверяет доступность (`_overrides`) и откуда берутся
            # id/слои, и только ПОСЛЕДНЕЙ — alias-карта. Обратный порядок давал
            # окно, в котором карта уже новая, а `known_ids()` ещё старый:
            # читатель видел ключ `u4`, которого нет среди агентов, и получал
            # «висячую» ссылку. Публикация карты последней гарантирует, что
            # любой ключ из неё уже имеет живого владельца в `_agents`.
            with self._lock:
                self._agents = new_agents
                self._baseline = new_baseline
                self._builtin_ids = new_builtin_ids
                self._discovered_ids = new_discovered_ids
                self._overrides = effective_overrides
                self._publish_alias_map(new_aliases)

            logger.info(
                f"apply_discovery: runtime-слой = {len(new_discovered_ids)} агентов, "
                f"всего {len(new_agents)}"
            )
            return len(new_discovered_ids)
        except Exception as exc:
            # Откат: реестр остаётся в состоянии до вызова
            self._agents = saved_agents
            self._alias_map = saved_aliases
            self._discovered_ids = saved_discovered
            self._overrides = saved_overrides
            self._baseline = saved_baseline
            self._builtin_ids = saved_builtin
            logger.error("apply_discovery упал — состояние реестра откатано", exc_info=True)
            # Голый `raise` — единственно верная форма для перевыброса внутри
            # `except`: причина остаётся в `__context__` автоматически, а
            # `raise exc from exc.__cause__` — тавтология (при `__cause__=None`
            # она ещё и обнулила бы `__suppress_context__`). Исключение здесь
            # не ПРЕОБРАЗУЕТСЯ в доменное, поэтому `from` не нужен вовсе.
            raise

    # ------------------------------------------------------------------ #
    # auto_discover
    # ------------------------------------------------------------------ #
    def auto_discover(self, package_dir: Optional[str] = None, package_name: str = "agents") -> int:
        if not package_dir:
            package_dir = os.path.dirname(os.path.abspath(__file__))
        package_dir = os.path.abspath(package_dir)

        if not os.path.isdir(package_dir):
            logger.error(f"auto_discover: {package_dir} не директория")
            return 0

        found = 0
        self._last_conflicts = []
        for _, module_name, _ in pkgutil.iter_modules([package_dir]):
            if module_name in ("base", "registry", "__init__", "errors", "discovery"):
                continue
            full_name = f"{package_name}.{module_name}"
            try:
                mod = importlib.import_module(full_name)
            except (ImportError, OSError, ValueError, TypeError, AttributeError) as e:
                # Скан независимых модулей: сломанный модуль не должен ронять
                # discovery остальных, но ошибка логируется с типом (§4).
                logger.error(f"auto_discover: импорт {full_name} упал: "
                             f"{type(e).__name__}: {e}")
                continue

            for cls_name, cls in inspect.getmembers(mod, inspect.isclass):
                if cls is AliceAgent:
                    continue
                try:
                    if not issubclass(cls, AliceAgent):
                        continue
                except TypeError:
                    continue
                # Класс, импортированный из другого модуля агентов (например,
                # ExpertAgent внутри observer.py), не принадлежит этому модулю:
                # регистрировать его повторно незачем — иначе счётчик found
                # растёт, а число уникальных id нет. Считаем только классы,
                # объявленные в самом модуле.
                if getattr(cls, "__module__", None) != full_name:
                    continue
                try:
                    instance = cls()
                    self.register(instance)
                    found += 1
                except AgentAliasConflictError as e:
                    # Fail fast для вызывающего кода, но auto_discover — скан
                    # независимых модулей: фиксируем и продолжаем, чтобы одна
                    # опечатка не ломала весь реестр.
                    self._last_conflicts.append(str(e))
                    logger.error(f"auto_discover: {full_name}.{cls_name}: {e}")
                except (TypeError, ValueError, KeyError, AttributeError, OSError) as e:
                    # Конструктор агента может упасть на неполном окружении:
                    # фиксируем и продолжаем скан, не теряя остальные агенты.
                    logger.error(f"auto_discover: {full_name}.{cls_name}() упал: "
                                 f"{type(e).__name__}: {e}")

        logger.info(f"auto_discover: +{found} агентов из {package_dir}")
        return found


registry = AgentRegistry()


__all__ = [
    "AgentRegistry",
    "registry",
    "DEFAULT_AGENT_ID",
]
