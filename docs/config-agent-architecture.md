# Конфигурация и агенты: контракт архитектуры

Документ фиксирует **контракты до реализации** (Contract First). Он —
единственный авторитетный источник правил загрузки конфигурации и
разрешения агентов. Любая реализация сверяется с ним.

## 0. Принципы

| Ответственность | Единственный источник истины | Модуль |
|---|---|---|
| TOML parsing | `parse_toml` | `config/loader.py` |
| Recursive include | `ConfigLoader` | `config/loader.py` |
| Валидация конфигурации | `validate_config` | `config/schema.py` |
| Нормализация конфигурации | `ConfigModel` | `config/model.py` |
| Agent discovery (RPC apps) | `AgentDiscovery` | `agents/discovery.py` |
| Agent aliases / ID resolution | `AgentRegistry` (он же resolver) | `agents/registry.py` |
| Нормализованная запись агента | `AliceAgent` (+ `to_record`) | `agents/base.py` |
| RPC communication | `AliceRpcClient` | `tools/transport.py` |
| Tool contracts | `tool_contract.py` | без изменений |
| Tool registration | `LocalToolRegistry` | `local_tools.py` |

CLI, gateway и MCP **не хранят собственных mappings** агентов. Все они
обращаются к одному `registry` / `AgentResolver`.

## 1. ConfigModel

Нормализованное типизированное состояние конфигурации. Единственный объект,
который читают потребители; сырой dict наружу не отдаётся.

```python
@dataclass(frozen=True)
class AgentOverride:
    aliases: tuple[str, ...] = ()      # доп. aliases от пользователя
    preset: str | None = None          # переопределение preset
    mode: str | None = None
    timeout: float | None = None
    description: str | None = None

@dataclass(frozen=True)
class ConfigModel:
    agents: Mapping[str, AgentOverride]   # ключ — канонический agent id
    default_agent: str = "pro"
    shell: Mapping[str, Any] = ...
    files: Mapping[str, Any] = ...
    meeseeks: Mapping[str, Any] = ...
    mcp_servers: Mapping[str, Mapping[str, Any]] = ...
    sources: tuple[Path, ...] = ()        # provenance: какие файлы участвовали
    provenance: Mapping[str, Path] = ...  # dotted.key -> файл-источник
```

`ConfigModel` **не** содержит runtime-данных агентов (discovered apps живут
только в `AgentRegistry`).

## 2. ConfigLoader — контракт

```python
class ConfigLoader:
    def __init__(self, *, base_dir: Path | None = None)
    def load(self, path: Path) -> ConfigModel
```

Правила:

1. Формат — **TOML** (единственный основной формат пользовательской конфигурации).
2. **Include** — рекурсивный, ключ `include = ["a.toml", "b.toml"]`.
   Текстовая подстановка выполняется **в точке включения, до финального
   TOML parsing**: включённые файлы читаются как текст и подставляются
   вместо директивы, затем полученный текст парсится один раз.
3. Все файлы проходят через **один** механизм: контроль циклов, нормализация
   путей (`Path.resolve()`), обработка ошибок.
4. Пути в `include` разрешаются относительно файла, в котором объявлены.
5. Цикл → `ConfigCycleError` (цепочка путей в сообщении). Не игнорируется.
6. Ошибка парсинга/отсутствующий include → `ConfigParseError` /
   `ConfigIncludeError`. **Частично загруженной конфигурации не существует**:
   `load()` либо возвращает полный `ConfigModel`, либо бросает исключение.
7. Для Python 3.10 `tomllib` недоступен → `parse_toml` использует
   `tomllib` при наличии и `tomli` иначе. Единственная реализация.

### Иерархия ошибок

```
ConfigError
├── ConfigParseError        # невалидный TOML
├── ConfigIncludeError      # include не найден / не читается
├── ConfigCycleError        # цикл include
└── ConfigValidationError   # структура/значения после парсинга
```

## 3. Merge и include — семантика

