"""Честная видимость каталога и деградации Алисы (§B).

Проверяем:
  - /v1/models отдаёт ВЕСЬ каталог (12 logical models) с honest status;
  - startup prime один раз спрашивает get_alice_apps и помечает app-модели
    без приложения degraded с конкретной причиной;
  - /v1/models/{id} для unknown/unavailable отдаёт 200 + status/reason,
    для несуществующего id — 404;
  - деградационный notice в non-stream и stream (первым content-delta),
    отключается ALICE_SHOW_DEGRADED=0;
  - max_tokens/max_completion_tokens принимаются (upstream лимит не
    применяется) и валидируются.
"""
import asyncio

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.base import AliceTurnResponse
from tools.effective import EffectiveMode
from tools.gateway import MODEL_TO_AGENT, ModelCatalog, attach_openai_routes

TROIKA_APP = "38add4b2-979d-4ac9-8689-496b0674b36a"
STEAM_APP = "c01b1a62-d232-4b15-a8b5-dc972e672076"


class _FakeRPC:
    def __init__(self, status=200, apps=None):
        self.calls = 0
        self.status = status
        self.apps = apps if apps is not None else [
            {"app_id": TROIKA_APP, "name": "Тройка"},
            {"app_id": STEAM_APP, "name": "Steam"},
        ]

    async def get_alice_apps(self, *a, **kw):
        self.calls += 1
        return self.status, list(self.apps), "ok"


class _FakeMgr:
    def __init__(self, rpc):
        self.rpc = rpc


class _FakeSession:
    def __init__(self, turns):
        self.dialog_id = None
        self._ephemeral_owner = False
        self._active = 0
        self.prompts = []
        self.agent_ids = []
        self.pending = list(turns)

    async def send_message(self, prompt, agent_id="pro", is_suggest=False):
        self._active += 1
        try:
            self.prompts.append(prompt)
            self.agent_ids.append(agent_id)
            if self.dialog_id is None:
                self.dialog_id = "dialog-deg-1"
            turn = self.pending.pop(0)
            turn.dialog_id = self.dialog_id
            yield turn
        finally:
            self._active -= 1

    async def close(self, delete_dialog=False):
        self.dialog_id = None

    async def cancel_current(self):
        return None


class _FakeRegistry:
    def __init__(self, session):
        self.session = session

    async def acquire(self, sid):
        return self.session


def _turn(text, effective=None):
    return AliceTurnResponse(dialog_id="d", request_id="r", text=text,
                             is_finished=True, effective=effective)


def _app(catalog, session):
    app = FastAPI()
    attach_openai_routes(app, catalog, _FakeRegistry(session))
    return TestClient(app)


def test_prime_marks_missing_apps_degraded_and_keeps_them_listed():
    rpc = _FakeRPC()
    catalog = ModelCatalog(manager_provider=lambda: _FakeMgr(rpc))
    asyncio.run(catalog.prime_from_account())

    assert len(catalog.list_diagnostics()) == 12
    assert set(MODEL_TO_AGENT) == {s.model_id for s in catalog.list_diagnostics()}

    troika = catalog.get_state("alice-troika")
    steam = catalog.get_state("alice-steam")
    taxi = catalog.get_state("alice-taxi")
    assert troika.status == "available"
    assert steam.status == "available"
    assert taxi.status == "degraded"
    assert "Яндекс Такси" in (taxi.reason or "")
    assert "недоступно на аккаунте" in (taxi.reason or "")
    # Не-app модели после prime считаются рабочими.
    assert catalog.get_state("alice-base").status == "available"


def test_prime_is_idempotent_and_runs_once():
    rpc = _FakeRPC()

    async def _scenario():
        catalog = ModelCatalog(manager_provider=lambda: _FakeMgr(rpc))
        await catalog.ensure_primed()
        await catalog.ensure_primed()
        await catalog.ensure_primed()
        return catalog

    catalog = asyncio.run(_scenario())
    assert rpc.calls == 1
    assert len(catalog.list_diagnostics()) == 12


def test_models_endpoint_lists_all_12_with_honest_alice_meta():
    catalog = ModelCatalog(manager_provider=lambda: None)
    client = _app(catalog, _FakeSession([_turn("ok")]))
    r = client.get("/v1/models")
    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data) == 12
    by_id = {m["id"]: m["alice"] for m in data}
    assert set(by_id) == set(MODEL_TO_AGENT)
    for meta in by_id.values():
        assert "status" in meta and "reason" in meta
        assert "effective_mode" in meta and "effective_preset" in meta
        assert meta["tool_contract_version"]
    assert by_id["alice-troika"]["type"] == "app"
    assert by_id["alice-troika"]["app_id"] == TROIKA_APP


def test_model_detail_200_for_unknown_and_unavailable():
    catalog = ModelCatalog(manager_provider=lambda: None)
    client = _app(catalog, _FakeSession([_turn("ok")]))
    catalog.set_status("alice-expert", "unknown", reason="not verified")
    catalog.set_status("alice-taxi", "unavailable", reason="trial exhausted")

    r_unknown = client.get("/v1/models/alice-expert")
    assert r_unknown.status_code == 200
    assert r_unknown.json()["alice"]["status"] == "unknown"
    assert r_unknown.json()["alice"]["reason"] == "not verified"

    r_unavail = client.get("/v1/models/alice-taxi")
    assert r_unavail.status_code == 200
    assert r_unavail.json()["alice"]["status"] == "unavailable"
    assert r_unavail.json()["alice"]["reason"] == "trial exhausted"

    assert client.get("/v1/models/does-not-exist").status_code == 404


