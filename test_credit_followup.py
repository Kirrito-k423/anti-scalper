"""白条提交后后台只读补查、重启限次与任务变更。"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from assistant.models import CHINA, NeedsHuman
from assistant.store import Store
from baitiao_config import BaitiaoOrderResult, BaitiaoTaskConfig
from credit_followup import CreditFollowup


OID = "910000000011"
SKU = "810000000011"
UNKNOWN = "京东订单列表暂未显示与本次提交时间、商品、数量和金额一致的新订单。"


def result(state):
    if state == "unknown":
        return BaitiaoOrderResult(outcome="unknown", message=UNKNOWN)
    return BaitiaoOrderResult(outcome="created", message="自动核实", order_id=OID,
                              sku=SKU, total_cents=300, settlement_state=state)


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "tasks.db")
    now = datetime.now(CHINA)
    cfg = BaitiaoTaskConfig(product={"sku": SKU, "title": "模拟商品", "url": "http://localhost/"},
                            scheduled_at=now, baitiao_periods=1, address_hint="模拟", max_total_cents=300)
    key = store.create(cfg)["id"]
    store.update(key, baseline=[], submitted_at=now.isoformat(), submit_intent="synthetic",
                 status="waiting_human", result=result("unknown").model_dump())
    case = SimpleNamespace(key=key, clock=now + timedelta(minutes=1), seen=[], finished=[], current="unknown",
                           claims=[], before_return=None)
    engine = SimpleNamespace(busy=False, job=None)
    app = SimpleNamespace(state=SimpleNamespace(engine=engine, browser=SimpleNamespace(), store=store))

    def finish(task_id, got):
        case.finished.append(got.settlement_state)
        store.update(task_id, status="succeeded" if got.outcome == "created" else "waiting_human",
                     result=got.model_dump())

    class OnlyReads:
        def baitiao_on_history_order(self, oid):
            case.claims.append(oid)
            store.update(key, submission_order_id=oid)
            return True

        async def verify(self, config, baseline, since=None):
            case.seen.append(since)
            assert self.credit_poll_delays == (0,) and config.product.sku == SKU and baseline == []
            got = result(case.current)
            if got.order_id and self.expected_order_id is None:
                assert self.baitiao_on_history_order(got.order_id)
            if case.before_return:
                case.before_return()
            return got

    def instance():
        return CreditFollowup(app, lambda task_id: OnlyReads(), lambda: case.clock)

    case.app, case.store, case.instance = app, store, instance
    engine.finish = finish
    try:
        yield case
    finally:
        store.close()


@pytest.mark.asyncio
async def test_late_order_then_paid_without_retrying_submission(env):
    env.current = "pending_payment"
    await env.instance().tick()
    await env.instance().tick()
    assert env.finished == ["pending_payment"] and env.claims == [OID]
    env.clock += timedelta(minutes=2)
    env.current = "paid_verified"
    await env.instance().tick()
    env.clock += timedelta(minutes=8)
    await env.instance().tick()
    assert env.finished == ["pending_payment", "paid_verified"] and len(env.seen) == 2


@pytest.mark.asyncio
async def test_attempt_budget_and_repeat_result_survive_new_watcher(env):
    for _ in range(8):
        await env.instance().tick()
        env.clock += timedelta(minutes=2)
    assert len(env.seen) == 3 and env.finished == []


@pytest.mark.asyncio
async def test_changed_or_busy_task_cannot_be_claimed_by_obsolete_probe(env):
    env.current = "paid_verified"
    env.before_return = lambda: env.store.update(env.key, message="用户已调整任务")
    await env.instance().tick()
    assert not env.finished and not env.claims
    env.clock += timedelta(minutes=2)
    env.before_return = lambda: setattr(env.app.state.engine, "busy", True)
    await env.instance().tick()
    assert not env.finished and not env.claims


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["draft", "old", "paused", "stopped", "deleted", "busy", "identity", "no_base"])
async def test_ineligible_or_paused_task_is_never_queried(env, mode):
    store, key = env.store, env.key
    if mode == "draft":
        store.update(key, status="draft", submit_intent=None)
    elif mode == "old":
        env.clock += timedelta(hours=1)
    elif mode == "paused":
        def restricted():
            raise NeedsHuman("京东要求本人验证")
        env.app.state.browser.protection = SimpleNamespace(check=restricted)
    elif mode == "stopped":
        store.event(key, "已停止后续购买动作；正在完成本次订单核验")
    elif mode == "deleted":
        store.delete(key)
    elif mode == "busy":
        env.app.state.engine.busy = True
    elif mode == "identity":
        store.update(key, result={"outcome": "unknown", "message": "京东收银台正在等待本人完成身份验证。"})
    else:
        store.update(key, baseline=None)
    if mode == "paused":
        with pytest.raises(NeedsHuman):
            await env.instance().tick()
    else:
        await env.instance().tick()
    assert env.seen == [] and env.claims == []


@pytest.mark.asyncio
async def test_no_downgrade_of_confirmed_order_when_later_check_missing(env):
    env.store.update(env.key, status="succeeded", result=result("order_verified").model_dump(),
                     submission_order_id=OID)
    await env.instance().tick()
    assert env.finished == [] and env.store.get(env.key)["status"] == "succeeded"
