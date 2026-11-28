"""Expert через HTTP gateway: тот же tool_contract, что и у CLI.

Ключевое, что проверяем:
  - первый Expert-ход — только контракт, затем отдельным сообщением чистая
    задача (два вызова, чтобы не триггерить system-теги);
  - native-текст Алисы сохраняется вместе с tool_calls (не подавляется);
  - continuation приходит в ТОТ ЖЕ Alice-диалог как tool-result;
  - без X-Alice-Session-ID диалог стабилен (ключ выводится из первой задачи),
    поэтому tool-loop не пересоздаёт контракт;
  - tool_choice=none/required/forced ведут себя как в OpenAI-контракте.
"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.base import AliceTurnResponse
from tools.effective import EffectiveMode
from tools.gateway import ModelCatalog, attach_openai_routes

BASH_TOOL = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a shell command on the user's machine",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer"},
            },
            "required": ["command"],
        },
    },
}

TASK = ("Посчитай 17*23 своим Python и заодно узнай дату командой date "
        "через инструмент bash вызывающей среды")

SYSTEM = "You are a DSH subagent running inside DeepSeek Harness."


class _FakeSession:
    """ChatSession-совместимая заглушка с явным dialog_id."""

    def __init__(self):
        self.dialog_id = None
        self.session_id = "fake"
        self._ephemeral_owner = False
        self._active = 0
        self.prompts = []
        self.closed = 0
        self.agent_ids = []
        self.pending = []

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        self._active += 1
        try:
            self.prompts.append(prompt)
            self.agent_ids.append(agent_id)
            if self.dialog_id is None:
                self.dialog_id = "dialog-expert-1"
            if self.pending:
                turn = self.pending.pop(0)
            else:
                turn = AliceTurnResponse(dialog_id=self.dialog_id,
                                         request_id="r", text="ok",
                                         is_finished=True)
            turn.dialog_id = self.dialog_id
            yield turn
        finally:
            self._active -= 1

    async def close(self, delete_dialog=False):
        self.closed += 1
        self.dialog_id = None

    async def cancel_current(self):
        return None

    async def release_if_ephemeral(self):
        return None


class _FakeRegistry:
    def __init__(self, default_session=None):
        self.sessions = {}
        self.acquired = []
        self.default_session = default_session

    async def acquire(self, sid):
        self.acquired.append(sid)
        key = sid or f"auto-{len(self.sessions)}"
        if key not in self.sessions:
            self.sessions[key] = self.default_session or _FakeSession()
        return self.sessions[key]


def _client(session=None):
    registry = _FakeRegistry(default_session=session)
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-expert", "available")
    app = FastAPI()
    attach_openai_routes(app, catalog, registry)
    client = TestClient(app)
    return client, registry, catalog


def _make_session(turns, handshake=True):
    session = _FakeSession()
    if handshake:
        # Первый вызов — отдельный handshake («Готова»), затем уже задача.
        session.pending = [_turn("Готова. Формат понял.")] + list(turns)
    else:
        session.pending = list(turns)
    return session


def _turn(text, effective=None):
    return AliceTurnResponse(dialog_id="dialog-expert-1", request_id="r",
                             text=text, is_finished=True,
                             effective=effective)


def _post(client, messages, **extra):
    body = {"model": "alice-expert", "messages": messages,
            "tools": [BASH_TOOL]}
    body.update(extra)
    return client.post("/v1/chat/completions", json=body)


def _user_messages():
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": TASK}]


def test_expert_returns_native_text_plus_tool_calls_in_one_turn():
    tool_turn = _turn(
        "17*23 = 391 (посчитала своим Python).\n"
        '<tool_call>{"tool": "bash", "args": {"cmd": "date"}}</tool_call>'
    )
    session = _make_session([tool_turn])
    client, registry, catalog = _client(session)

    r = _post(client, _user_messages())
    assert r.status_code == 200, r.text[:500]
    body = r.json()
    msg = body["choices"][0]["message"]
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert msg["tool_calls"], "expert должен отдать OpenAI tool_calls"
    call = msg["tool_calls"][0]
    assert call["function"]["name"] == "bash"
    args = __import__("json").loads(call["function"]["arguments"])
    # Алиса любит cmd вместо command — gateway нормализует по схеме.
    assert args["command"] == "date"
    assert call["id"]
    # Native-результат сохранён в content (коррекция Lead: не подавлять).
    assert "391" in (msg["content"] or "")
    assert "<tool_call>" not in (msg["content"] or "")
    # Первый вызов — только контракт, второй — чистая задача.
    assert len(session.prompts) == 2
    assert '{"tool": "bash", "args": {"command": "uname -a"}}' in session.prompts[0]
    assert "ЧТО ОТ ТЕБЯ НУЖНО" in session.prompts[0]
    assert "у тебя нет к ним" in session.prompts[0]
    assert "Ответь одним словом: Ок." in session.prompts[0]
    assert session.prompts[1].startswith(TASK)
    assert "ПАМЯТКА НА ЭТОТ ХОД" in session.prompts[1]
    assert "Это новый чат: контекст сброшен" in session.prompts[1]
    assert "bash(command,timeout?)" in session.prompts[1]
    assert "начни с JSON-вызова" in session.prompts[1]
    assert "Не утверждай «создано»" in session.prompts[1]
    assert "Без ```json" in session.prompts[1]
    assert "<system_instructions>" not in session.prompts[1]
    assert "СЕЙЧАС ВЫПОЛНИ ЗАДАЧУ" not in session.prompts[1]
    assert body["alice"]["status"] == "available"
    assert body["alice"]["tool_contract_version"]


def test_expert_tool_continuation_in_same_dialog():
    tool_turn = _turn(
        "17*23 = 391.\n"
        '<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>'
    )
    final_turn = _turn(
        "Дата на машине пользователя: Thu Nov 27 17:00:00 MSK 2026. "
        "Итого 391."
    )
    session = _make_session([tool_turn, final_turn])
    client, registry, catalog = _client(session)

    first = _post(client, _user_messages()).json()
    assistant_msg = first["choices"][0]["message"]
    history = _user_messages() + [assistant_msg, {
        "role": "tool",
        "tool_call_id": assistant_msg["tool_calls"][0]["id"],
        "name": "bash",
        "content": "Thu Nov 27 17:00:00 MSK 2026",
    }]
    r2 = _post(client, history)
    assert r2.status_code == 200, r2.text[:500]
    body2 = r2.json()
    content2 = body2["choices"][0]["message"]["content"]
    assert body2["choices"][0]["finish_reason"] == "stop"
    assert "391" in content2
    assert "Thu Nov 27 17:00:00 MSK 2026" in content2
    # Тот же Alice-диалог, без повторной отправки контракта.
    assert session.dialog_id == "dialog-expert-1"
    assert len(session.prompts) == 3
    # [0] контракт, [1] задача, [2] короткая обёртка результата.
    assert session.prompts[1].startswith(TASK)
    assert "ПАМЯТКА НА ЭТОТ ХОД" in session.prompts[1]
    assert "bash вернул:" in session.prompts[2]
    assert "ПАМЯТКА НА ЭТОТ ХОД" in session.prompts[2]
    assert "Это продолжение: выше — наблюдения инструментов" in session.prompts[2]
    assert "Thu Nov 27 17:00:00 MSK 2026" in session.prompts[2]
    assert "<tool_result" not in session.prompts[2]
    assert "Продолжай." in session.prompts[2]
    # Без X-Alice-Session-ID gateway вывел стабильный ключ → одна сессия.
    assert len(registry.sessions) == 1
    assert registry.acquired[0] and registry.acquired[1] == registry.acquired[0]


def test_expert_required_tool_choice_retries_once():
    session = _make_session([
        _turn("Не могу", effective=None),  # без вызова
        _turn('<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>'),
    ])
    client, registry, catalog = _client(session)
    r = _post(client, _user_messages(), tool_choice="required")
    assert r.status_code == 200, r.text[:500]
    body = r.json()
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert len(session.prompts) == 3
    assert "[RETRY:" in session.prompts[2]


def test_expert_required_tool_choice_422_after_retry():
    session = _make_session([_turn("text only"), _turn("still text")])
    client, registry, catalog = _client(session)
    r = _post(client, _user_messages(), tool_choice="required")
    assert r.status_code == 422
    assert r.json()["error"]["type"] == "tool_choice_required_no_call"
    assert len(session.prompts) == 3


def test_expert_forced_function_filters_wrong_calls():
    session = _make_session([
        _turn('<tool_call>{"tool": "read", "args": {"path": "x"}}</tool_call>'
              '<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>'),
    ])
    client, registry, catalog = _client(session)
    forced = {"type": "function", "function": {"name": "bash"}}
    read_tool = {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file",
            "parameters": {"type": "object",
                           "properties": {"path": {"type": "string"}},
                           "required": ["path"]},
        },
    }
    body = {"model": "alice-expert", "messages": _user_messages(),
            "tools": [BASH_TOOL, read_tool], "tool_choice": forced}
    r = client.post("/v1/chat/completions", json=body)
    assert r.status_code == 200, r.text[:500]
    msg = r.json()["choices"][0]["message"]
    assert [c["function"]["name"] for c in msg["tool_calls"]] == ["bash"]


def test_expert_tool_choice_none_uses_plain_chat_path():
    session = _make_session([_turn("просто текст")], handshake=False)
    client, registry, catalog = _client(session)
    r = _post(client, _user_messages(), tool_choice="none")
    assert r.status_code == 200, r.text[:500]
    assert "просто текст" in r.json()["choices"][0]["message"]["content"]
    assert "<tool_call>" not in session.prompts[0]

def test_expert_handshake_failure_returns_502():
    session = _make_session([], handshake=False)
    session.pending = [_turn("", effective=None)]
    session.pending[0].error = "upstream exploded"
    client, registry, catalog = _client(session)
    r = _post(client, _user_messages())
    assert r.status_code == 502, r.text[:300]
    assert r.json()["error"]["type"] == "expert_handshake_failed"


def test_expert_handshake_refusal_returns_502_and_resets_dialog():
    session = _make_session([], handshake=False)
    session.pending = [_turn("Не могу принять такой формат — нет канала.")]
    client, registry, catalog = _client(session)
    r = _post(client, _user_messages())
    assert r.status_code == 502, r.text[:300]
    assert r.json()["error"]["type"] == "expert_handshake_failed"
    assert session.dialog_id is None
    assert session.closed >= 1


def test_expert_response_format_suffix_reaches_prompt():
    session = _make_session([_turn('{"ok": true}')])
    client, registry, catalog = _client(session)
    r = _post(client, _user_messages(),
              response_format={"type": "json_object"})
    assert r.status_code == 200, r.text[:300]
    assert len(session.prompts) == 2
    assert "Answer ONLY with a single valid JSON object" in session.prompts[1]


def test_expert_continuation_without_tool_name_uses_call_id_map():
    tool_turn = _turn(
        "17*23 = 391.\n"
        '{"tool": "bash", "args": {"command": "date"}}'
    )
    final_turn = _turn("Дата: Thu Nov 27 17:00:00 MSK 2026. Итого 391.")
    session = _make_session([tool_turn, final_turn])
    client, registry, catalog = _client(session)
    first = _post(client, _user_messages()).json()
    assistant_msg = first["choices"][0]["message"]
    history = _user_messages() + [assistant_msg, {
        "role": "tool",
        "tool_call_id": assistant_msg["tool_calls"][0]["id"],
        "content": "Thu Nov 27 17:00:00 MSK 2026",
    }]
    r2 = _post(client, history)
    assert r2.status_code == 200, r2.text[:300]
    assert "bash вернул:" in session.prompts[2]


def test_expert_new_chat_after_runtime_context_change_repeats_full_instruction():
    """compact_context/смена runtime-context → новый Alice-чат и полная памятка.

    У Алисы короткая память: после сброса она не должна опираться на старый
    контракт. Gateway обязан снова отправить handshake и памятку на ход.
    """
    runtime_1 = ("Current runtime context. Snapshot A.\n"
                 "Current working directory: /Users/u/project")
    runtime_2 = ("Current runtime context. Snapshot B.\n"
                 "Current working directory: /Users/u/other")

    def messages(runtime_text):
        return [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": TASK},
            {"role": "user", "content": runtime_text},
        ]

    session = _make_session([
        _turn('<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>'),
        _turn("Готово."),
        _turn('<tool_call>{"tool": "bash", "args": {"command": "date"}}</tool_call>'),
        _turn("Готово."),
    ])
    client, registry, catalog = _client(session)

    assert _post(client, messages(runtime_1)).status_code == 200
    assert session.closed == 0
    first_task = session.prompts[1]
    assert "Это новый чат: контекст сброшен" in first_task

    # Тот же runtime-context: диалог не рвём, но памятка всё равно на ходе.
    assert _post(client, messages(runtime_1)).status_code == 200
    assert session.closed == 0
    assert any("ПАМЯТКА НА ЭТОТ ХОД" in p for p in session.prompts[2:])

    # Смена runtime-context: закрываем диалог, handshake заново, новая памятка.
    before = len(session.prompts)
    assert _post(client, messages(runtime_2)).status_code == 200
    assert session.closed == 1
    assert len(session.prompts) == before + 2  # handshake + task
    assert "Ответь одним словом: Ок." in session.prompts[before]
    assert "Это новый чат: контекст сброшен" in session.prompts[before + 1]
    assert "bash(command,timeout?)" in session.prompts[before + 1]
