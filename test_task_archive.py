"""通过离线 HTTP 请求复测归档、只读恢复与同款任务启用。"""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import httpx
import pytest

from assistant import app as upstream
from assistant.models import CHINA, NeedsHuman, Status, TaskConfig
from task_archive import install_task_archive


class LocalAdapter:
    def __init__(self):
        self.reading = asyncio.Event()
        self.closed = 0
        self.preparations = 0

    async def verify(self, config, baseline, since=None):
        self.reading.set()
        await asyncio.Event().wait()

    async def prepare(self, config):
        self.preparations += 1
        raise NeedsHuman("模拟任务在准备阶段停止")

    async def screenshot(self, task_id):
        return None

    async def aclose(self):
        self.closed += 1


@asynccontextmanager
async def service(path, monkeypatch):
    monkeypatch.setattr(upstream, "lan_ips", lambda: [])
    adapter = LocalAdapter()
    app = upstream.create_app(data=path, adapter_factory=lambda: adapter)
    install_task_archive(app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app)) as client:
            yield app, adapter, client


def seed(store, submitted=False):
    cfg = TaskConfig(product={"sku": "920000000001", "title": "示例商品", "url": "http://localhost/"},
                     scheduled_at=datetime.now(CHINA) + timedelta(minutes=10),
                     max_total_cents=100, address_hint="示例")
    task_id = store.create(cfg)["id"]
    if submitted:
        store.update(task_id, status=Status.WAITING, submit_intent="attempt-" + task_id,
                     submitted_at=datetime.now(CHINA).isoformat(), baseline=["810000000001"],
                     result={"outcome": "unknown", "message": "未确认订单"})
    return "/api/tasks/" + task_id


async def login(app, client):
    (await client.post("/api/auth/login", json={"code": app.state.access.code})).raise_for_status()


@pytest.mark.asyncio
async def test_explicit_archive_is_reversible_durable_and_does_not_start_the_draft(tmp_path, monkeypatch):
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        store = app.state.store
        old, draft = seed(store, True), seed(store)
        task_id = old.split("/")[-1]
        before = store.get(task_id)
        url = old + "?release_attempt=true"
        assert (await client.delete(url)).status_code == 401
        await login(app, client)
        assert (await client.delete(url, headers={"origin": "http://other.example"})).status_code == 403
        assert (await client.post(draft + "/start")).status_code == 409
        replies = await asyncio.gather(client.delete(url), client.delete(url))
        assert all(r.json() == {"ok": True, "released": True} for r in replies)
        archived = store.get(task_id, include_deleted=True)
        assert archived["deleted_at"]
        assert {k: v for k, v in archived.items() if k != "deleted_at"} == {
            k: v for k, v in before.items() if k != "deleted_at"}
        assert (await client.get(old)).status_code == 404
        assert (await client.post(old + "/resume")).status_code == 404
        assert (await client.get(draft)).json()["status"] == "draft"
        assert adapter.preparations == 0
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        await login(app, client)
        (await client.post(draft + "/start")).raise_for_status()
        await app.state.engine.job
        assert adapter.preparations == 1
        restored = (await client.post(old + "/restore")).json()
        assert restored["submit_intent"] == before["submit_intent"] and restored["result"] == before["result"]
        assert (await client.post(draft + "/start")).status_code == 409
        assert (await client.delete(old)).json()["released"] is False
        assert (await client.post(draft + "/start")).status_code == 409


@pytest.mark.asyncio
async def test_old_soft_delete_and_another_unknown_still_block(tmp_path, monkeypatch):
    async with service(tmp_path, monkeypatch) as (app, _, client):
        store = app.state.store
        older, another, draft = seed(store, True), seed(store, True), seed(store)
        store.delete(older.split("/")[-1])  # A v0.4.0 soft deletion has no release decision.
        await login(app, client)
        assert (await client.delete(another + "?release_attempt=true")).json()["released"]
        assert (await client.post(draft + "/start")).status_code == 409
        assert (await client.delete(older + "?release_attempt=true")).json()["released"] is False
        (await client.post(older + "/restore")).raise_for_status()
        assert (await client.delete(older + "?release_attempt=true")).json()["released"]
        assert store.unresolved_submission("920000000001", draft.split("/")[-1]) is None


@pytest.mark.asyncio
async def test_delete_during_read_only_resume_cancels_and_joins(tmp_path, monkeypatch):
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        await login(app, client)
        old, draft = seed(app.state.store, True), seed(app.state.store)
        (await client.post(old + "/resume")).raise_for_status()
        await asyncio.wait_for(adapter.reading.wait(), 1)
        responses = await asyncio.wait_for(asyncio.gather(
            client.delete(old + "?release_attempt=true"), client.delete(old + "?release_attempt=true")), 2)
        assert all(r.json()["released"] for r in responses)
        assert not app.state.engine.busy and adapter.closed == 1 and adapter.preparations == 0
        (await client.post(draft + "/start")).raise_for_status()
        await app.state.engine.job
        assert adapter.preparations == 1


@pytest.mark.asyncio
async def test_inflight_submit_drains_and_a_late_order_id_preserves_the_lock(tmp_path, monkeypatch):
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        await login(app, client)
        store, engine = app.state.store, app.state.engine
        old, draft = seed(store, True), seed(store)
        key = old.split("/")[-1]
        engine.task_id = key
        store.update(key, status=Status.SUBMITTING)
        sent = asyncio.Event()

        async def active_checkout():
            await sent.wait()
            store.update(key, status=Status.VERIFYING, submission_order_id="830000000001")
            await asyncio.Event().wait()

        engine.job = asyncio.create_task(active_checkout())
        deleting = asyncio.create_task(client.delete(old + "?release_attempt=true"))
        await asyncio.wait_for(engine.stop_event.wait(), 2)
        assert not deleting.done() and not engine.job.cancelling()
        assert store.get(key) and (await client.post(draft + "/start")).status_code == 409
        sent.set()
        response = await asyncio.wait_for(deleting, 2)
        assert response.json() == {"ok": True, "released": False}
        assert (await client.post(draft + "/start")).status_code == 409
        assert store.get(key, include_deleted=True)["submission_order_id"] == "830000000001"
        assert adapter.preparations == 0


