"""保留旧提交记录，并支持用户显式结束一次结果未知的购买尝试。"""

import asyncio
import json
import re

from fastapi import APIRouter, HTTPException
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from assistant.models import ACTIVE, Status, now_iso
from baitiao_config import BaitiaoTaskConfig


class RearmRequest(BaseModel):
    submit_intent: str = Field(min_length=1, max_length=120, strict=True)


def _unsubmitted_quote(data, task):
    result = task["result"] or {}
    if (not task["submit_intent"] or task["status"] not in (Status.WAITING, Status.INTERRUPTED, Status.FAILED, Status.STOPPED)
            or any((task["submission_order_id"], task["payment_order_id"], task["payment_entered_at"],
                    result.get("order_id"), result.get("payment_entered"), result.get("paid_observed_at")))
            or result.get("outcome") not in (None, "unknown", "failed")
            or result.get("settlement_state") not in (None, "unknown")
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task["id"])):
        return None
    try:
        config = BaitiaoTaskConfig.model_validate(task["config"])
        receipt = data / "baitiao-terms" / (task["id"] + ".json")
        quote = json.loads(receipt.read_text(encoding="utf-8"))
        if not isinstance(quote, dict):
            return None
        total, periods, amounts = quote["total"], quote["periods"], quote["installments"]
        if (quote["dispatch_state"] == "prepared" and quote["intent"] == task["submit_intent"]
                and quote["sku"] == config.product.sku and type(periods) is int and periods == config.baitiao_periods
                and type(total) is int and config.price_allowed(total)
                and type(quote["fee_cents"]) is int and quote["fee_cents"] == 0
                and type(quote["discount_cents"]) is int and quote["discount_cents"] >= 0
                and isinstance(amounts, list) and len(amounts) == periods
                and all(type(x) is int and x > 0 for x in amounts) and sum(amounts) == total):
            return quote
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _unknown(task):
    result = task["result"] or {}
    return bool(task["submit_intent"]) and result.get("outcome") in (None, "unknown")


def _releasable(task):
    return (_unknown(task) and task["status"] != Status.SUCCEEDED
            and not any((task["submission_order_id"], task["payment_order_id"],
                         (task["result"] or {}).get("order_id"))))


def _install_archive_store(store):
    with store.lock, store.db:
        store.db.execute("""CREATE TABLE IF NOT EXISTS task_archive_releases (
            task_id TEXT PRIMARY KEY, intent TEXT NOT NULL, deleted_at TEXT NOT NULL)""")

    def unresolved(sku, exclude_id):
        with store.lock:
            rows = store.db.execute("""SELECT t.*, r.task_id AS released FROM tasks AS t
                LEFT JOIN task_archive_releases AS r ON
                    (r.task_id=t.id AND r.intent=t.submit_intent AND r.deleted_at=t.deleted_at)
                WHERE t.submit_intent IS NOT NULL AND t.id!=?""", (exclude_id,))
            for row in rows:
                task = store.decode(row)
                released = task.pop("released")
                if task["config"]["product"]["sku"] != sku or not _unknown(task):
                    continue
                if not released or not _releasable(task):
                    return task
        return None

    store.unresolved_submission = unresolved

    def archive(task_id, expected_intent):
        with store.lock, store.db:
            task = store.get(task_id, include_deleted=True)
            if task["deleted_at"]:
                return bool(store.db.execute("""SELECT 1 FROM task_archive_releases
                    WHERE task_id=? AND intent=? AND deleted_at=?""",
                    (task_id, task["submit_intent"], task["deleted_at"])).fetchone()) and _releasable(task)
            if expected_intent and task["submit_intent"] != expected_intent:
                raise HTTPException(409, "任务的提交记录已变化，请刷新后重新删除")
            stamp = now_iso()
            release = bool(expected_intent and _releasable(task))
            store.db.execute("UPDATE tasks SET deleted_at=? WHERE id=?", (stamp, task_id))
            if release:
                store.db.execute("INSERT OR REPLACE INTO task_archive_releases VALUES (?,?,?)",
                                 (task_id, expected_intent, stamp))
                store.db.execute("INSERT INTO events(task_id,time,level,message) VALUES(?,?,?,?)",
                                 (task_id, stamp, "info", "已归档此次提交，允许另行启用同商品的新任务"))
            else:
                store.db.execute("DELETE FROM task_archive_releases WHERE task_id=?", (task_id,))
            return release

    return archive