- Порядок: include-файлы применяются **до** объявлений включающего файла
  (в порядке перечисления), затем применяется сам файл.
- Скаляры: **переопределение** (позднее значение побеждает), с записью
  provenance.
- Словари (`[agents.<id>]`, `[mcp_servers.<name>]`): **deep merge**;
  повторное объявление поля переопределяет, а не дублирует.
- Списки: **переопределение целиком** (не конкатенация) — кроме
  `include` и `agents.<id>.aliases`, которые объединяются с дедупликацией
  (aliases нужны, чтобы пользователь мог добавить алиас, не переписывая
  встроенные).
- Конфликт типов (скаляр vs словарь) → `ConfigValidationError`.
- Происхождение каждого ключа доступно через `ConfigModel.provenance`.

## 4. AgentDiscovery — контракт

```python
class AgentDiscovery:
    def __init__(self, rpc: AliceRpcClient)
    async def discover(self) -> list[AliceAgent]   # GenericAppAgent-ы
```

- Единственный источник **фактических** приложений — `rpc.get_alice_apps()`.
- Возвращает только нормализованные `AliceAgent`-подобные записи.
- Ошибка RPC **не маскируется** пустым успешным результатом:
  не-200 → `AgentDiscoveryError`; discovery сообщает причину наверх.
- Отсутствие приложения Яндекса **не** приводит к подмене его другим агентом.

## 5. Нормализованная запись агента

`AliceAgent` уже является этой записью. Дополняется методами:

```python
def resolve_keys(self) -> tuple[str, ...]   # id, name, aliases — все lower()
```

Никаких параллельных dataclass-ов вида `AgentRecord` не вводится.

## 6. Разрешение идентификаторов

`AgentRegistry.resolve(identifier)` — единственная точка.

Порядок:
1. Точное совпадение по `id` (case-insensitive).
2. Точное совпадение по alias / name.
3. Единственное префиксное/подстрочное совпадение — допустимо.
4. Несколько подстрочных совпадений → `AgentAmbiguousError` (не выбирать
   произвольно).
5. Ничего не найдено:
   - явный идентификатор → `AgentNotFoundError` (**fail fast**, без подмены);
   - `identifier is None` → `default_agent` из `ConfigModel` (по умолчанию `pro`).

Совместимость: `registry.get(ident)` — алиас `resolve` для существующих
вызовов; он **больше не подменяет** явный неизвестный идентификатор на `pro`.

## 7. Обновление registry

```python
registry.register(agent)            # конфликт alias'а -> AgentAliasConflictError
registry.apply_discovery(agents, overrides)  # атомарно
```

- Регистрация builtin-агентов: конфликт alias между двумя **разными** id →
  `AgentAliasConflictError` при регистрации (fail fast), а не warning.
- `apply_discovery` — атомарная замена runtime-слоя discovered apps.
  Пользовательские `overrides` (из TOML) **применяются заново** после
  каждого discovery и не теряются.
- builtin-агенты не удаляются повторным discovery.

## 8. Интерфейсы

```
CLI ─┐
HTTP gateway ─┼─> AgentRegistry.resolve / list_all  ─> AliceAgent ─> AliceRpcClient
MCP ─┘                     ▲
                           │ overrides из ConfigModel
                    AgentDiscovery.discover()
```

- Бизнес-логика не импортирует `argparse`.
- CLI передаёт `--agent` в resolver, а не в собственный словарь.
- Gateway `MODEL_TO_AGENT` строится из тех же агентов реестра.

## 9. Fail Fast — контрольный список

- [x] Неизвестный явный агент → понятная ошибка.
- [x] Конфликт aliases → ошибка при регистрации/обновлении.
- [x] Некорректный TOML → исключение, нет частичной конфигурации.
- [x] Ошибка include → исключение.
- [x] Ошибка RPC discovery → ошибка, не пустой успех.
- [x] Нет приложения → нет подмены другим агентом.
- [x] Неоднозначный alias → ошибка, не произвольный выбор.
- [x] Overrides не теряются при повторном discovery.
