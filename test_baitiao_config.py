from datetime import datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError

from assistant import app as upstream_app
from assistant import engine as upstream_engine
from assistant.models import CHINA, NeedsHuman, OrderResult, TaskConfig
from baitiao_config import BAITIAO_PERIODS, BaitiaoOrderResult, BaitiaoTaskConfig, create_checkout_app


def payload(**changes):
    return {"product": {"sku": "1234567890", "title": "模拟商品", "url": "http://localhost/"},
            "scheduled_at": (datetime.now(CHINA) + timedelta(minutes=5)).isoformat(),
            "max_total_cents": 350, "address_hint": "测试", **changes}


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    # Restore the process-local extension after every test of the local app.
    monkeypatch.setattr(upstream_engine, "TaskConfig", TaskConfig)
    monkeypatch.setattr(upstream_app, "lan_ips", lambda: [])


@pytest.mark.parametrize("periods", BAITIAO_PERIODS)
def test_periods_round_trip_in_native_task_config(periods):
    cfg = BaitiaoTaskConfig.model_validate(payload(baitiao_periods=periods))
    assert BaitiaoTaskConfig.model_validate_json(cfg.model_dump_json()).baitiao_periods == periods
    assert cfg.model_copy(update={"product": cfg.product}).baitiao_periods == periods


@pytest.mark.parametrize("options", [
    {"baitiao_periods": 0}, {"baitiao_periods": 2}, {"baitiao_periods": 48},
    {"baitiao_periods": True}, {"baitiao_periods": "3"}, {"baitiao_periods": 3.0},
    {"baitiao_periods": 3, "skip_checks": True}, {"baitiao_periods": 1, "use_api": True},
    {"baitiao_periods": 3, "ignore_price": True}, {"baitiao_periods": 3, "max_total_cents": 0},
    {"baitiao_periods": 6, "max_total_cents": True}, {"baitiao_periods": 6, "max_total_cents": None},
])
def test_invalid_installment_combinations(options):
    with pytest.raises(ValidationError):
        BaitiaoTaskConfig.model_validate(payload(**options))


def test_scan_payment_keeps_upstream_schema_and_legacy_configs():
    for options in [{}, {"baitiao_periods": None}, {"ignore_price": True}, {"skip_checks": True}, {"use_api": True}]:
        config = BaitiaoTaskConfig.model_validate(payload(**options))
        assert config.baitiao_periods is None
        assert "baitiao_periods" not in config.model_dump()
        TaskConfig.model_validate_json(config.model_dump_json())


@pytest.mark.asyncio
async def test_authenticated_crud_persistence_and_restart(tmp_path):
    class LocalAdapter:
        baitiao_task_id = None
        seen = []

        async def prepare(self, config):
            self.seen.append(("prepare", self.baitiao_task_id, config.baitiao_periods))
            raise NeedsHuman("模拟暂停")

        async def screenshot(self, _):
            return None

        async def baseline(self, config):
            self.seen.append(("reset", self.baitiao_task_id, config.baitiao_periods))
            return []

    for restarting in (False, True):
        app = create_checkout_app(tmp_path, LocalAdapter)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app)) as client:
                assert (await client.get("/api/payment-options")).status_code == 401
                (await client.post("/api/auth/login", json={"code": app.state.access.code})).raise_for_status()
                assert (await client.get("/api/payment-options")).json() == {"baitiao_periods": list(BAITIAO_PERIODS)}
                if not restarting:
                    assert (await client.post("/api/tasks", json=payload(baitiao_periods=6, use_api=True))).status_code == 422
                    created = await client.post("/api/tasks", json=payload(baitiao_periods=6))
                    assert created.status_code == 201, created.text
                    task_id = created.json()["id"]
                    url = f"/api/tasks/{task_id}"
                    assert (await client.put(url, json=payload())).status_code == 409
                    changed = await client.put(url, json=payload(baitiao_periods=12))
                    assert changed.json()["config"]["baitiao_periods"] == 12
                else:
                    assert (await client.get(url)).json()["config"]["baitiao_periods"] == 12
                    (await client.post(url + "/start")).raise_for_status()
                    await app.state.engine.job
                    await app.state.engine.reset(task_id)
                    assert LocalAdapter.seen == [("prepare", task_id, 12), ("reset", task_id, 12)]
                    ordinary = await client.put(url, json=payload(baitiao_periods=None))
                    assert ordinary.status_code == 200 and "baitiao_periods" not in ordinary.json()["config"]
                    assert (await client.put(url, json=payload())).status_code == 200


