# Единый tool-контракт alice-cli ↔ DSH

Статус: **v1.0**, действует для всех маршрутов. Источник истины —
[`tool_contract.py`](../tool_contract.py) (Lead-owned). Дублировать сборку
промпта или парсер в других модулях запрещено.

## Зачем

Алиса — не «бесправная удалённая модель»: у неё есть собственные возможности
(Python, вычисления, графики, поиск, файлы в её песочнице). Мы её
**расширяем**, добавляя канал к инструментам вызывающей среды (CLI/DSH), а не
заменяем способности. Поэтому любой контракт обязан:

1. сохранять native-возможности и не утверждать, что они «отключены»;
2. давать один однозначный формат вызова инструментов вызывающей среды.

## Канонический формат (base/pro/MCP)

> Для Expert используется пользовательский формат из
> `prompts/expert_preagreement.txt`: сырой JSON `{"tool": "...", "args": {...}}`
> без `<tool_call>` (см. `expert_prompt.py`). Остальные маршруты — формат ниже.

```text
<tool_call>{"tool": "<name>", "args": {...}}</tool_call>
```

Один вызов за раз. После вызова Алиса получает наблюдение:

```text
<tool_result tool="<name>" id="call_...">…</tool_result>
```

Финальный ответ — обычный текст без маркеров. Если инструмент вернул ошибку —
нельзя выдумывать результат.

Парсер (`tool_contract.parse_tool_calls`) дополнительно принимает «голый»
JSON-объект и fenced-JSON — **но только** если имя инструмента входит в
allowlist `tools` текущего запроса. Произвольный текст, `$ command` и
key-value строки в вызов не превращаются (опасные legacy-эвристики CLI
доступны только через `ALICE_BRIDGE_LEGACY_PARSER=1` и выключены по умолчанию).

## Маршруты и использование

| Маршрут | Модуль | Контракт | Парсер | Исполнение tools |
|---|---|---|---|---|
| CLI, base/pro/expert через человеческий диалог | `tool_bridge.py` (`LocalToolBridge`) | `build_contract(tools, caller="CLI пользователя")` | локальный `_parse_calls` (маркеры) | CLI, `local_tools.py` + approval |
| CLI, Expert (raw-JSON) | `expert_bridge.py` (`ExpertBridge`) | `expert_prompt.build_expert_contract()` (`prompts/expert_preagreement.txt`) | `tool_contract.parse_tool_calls` (+ allowlist) | CLI, `local_tools.py` + approval |
| HTTP gateway (DSH subagent) | `tools/gateway.py` | Expert: `expert_prompt.build_expert_contract()`; base/pro: `build_contract` | `tool_contract.parse_tool_calls` → OpenAI `tool_calls` | DSH tool runtime; gateway только релеит |
| MCP | `tools/manager.py` (`AliceMcpServer`) | имена/описания `alice_ask_*` | MCP `tools/call` schema | MCP-host (DSH) |

Gateway **не исполняет** инструменты DSH: он возвращает стандартные
`tool_calls`, исполнение и policy — на стороне DSH, результат приходит
continuation-сообщением `role="tool"` с тем же `tool_call_id`.

## Инварианты

- Один вызов — один `tool_call`; неизвестное имя или невалидные аргументы —
  детерминированная ошибка/отсутствие вызова, не «догадка».
- `tool_choice=none|auto|required|forced` имеет проверяемую семантику;
  `required` не зацикливается (bounded retry).
- Ответ с `finish_reason="tool_calls"` содержит `assistant.tool_calls`
  (`id`, `type="function"`, `function.name`, JSON-string `function.arguments`).
- Continuation включает исходный `assistant.tool_calls` и `role="tool"` с тем же
  `tool_call_id`.
- Native-действия Алисы и наши tool_calls могут встречаться в одном ответе;
  подавлять native-результат нельзя.
- Секреты не попадают в prompt/логи; allowlist tools формируется из фактической
  схемы запроса, а не из текста.

## Тесты

- `tests/test_tool_contract.py` — сборка промпта, парсинг маркеров/bare/fenced
  JSON, allowlist, отказ от `$`/KV-эвристик, формат tool_result.
- `tests/test_bridge_contract.py` — CLI-мосты используют канонический контракт,
  native-клауза на месте, legacy-эвристики opt-in.
- `tests/test_openai_tools.py`, `tests/test_openai_tool_continuation.py` —
  OpenAI-совместимость gateway.
## Устойчивость парсинга (v1.0.1)

Base/Pro иногда добавляют markdown-фенс вокруг маркера и теряют закрывающие
скобки JSON, например:

```text
```
<tool_call>
{"tool": "bash", "args": {"command": "date"}
</tool_call>
```
```

`parse_tool_calls` теперь:

1. ищет тело `<tool_call>` целиком (в т.ч. без `</tool_call>` / внутри фенса);
2. пробует `json.loads`;
3. при неудаче консервативно восстанавливает баланс незакрытых `{}`, `[]` и
   строки (`_repair_json_object`), после чего снова валидирует структуру и
   allowlist.

Восстановленный объект обязан иметь известное имя инструмента — случайный
текст вызовом не становится (есть regression-тест). Это исправило реальные
пропуски tool_calls gateway'ем (3/3 живых запроса после фикса вместо 2/3).

Gateway больше не держит собственную regex-копию парсера:
`_extract_tool_calls` делегирует в `tool_contract.parse_tool_calls`, поэтому
CLI, gateway, MCP и Expert-маршрут используют один и тот же код.

## Evidence live (2026-11-27, профиль web, gateway 127.0.0.1:8000)

- `/v1/models` → 12 логических моделей; `alice-troika`/`alice-steam` —
  `available`, `alice-pro` — `degraded` (Pro→Base), app-модели
  taxi/lavka/market/legal/gas — `degraded` с конкретной причиной
  «app_id отсутствует в get_alice_apps».
- `alice-base` + tools=[bash]: 3/3 запроса → `finish_reason="tool_calls"`,
  `bash {"command": "date"}`; continuation (`assistant.tool_calls` +
  `role="tool"`) → `finish_reason="stop"`, ответ «Текущая дата: …», без
  повторного вызова.
- `alice-taxi` → notice «⚠️ Алиса: приложение «Яндекс Такси» недоступно на
  аккаунте — ответ через fallback 'neuralsearch'.» + `alice.status=degraded`.
- CLI (`LocalToolBridge`, base) после фикса continuation: 1 вызов shell →
  финальный ответ с датой (раньше зацикливался до лимита итераций).
- MCP stdio: 13 читаемых `alice_ask_*` инструментов, per-agent диалоги не
  смешиваются.
- ❗ Expert как источник tool_calls: см. `docs/expert-limitation.md`.