@pytest.mark.asyncio
async def test_confirmed_order_survives_delete_and_restore(tmp_path, monkeypatch):
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        await login(app, client)
        store = app.state.store
        old = seed(store, True)
        oid = "830000000002"
        result = {"outcome": "created", "order_id": oid, "message": "假订单已支付",
                  "settlement_state": "paid_verified"}
        store.update(old.split("/")[-1], status=Status.SUCCEEDED, submission_order_id=oid, result=result)
        assert (await client.delete(old + "?release_attempt=true")).json()["released"] is False
        restored = (await client.post(old + "/restore")).json()
        assert restored["result"] == result and restored["submission_order_id"] == oid
        assert restored["status"] == "succeeded" and adapter.preparations == 0


def prepared(store, path):
    url = seed(store, True)
    key = url.split("/")[-1]
    task = store.get(key)
    store.update(key, config=dict(task["config"], baitiao_periods=3))
    quote = {"intent": task["submit_intent"], "sku": task["config"]["product"]["sku"], "periods": 3,
             "discount_cents": 0, "fee_cents": 0, "total": 90, "installments": [30, 30, 30],
             "dispatch_state": "prepared"}
    file = path / "baitiao-terms" / (key + ".json")
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps(quote), encoding="utf-8")
    return url, key, quote, file


@pytest.mark.asyncio
async def test_rearm_preserves_same_task_and_snapshot_without_buying(tmp_path, monkeypatch):
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        store = app.state.store
        url, key, quote, file = prepared(store, tmp_path)
        before = store.get(key)
        api = url + "/rearm-unsubmitted"
        body = {"submit_intent": before["submit_intent"]}
        assert (await client.post(api, json=body)).status_code == 401
        await login(app, client)
        assert (await client.post(api, json=body, headers={"origin": "http://other.example"})).status_code == 403
        assert (await client.get(api)).json() == {"eligible": True}
        both = await asyncio.gather(client.post(api, json=body), client.post(api, json=body))
        assert both[0].json() == both[1].json()
        restored = both[0].json()
        assert restored["id"] == key and restored["status"] == "draft" and restored["config"] == before["config"]
        assert all(restored[k] is None for k in ("submit_intent", "submitted_at", "baseline", "result", "screenshot"))
        assert adapter.preparations == 0 and not app.state.engine.busy
        assert not (await client.get(api)).json()["eligible"]
        rows = store.db.execute("SELECT snapshot FROM task_resets WHERE task_id=?", (key,)).fetchall()
        assert len(rows) == 1
        snapshot = json.loads(rows[0][0])
        assert snapshot.pop("unsubmitted_quote") == quote and snapshot == before
        # An old journal can never unlock a later attempt on this same task.
        store.update(key, status=Status.WAITING, submit_intent="later")
        assert not (await client.get(api)).json()["eligible"]
        assert (await client.post(api, json={"submit_intent": "later"})).status_code == 409
        file.write_text(json.dumps(dict(quote, intent="later")), encoding="utf-8")
        assert (await client.post(api, json=body)).status_code == 409
        (await client.post(api, json={"submit_intent": "later"})).raise_for_status()


@pytest.mark.asyncio
@pytest.mark.parametrize("quote_change,task_change", [
    (None, {}),
    ({"dispatch_state": "click_attempted"}, {}), ({"dispatch_state": "click_returned"}, {}),
    ({"dispatch_state": "click_guard_blocked"}, {}), ({"dispatch_state": None}, {}),
    ({"sku": "920000000002"}, {}), ({"periods": 1}, {}), ({"fee_cents": 1}, {}),
    ({"total": 150, "installments": [50, 50, 50]}, {}), ({"installments": [31, 30, 30]}, {}),
    ({}, {"submission_order_id": "830000000002"}), ({}, {"payment_order_id": "830000000002"}),
    ({}, {"payment_entered_at": "2026-12-04T14:30:30+08:00"}),
    ({}, {"result": {"outcome": "created", "order_id": "830000000002"}}),
    ({}, {"status": Status.VERIFYING}),
])
async def test_rearm_rejects_dispatched_uncertain_or_conflicting_attempts(tmp_path, monkeypatch, quote_change, task_change):
    async with service(tmp_path, monkeypatch) as (app, adapter, client):
        await login(app, client)
        store = app.state.store
        url, key, quote, file = prepared(store, tmp_path)
        if quote_change is None:
            file.unlink()
        else:
            file.write_text(json.dumps(quote | quote_change), encoding="utf-8")
        if task_change:
            store.update(key, **task_change)
        api = url + "/rearm-unsubmitted"
        assert not (await client.get(api)).json()["eligible"]
        assert (await client.post(api, json={"submit_intent": quote["intent"]})).status_code == 409
        assert store.get(key)["submit_intent"] == quote["intent"] and adapter.preparations == 0
        assert not store.db.execute("SELECT count(*) FROM task_resets").fetchone()[0]
        store.delete(key)
        assert (await client.post(api, json={"submit_intent": quote["intent"]})).status_code == 404
