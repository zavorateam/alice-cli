#!/usr/bin/env python3
"""Динамический реестр агентов — единственная точка разрешения идентификаторов.

Контракт: docs/config-agent-architecture.md §6-7.

Слои реестра:
  - builtin  — агенты из пакета agents/ (auto_discover), не удаляются никогда;
  - runtime  — discovered apps (apply_discovery), заменяются атомарно.

`resolve()` (он же `get()`) реализует строгий алгоритм §6: точный id →
точный alias/name → единственное подстрочное совпадение → ошибка.
Явный неизвестный идентификатор больше не подменяется на "pro".
"""

from __future__ import annotations

import importlib
import inspect
import logging
import os
import pkgutil
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Optional, Tuple

from agents.base import DEFAULT_AGENT_ID, AliceAgent
from agents.errors import (
    AgentAliasConflictError,
    AgentAmbiguousError,
    AgentError,
    AgentNotFoundError,
)

if TYPE_CHECKING:  # pragma: no cover - только для типов, без рантайм-зависимости
    from config.model import AgentOverride

logger = logging.getLogger("agents.registry")

# Поля агента, которые может переопределить пользовательский override
_OVERRIDABLE_FIELDS = ("preset", "mode", "timeout", "description")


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
        self._agents: Dict[str, AliceAgent] = {}
        self._alias_map: Dict[str, AliceAgent] = {}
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

    # ------------------------------------------------------------------ #
    # Регистрация
    # ------------------------------------------------------------------ #
    def _register_aliases(self, agent: AliceAgent) -> None:
        """Заполняет alias-карту для агента. Конфликт между РАЗНЫМИ id — ошибка.

        Вызывается только после проверки конфликтов: здесь map не модифицируется
        до полной валидации, поэтому регистрация атомарна.
        """
        for key in self._keys_of(agent):
            self._alias_map[key] = agent

    def _keys_of(self, agent: AliceAgent) -> List[str]:
        keys = [agent.id.lower(), _agent_name(agent).lower()]
        keys.extend(a.lower() for a in _agent_aliases(agent))
        seen = set()
        out = []
        for k in keys:
            if k and k not in seen:
                seen.add(k)
                out.append(k)
        return out

    def _check_conflicts(self, agent: AliceAgent) -> None:
        """Проверяет конфликты alias'ов ДО изменения состояния (fail fast)."""
        own_id = agent.id
        for key in self._keys_of(agent):
            existing = self._alias_map.get(key)
            if existing is None or existing is agent:
                continue
            if existing.id == own_id:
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
            {f: getattr(agent, f) for f in _OVERRIDABLE_FIELDS},
        )
        self._register_aliases(agent)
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
        """default_agent: настроенный (ConfigModel) > "pro" > первый по порядку."""
        configured = self._default_agent_id
        if configured:
            agent = self._agents.get(configured)
            if agent is None:
                for aid, candidate in self._agents.items():
                    if aid.lower() == configured.lower():
                        agent = candidate
                        break
            if agent is not None:
                return agent
            # Fail fast: явно настроенный, но отсутствующий default — ошибка,
            # а не тихая подмена другим агентом (§0.5).
            raise AgentNotFoundError(configured, self.known_ids())
        agent = self._agents.get(DEFAULT_AGENT_ID)
        if agent is not None:
            return agent
        for agent in self._agents.values():
            return agent
        raise RuntimeError(
            "Реестр агентов пуст. auto_discover ничего не зарегистрировал. "
            "Запусти с -v, чтобы увидеть причины."
        )

    def resolve(self, identifier: Optional[str]) -> AliceAgent:
        """Строгое разрешение идентификатора (§6).

        1. точный id (case-insensitive);
        2. точный alias / name;
        3. единственное подстрочное совпадение;
        4. несколько → AgentAmbiguousError;
        5. ничего → AgentNotFoundError (явный id) / default (identifier is None).
        """
        if identifier is None or (isinstance(identifier, str) and not identifier.strip()):
            return self.get_default()
        if not isinstance(identifier, str):
            raise AgentNotFoundError(str(identifier), self.known_ids())

        ident = identifier.strip().lower()

        # 1. точный id
        exact_id = self._agents.get(ident)
        if exact_id is not None:
            return exact_id
        for agent_id, agent in self._agents.items():
            if agent_id.lower() == ident:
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

    def resolve_keys(self, agent: AliceAgent) -> Tuple[str, ...]:
        """Все ключи агента (id, name, aliases) в lower()."""
        return tuple(self._keys_of(agent))

    # ------------------------------------------------------------------ #
    # Чтение
    # ------------------------------------------------------------------ #
    def list_all(self) -> List[AliceAgent]:
        return list(self._agents.values())

    def all_aliases(self) -> Dict[str, AliceAgent]:
        return self._alias_map

    def known_ids(self) -> List[str]:
        return list(self._agents.keys())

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

        for field in _OVERRIDABLE_FIELDS:
            value = getattr(override, field, None)
            if value is not None:
                setattr(agent, field, value)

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
        if not overrides:
            return 0
        normalized: Dict[str, "AgentOverride"] = {}
        for key, override in overrides.items():
            if override is None:
                continue
            normalized[str(key).lower()] = override

        # Атомарность: сначала ВЫЧИСЛЯЕМ итоговые ключи для каждого агента и
        # проверяем конфликты, и только потом мутируем самих агентов.
        # Иначе при AgentAliasConflictError агенты остаются с наложенным
        # override, хотя реестр «не изменился».
        plan: Dict[str, tuple] = {}
        for agent in list(self._agents.values()):
            override = normalized.get(agent.id.lower())
            if override is None:
                continue
            plan[agent.id] = (agent, override)

        if not plan:
            return 0

        # Прогноз alias-карты: ключи агентов после применения overrides.
        projected: Dict[str, str] = {}
        for agent in self._agents.values():
            pair = plan.get(agent.id)
            keys = (self._projected_keys(agent, pair[1]) if pair
                    else self._keys_of(agent))
            for key in keys:
                owner = projected.get(key)
                if owner is not None and owner != agent.id:
                    raise AgentAliasConflictError(key, owner, agent.id)
                projected[key] = agent.id

        for agent, override in plan.values():
            self._restore_baseline(agent)
            self._apply_override(agent, override)
        self._rebuild_alias_map()
        return len(plan)

    def _projected_keys(self, agent: AliceAgent, override: "AgentOverride") -> List[str]:
        """Ключи агента, какими они станут после применения override."""
        raw_aliases, _ = self._baseline.get(agent.id, (list(_agent_aliases(agent)), {}))
        aliases = list(raw_aliases)
        for extra in getattr(override, "aliases", ()) or ():
            if extra and extra not in aliases:
                aliases.append(extra)
        name = getattr(override, "name", None) or _agent_name(agent)
        keys = [agent.id.lower(), (name or "").lower()]
        keys.extend(a.lower() for a in aliases)
        seen, out = set(), []
        for k in keys:
            if k and k not in seen:
                seen.add(k)
                out.append(k)
        return out

    def _build_alias_map(self, agents: Mapping[str, AliceAgent]) -> Dict[str, AliceAgent]:
        """Единственная реализация инварианта alias-конфликта (fail fast)."""
        new_map: Dict[str, AliceAgent] = {}
        for agent in agents.values():
            for key in self._keys_of(agent):
                existing = new_map.get(key)
                if existing is not None and existing.id != agent.id:
                    raise AgentAliasConflictError(key, existing.id, agent.id)
                new_map[key] = agent
        return new_map

    def _rebuild_alias_map(self) -> None:
        """Пересобирает alias-карту из текущего состояния агентов."""
        self._alias_map = self._build_alias_map(self._agents)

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
                if agent.id in new_agents:
                    logger.debug(
                        f"apply_discovery: '{agent.id}' уже зарегистрирован "
                        f"({new_agents[agent.id].__class__.__name__}) — "
                        f"runtime-запись пропущена"
                    )
                    continue
                new_agents[agent.id] = agent
                new_baseline[agent.id] = (
                    list(_agent_aliases(agent)),
                    {f: getattr(agent, f) for f in _OVERRIDABLE_FIELDS},
                )
                new_discovered_ids.add(agent.id)

            # 2. Переприменяем overrides к новым агентам — через те же
            #    helpers, что и apply_overrides (единая реализация правила).
            for agent in new_agents.values():
                override = effective_overrides.get(agent.id.lower())
                if override is None:
                    continue
                self._restore_baseline(agent, new_baseline)
                self._apply_override(agent, override, new_baseline)

            # 3. Собираем alias-карту; конфликт между разными id → исключение
            new_aliases = self._build_alias_map(new_agents)

            # 4. Публикуем атомарно — единственное место изменения состояния
            self._agents = new_agents
            self._baseline = new_baseline
            self._alias_map = new_aliases
            self._builtin_ids = new_builtin_ids
            self._discovered_ids = new_discovered_ids
            self._overrides = effective_overrides

            logger.info(
                f"apply_discovery: runtime-слой = {len(new_discovered_ids)} агентов, "
                f"всего {len(new_agents)}"
            )
            return len(new_discovered_ids)
        except Exception:
            # Откат: реестр остаётся в состоянии до вызова
            self._agents = saved_agents
            self._alias_map = saved_aliases
            self._discovered_ids = saved_discovered
            self._overrides = saved_overrides
            self._baseline = saved_baseline
            self._builtin_ids = saved_builtin
            logger.error("apply_discovery упал — состояние реестра откатано", exc_info=True)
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
            except Exception as e:
                logger.error(f"auto_discover: импорт {full_name} упал: {e!r}")
                continue

            for cls_name, cls in inspect.getmembers(mod, inspect.isclass):
                if cls is AliceAgent:
                    continue
                try:
                    if not issubclass(cls, AliceAgent):
                        continue
                except TypeError:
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
                except Exception as e:
                    logger.error(f"auto_discover: {full_name}.{cls_name}() упал: {e!r}")

        logger.info(f"auto_discover: +{found} агентов из {package_dir}")
        return found


registry = AgentRegistry()


__all__ = [
    "AgentRegistry",
    "registry",
    "DEFAULT_AGENT_ID",
]