def test_installment_finish_requires_correlated_new_order_and_preserves_evidence(tmp_path):
    class Adapter:
        baitiao_task_id = None

    app = create_checkout_app(tmp_path, Adapter)
    store, engine = app.state.store, app.state.engine
    cfg = BaitiaoTaskConfig.model_validate(payload(baitiao_periods=3))
    task_id = store.create(cfg)["id"]
    oid = "100000099999"
    engine.task_id = task_id
    adapter = engine.adapter_factory()
    assert adapter.baitiao_submit_intent() is None
    engine.task_id = "different-task"
    store.update(task_id, submit_intent="local-intent", baseline=[], submission_order_id=oid)
    assert adapter.baitiao_submit_intent() == "local-intent"
    order = BaitiaoOrderResult(outcome="created", message="fixture", order_id=oid, sku=cfg.product.sku,
                               total_cents=330, settlement_state="order_verified")
    try:
        for state, expected in [("order_verified", "order_verified"), ("pending_payment", "pending_payment"),
                                ("paid_verified", "order_verified")]:
            engine.finish(task_id, order.model_copy(update={"settlement_state": state}))
            task = store.get(task_id)
            assert task["status"] == "succeeded" and task["result"]["settlement_state"] == expected
            assert ("京东显示待付款" in task["message"]) == (expected == "pending_payment")
            assert not task["result"]["payment_entered"]
            with pytest.raises(ValueError, match="核对付款状态"):
                engine.start(task_id)

        for changes in ({"submission_order_id": None}, {"payment_order_id": "other"}, {"baseline": [oid]},
                        {"submit_intent": None}):
            store.update(task_id, **({"submit_intent": "local-intent", "baseline": [], "submission_order_id": oid,
                                     "payment_order_id": None} | changes))
            engine.finish(task_id, order)
            assert store.get(task_id)["result"]["settlement_state"] == "unknown"
        store.update(task_id, submit_intent="local-intent", baseline=[], submission_order_id=oid, payment_order_id=None)
        for result in (order.model_copy(update={"sku": "wrong"}), order.model_copy(update={"total_cents": 351}),
                       OrderResult(outcome="created", order_id=oid, message="fixture", payment_entered=True)):
            engine.finish(task_id, result)
            task = store.get(task_id)
            assert task["status"] == "waiting_human" and task["submit_intent"]
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("merchant_pending", [True, False], ids=["pending", "already_settled"])
async def test_lost_credit_submission_cannot_reset_or_repeat(tmp_path, merchant_pending):
    class PendingProbe:
        checks = 0
        verifies = 0

        async def baseline(self, config):
            type(self).checks += 1
            if merchant_pending:
                raise NeedsHuman("已有待付款订单")
            return ["fixture-settled-order"]

        async def verify(self, config, baseline, since=None):
            type(self).verifies += 1
            return BaitiaoOrderResult(outcome="unknown", message="无可匹配的本次候选订单号")

    app = create_checkout_app(tmp_path, PendingProbe)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=httpx.ASGITransport(app=app)) as client:
            (await client.post("/api/auth/login", json={"code": app.state.access.code})).raise_for_status()
            task_id = (await client.post("/api/tasks", json=payload(baitiao_periods=1))).json()["id"]
            store = app.state.store
            store.update(task_id, baseline=[], submit_intent="original", status="waiting_human",
                         result={"outcome": "unknown"})
            url = f"/api/tasks/{task_id}"
            for path in ("/reset", "/start"):
                resp = await client.post(url + path, json={"confirm_no_order": True})
                assert resp.status_code == 409
            (await client.post(url + "/resume")).raise_for_status()
            await app.state.engine.job
            assert PendingProbe.checks == 0 and PendingProbe.verifies == 1
            task = store.get(task_id)
            assert task["submit_intent"] == "original" and task["result"]["outcome"] == "unknown"
            assert (await client.post(url + "/reset", json={"confirm_no_order": True})).status_code == 409

            # A QR task continues to use the original pending-order guard.
            other = (await client.post("/api/tasks", json=payload())).json()["id"]
            store.update(other, baseline=[], submit_intent="qr-intent", status="waiting_human")
            qr = await client.post(f"/api/tasks/{other}/reset", json={"confirm_no_order": True})
            assert qr.status_code == (409 if merchant_pending else 200)
            assert PendingProbe.checks == 1
