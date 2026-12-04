import json
from datetime import datetime, timedelta

import pytest

import timing
from assistant.app import create_app
from assistant.models import CHINA, Checkout, OrderResult, Product, TaskConfig


class LocalAdapter:
    """用本地方法替代页面动作，保留真实引擎与任务数据库。"""

    before_dispatch = on_submit_order = None
    order = "90001234567890"

    def __init__(self):
        self.count = 0
        self.unknown = False

    async def prepare(self, config):
        return config.product

    async def baseline(self, config):
        return []

    async def prepare_cart(self, config):
        pass

    async def checkout(self, config):
        return Checkout(sku=config.product.sku, quantity=1, total_cents=100, address="private")

    async def submit(self, config):
        self.before_dispatch()
        self.count += 1
        self.on_submit_order(self.order)
        if self.unknown:
            raise TimeoutError("sensitive exception text")

    async def enter_payment(self, config):
        return self.order

    async def lock_order(self, config):
        pass

    async def verify(self, config, baseline, since):
        if self.unknown:
            return OrderResult(outcome="unknown", message="private verification details")
        return OrderResult(outcome="created", message="verified", sku=config.product.sku,
                           order_id=self.order, total_cents=100, payment_entered=True)


def make_task(app):
    config = TaskConfig(
        product=Product(sku="1234567890", title="水", url="https://example.invalid/"),
        scheduled_at=datetime.now(CHINA) - timedelta(seconds=1),
        max_total_cents=200, address_hint="private address",
    )
    return app.state.store.create(config)["id"]


def rows(data):
    return [json.loads(line) for line in (data / "timing.jsonl").read_text().splitlines()]


@pytest.mark.asyncio
async def test_order_timing_from_real_engine(tmp_path):
    adapter = LocalAdapter()
    app = create_app(tmp_path, lambda: adapter)
    journal = timing.install_timing(app, tmp_path)
    assert timing.install_timing(app, tmp_path) is journal
    async with app.router.lifespan_context(app):
        task_id = make_task(app)
        app.state.engine.start(task_id)
        await app.state.engine.job
    events = rows(tmp_path)
    assert [r["event"] for r in events] == [
        "start", "execution_window", "submit_intent", "submit_call", "dispatch_ready",
        "order_candidate", "submit_returned", "cashier_entered", "order_matched", "final",
    ]
    assert adapter.count == 1
    assert events[0]["platform"] and events[0]["python_version"]
    assert events[-1]["status"] == "succeeded"
    assert events[-2]["order_ref"] == timing.order_ref(task_id, adapter.order)
    assert events[-2]["order_ref"] == events[5]["order_ref"]
    assert events[-2]["process_id"] == timing.PROCESS_ID
    assert 1000 <= events[-2]["sale_offset_ms"]
    assert datetime.fromisoformat(events[-2]["at"]).tzinfo
    assert all(r["run_id"] == events[0]["run_id"] for r in events)
    assert all(a["monotonic_ns"] <= b["monotonic_ns"] for a, b in zip(events, events[1:]))
    log = (tmp_path / "timing.jsonl").read_text()
    assert adapter.order not in log and "private" not in log and "paid" not in log


@pytest.mark.asyncio
async def test_recovery_has_own_run_and_no_sale_duration(tmp_path):
    adapter = LocalAdapter()
    for recovery in [False, True]:
        app = create_app(tmp_path, lambda: adapter)
        timing.install_timing(app, tmp_path)
        async with app.router.lifespan_context(app):
            if not recovery:
                task_id = make_task(app)
            adapter.unknown = not recovery
            app.state.engine.start(task_id, resume=recovery)
            await app.state.engine.job
    events = rows(tmp_path)
    initial = [r for r in events if r["mode"] == "purchase"]
    recovered = [r for r in events if r["mode"] == "reconcile"]
    assert initial[-1]["outcome"] == "unknown" and initial[-1]["status"] == "waiting_human"
    assert any(r["event"] == "submit_exception" for r in initial)
    assert all(r["event"] != "order_matched" for r in initial)
    assert [r["event"] for r in recovered] == ["start", "order_matched_on_recovery", "final"]
    assert adapter.count == 1
    assert initial[0]["run_id"] != recovered[0]["run_id"]
    assert all(r["sale_offset_ms"] is None for r in recovered)


def test_sale_clock_excludes_waiting_and_survives_wall_jump():
    class Memory:
        def __init__(self):
            self.rows = []

        def append(self, row):
            self.rows.append(row)

    journal = Memory()
    sale = datetime(2026, 12, 5, tzinfo=CHINA)
    task = {"id": "local", "config": {"scheduled_at": sale.isoformat(), "product": {"sku": "1234567890"}}}
    run = timing._Attempt(journal, task, (sale - timedelta(minutes=3), 0))
    run.record("execution_window", (sale + timedelta(milliseconds=20), 180_020_000_000))
    run.record("order_matched", (sale + timedelta(hours=1), 180_130_000_000))
    assert journal.rows[-1]["elapsed_ms"] == 180130
    assert journal.rows[-1]["sale_offset_ms"] == 130


@pytest.mark.asyncio
async def test_unwritable_journal_preserves_engine_result(tmp_path):
    adapter = LocalAdapter()
    app = create_app(tmp_path, lambda: adapter)
    (tmp_path / "timing.jsonl").mkdir()
    timing.install_timing(app, tmp_path)
    async with app.router.lifespan_context(app):
        task_id = make_task(app)
        app.state.engine.start(task_id)
        await app.state.engine.job
        assert app.state.store.get(task_id)["status"] == "succeeded"
        assert adapter.count == 1


@pytest.mark.asyncio
async def test_page_error_before_sale_has_no_claimed_submission(tmp_path):
    class Unavailable(LocalAdapter):
        async def prepare(self, config):
            raise ConnectionError("private network diagnostic")

        async def screenshot(self, task_id):
            return "/private/screenshot"

    app = create_app(tmp_path, Unavailable)
    timing.install_timing(app, tmp_path)
    async with app.router.lifespan_context(app):
        app.state.engine.start(make_task(app))
        await app.state.engine.job
    events = rows(tmp_path)
    assert [r["event"] for r in events] == ["start", "operation_exception", "final"]
    assert events[-1]["status"] == "waiting_human"
    assert all(r["sale_offset_ms"] is None for r in events)
    assert "private" not in (tmp_path / "timing.jsonl").read_text()
