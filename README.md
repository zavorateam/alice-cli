# Alice CLI

[![CI](https://github.com/zavorateam/alice-cli/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/zavorateam/alice-cli/actions/workflows/ci.yml)

**Неофициальный локальный клиент Яндекс Алисы на Python:** интерактивный терминал, локальные инструменты, MCP-сервер через stdio и HTTP gateway с ограниченным подмножеством OpenAI API.

> [!WARNING]
> Проект использует внутренние, официально не документированные WebSocket/RPC-интерфейсы Яндекс Алисы. Их поведение может измениться без уведомления. Это не официальный продукт Яндекса и не связан с Яндексом.
>
> CLI и подключённые инструменты работают с правами текущего пользователя. Не включайте автоматическое одобрение инструментов для недоверенных задач и не открывайте HTTP gateway в публичную сеть без отдельной сетевой защиты.

## Содержание

- [Возможности](#возможности)
- [Требования](#требования)
- [Установка](#установка)
- [Авторизация](#авторизация)
- [Интерактивный CLI](#интерактивный-cli)
- [Конфигурация](#конфигурация)
- [MCP через stdio](#mcp-через-stdio)
- [HTTP и OpenAI-compatible API](#http-и-openai-compatible-api)
- [Безопасность и ограничения](#безопасность-и-ограничения)
- [Разработка и тестирование](#разработка-и-тестирование)
- [Лицензия](#лицензия)

## Возможности

- Подключение к Алисе через OAuth-токен и/или cookies.
- Потоковые ответы, обычные и временные диалоги, переключение доступных агентов и приложений аккаунта.
- Реализованные профили Base, Pro и Expert; доступность приложений и сервисных агентов зависит от аккаунта.
- Локальные инструменты: выполнение shell-команд, чтение/запись файлов, прикрепление файлов и запуск внешних MCP-серверов.
- Контур подтверждения локальных действий; настройки инструментов и агентов через TOML.
- Meeseeks — локальная оркестрация одного или нескольких подзадач из CLI.
- Нативный MCP JSON-RPC сервер через stdin/stdout.
- HTTP gateway с маршрутами `/v1/models`, `/v1/chat/completions` и `/v1/responses`.

## Требования

- Python **3.11 или новее**.
- Windows, macOS или Linux.
- Сетевой доступ к сервисам Яндекса.
- Действующий OAuth-токен и/или cookies Яндекса.

CI проекта проверяет Python 3.11–3.15. Поддержка конкретной версии Python также зависит от совместимости установленных зависимостей и окружения.

## Установка

```bash
git clone https://github.com/zavorateam/alice-cli.git
cd alice-cli

python -m venv .venv
```

Активируйте виртуальное окружение:

```bash
# Linux / macOS
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

Установите runtime-зависимости:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Playwright не нужен для обычной работы CLI или HTTP gateway. Он используется вспомогательными browser diagnostics/live scripts, например `tools/browser_tap.py` и `tools/browser_expert_test.py`:

```bash
python -m pip install -r requirements-optional.txt
playwright install chromium
```

Для запуска тестов установите dev-зависимости:

```bash
python -m pip install -r requirements-dev.txt
```

## Авторизация

Поддерживаются OAuth-токен вида `y0_...`, cookies в поддерживаемом формате и их совместное использование. Для WebSocket/RPC нужен OAuth; cookies могут требоваться отдельным сценариям.

### Передача через аргументы

```bash
# OAuth-токен
python alice_cli.py --token 'y0_...'

# Путь к файлу с токеном
python alice_cli.py --token ./token.txt

# Cookies
python alice_cli.py --cookies ./.alice_cookies

# Универсальный источник: токен или путь к файлу
python alice_cli.py --auth ./token.txt

# Рекомендуемый вариант, когда нужны оба источника
python alice_cli.py --token ./token.txt --cookies ./.alice_cookies
```

### Переменные окружения

```bash
export ALICE_TOKEN='y0_...'
# Альтернативное имя переменной для OAuth:
# export YANDEX_TOKEN='y0_...'
# Путь к файлу cookies:
export ALICE_COOKIES="$HOME/.alice_cookies"
```

При отсутствии явных параметров приложение ищет credentials в переменных окружения и стандартных локальных файлах (`token.txt`, `.alice_token`, `.alice_cookies`, `cookies.txt`). В интерактивном CLI при необходимости будет предложен ввод источника авторизации.

Не помещайте реальные токены или cookies в Git, TOML/JSON-примеры, issue и логи. Локальные файлы credentials уже добавлены в `.gitignore`; всё равно проверяйте `git status` перед публикацией изменений.

## Интерактивный CLI

Запуск:

```bash
python alice_cli.py
```

Или с явным агентом и отображением thinking-шагов:

```bash
python alice_cli.py --agent pro --thinking
```

Основные параметры:

| Параметр | Назначение |
|---|---|
| `--auth SOURCE` | OAuth-токен или путь к файлу токена/cookies |
| `--token SOURCE` | OAuth-токен или путь к файлу токена |
| `--cookies PATH` | Путь к файлу cookies |
| `--agent AGENT` | Начальный агент: ID, alias или имя |
| `--config PATH` | Путь к TOML-конфигурации; по умолчанию используется `alice.toml`, если файл существует |
| `--tools-config PATH` | Путь к legacy JSON-конфигурации локальных инструментов |
| `-e`, `--ephemeral` | Временный диалог с очисткой при завершении |
| `-v`, `--verbose` | Подробные диагностические логи |
| `--thinking` | Отображать thinking-шаги |
| `--no-tools` | Не загружать локальные инструменты |
| `--no-meeseeks` | Не запускать Meeseeks |
| `--yolo` | Автоматически одобрять локальные действия без подтверждения |
| `--dialog-id ID` | Продолжить указанный диалог |

Команды внутри CLI (с `/` или без него):

| Команда | Действие |
|---|---|
| `help` | Показать справку |
| `list` / `agents` | Показать доступных агентов |
| `get-agents` | Обновить список приложений/агентов аккаунта |
| `agent <name>` | Переключить агента по ID, alias или имени |
| `new` | Создать новый диалог |
| `dialogs` | Показать известные диалоги |
| `switch <id\|N>` | Переключить диалог по ID или номеру |
| `ephemeral on\|off` | Включить или выключить временный режим |
| `tools` | Показать загруженные локальные инструменты |
| `exec <command>` | Запустить shell-команду через контур одобрения |
| `attach <path>` | Прикрепить файл к следующему сообщению |
| `expert <task>` | Передать задачу Expert |
| `meeseeks [@agent] <task>` | Запустить одну подзадачу |
| `meeseeks-batch <task1> \| <task2>` | Запустить несколько подзадач |
| `yolo on\|off` | Изменить режим автоматического одобрения |
| `clear` | Очистить терминал |
| `exit` | Завершить работу |

## Конфигурация

Основной формат конфигурации — TOML. Скопируйте пример и отредактируйте его:

```bash
cp alice.toml.example alice.toml
```

Или укажите другой файл:

```bash
python alice_cli.py --config ./config/alice.toml
```

В [`alice.toml.example`](alice.toml.example) приведены примеры следующих секций:

| Секция | Назначение |
|---|---|
| `default_agent` | Агент по умолчанию |
| `[include]` | Подключение других TOML-файлов |
| `[agents.mapping]` | Пользовательские aliases для реальных ID агентов |
| `[agents.overrides.<id>]` | Имя, aliases, режим, preset, timeout и включение/отключение агента |
| `[shell]` | ShellTool, рабочий каталог, allowlist/blocklist и timeout |
| `[files]` | Корни файлового доступа и ограничения чтения/записи |
| `[meeseeks]` | Ограничения глубины и параллельности подзадач |
| `[mcp_servers.<name>]` | Команды внешних MCP stdio-серверов |

Поддерживается legacy JSON-конфигурация инструментов через `--tools-config`; при совпадении настроек TOML имеет приоритет. Пример JSON: [`alice_tools.example.json`](alice_tools.example.json). Пример разделённой TOML-конфигурации: [`examples/config-split/`](examples/config-split/).

Секреты не следует хранить в TOML/JSON. Для MCP-серверов передавайте секреты через защищённое окружение процесса или системный менеджер секретов.

## MCP через stdio

`alice_server.py` без `--http` запускает нативный MCP JSON-RPC сервер, который обменивается сообщениями через stdin/stdout:

```bash
python alice_server.py --token 'y0_...'
```

Пример конфигурации MCP-клиента (замените путь на абсолютный путь к клону репозитория):

```json
{
  "mcpServers": {
    "alice": {
      "command": "python",
      "args": ["/absolute/path/to/alice-cli/alice_server.py"],
      "env": {
        "ALICE_TOKEN": "${ALICE_TOKEN}"
      }
    }
  }
}
```

Поддержка подстановки `${ALICE_TOKEN}` зависит от MCP-клиента. Если клиент не выполняет такую подстановку, задайте переменную окружения в его конфигурации способом, предусмотренным самим клиентом. Не записывайте реальный токен в конфигурацию, которую планируете коммитить.

Совместный режим MCP stdio + HTTP gateway запускается с `--with-mcp`:

```bash
python alice_server.py --with-mcp --token 'y0_...'
```

В совместном режиме HTTP gateway по умолчанию использует `127.0.0.1:8000`. Это MCP stdio-сервер с HTTP gateway в том же процессе, а не MCP Streamable HTTP endpoint.

## HTTP и OpenAI-compatible API

Запуск HTTP gateway:

```bash
python alice_server.py --http --host 127.0.0.1 --port 8000 --token 'y0_...'
```

Базовый URL для OpenAI-клиентов: `http://127.0.0.1:8000/v1`.

Доступные маршруты:

| Метод | Маршрут | Назначение |
|---|---|---|
| `GET` | `/v1/models` | Список моделей и доступных приложений |
| `GET` | `/v1/models/diagnostics` | Диагностические статусы моделей |
| `GET` | `/v1/models/{model_id}` | Статус конкретной модели |
| `POST` | `/v1/chat/completions` | Поддерживаемое подмножество Chat Completions |
| `POST` | `/v1/responses` | Поддерживаемое подмножество Responses API |
| `POST` | `/chat` | Legacy endpoint для текстового запроса |

Получить список моделей:

```bash
curl http://127.0.0.1:8000/v1/models
```

Пример Chat Completions:

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "alice-pro",
    "messages": [
      {"role": "user", "content": "Привет! Кратко представься."}
    ]
  }'
```

При установленном `ALICE_API_KEY` для `/v1/*` требуется заголовок `Authorization: Bearer <key>`:

```bash
export ALICE_API_KEY="$(openssl rand -hex 32)"

curl http://127.0.0.1:8000/v1/models \
  -H "Authorization: Bearer $ALICE_API_KEY"
```

Для внешнего bind ключ обязателен:

```bash
export ALICE_API_KEY="$(openssl rand -hex 32)"
export ALICE_TRUSTED_HOSTS="alice.example.com"
python alice_server.py --http --host 0.0.0.0 --port 8000 --token 'y0_...'
```

`ALICE_TRUSTED_HOSTS` задаёт разрешённые значения Host. Для браузерных клиентов список разрешённых Origin настраивается через `ALICE_ALLOWED_ORIGINS`. Сам gateway не настраивает TLS: при удалённом доступе используйте reverse proxy с TLS, firewall и дополнительными сетевыми ограничениями.

### Границы совместимости

Gateway **не является полной реализацией OpenAI API**. Он реализует ограниченный текстовый сценарий и отклоняет известные неподдерживаемые поля вместо того, чтобы молча имитировать их действие.

- Chat Completions поддерживает сообщения, streaming и function tools в реализованном формате.
- Responses поддерживает ограниченный набор элементов истории: `message`, `function_call` и `function_call_output`.
- Для function tools передаётся полная JSON Schema; суммарный размер описаний и схем ограничен 64 KiB на запрос.
- Строгая constrained-generation семантика function tools не реализована. Chat отклоняет `strict: true`; Responses требует явный `strict: false`.
- `response_format: {type: "json_schema"}` проверяется как JSON Schema Draft 2020-12 до обращения к каталогу и сессии. При `strict: true` gateway проверяет уже сгенерированный JSON после ответа Alice; это не constrained decoding и не гарантия upstream, что модель будет соблюдать схему.
- Неподдерживаемые параметры генерации, мультимодальные поля и неизвестные варианты элементов Responses не следует считать работающими. Известные неподдерживаемые поля возвращают HTTP 400.
- Учёт токенов недоступен: поле `usage` возвращается как `null`.
- `X-Alice-Session-ID` позволяет явно передавать идентификатор сессии. Состояние сессий и `previous_response_id` хранится в памяти процесса и не является распределённым или постоянным хранилищем.
- Лимиты gateway: тело запроса до 8 MiB, чтение тела до 30 секунд, до 8 одновременных POST-запросов на процесс.
- Один общий `ALICE_API_KEY` соответствует одному principal; это не система управления отдельными пользователями и ключами.

Перед интеграцией с OpenAI SDK или сторонним клиентом сверяйте используемые параметры с фактическим подмножеством выше. Неподдерживаемые параметры нужно исключить из запросов клиента.

#### Restricted engineering observer

Для интеграции автономного инженерного цикла существует отдельный endpoint:

- `GET /v1/observer/health` — проверяет, что `ObserverAgent` зарегистрирован и
  его capability envelope содержит только `TAliceCapability` и
  `TAliceChatCapability`.
- `POST /v1/observer/review` — принимает строго ограниченный JSON checkpoint
  проекта `TN9K-REV1` и возвращает только текстовый review.

Этот endpoint не использует `/v1/chat/completions`, `ExpertBridge`,
`TJeevesCapability`, локальный MCP/tool registry или переданные клиентом
`tools`/attachments. Он создаёт отдельный ephemeral observer dialog и
сериализует review requests. Обычный `alice-expert` и его capabilities не
изменяются. Повтор того же `request_id` в рамках жизни процесса возвращает
закэшированный отчёт; неопределённый уже начатый запрос блокирует повторную
отправку с тем же ID.

Контракт POST содержит ровно семь ключей:

```json
{
  "request_id": "a9f0ce94-6bdb-4d66-a2d5-3eb217f5d3d1",
  "goal_id": "TN9K-REV1",
  "observed_at": "2026-12-26T12:00:00Z",
  "snapshot_sha256": "64-lowercase-hex-characters",
  "watchdog": {},
  "task_register_summary": "redacted task summary",
  "peer_challenges": [],
  "redacted_evidence_summaries": []
}
```

Лимит тела — 48 KiB; ограничения на глубину/размер JSON и длину списков
проверяются до вызова Expert. При заданном `ALICE_API_KEY` действуют обычные
Bearer-auth middleware и loopback restrictions. Клиент должен сначала проверить
`/v1/observer/health`; fallback на общий Expert endpoint запрещён.

## Безопасность и ограничения

- Храните OAuth-токены и cookies вне репозитория. Не публикуйте HAR-файлы, трассы, дампы WebSocket и диагностические логи с пользовательскими данными.
- `--yolo` и `yolo on` отключают ручное подтверждение локальных действий. Используйте их только в доверенной среде.
- Shell-фильтрация — дополнительная проверка, а не sandbox. `strict = false` разрешает shell-синтаксис и не подходит для недоверенного ввода.
- Локальные инструменты исполняются с правами текущего пользователя. Ограничивайте файловые корни и используйте системную изоляцию для недоверенных задач.
- Не публикуйте gateway напрямую в Интернет. API key не заменяет TLS, firewall, reverse proxy и ограничение сетевого доступа.
- `ALICE_DEBUG_TAP` — opt-in JSONL-диагностика с редактированием известных секретных полей, но в ней остаётся текст переписки. `ALICE_DEBUG_FRAMES` содержит сырые, неотредактированные кадры. Оба канала доступны только при наличии POSIX `O_NOFOLLOW` и `flock`: файл защищён режимом `0600`, symlink/hardlink targets отклоняются, блокировки неблокирующие, размер каждого файла ограничен 10 MiB; при конфликте блокировки запись кадра пропускается, а без необходимых механизмов канал отключён. `O_NOFOLLOW` защищает конечный компонент пути; родительские каталоги задаются оператором и должны быть доверенными и недоступными для записи посторонним. Не включайте эти каналы без необходимости и никогда не коммитьте их файлы.
- Ошибки проверки MCP credentials, upstream Alice ErrorMessage и неожиданные исключения MCP tools/call не возвращаются модели как сырые body/error-тексты. MCP возвращает общее сообщение с correlation ID; локальный журнал содержит ID и безопасную классификацию ошибки, но не её произвольное содержимое. Legacy `/chat` также использует фиксированный публичный текст ошибки.
- Ограничения конкурентности и хранилища сессий действуют внутри одного процесса. Для нескольких реплик потребуется внешний слой координации, которого проект сейчас не предоставляет.
- Очистка групп процессов реализована для POSIX; на Windows гарантируется завершение непосредственного процесса, но не обязательно всех его потомков.
- Redaction в трассах — best effort и не гарантирует удаление произвольных секретов.
- Поведение внутренних Alice API, профилей и callbacks может меняться на стороне Яндекса. Ultra и Act не заявляются как реализованные профили.

## Разработка и тестирование

Установите dev-зависимости:

```bash
python -m pip install -r requirements-dev.txt
```

Тесты разделены на три независимых слоя. Запускайте их по отдельности:

```bash
# Unit
python -m pytest tests -q --strict-markers -ra -m "unit and not live"

# Integration
python -m pytest tests -q --strict-markers -ra -m "integration and not live"

# End-to-end
python -m pytest tests -q --strict-markers -ra -m "e2e and not live"
```

Live-тесты выполняют реальные запросы к сервисам Алисы и не входят в стандартный CI. Для них нужны credentials и явное включение `ALICE_LIVE=1`.

CI выполняет тестовые слои на Python 3.11–3.15, проверку критичных Ruff-категорий, actionlint, аудит зависимостей, secret scanning и CodeQL.

При отправке изменений:

1. Создайте отдельную ветку от актуального `main`.
2. Добавьте тесты на изменяемое поведение.
3. Не включайте токены, cookies, HAR, дампы или локальные конфигурации.
4. Запустите соответствующие слои тестов и `git diff --check`.
5. Откройте Pull Request в `main` и дождитесь обязательных CI/security checks.

Для больших изменений сначала создайте Issue с описанием проблемы и предлагаемого поведения.

## Лицензия

В репозитории пока нет файла `LICENSE`. До добавления лицензии права на повторное использование и распространение кода явно не предоставлены; не предполагайте наличие open-source лицензии.
