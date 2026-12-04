"""为单账号京东网页任务记录本机观测时间，不参与提交或支付决策。"""

import atexit
import asyncio
import hashlib
import json
import logging
import os
import platform
import queue
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path


PROCESS_ID = uuid.uuid4().hex
_SYSTEM = platform.system()
_PLATFORM = f"{'macOS' if _SYSTEM == 'Darwin' else _SYSTEM}-{platform.machine()}"
_PYTHON_VERSION = platform.python_version()
_CHINA = timezone(timedelta(hours=8))
_LOG = logging.getLogger(__name__)
_FINAL = {"succeeded", "waiting_human", "failed", "stopped", "interrupted"}
_PARENT = ContextVar("checkout_timing_span", default=None)
_ADAPTER_STAGES = {
    "prepare": "prepare", "reserve": "reserve", "baseline": "baseline",
    "prepare_cart": "prepare_cart", "prepare_checkout": "prepare_checkout", "checkout": "checkout",
    "refresh_cart": "refresh_cart", "_cart_target": "locate_cart_item",
    "_cart_settle_button": "cart_settle_button", "read_checkout": "read_checkout",
    "recheck_checkout": "recheck_checkout", "_read_checkout_fields": "check_fields",
    "_unchecked_checkout": "locate_submit", "ensure_manual_payment": "ensure_manual_payment",
    "check_manual_payment": "check_manual_payment", "enter_payment": "enter_payment",
    "_visible_terms": "baitiao_terms",
    "lock_order": "lock_order", "exit_payment_dialog": "exit_payment_dialog",
    "verify": "verify", "_orders": "read_orders",
}


def order_ref(task_id, order_id):
    """仅在本任务内关联同一订单，不把订单号写入计时记录。"""
    return hashlib.blake2s(f"{task_id}/{order_id}".encode(), digest_size=12).hexdigest()


def _clock():
    return datetime.now(_CHINA), time.monotonic_ns()