async def _drain(engine, task_id):
    """Only verification may be interrupted after a durable submission intent."""
    if not engine.busy or engine.task_id != task_id:
        return
    job = engine.job
    await engine.stop(task_id)
    deadline = asyncio.get_running_loop().time() + 30
    while not job.done():
        task = engine.store.get(task_id)
        if task and task["submit_intent"] and task["status"] in (Status.PREPARING, Status.VERIFYING):
            # The original run has passed submit/enter_payment/lock_order. A
            # recovery with an existing intent also enters verify directly.
            if not job.cancelling():
                job.cancel()
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise HTTPException(409, "本次提交仍在结束，请等提交动作完成后再删除")
        await asyncio.wait({job}, timeout=min(.25, remaining))
    if engine.busy and engine.task_id == task_id:
        raise HTTPException(409, "任务已再次启动，请重新删除")
    task = engine.store.get(task_id)
    if task and task["status"] in ACTIVE:
        status = Status.WAITING if task["submit_intent"] else Status.STOPPED
        engine.state(task_id, status, "已停止此次任务")


def install_task_archive(app):
    store, engine = app.state.store, app.state.engine
    archive = _install_archive_store(store)
    start_task = engine.start

    def start(task_id, resume=False):
        try:
            return start_task(task_id, resume=resume)
        except ValueError as exc:
            if not str(exc).startswith("该商品存在未核验的提交记录"):
                raise
            task = store.get(task_id)
            old = store.unresolved_submission(task["config"]["product"]["sku"], task_id)
            if not old:
                raise
            location = "请在「已删除任务」还原该任务，再" if old["deleted_at"] else "请在之前的任务中"
            action = ("删除并确认允许同款新任务，或继续核验原订单" if _releasable(old)
                      else "核验已取得的订单号")
            raise ValueError(f"已有同商品的提交结果未确认。{location}{action}。") from None

    engine.start = start
    router = APIRouter()
    delete_lock = asyncio.Lock()

    def current_task(task_id):
        task = store.get(task_id)
        if task is None:
            raise HTTPException(404, "任务不存在")
        return task

    @router.get("/api/tasks/{task_id}/rearm-unsubmitted")
    async def can_rearm(task_id: str):
        task = current_task(task_id)
        available = not (engine.busy and engine.task_id == task_id)
        return {"eligible": available and _unsubmitted_quote(app.state.browser.data, task) is not None}

    @router.post("/api/tasks/{task_id}/rearm-unsubmitted")
    async def rearm(task_id: str, body: RearmRequest):
        # No await between checking the engine, reading the atomically replaced
        # dispatch journal and committing the new draft. The submitting worker
        # is always joined before a task can become eligible.
        with store.lock, store.db:
            task = current_task(task_id)
            if engine.busy and engine.task_id == task_id:
                raise HTTPException(409, "此次任务仍在运行")
            if task["status"] == Status.DRAFT and not task["submit_intent"]:
                last = store.db.execute("SELECT snapshot FROM task_resets WHERE task_id=? ORDER BY id DESC LIMIT 1",
                                        (task_id,)).fetchone()
                if last and json.loads(last[0]).get("unsubmitted_quote", {}).get("intent") == body.submit_intent:
                    return task
            quote = _unsubmitted_quote(app.state.browser.data, task)
            if body.submit_intent != task["submit_intent"] or quote is None:
                raise HTTPException(409, "仅能恢复已确认停在提交点击前的原尝试")
            stamp = now_iso()
            snapshot = dict(task, unsubmitted_quote=quote)
            store.db.execute("INSERT INTO task_resets(task_id,time,snapshot) VALUES(?,?,?)",
                             (task_id, stamp, json.dumps(snapshot, ensure_ascii=False)))
            message = "上次尝试在点击前停止，已恢复草稿，可修改场次后启用"
            store.db.execute("""UPDATE tasks SET status=?, message=?, updated_at=?, result=NULL, submit_intent=NULL,
                submitted_at=NULL, baseline=NULL, screenshot=NULL, payment_entered_at=NULL, payment_order_id=NULL,
                submission_order_id=NULL WHERE id=?""", (Status.DRAFT, message, stamp, task_id))
            cursor = store.db.execute("INSERT INTO events(task_id,time,level,message) VALUES(?,?,?,?)",
                                      (task_id, stamp, "info", message))
            event = dict(store.db.execute("SELECT * FROM events WHERE id=?", (cursor.lastrowid,)).fetchone())
            updated = store.get(task_id)
        engine.emit({"type": "task", "task": updated})
        engine.emit({"type": "log", "event": event})
        return updated

    @router.delete("/api/tasks/{task_id}")
    async def remove(task_id: str, release_attempt: bool = False):
        async with delete_lock:
            task = store.get(task_id, include_deleted=True)
            if task is None:
                raise HTTPException(404, "任务不存在")
            if not task["deleted_at"]:
                await _drain(engine, task_id)
            expected = task["submit_intent"] if release_attempt and _releasable(task) else None
            released = archive(task_id, expected)
            if not task["deleted_at"]:
                engine.emit({"type": "deleted", "task_id": task_id})
            return {"ok": True, "released": released}

    routes = app.router.routes
    index = next(i for i, route in enumerate(routes)
                 if isinstance(route, APIRoute) and route.path == "/api/tasks/{task_id}" and "DELETE" in route.methods)
    routes[index:index+1] = router.routes
