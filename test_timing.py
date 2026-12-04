import json
import time
from datetime import datetime, timedelta

import pytest

import timing
from assistant.app import create_app
from assistant.models import CHINA, Checkout, NotReady, OrderResult, Product, TaskConfig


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


def make_task(app, **changes):
    config = TaskConfig(
        product=Product(sku="1234567890", title="水", url="https://example.invalid/"),
        scheduled_at=datetime.now(CHINA) - timedelta(seconds=1),
        max_total_cents=200, address_hint="private address",
    )
    return app.state.store.create(config.model_copy(update=changes))["id"]


def rows(data):
    return [json.loads(line) for line in (data / "timing.jsonl").read_text().splitlines()]


def milestones(events):
    return [r["event"] for r in events if r["event"] not in {"stage_begin", "stage_end"}]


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
    assert milestones(events) == [
        "start", "execution_window", "submit_intent", "submit_call", "dispatch_ready",
        "order_candidate", "submit_returned", "payment_check_started", "cashier_entered", "order_matched", "final",
    ]
    assert adapter.count == 1
    assert events[0]["platform"] and events[0]["python_version"]
    assert events[-1]["status"] == "succeeded"
    assert events[-2]["order_ref"] == timing.order_ref(task_id, adapter.order)
    by_event = {r["event"]: r for r in events}
    assert events[-2]["order_ref"] == by_event["order_candidate"]["order_ref"]
    assert isinstance(by_event["submit_intent"]["engine_checkout_ms"], int)
    assert isinstance(by_event["payment_check_started"]["engine_submit_ms"], int)
    ended = {r["stage"] for r in events if r["event"] == "stage_end" and r["stage_outcome"] == "ok"}
    assert {"prepare", "baseline", "prepare_cart", "checkout", "submit", "enter_payment", "lock_order", "verify"} <= ended
    begins = {r["span_id"]: r for r in events if r["event"] == "stage_begin"}
    for end in (r for r in events if r["event"] == "stage_end"):
        begin = begins.pop(end["span_id"])
        assert end["duration_ms"] == round((end["monotonic_ns"] - begin["monotonic_ns"])/1e6, 3)
    assert not begins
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
    assert milestones(recovered) == ["start", "order_matched_on_recovery", "final"]
    assert {r["stage"] for r in recovered if r["event"] == "stage_end"} == {"verify"}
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
    assert milestones(events) == ["start", "operation_exception", "final"]
    assert [(r["stage"], r["stage_outcome"]) for r in events if r["event"] == "stage_end"] == [("prepare", "error")]
    assert events[-1]["status"] == "waiting_human"
    assert all(r["sale_offset_ms"] is None for r in events)
    assert "private" not in (tmp_path / "timing.jsonl").read_text()


@pytest.mark.parametrize("use_api", [False, True])
@pytest.mark.parametrize("check_mode", ["normal", "ignore_price", "unchecked"])
@pytest.mark.asyncio
async def test_timing_labels_each_mode_without_claiming_unchecked_sku(tmp_path, use_api, check_mode):
    adapter = LocalAdapter()
    app = create_app(tmp_path, lambda: adapter)
    timing.install_timing(app, tmp_path)
    async with app.router.lifespan_context(app):
        task_id = make_task(app, use_api=use_api, skip_checks=check_mode == "unchecked", ignore_price=check_mode == "ignore_price")
        app.state.engine.start(task_id)
        await app.state.engine.job
    events = rows(tmp_path)
    assert events[0]["submission_mode"] == ("api" if use_api else "page")
    assert events[0]["check_mode"] == check_mode
    names = milestones(events)
    assert ("dispatch_ready" in names) == (not use_api)
    assert ("order_reported_unchecked" in names) == (check_mode == "unchecked")
    assert ("order_matched" in names) == (check_mode != "unchecked")
    assert adapter.count == 1 and events[-1]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_preparation_and_repeated_checkout_use_separate_nested_spans(tmp_path):
    class Retry(LocalAdapter):
        attempts = 0

        async def prepare_checkout(self, config):
            await self.read_checkout(config)

        async def read_checkout(self, config):
            pass

        async def checkout(self, config):
            self.attempts += 1
            if self.attempts == 1:
                raise NotReady("fixture still loading")
            return await super().checkout(config)

    adapter = Retry()
    app = create_app(tmp_path, lambda: adapter)
    app.state.engine.retry_interval = lambda _: .01
    timing.install_timing(app, tmp_path)
    async with app.router.lifespan_context(app):
        task_id = make_task(app, scheduled_at=datetime.now(CHINA) + timedelta(milliseconds=400))
        app.state.engine.start(task_id)
        await app.state.engine.job
    events = rows(tmp_path)
    ends = [r for r in events if r["event"] == "stage_end"]
    parents = {r["span_id"]: r for r in ends}
    nested = next(r for r in ends if r["stage"] == "read_checkout")
    assert parents[nested["parent_span_id"]]["stage"] == "prepare_checkout"
    assert nested["elapsed_ms"] < next(r["elapsed_ms"] for r in events if r["event"] == "execution_window")
    attempts = [r for r in ends if r["stage"] == "checkout"]
    assert [r["stage_outcome"] for r in attempts] == ["not_ready", "ok"] and attempts[0]["span_id"] != attempts[1]["span_id"]
    assert sum(r["stage"] == "retry_wait" for r in ends) == 1
    assert adapter.count == 1


@pytest.mark.asyncio
async def test_capture_existing_probe_records_cumulative_times_after_jobs_finish(tmp_path):
    class Probe:
        def __init__(self):
            now = time.monotonic()
            self.requests = {1: ("single", now), 2: ("ambiguous", now), 3: ("ambiguous", now)}
            self.samples = []

        async def close(self):
            self.requests.clear()
            for endpoint in ("single", "ambiguous"):
                self.samples.append(dict(endpoint=endpoint, headers_ms=733, body_ms=755, http_status=200, signal="candidate"))

    class SampleAdapter(LocalAdapter):
        async def submit(self, config):
            self.submit_probe = Probe()
            await super().submit(config)

        async def aclose(self):
            await self.submit_probe.close()
            self.submit_probe = None

    adapter = SampleAdapter()
    app = create_app(tmp_path, lambda: adapter)
    timing.install_timing(app, tmp_path)
    async with app.router.lifespan_context(app):
        app.state.engine.start(make_task(app))
        await app.state.engine.job
    samples = [r for r in rows(tmp_path) if r["event"] == "http_response_sample"]
    assert len(samples) == 2 and samples[0]["request_elapsed_ms"] >= 0 and samples[1]["request_elapsed_ms"] is None
    assert [(s["headers_ms"], s["body_ms"], s["http_status"], s["signal"]) for s in samples] == [(733,755,200,"candidate")]*2
    assert "endpoint" not in samples[0] and adapter.count == 1
