# Итоговая верификация alice-cli → DSH (2026-11-27)

Ветка `feat`, HEAD текущей ветки (feature `2d62342` + merge `71d89cc`), рабочее
дерево чистое. Коммиты подготовлены локально; пуш — после финального аудита.

## Статусы по направлениям

| # | Направление | Статус | Доказательство |
|---|---|---|---|
| 1 | Gateway 127.0.0.1:8000, полный каталог | **SUCCESS** | `/v1/models` → 12; `/v1/models/diagnostics` → 12; prime `apps_http=200 available_apps=2` |
| 2 | Честные статусы + fallback-причины + 503 | **SUCCESS** | `alice-pro` degraded «Pro→Base»; taxi/lavka/market/legal/gas degraded с app_id-причиной; troika/steam available; unknown → 503 (unit) |
| 3 | Expert как DSH-субагент (tool_calls) | **SUCCESS** | Пользовательский prompt (raw JSON) принят; CLI live: `shell` выполнен, реальный `uname -a`/`nproc`; gateway live: `finish_reason=tool_calls`; см. `docs/expert-limitation.md` |
| 4 | Base/Pro tool-calling + continuation | **SUCCESS** | live 3/3: `finish_reason=tool_calls` bash date; continuation → `finish_reason=stop`, ответ с датой, без повторного вызова |
| 5 | Сессии/диалоги/контекст | **SUCCESS** | runtime-context hash не рвёт диалог при одинаковом блоке; per-agent диалоги MCP не смешиваются (market vs best_price) |
| 6 | MCP (stdio) корректность | **SUCCESS** | 13 `alice_ask_*`; читаемые имена troika/steam; delta без дублей (газовый snapshot 239→129→992), sources без мусора |
| 7 | Единый контракт MCP/HTTP/CLI/subagent | **SUCCESS** | `tool_contract.py` — единственный источник; gateway `_extract_tool_calls` делегирует туда; tests `test_tool_contract` 12, `test_bridge_contract` 6 |
| 8 | DSH-профиль: все модели, subagent allowedModels | **SUCCESS (static)** | `dsh --profile web --dump-config` exit 0, 14 alice-* id; YAML OK. Live-пикер — **NOT_VERIFIED** (нужен рестарт GUI) |
| 9 | CLI shell/exec/files/network/secrets аудит | **PARTIAL** | критичные C1/H1/H2/H3/H5/C3/M4/M3 закрыты кодом+тестами; MCP env scrubbed; остатки: реальный `alice_tools.json` — `strict=false` (осознанно), TOCTOU LOW |
| 10 | Регрессия/контрактные тесты | **SUCCESS** | `pytest tests -q` → **504 passed**; compileall OK |
| 11 | Живые проверки с лимитом | **SUCCESS** | Expert CLI: handshake + 2 tool-итерации, реальный shell; gateway: handshake+task → `tool_calls`; base/pro/taxi — без Expert-квоты |
| 12 | Независимый review точного снапшота | **SUCCESS (по рабочему дереву)** | security-аудит + независимый reviewer; замечания blocker/major устранены, см. раздел ниже |
| 13 | MCP `alice_expert` на длинной задаче после restart DSH | **SUCCESS** | `toolCallTimeoutMs: 600000` в dump-config; тот же lossless-кодек-запрос, который падал с `Request timed out`, занял 71,4 c и вернул полный ответ |
| 14 | DSH-сабагент на Alice base/pro/expert | **SUCCESS** | реальные сабагенты вызвали `bash` → `OS=Linux; CORES=16`; до фикса base не вызывал tool, expert отказывался; см. `docs/subagent-alice-verification.md` |
| 15 | Регрессия после фикса сабагента | **SUCCESS** | `pytest tests -q` → **504 passed**; `git diff --check` clean |

## Живые доказательства (кратко)

- `curl /v1/models` → 12 моделей, статусы честные; `alice-taxi` content начинается
  с «⚠️ Алиса: приложение «Яндекс Такси» недоступно на аккаунте — ответ через
  fallback 'neuralsearch'.»
- base: `bash {"command":"date"}` → `tool_calls` (3/3), continuation →
  «Текущая дата: 27 ноября 2026 года, 17:45:00 по московскому времени.»
- CLI `LocalToolBridge` base live: 1 вызов shell → финальный ответ (после фикса
  зацикливания continuation).
- MCP stdio handshake: 13 tools (base/pro/expert/deep-research/best_price/taxi/
  lavka/market/legal/gas/troyka/steam/click_action).

## Остаточные риски / что не проверено

1. **Expert tool-calling live** — **снято**: пользовательский raw-JSON prompt
   работает; CLI end-to-end и gateway handshake+task проверены 27.11.2026.
2. **DSH GUI live** (пикер моделей/сабагент на alice-модели) — конфиг
   валидирован через `--dump-config`, но окно DSH не перезапускалось (нельзя
   без потери сессии владельца).
3. **Security residual**: реальный `alice_tools.json` — `strict=false`
   (осознанно, чтобы не сломать рабочий shell владельца); настоящая граница —
   только OS-sandbox. MCP stdio env очищен от credentials, но `uvx` не
   пиннится. Существующие файлы секретов ужесточаются до 0600 при загрузке,
   новые — всегда 0600.
4. **Коммиты**: feature `2d62342`, merge `71d89cc`, fix `6d6c8a3`; пуш
   выполняется после финального security-аудита и review.

## Независимое ревью и устранённые замечания