def test_chat_unknown_model_attempts_upstream():
    catalog = ModelCatalog(manager_provider=lambda: None)
    client = _app(catalog, _FakeSession([_turn("ok")]))
    r = client.post("/v1/chat/completions", json={
        "model": "alice-expert",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text[:300]
    assert r.json()["choices"][0]["message"]["content"] == "ok"


def test_nonstream_app_degradation_notice_prepended():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-taxi", "available")
    eff = EffectiveMode(requested_mode="External", effective_mode="External",
                        effective_preset="neuralsearch")
    session = _FakeSession([_turn("Еду в аэропорт", effective=eff)])
    client = _app(catalog, session)

    r = client.post("/v1/chat/completions", json={
        "model": "alice-taxi",
        "messages": [{"role": "user", "content": "такси до аэропорта"}],
    })
    assert r.status_code == 200, r.text[:500]
    body = r.json()
    content = body["choices"][0]["message"]["content"]
    assert content.startswith(
        "⚠️ Алиса: приложение «Яндекс Такси» недоступно на аккаунте"
    )
    assert "'neuralsearch'" in content
    assert content.endswith("Еду в аэропорт")
    assert body["alice"]["status"] == "degraded"
    assert body["alice"]["notice"]
    # Статус в каталоге обновлён по факту хода.
    assert catalog.get_state("alice-taxi").status == "degraded"


def test_notice_disabled_by_env(monkeypatch):
    monkeypatch.setenv("ALICE_SHOW_DEGRADED", "0")
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-taxi", "available")
    eff = EffectiveMode(requested_mode="External", effective_mode="External",
                        effective_preset="neuralsearch")
    session = _FakeSession([_turn("fallback ответ", effective=eff)])
    client = _app(catalog, session)

    r = client.post("/v1/chat/completions", json={
        "model": "alice-taxi",
        "messages": [{"role": "user", "content": "такси"}],
    })
    assert r.status_code == 200
    content = r.json()["choices"][0]["message"]["content"]
    assert "⚠️" not in content
    assert content == "fallback ответ"


def test_stream_app_degradation_notice_is_first_content_delta():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-taxi", "available")
    eff = EffectiveMode(requested_mode="External", effective_mode="External",
                        effective_preset="neuralsearch")
    session = _FakeSession([_turn("Еду", effective=eff)])
    client = _app(catalog, session)

    r = client.post("/v1/chat/completions", json={
        "model": "alice-taxi",
        "messages": [{"role": "user", "content": "такси"}],
        "stream": True,
    })
    assert r.status_code == 200, r.text[:500]
    import json as _j
    contents = []
    for line in r.text.split("\n\n"):
        if not line.startswith("data: ") or line.strip() == "data: [DONE]":
            continue
        obj = _j.loads(line[len("data: "):])
        for choice in obj.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content"):
                contents.append(delta["content"])
    assert contents, r.text[:500]
    assert contents[0].startswith(
        "⚠️ Алиса: приложение «Яндекс Такси» недоступно на аккаунте"
    )
    assert "".join(contents).endswith("Еду")


def test_max_tokens_fields_accepted_and_validated():
    catalog = ModelCatalog(manager_provider=lambda: None)
    catalog.set_status("alice-base", "available")
    client = _app(catalog, _FakeSession([_turn("ok")]))

    r = client.post("/v1/chat/completions", json={
        "model": "alice-base",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 64,
        "max_completion_tokens": 64,
    })
    assert r.status_code == 200, r.text[:500]

    for bad in (0, -1, "64", 3.5, True):
        rb = client.post("/v1/chat/completions", json={
            "model": "alice-base",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": bad,
        })
        assert rb.status_code == 400, f"bad={bad!r}: {rb.status_code} {rb.text[:200]}"

def test_missing_app_model_routes_to_expert_immediately():
    """App без приложения на аккаунте уходит на Expert, не дожидаясь таймаута.

    Раньше запрос летел в несуществующий preset и висел до agent.timeout
    (90 с у alice-legal), хотя каталог уже знал исход после prime.
    """
    rpc = _FakeRPC()
    catalog = ModelCatalog(manager_provider=lambda: _FakeMgr(rpc))
    asyncio.run(catalog.prime_from_account())

    legal = catalog.get_state("alice-legal")
    assert legal.status == "degraded"
    assert "Нейроюрист" in (legal.reason or "")
    assert catalog.effective_agent_id("alice-legal") == "expert"

    # Приложение установлено — остаётся своим агентом (динамические app-
    # агенты используют app_id как agent_id).
    assert catalog.effective_agent_id("alice-troika") == TROIKA_APP
    # Не-app модели не подменяются.
    assert catalog.effective_agent_id("alice-base") == "base"


def test_effective_agent_id_keeps_agent_when_apps_unknown():
    """Без успешного get_alice_apps подмены нет — не гадаем вслепую."""
    catalog = ModelCatalog(manager_provider=lambda: None)
    assert catalog.effective_agent_id("alice-legal") == "legal"


def test_chat_completions_uses_expert_for_missing_app():
    rpc = _FakeRPC()
    catalog = ModelCatalog(manager_provider=lambda: _FakeMgr(rpc))
    asyncio.run(catalog.prime_from_account())
    session = _FakeSession([_turn("законно")])
    client = _app(catalog, session)

    r = client.post("/v1/chat/completions", json={
        "model": "alice-legal",
        "messages": [{"role": "user", "content": "вопрос"}],
    })
    assert r.status_code == 200, r.text[:500]
    assert session.agent_ids == ["expert"], session.agent_ids