class _Journal:
    """按事件顺序落盘；慢盘不阻塞提交，服务正常退出时排空队列。"""

    def __init__(self, path):
        self.path = path
        self.events = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.closed = False
        self.thread = threading.Thread(target=self._write, name="purchase-timing", daemon=True)
        self.thread.start()
        atexit.register(self.close)

    def append(self, row):
        with self.lock:
            if not self.closed:
                self.events.put(row)

    def close(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self.events.put(None)
        self.thread.join()
        atexit.unregister(self.close)

    def _write(self):
        file = None
        warned = False
        try:
            while (row := self.events.get()) is not None:
                try:
                    if file is None:
                        file = open(self.path, "a+b", buffering=0,
                                    opener=lambda name, flags: os.open(name, flags, 0o600))
                        # 保留上次硬中断留下的尾行，确保下一条完整记录从新行开始。
                        if file.tell():
                            file.seek(-1, os.SEEK_END)
                            if file.read(1) != b"\n":
                                file.write(b"\n")
                    payload = json.dumps(row, separators=(",", ":"), allow_nan=False).encode()
                    file.write(payload + b"\n")
                    os.fsync(file.fileno())
                except Exception:
                    if not warned:
                        _LOG.warning("本地计时日志写入失败，部分阶段可能缺失。")
                        warned = True
                    if file is not None:
                        file.close()
                        file = None
        finally:
            if file is not None:
                file.close()


class _Attempt:
    def __init__(self, journal, task, stamp):
        self.journal = journal
        config = task["config"]
        self.task_id = task["id"]
        self.sku = config["product"]["sku"]
        self.scheduled = datetime.fromisoformat(config["scheduled_at"])
        self.mode = "reconcile" if task.get("submit_intent") else "purchase"
        self.submission_mode = "api" if config.get("use_api") else "page"
        self.check_mode = "unchecked" if config.get("skip_checks") else "ignore_price" if config.get("ignore_price") else "normal"
        self.run_id = uuid.uuid4().hex
        self.start_ns = stamp[1]
        self.span_number = 0
        self.sale_ns = None
        self.final = False
        self.record("start", stamp, advance_ms=config.get("advance_ms", 0), submission_mode=self.submission_mode, check_mode=self.check_mode,
                    platform=_PLATFORM, python_version=_PYTHON_VERSION)

    def record(self, event, stamp=None, **fields):
        wall, mono = stamp or _clock()
        if event == "execution_window" and self.mode == "purchase":
            # RUNNING can be late or early. Anchor to the configured sale, not
            # the wake-up time or time spent logged in before the sale.
            offset = (wall - self.scheduled).total_seconds()
            self.sale_ns = mono - round(offset * 1_000_000_000)
        self.journal.append({
            "version": 2, "task_id": self.task_id, "run_id": self.run_id,
            "sku": self.sku, "mode": self.mode, "event": event,
            "process_id": PROCESS_ID, "at": wall.isoformat(timespec="microseconds"),
            "scheduled_at": self.scheduled.isoformat(), "monotonic_ns": mono,
            "elapsed_ms": round((mono - self.start_ns) / 1_000_000, 3),
            "sale_offset_ms": (round((mono - self.sale_ns) / 1_000_000, 3)
                               if self.sale_ns is not None else None),
            **fields,
        })

    def begin(self, stage):
        stamp = _clock()
        self.span_number += 1
        parent = _PARENT.get()
        span = dict(stage=stage, span_id=self.span_number, parent_span_id=parent[1] if parent and parent[0] == self.run_id else None)
        self.record("stage_begin", stamp, **span)
        return span, stamp[1]

    def end(self, span, started_ns, outcome):
        stamp = _clock()
        self.record("stage_end", stamp, **span, stage_outcome=outcome,
                    duration_ms=round((stamp[1] - started_ns) / 1_000_000, 3))

    def http_samples(self, starts, samples):
        for sample in samples:
            # Upstream keys requests by Playwright Request, while completed samples carry
            # only an endpoint. Never guess alignment if several requests used that endpoint.
            times = [stamp for endpoint, stamp in starts if endpoint == sample.get("endpoint")]
            elapsed = round((round(times[0] * 1e9) - self.start_ns) / 1e6, 3) if len(times) == 1 else None
            signal = sample.get("signal")
            self.record("http_response_sample", request_elapsed_ms=elapsed, headers_ms=sample.get("headers_ms"),
                        body_ms=sample.get("body_ms"), http_status=sample.get("http_status"),
                        signal=signal if signal in {"candidate", "rejected", "restricted", "conflict", "unknown"} else "unknown")

    def state(self, status, fields, message):
        if self.final:
            return
        if status == "running":
            self.record("execution_window")
        elif status == "submitting" and fields.get("submit_intent"):
            match = re.search(r"本次结算检查 (\d+) 毫秒", message)
            self.record("submit_intent", engine_checkout_ms=int(match[1]) if match else None)
        elif status == "entering_payment":
            match = re.search(r"(?:页面操作耗时|含提交前复核) (\d+) 毫秒", message)
            self.record("payment_check_started", engine_submit_ms=int(match[1]) if match else None)
        elif status == "locking":
            self.record("cashier_entered")
        elif status in _FINAL:
            # Both handled exception paths in Engine.run pass screenshot
            # (possibly None). A manual stop and verify() returning unknown do not.
            if status == "waiting_human" and "screenshot" in fields:
                self.record("operation_exception")
            result = fields.get("result") or {}
            matched = (self.check_mode != "unchecked" and result.get("outcome") == "created" and result.get("order_id")
                       and result.get("sku") == self.sku)
            if matched:
                event = "order_matched" if self.mode == "purchase" else "order_matched_on_recovery"
                self.record(event, order_ref=order_ref(self.task_id, result["order_id"]))
            elif self.check_mode == "unchecked" and result.get("outcome") == "created" and result.get("order_id"):
                self.record("order_reported_unchecked", order_ref=order_ref(self.task_id, result["order_id"]))
            self.record("final", status=str(status), outcome=result.get("outcome"))
            self.final = True


class _Observer:
    def __init__(self, journal):
        self.journal = journal
        self.active = None
        self.warned = False

    def observe(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            if not self.warned:
                _LOG.warning("本地计时事件缺失，请检查计时文件。")
                self.warned = True

    def state(self, task, status, fields, message):
        if status == "preparing":
            self.active = None
            self.active = _Attempt(self.journal, task, _clock())
        elif self.active and self.active.task_id == task["id"]:
            self.active.state(status, fields, message)

    @contextmanager
    def stage(self, run, name):
        from assistant.models import NeedsHuman, NotReady

        started = self.observe(run.begin, name)
        if started is None:
            yield
            return
        span, started_ns = started
        parent = _PARENT.set((run.run_id, span["span_id"]))
        outcome = "ok"
        try:
            yield
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                outcome = "cancelled"
            elif isinstance(exc, NotReady):
                outcome = "not_ready"
            elif isinstance(exc, NeedsHuman):
                outcome = "needs_human"
            else:
                outcome = "error"
            raise
        finally:
            _PARENT.reset(parent)
            self.observe(run.end, span, started_ns, outcome)

    def wrap_stage(self, adapter, method, name, run):
        current = getattr(adapter, method, None)
        if current is None:
            return
        original = getattr(current, "_timing_original", current)

        async def traced(*args, **kwargs):
            if self.active is not run or run.final:
                return await original(*args, **kwargs)
            with self.stage(run, name):
                return await original(*args, **kwargs)

        traced._timing_original = original
        setattr(adapter, method, traced)

    def capture_response_samples(self, adapter, run):
        current = getattr(adapter, "aclose", None)
        if current is None:
            return
        original = getattr(current, "_timing_original", current)

        async def aclose():
            probe = getattr(adapter, "submit_probe", None)
            if probe is None or self.active is not run:
                return await original()
            close_probe = getattr(probe, "close", None)
            if close_probe is None:
                return await original()

            async def close_observed():
                # Upstream clears request timestamps in close(). Copy those values before
                # calling it, then inspect the finished samples after its response jobs drain.
                starts = self.observe(lambda: tuple(probe.requests.values())) or ()
                try:
                    return await close_probe()
                finally:
                    self.observe(lambda: run.http_samples(starts, probe.samples))

            try:
                probe.close = close_observed
            except (AttributeError, TypeError):
                return await original()
            try:
                return await original()
            finally:
                self.observe(setattr, probe, "close", close_probe)

        aclose._timing_original = original
        adapter.aclose = aclose

    def attach_submit(self, adapter, run):
        original = getattr(adapter.submit, "_timing_original", adapter.submit)

        async def submit(config):
            if self.active is not run or run.final:
                return await original(config)
            self.observe(run.record, "submit_call")
            # The API bridge may invoke the same guard several times. Only the
            # page-click path supplies the original dispatch-ready milestone.
            before = getattr(adapter, "before_dispatch", None) if run.submission_mode == "page" else None
            capture = getattr(adapter, "on_submit_order", None) if run.submission_mode == "page" else None

            def ready():
                result = before()
                self.observe(run.record, "dispatch_ready")
                return result

            def candidate(order_id):
                stamp = _clock()
                result = capture(order_id)
                if order_id:
                    self.observe(run.record, "order_candidate", stamp,
                                 order_ref=order_ref(run.task_id, order_id))
                return result

            if before is not None:
                adapter.before_dispatch = ready
            if capture is not None:
                # A response may arrive after submit() returns. Keep the
                # observer attached until this task's adapter is discarded.
                adapter.on_submit_order = candidate
            try:
                with self.stage(run, "submit"):
                    result = await original(config)
            except BaseException:
                self.observe(run.record, "submit_exception")
                raise
            self.observe(run.record, "submit_returned")
            return result

        submit._timing_original = original
        adapter.submit = submit


def install_timing(app, data_dir):
    """在 create_app 后调用一次。返回可幂等关闭的日志对象。"""
    if hasattr(app.state, "timing"):
        return app.state.timing
    journal = _Journal(Path(data_dir) / "timing.jsonl")
    app.state.timing = journal
    observer = _Observer(journal)
    engine = app.state.engine
    upstream_state, upstream_run, make_adapter = engine.state, engine.run, engine.adapter_factory
    upstream_wait = engine.wait_for_start
    upstream_delay = engine.delay

    def state(task_id, status, message, **fields):
        task = upstream_state(task_id, status, message, **fields)
        observer.observe(observer.state, task, status, fields, message)
        return task

    def factory():
        adapter = make_adapter()
        run = observer.active
        if run and not run.final:
            for method, stage in _ADAPTER_STAGES.items():
                observer.observe(observer.wrap_stage, adapter, method, stage, run)
            if run.mode == "purchase":
                observer.observe(observer.attach_submit, adapter, run)
                if run.submission_mode == "page":
                    observer.observe(observer.capture_response_samples, adapter, run)
        return adapter

    async def observed_wait(*args, **kwargs):
        run = observer.active
        if run and not run.final and run.task_id == engine.task_id:
            with observer.stage(run, "wait_for_start"):
                return await upstream_wait(*args, **kwargs)
        return await upstream_wait(*args, **kwargs)

    async def observed_delay(seconds):
        run = observer.active
        # wait_for_start performs repeated short sleeps internally. Record only the
        # other engine.delay call, which is the backoff between checkout attempts.
        if run and not run.final and run.task_id == engine.task_id and _PARENT.get() is None:
            with observer.stage(run, "retry_wait"):
                return await upstream_delay(seconds)
        return await upstream_delay(seconds)

    async def observed_run(task_id, config):
        run = observer.active
        try:
            return await upstream_run(task_id, config)
        except BaseException as exc:
            if run and run.task_id == task_id:
                status = "interrupted" if isinstance(exc, asyncio.CancelledError) else "exception"
                if run.final:
                    observer.observe(run.record, "cleanup_exception", status=status)
                else:
                    observer.observe(run.record, "final", status=status, outcome=None)
                    run.final = True
            raise

    engine.state, engine.run, engine.adapter_factory = state, observed_run, factory
    engine.wait_for_start = observed_wait
    engine.delay = observed_delay
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with original_lifespan(application) as resources:
                yield resources
        finally:
            journal.close()

    app.router.lifespan_context = lifespan
    return journal
