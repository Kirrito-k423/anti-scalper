"""在原白条任务提交后低频补查京东订单，每次只读取一次。"""

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import datetime

from assistant.models import CHINA, NeedsHuman, Status
from assistant.protection import check_access
from baitiao_config import BaitiaoTaskConfig

LOG = logging.getLogger(__name__)
FIRST_DELAY = 30
INTERVALS = (90, 240, 0)
MAX_AGE = 1800
TRANSIENT = (
    "京东订单列表暂未显示", "尚未在订单列表确认本次白条订单", "已找到符合条件的新增订单",
    "京东订单页面尚未成功加载", "订单列表尚未显示", "拆单组尚未显示", "无法读取订单列表",
)
RANK = {"unknown": 0, "order_verified": 1, "pending_payment": 2, "paid_verified": 3}


def retryable(message):
    return any(fragment in message for fragment in TRANSIENT)


class CreditFollowup:
    def __init__(self, app, make_adapter, now=None):
        self.store, self.engine = app.state.store, app.state.engine
        self.browser, self.make_adapter = app.state.browser, make_adapter
        self.now = now or (lambda: datetime.now(CHINA))
        with self.store.lock, self.store.db:
            self.store.db.execute("""CREATE TABLE IF NOT EXISTS credit_followup (
                task_id TEXT PRIMARY KEY, intent TEXT NOT NULL, attempts INTEGER NOT NULL,
                next_at REAL NOT NULL)""")

    def _eligible(self, task, now):
        if (task["config"].get("baitiao_periods") is None or not task["submit_intent"]
                or not isinstance(task["baseline"], list) or not task.get("submitted_at")
                or task["status"] not in (Status.WAITING, Status.INTERRUPTED, Status.SUCCEEDED)):
            return False
        result = task.get("result") or {}
        if result.get("settlement_state") == "paid_verified":
            return False
        if result.get("outcome") == "unknown" and not retryable(result.get("message", "")):
            return False
        try:
            age = (now - datetime.fromisoformat(task["submitted_at"])).total_seconds()
        except (TypeError, ValueError):
            return False
        return FIRST_DELAY <= age <= MAX_AGE

    def _claim(self, task, now):
        store = self.store
        with store.lock, store.db:
            # A manual stop remains effective across restarts. An explicit
            # resume afterwards permits further read-only verification.
            event = store.db.execute("""SELECT message FROM events WHERE task_id=? AND time>=?
                AND (message LIKE '已停止后续购买动作%' OR message LIKE '检测到历史提交记录%')
                ORDER BY id DESC LIMIT 1""", (task["id"], task["submitted_at"])).fetchone()
            if event and event[0].startswith("已停止"):
                return False
            row = store.db.execute("SELECT intent,attempts,next_at FROM credit_followup WHERE task_id=?",
                                   (task["id"],)).fetchone()
            attempts = 0
            if row and row[0] == task["submit_intent"]:
                attempts = row[1]
                if attempts >= len(INTERVALS) or row[2] > now:
                    return False
            store.db.execute("INSERT OR REPLACE INTO credit_followup VALUES(?,?,?,?)",
                             (task["id"], task["submit_intent"], attempts + 1, now + INTERVALS[attempts]))
            return True

    def _done(self, task):
        with self.store.lock, self.store.db:
            self.store.db.execute("UPDATE credit_followup SET attempts=? WHERE task_id=? AND intent=?",
                                  (len(INTERVALS), task["id"], task["submit_intent"]))

    async def tick(self):
        if self.engine.busy:
            return
        check_access(self.browser)
        now = self.now()
        for task in self.store.tasks():
            if self._eligible(task, now) and self._claim(task, now.timestamp()):
                await self._verify(task)
                return  # at most one list request per tick

    async def _verify(self, task):
        engine, key = self.engine, task["id"]
        original_job = engine.job
        def unchanged():
            return not engine.busy and engine.job is original_job and self.store.get(key) == task
        adapter = self.make_adapter(key)
        adapter.expected_order_id = task.get("submission_order_id")
        adapter.credit_poll_delays = (0,)
        # Defer a discovered order's durable claim until after checking that
        # the user has not deleted, resumed or otherwise changed the task.
        claim = getattr(adapter, "baitiao_on_history_order", None)
        staged = []
        if claim:
            def stage(oid):
                staged.append(oid)
                return len(staged) == 1
            adapter.baitiao_on_history_order = stage
        job = asyncio.create_task(adapter.verify(BaitiaoTaskConfig.model_validate(task["config"]),
                                                 task["baseline"], since=datetime.fromisoformat(task["submitted_at"])))
        try:
            while not job.done():
                await asyncio.wait({job}, timeout=.5)
                if not unchanged():
                    return
            result = job.result()
            check_access(self.browser)
            if not unchanged():
                return
            previous = task.get("result") or {}
            if result.outcome != "created":
                if not retryable(result.message):
                    self._done(task)
                if task["status"] != Status.SUCCEEDED and previous.get("message") != result.message:
                    engine.finish(key, result)
                return
            if (previous.get("order_id") not in (None, result.order_id)
                    or RANK.get(result.settlement_state, 0) <= RANK.get(previous.get("settlement_state"), 0)):
                return
            if staged and (staged != [result.order_id] or not claim(result.order_id)):
                self._done(task)
                return
            engine.finish(key, result)
        finally:
            if not job.done():
                job.cancel()
                with suppress(asyncio.CancelledError):
                    await job
            if hasattr(adapter, "aclose"):
                await adapter.aclose()


def install_credit_followup(app, make_adapter):
    followup = CreditFollowup(app, make_adapter)
    original = app.router.lifespan_context

    async def monitor():
        while True:
            await asyncio.sleep(15)
            try:
                await followup.tick()
            except asyncio.CancelledError:
                raise
            except (NeedsHuman, OSError, ValueError, sqlite3.Error):
                LOG.debug("本轮白条补查暂缓", exc_info=False)
            except Exception:
                LOG.exception("白条补查未完成")

    @asynccontextmanager
    async def lifespan(asgi_app):
        async with original(asgi_app) as state:
            watcher = asyncio.create_task(monitor())
            try:
                yield state
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher

    app.router.lifespan_context = lifespan
