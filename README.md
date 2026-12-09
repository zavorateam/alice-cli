# Alice CLI

Неофициальный клиент и сервер для Яндекс Алисы. Проект работает напрямую с
внутренним WebSocket/RPC-протоколом Алисы и даёт четыре способа использования:

- интерактивный терминальный CLI;
- локальные инструменты (shell, файлы, MCP-серверы) для tool-calling;
- OpenAI-совместимый gateway `/v1` для внешних клиентов и DSH;
- MCP-сервер через stdio.

Проект рассчитан на **локальный запуск**: credentials передаются напрямую
серверам Яндекса, отдельного облачного backend у проекта нет.

> **Безопасность прежде всего.** CLI и gateway могут выполнять команды и читать
> файлы от имени вашего пользователя. Не запускайте `--yolo`, не давайте доступ
> к чужим данным и не выставляйте gateway в публичную сеть без
> `ALICE_API_KEY` и дополнительной защиты. Подробнее — в разделе
> [Безопасность](#безопасность).

## Возможности

- OAuth-токены `y0_...`, cookies или оба источника одновременно.
- Healthcheck credentials перед запуском; автоматический device UUID.
- Обычные и временные диалоги, переключение агентов и приложений Алисы.
- Потоковый ответ, thinking-логи, виджеты, suggested actions, вложения.
- Локальные инструменты: `shell`, чтение/запись файлов, лимиты и approval.
- Expert: текстовый JSON-контракт с handshake и реальным выполнением команд.
- MCP-сервер со статическими и динамическими `alice_ask_*` инструментами.
- OpenAI-совместимый gateway: `/v1/models`, `/v1/chat/completions`,
  `/v1/responses`, tool-loop, `X-Alice-Session-ID`.
- Опциональный gateway API key (`ALICE_API_KEY`) и защита от bind не на loopback
  без ключа.

## Требования

`Python 3.10+` (Windows, macOS, Linux).

```bash
git clone https://github.com/zavorateam/alice-cli.git
cd alice-cli
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Для Windows активация: `.venv\Scripts\activate`.

Опционально — Playwright для скачивания файлов Expert:

```bash
pip install -r requirements-optional.txt
playwright install chromium
```

Зависимости для разработки и тестов:

```bash
pip install -r requirements-dev.txt
```

## Быстрый старт

### CLI

```bash
python alice_cli.py --token y0_...
```

Без аргументов CLI сам найдёт credentials (env, `token.txt`, `.alice_cookies`).
Если ничего не найдено, предложит ввести токен/cookies интерактивно.

```bash
python alice_cli.py --agent pro --thinking
python alice_cli.py --agent lavka -e -v
```

### HTTP / OpenAI gateway

```bash
python alice_server.py --http --host 127.0.0.1 --port 8000
```

Gateway слушает `127.0.0.1:8000`. Для доступа с другой машины:

```bash
export ALICE_API_KEY='длинный-случайный-секрет'
export ALICE_TRUSTED_HOSTS='alice.example.com'
python alice_server.py --http --host 0.0.0.0 --port 8000 \
  --token y0_...
```

Сервер **откажется** стартовать на не-loopback адресе без `ALICE_API_KEY`.

### MCP (stdio)

```bash
python alice_server.py --token y0_...
```

Без `--http` сервер работает как MCP-сервер: JSON-RPC построчно через
stdin/stdout. Если credentials не заданы заранее, включится динамический режим:
каждый tool-call может передать свой `auth`.

## Авторизация

Поддерживаются два взаимозаменяемых источника и их комбинация:

1. **OAuth-токен** `y0_...` — для WebSocket/RPC.
2. **Cookies** — Netscape-файл или строка `name=value; name2=value2`.
   Нужны для части сценариев (safeclick, отдельные приложения).

Если заданы оба, создаётся `auth_type="both"`: OAuth используется для
WebSocket/RPC, cookies — там, где они нужны. Device UUID по возможности берётся
из cookies (`alice_uuid`/`yandexuid`), чтобы устройство совпадало с браузером.

### Способы передачи

```bash
# OAuth-токен или файл с токеном
python alice_cli.py --token y0_...
python alice_cli.py --token ./token.txt

# cookies
python alice_cli.py --cookies .alice_cookies

# универсальный источник: токен или путь к cookies
python alice_cli.py --auth ./token.txt
python alice_cli.py --auth .alice_cookies
```

Переменные окружения:

```bash
export ALICE_TOKEN='y0_...'
export YANDEX_TOKEN='y0_...'
export ALICE_COOKIES='./cookies.txt'
```

Порядок поиска без явных аргументов: `ALICE_TOKEN`, `YANDEX_TOKEN`,
`ALICE_COOKIES`, затем `token.txt`, `.alice_token`, `.alice_cookies`,
`cookies.txt`.

При сохранении токена файл пишется атомарно с правами `0600`; при загрузке
права ужесточаются. Служебные файлы: `token.txt`, `.alice_cookies`,
`.alice_device_uuid`, `cookies.txt` — все перечислены в `.gitignore`.

Перед работой CLI/HTTP выполняют healthcheck через RPC Алисы. HTTP 200 —
credentials приняты; 401/403 — недействительны или отозваны. Для `POST /chat` credentials
принимаются в `Authorization` (legacy, если `ALICE_API_KEY` не задан) или
`X-Alice-Auth`; `/v1/*` использует credentials, загруженные при старте.

## CLI

```bash
python alice_cli.py [--auth AUTH] [--token TOKEN] [--cookies PATH]
                    [--agent AGENT] [-e] [-v] [--thinking]
                    [--tools-config PATH] [--yolo] [--no-tools]
                    [--no-meeseeks] [--dialog-id ID]
```

| Параметр | Назначение |
|---|---|
| `--auth` | Токен `y0_...` или путь к токену/cookies |
| `--token` | OAuth-токен или файл токена |
| `--cookies` | Путь к cookies |
| `--agent` | Начальный агент, по умолчанию `pro` |
| `-e`, `--ephemeral` | Временная сессия; диалог удаляется при выходе |
| `-v`, `--verbose` | Подробный лог WebSocket/RPC |
| `--thinking` | Показывать thinking-шаги |
| `--tools-config` | Путь к `alice_tools.json` |
| `--config` | TOML-конфигурация агентов (`alice.toml` по умолчанию, если существует) |
| `--yolo` | Авто-одобрение инструментов **без подтверждения** |
| `--no-tools` | Отключить локальные инструменты |
| `--no-meeseeks` | Отключить Meeseeks |
| `--dialog-id` | Продолжить конкретный диалог |

### Команды

Команды принимаются с `/` и без него.

```text
help, ?                  справка
list, agents             список агентов/приложений
agent <name>, model <name> переключить агента
new                      новый диалог
dialogs                  известные диалоги
switch <id>, dialog <id> переключиться на диалог
ephemeral on|off         временный режим
clear                    очистить экран
tools                    список локальных инструментов
exec <cmd>               shell через тот же approval pipeline
attach <path>            приложить файл к следующему сообщению
yolo on|off              авто-одобрение
expert <task>            запустить Expert напрямую
meeseeks [@agent] <task> один сабагент
meeseeks-batch <t1> | <t2> несколько сабагентов
exit, bye, quit, q       выход
```

После ответа suggested actions можно выбрать номером: выбранный payload
уйдёт как `suggested_input`.

## Конфигурация агентов (TOML)

Пользовательская конфигурация агентов задаётся в `alice.toml` (или через
`--config`). TOML — единственный основной формат; `include` рекурсивный, с
контролем циклов и отслеживанием происхождения значений.

```toml
# alice.toml
include = ["agents.local.toml"]   # допустим только в корне документа

default_agent = "base"

[agents.pro]
aliases = ["умный"]              # добавляется к встроенным, не заменяет их

[agents.taxi]
timeout = 120.0
```

`include` подключается в точке объявления и разрешается относительно файла,
в котором объявлен. Ошибки не игнорируются: невалидный TOML, отсутствующий
include или цикл приводят к понятной ошибке и завершению — частично
загруженной конфигурации не бывает.

Неизвестный или неоднозначный `--agent`/`agent <name>` — тоже ошибка
(агент не подменяется другим молча). Полный контракт:
[`docs/config-agent-architecture.md`](docs/config-agent-architecture.md).

## Локальные инструменты

Инструменты читают конфиг `alice_tools.json` (пример —
`alice_tools.example.json`). Это **не sandbox**: ограничения best-effort,
рассчитанные на доверенный локальный запуск.

```json
{
  "shell": {
    "enabled": true,
    "strict": true,
    "blocked_commands": ["rm", "mv", "sudo", "dd", "mkfs", "chmod"],
    "working_directory": "/tmp",
    "timeout_sec": 60
  },
  "files": {
    "root": "~/Documents",
    "read_enabled": true,
    "write_enabled": true,
    "write_root": "~/Downloads",
    "write_max_bytes": 10485760,
    "allow_sensitive_paths": false
  }
}
```

- `shell.strict=true` — без `shell=True`, без пайпов/`;`/`&&`, опциональный
  whitelist, таймаут и kill process group.
- `strict=false` — пайпы разрешены, опасное блокируется по первому токену
  команды (`;`, `|`, `&&`, `||`).
- `files.root` / `write_root` — чтение и запись только внутри этих каталогов;
  запись вне `write_root` отклоняется.
- Сенситивные пути (`.ssh`, `.env`, `.alice_cookies`, `token.txt`, key-файлы и
  т.п.) блокируются, если явно не разрешены `allow_sensitive_paths=true`.
- Дочерний shell получает очищенное окружение: `ALICE_TOKEN`, `YANDEX_TOKEN`,
  cookie-переменные и прочие секреты не наследуются.
- Вывод ограничен по размеру; таймаут убивает всю process group.
- Опасные инструменты требуют approval. Без approver вызов получает
  `denied="approval_unavailable"` (fail-closed), а не выполняется молча.

`--yolo` (или `yolo on`) отключает подтверждения — используйте только в
изолированной среде и с понятными данными.

## Expert

`alice-expert` поддерживает два режима: нативные инструменты Jeeves и текстовый
JSON-контракт, который исполняет локальная обёртка. Второй режим нужен, когда
Expert должна работать с вашей машиной.

Контракт:

1. Первым сообщением идёт согласование формата (handshake).
2. Только после согласия отправляется задача.
3. Expert возвращает строку-описание и JSON:

```json
{"tool": "bash", "args": {"command": "uname -s", "description": "ОС"}}
```

4. Обёртка реально исполняет вызов и присылает:

```text
shell вернул:

<stdout>
exit_code: 0
stderr: (пусто)
```

Если команда шла с `2>/dev/null` и stderr пуст, выводится явное
`stderr: (подавлен командой 2>/dev/null)` — чтобы подавление ошибок не было
незаметным. Ошибка выполнения всегда видна как `error: ...`, а не `(пусто)`.

Лимиты и особенности:

- квота Expert ограничена (примерно 5 запросов/24 ч на аккаунт);
- длинные задачи идут дольше 60 с — для MCP/gateway это учтено отдельным
  timeout;
- если инструмента нет в списке `КАТАЛОГ КОМАНД`, Expert не должен его
  выдумывать;
- handshake обязателен: без него задача не считается установленным контрактом.

## Встроенные агенты

В репозитории есть реализации: `pro`, `base`, `expert`, `taxi`, `lavka`,
`market`, `gas`, `legal`, `best_price`, `deep_research`. Сервер динамически получает Alice Apps
через RPC и регистрирует их как внешние приложения, поэтому фактический список
может меняться без изменения README; смотрите `list`/`agents` в CLI.

## HTTP API и OpenAI gateway

Запуск:

```bash
python alice_server.py --http --host 127.0.0.1 --port 8000
```

Параметры сервера:

```text
--auth AUTH        универсальный источник авторизации
--token TOKEN      OAuth-токен или файл токена
--cookies PATH     cookies
--http             HTTP API вместо MCP stdio
--host HOST        по умолчанию 127.0.0.1
--port PORT        по умолчанию 8000
-v, --verbose      подробный лог
--thinking         thinking-логи
```

### Аутентификация gateway

Если задан `ALICE_API_KEY`, все `/v1/*` и `POST /chat` требуют:

```http
Authorization: Bearer <ALICE_API_KEY>
```

При этом Alice credentials для `POST /chat` передаются отдельно, в
`X-Alice-Auth` (не в `Authorization`); `/v1/*` использует серверные
credentials. Сравнение ключа — `hmac.compare_digest`.

Если `ALICE_API_KEY` не задан, gateway работает без своей аутентификации и
рассчитан только на loopback. Bind на не-loopback без ключа запрещён на старте.

### Модели

```bash
curl -s http://127.0.0.1:8000/v1/models
```

Доступные id: `alice-pro`, `alice-base`, `alice-expert`,
`alice-deep-research`, `alice-best-price`, `alice-taxi`, `alice-lavka`,
`alice-market`, `alice-legal`, `alice-gas`, `alice-troika`, `alice-steam`.

Статус моделей динамический. Если Алиса деградирует (например, `Base -> Pro`),
gateway по умолчанию добавляет в ответ честное уведомление. Отключить:
`ALICE_SHOW_DEGRADED=0`. Диагностика: `GET /v1/models/diagnostics`.

### `POST /v1/chat/completions`

OpenAI-совместимый Chat Completions:

```bash
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"alice-base","messages":[{"role":"user","content":"Привет"}]}'
```

Поддерживается:

- `tools` / `tool_calls` — tool-loop: gateway валидирует аргументы и
  возвращает `tool_calls` клиенту; исполняет их клиент (например, DSH);
- `stream=true`, `stream_options.include_usage`;
- `tool_choice` (`auto`, `none`, `required`, конкретная функция);
- `X-Alice-Session-ID` или `metadata.session_id` — изоляция диалогов,
  особенно для параллельных сабагентов;
- `max_tokens`/`max_completion_tokens` валидируются, но не применяются:
  upstream API Алисы не поддерживает лимит длины.

### `POST /v1/responses`

Responses API: `input`/`instructions`, output items `message` и
`function_call`, `previous_response_id`, `store`. Response ID хранится в
LRU+TTL (по умолчанию 1 час / 256 записей), поэтому продолжение работает в
пределах этого окна.

### `POST /chat`

Простой текстовый endpoint:

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H 'Content-Type: text/plain; charset=utf-8' \
  -H 'X-Alice-Auth: y0_...' \
  --data 'Привет, Алиса!'
```

Возвращает `text/plain`. При заданном `ALICE_API_KEY` дополнительно нужен
`Authorization: Bearer ...`. Коды: `200`, `401` (нет/невалидные credentials),
`500` (Алиса не вернула финальный ответ).

### Ошибки

Формат ошибок OpenAI-совместимый:

```json
{"error": {"message": "...", "type": "invalid_request_error"}}
```

Основные коды: `400` (невалидный JSON/параметры), `401` (API key),
`404` (модель), `409` (конфликт сессии), `502` (handshake Expert),
`503` (модель не проверена/недоступна).

## MCP

Без `--http` `alice_server.py` — MCP-сервер через stdio.

```bash
python alice_server.py --token y0_...
```

Пример конфигурации клиента:

```json
{
  "mcpServers": {
    "alice": {
      "command": "python",
      "args": ["/path/to/alice-cli/alice_server.py"],
      "env": {"ALICE_TOKEN": "y0_..."}
    }
  }
}
```

Инструменты:

- `alice_ask_<service>` — запрос к конкретному агенту/приложению;
- `alice_click_action` — выбрать suggested action.

Параметры `alice_ask_*`: `message` (обязательный), `dialog_id`, `auth`.
Без `dialog_id` используется автоматический диалог этого сервиса; разные
сервисы не делят один диалог. `auth` позволяет вызывать чужой аккаунт, не
меняя серверные credentials.

Результат — JSON в MCP text content: `dialog_id`, `text`, `thinking_steps`,
`widgets`, `suggested_actions`.

## DSH

Alias-модели gateway можно использовать в DSH как OpenAI-совместимый провайдер.
Для сабагентов разрешены, например:

```yaml
subagent-model-selection-settings:
  allowedModels:
    - alice-gateway/alice-base
    - alice-gateway/alice-pro
    - alice-gateway/alice-expert
```

Особенности:

- gateway отправляет Алисе компактный каталог
  (`name(args): описание`), а не полные JSON Schema — иначе на 100+ tools
  prompt раздувается и модель теряет задачу;
- для Expert каждый сабагент должен иметь свой `X-Alice-Session-ID`, иначе
  параллельные задачи с одинаковым текстом могут сойтись в один диалог;
- MCP tool-call timeout в DSH по умолчанию 60 с; для длинных Expert-задач
  увеличьте `toolCallTimeoutMs` (например, до `600000`).

## Архитектура

```text
alice_cli.py        интерактивный CLI
alice_server.py     WebSocket/RPC клиент, FastAPI, MCP stdio
alice_auth.py       OAuth/cookies, device UUID, healthcheck, права файлов
agents/             встроенные агенты и registry
tool_contract.py    единый парсер/формат tool-call (CLI/gateway/Expert)
tool_bridge.py      исполнение tools с approval
local_tools.py      shell/files/meeseeks/MCP tools
tools/gateway.py    OpenAI gateway, модели, сессии, tool-loop
expert_prompt.py    контракт Expert и формат результата
expert_bridge.py    цикл handshake/task/observation для Expert
tools/transport.py  WebSocket/RPC транспорт и capabilities
tests/              pytest
docs/               отчёты о проверках и известных ограничениях
```

Транспорт: WebSocket `wss://uniproxy.alice.yandex.ru/uni.ws`, RPC
`https://rpc.alice.yandex.ru`. Используются внутренние, непубличные интерфейсы
Яндекса; они могут меняться без предупреждения.

## Тесты

```bash
pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests -q
git diff --check
```

Актуальный прогон: **505 passed**.

## Безопасность

Этот раздел — обязательный минимум, а не «галочка».

### Секреты и git

- `token.txt`, `.alice_cookies`, `.alice_token`, `.alice_device_uuid`,
  `cookies.txt`, `alice_tools.json` не должны попадать в git; они в
  `.gitignore`.
- Перед push проверьте:

```bash
git status --short
git ls-files | grep -Ei 'token|cookie|secret|\.env|alice_tools'
git grep -nE 'y0_[A-Za-z0-9_-]{20,}|Session_id=[A-Za-z0-9._-]{20,}' HEAD
git grep -nE '[0-9a-f]{32}|[0-9]{15,}' HEAD   # device UUID / Yandex UID
```

- Токены/cookies дают доступ к аккаунту. Не вставляйте их в issue, логи,
  скриншоты и сообщения агентам.
- Файлы credentials должны иметь права `0600`; проект ужесточает их при
  загрузке, но проверьте вручную: `stat -c '%a %n' token.txt .alice_cookies`.

### Локальный запуск и агент

- CLI/gateway выполняют инструменты **с правами вашего пользователя**. Это не
  контейнер и не sandbox.
- По умолчанию approval включён; `--yolo` его отключает. Не используйте
  `--yolo` на машине с чувствительными данными.
- `shell.strict`, blocklist, `write_root` и denylist сенситивных путей —
  best-effort защита. Они не заменяют отдельного пользователя/контейнера.
- Дочерние процессы получают очищенное окружение, но файлы, доступные
  пользователю, остаются доступны. Для работы с чужими данными запускайте
  проект в отдельном пользователе/контейнере.
- Скачивание и вложения проверяются по размеру/пути; не открывайте
  скачанные файлы автоматически.

### Gateway в сети

- По умолчанию только `127.0.0.1`.
- Bind на `0.0.0.0` без `ALICE_API_KEY` запрещён на старте.
- По умолчанию принимаются только loopback-Host'ы (`127.0.0.1`, `localhost`,
  `::1`); чужой `Host` (DNS-rebinding) отклоняется. Для нестандартного
  host/прокси задайте `ALICE_TRUSTED_HOSTS` (через запятую).
- Браузерные cross-origin запросы отклоняются; `ALICE_ALLOWED_ORIGINS`
  (через запятую) задаёт белый список Origin, но CORS-заголовки этим не
  добавляются — для браузерного UI нужен CORS/reverse proxy.
- `ALICE_API_KEY` — только Bearer-ключ gateway; он не заменяет TLS,
  rate limiting и сетевые ACL. Для внешнего доступа ставьте reverse proxy
  с TLS и аутентификацией.
- Не передавайте Alice credentials в `Authorization`, если задан
  `ALICE_API_KEY`: для `POST /chat` есть `X-Alice-Auth`.
- Логи не должны содержать токены/cookies; не включайте `-v`/debug в
  публичном окружении без контроля доступа к логам.

### Что делать при утечке

1. Отозвать OAuth-токен и сменить cookies/пароль аккаунта Яндекса.
2. Удалить секрет из рабочей копии и из истории git (не только из HEAD).
3. Проверить логи gateway/прокси на использование скомпрометированных
   credentials.
4. Перевыпустить `ALICE_API_KEY`, если он был в утечке.

## Ограничения

- Проект использует внутренние интерфейсы Алисы; возможны поломки при
  изменениях на стороне Яндекса.
- Список приложений динамический; часть приложений может быть недоступна в
  текущем аккаунте/регионе.
- Expert имеет квоту и может деградировать/отказывать; handshake обязателен.
- `alice-base` может фактически обслуживаться `Pro` — gateway показывает это
  честно.
- `max_tokens` не применяется upstream-ом.
- MCP/gateway не являются sandbox; безопасность данных — ответственность
  владельца машины и deploy-окружения.

## Лицензия и использование

Перед использованием проверьте применимые условия сервисов Яндекса.
Репозиторий не является официальным клиентом Яндекса и не утверждает наличие
поддержки со стороны Яндекса.
