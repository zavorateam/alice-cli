# Отладка протокола Alice (WS) — что, куда и как мы шлём

Два независимых канала отладки. Оба пишут JSONL, секреты редактируются
(`<redacted:N>`): токены, cookies, icookie, device_id, session_id.

## 1. Наш прямой клиент (alice-cli → uniproxy)

```bash
# все кадры в обе стороны + имена директив/ref/ключи payload
ALICE_DEBUG_TAP=/tmp/alice.tap.jsonl \
ALICE_DEBUG_FRAMES=/tmp/alice.raw.jsonl \
.venv/bin/python alice_server.py --http --host 127.0.0.1 --port 8000
```

* `ALICE_DEBUG_TAP` — `{"ts","dir":"out|in","name","ref","payload_keys","data"}`;
  `dir=out` — мы отправили, `in` — нам ответили. По `name` видно
  `TextInput`, `VinsResponse`, `DeferredAliceResponse`, `ErrorMessage` и т.п.
* `ALICE_DEBUG_FRAMES` — сырые входящие кадры без обработки (для спорных
  случаев и багрепортов).

Разбор:

```bash
python - <<'PY'
import json
for l in open('/tmp/alice.tap.jsonl'):
    r=json.loads(l); print(r['dir'], r['name'], r['payload_keys'])
PY
```

Важно: `DeferredAliceResponse` несёт `payload.json_response.base_response`
(`cards`,`text`,`directives`), а `VinsResponse` — `payload.response.directives`
(там приходят `limit_updated_directive`, `expert_limit_notice_directive` и др.).

## 2. Настоящий веб-клиент (Playwright) — эталон протокола

```bash
.venv/bin/python tools/browser_tap.py \
  --prompt "Сколько будет 17*19?" --seconds 30 \
  --intel auto --out /tmp/web.tap.jsonl

# результат: /tmp/web.tap.jsonl + /tmp/web.tap.jsonl.summary.json
```

Скрипт открывает `alice.yandex.ru` с cookies пользователя, перехватывает
`framesent`/`framereceived` каждого WebSocket и пишет тот же формат. В summary:
список capability из реального `TextInput`, точный `TJeevesCapability` и все
пришедшие директивы.

Сравнение нашего `TextInput` с браузерным — самый быстрый способ найти
расхождение в конфигурации (capabilities/experiments/features/поля запроса).

## Что уже выяснено этим методом (27.11.2026)

* Реальный браузер шлёт 12 capabilities; `TJeevesCapability` у него ровно
  `{"@type":"...TJeevesCapability","meta":{},"parameters":{},
  "state":{"enabled_plugin_ids":[]}}` — **идентично нашему** клиенту.
  Значит «контракт не отправляется» — не про capability: расхождения в
  transport-конфиге нет. Контракт уходит первым сообщением в диалог, это видно
  в tap.
* `send_jeeves_request` — это **клиентская директива**: веб-клиент по ней
  переключается в режим Jeeves-чата и подставляет `payload.text`
  (`{text, autoSubmit}`). Это не выдача инструмента клиенту на исполнение.
* Нативные tool-call'ы Expert исполняются **на стороне Яндекса** (Jeeves).
  В наш WS не приходит ни структурированный вызов, ни его аргументы — только
  текст ответа/ошибки («Неизвестный тул shell»). Поэтому перехватить нативный
  вызов на клиенте нельзя; можно только (а) заставить модель вернуть вызов
  текстом в нашем контракте, либо (б) использовать режим, где инструменты
  реально регистрируются на сервере (Jeeves agent mode).
* Квота Expert на аккаунте была исчерпана во время проверок:
  `requests_used=15`, `requests_left=0`, `kind=EK_EXHAUSTED`, обновление
  28 ноября. Владелец подтвердил, что лимиты реальны, а «Экспертный» в UI —
  тот же агент, который работает по нашему pre-agreement. Поэтому вывод
  «Expert игнорирует контракт» снят: проверку надо повторить после сброса
  лимита (см. `tools/browser_expert_test.py`).
* Режим Jeeves/«Агент» в веб-интерфейсе на бесплатном тарифе недоступен
  (в меню «Интеллект» только Авто/Экспертный), поэтому снять поток
  `send_jeeves_request` с реального клиента пока нельзя — нужен Plus/agentic.

## Как проверять изменения

1. Поднять gateway с `ALICE_DEBUG_TAP` и послать `curl` на
   `/v1/chat/completions`; убедиться, что в `out TextInput` есть нужные
   capability/эксперименты, а в `in DeferredAliceResponse` — ожидаемый текст.
2. Для сравнения с браузером — `browser_tap.py` с тем же промптом и
   `diff` summary (capabilities, директивы).
3. Не логировать `Authorization`/cookies в открытом виде: tap уже редактирует,
   но при своих скриптах проверяйте.