Ревьюер (fresh-контекст, read-only) нашёл: blocker-ов нет; must-fix — дубль парсера
в CLI, утечка auth-заголовков на редиректах, дублирование истории в persistent
диалоге, notice в content у app-моделей, `unknown`→503 гонка, fail-open для
не перечисленных инструментов.

Исправлено после ревью (все с тестами, suite 504 passed):

1. `tool_bridge.py` больше не содержит второй regex-парсер: `_parse_calls`
   делегирует в `tool_contract.parse_tool_calls` с allowlist реестра; shell
   `command→cmd`; fenced/обрезанный JSON восстанавливается. Live CLI: 1 вызов
   shell → финальный ответ с датой.
2. `expert_bridge.py`: auth-заголовки пересчитываются на КАЖДОМ хопе редиректа
   (`_headers_for_download`), 302 с gproxy не уносит OAuth/cookies; regression
   тест с fake-сессией.
3. Persistent base/pro: в существующий Alice-диалог отправляется только новый
   хвост истории (`_sent_history_len`), без дублирования; live persistent
   session: call1 tool_calls → call2 stop с датой.
4. Streaming app-моделей: notice из уже известного каталога отдаётся первым
   delta, полная буферизация больше не нужна; live: 5 content-дельт, notice
   в первой на 0.0s.
5. `unknown`-модель: ограниченное ожидание prime, затем попытка upstream вместо
   жёсткого 503 (кроме `unavailable`, который остаётся 503).
6. Fail-closed approval: политика в `tool_contract.READ_ONLY_TOOLS`; без
   approval-канала разрешены только `read_file`/`list_dir`, ЛЮБОЙ другой
   инструмент (включая MCP-proxy fetch) — deny. DANGEROUS_TOOLS централизован.
7. Streaming tool-call: `strip_tool_call_markers` из единого модуля вместо
   локальной regex (обрезанные/bare-вызовы не протекают в content).

Осталось (осознанно, в отчёт как residual): Responses-путь не имеет полного
continuation-parity (function_call items отклоняются 400); DNS-pinning/TOCTOU в
загрузках; `alice_tools.json` владельца остаётся `strict=false`; `uvx` не
пиннится; DSH GUI live не перезапускался; коммиты подготовлены локально.


## Expert raw-JSON prompt: итоговая архитектура (27.11.2026)

- Единый источник: `prompts/expert_preagreement.txt` (оригинал сохранён как
  `prompts/expert_preagreement.original.txt`), сборщик — `expert_prompt.py`.
- Формат — пользовательский: `{"tool": "...", "args": {...}}`, НЕ `<tool_call>`.
- В промпт добавлен блок «ЧТО ОТ ТЕБЯ НУЖНО»: без ролей, согласия и каталога
  «своих» tools; Expert только возвращает JSON-вызов, выполняет обёртка.
- `ExpertBridge` и gateway используют один и тот же builder.
- Gateway Expert: **два вызова** — сначала только контракт, после согласия
  отдельная чистая задача без `<system_instructions>` и без
  «СЕЙЧАС ВЫПОЛНИ ЗАДАЧУ» (Алиса на них триггерилась).
- Обёртка результата: короткая, только факт:
  ```
  shell вернул:

  <stdout>
  exit_code: 0
  stderr: (пусто)

  Продолжай.
  ```
  Если команда содержит `2>/dev/null`, выводится
  `stderr: (подавлен командой 2>/dev/null)` — чтобы не потерять факт подавления.
- `ToolResult` теперь несёт `stdout`, `stderr`, `exit_code`, `stderr_suppressed`.
- Парсер терпит невалидный `\$` в JSON (`echo \"$?\"`), см.
  `test_tool_contract.py::test_bare_json_with_invalid_dollar_escape_is_repaired`.
- Live CLI: `uname -a` → Linux <hostname>; `nproc` → 16. Для одиночной
  `ls /missing 2>/dev/null` — `exit_code: 2`; в составной команде с `echo done`
  общий exit_code 0, а в обёртке отдельно видно
  `stderr: (подавлен командой 2>/dev/null)`.


## Проверено и исправлено: MCP `alice_expert` timeout на длинных задачах

Зафиксировано 27.11.2026 по живому вызову из DSH:

```
Tool callError: Request timed out
IN {"message": "Консультация по дизайну компактного lossless-кодека ...", "auth": "", "dialog_id": ""}
OUT Error: Request timed out
```

Причина: Expert реально думает дольше клиентского таймаута MCP-вызова DSH;
stdio MCP-сервер `alice_server.py` ждёт ответ Алисы до `agent.timeout` (300 c),
а MCP-хост обрывает запрос раньше. Это не ошибка контракта и не ошибка
`expert_bridge.py` — длинная задача просто не успевает вернуться в одном
синхронном MCP tool call.

Что сделано: для `mcp-alice` в `~/.dsh/profiles/web/cordis.patch.yml`
добавлен `toolCallTimeoutMs: 600000` (дефолт 60000). DSH перезапущен после
правки; тот же длинный запрос про lossless-кодек, который раньше падал,
теперь занял **71,4 c** и вернул полный ответ Expert — старый лимит 60 c
его бы снова убил. `dsh --profile web --dump-config`
подтверждает `toolCallTimeoutMs: 600000`; время старта DSH (21:51) позже
правки конфига (20:44), т.е. значение загружено.

Если понадобится сценарий дольше 10 минут:
1. Сделать `alice_expert` асинхронным job-инструментом:
   `start` → `job_id`, затем `poll`/`result` (MCP progress notifications).
2. Либо для длинных задач ходить в Expert через HTTP gateway
   (`/v1/chat/completions`, model `alice-expert`) с большим HTTP-таймаутом
   и продолжением по `role=tool`.
