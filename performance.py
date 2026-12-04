"""本地订单时间线与只读付款核验。收银页面保持由京东控制。"""
import asyncio
from contextlib import asynccontextmanager, closing, suppress
from datetime import datetime
from decimal import Decimal
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from playwright.async_api import Error as BrowserError
from starlette.routing import Mount

from timing import PROCESS_ID, order_ref
from task_profile import STAGES, build_task_profile, payment_receipts_by_run

CHINA = ZoneInfo("Asia/Shanghai")
LOGGER = logging.getLogger(__name__)
ORDER_EVENTS = {"order_matched", "order_matched_on_recovery"}


def detail_order_id(url):
    """只接受工作台浏览器中单一订单的京东详情页。"""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in {"details.jd.com", "order.jd.com"}:
        return None
    if not re.fullmatch(r"/(?:(?:normal|virtual|order)/)?(?:item|orderDetail|detail)\.action", parts.path):
        return None
    ids = [v for key, values in parse_qs(parts.query).items() if key.lower() == "orderid" for v in values]
    if len(ids) == 1 and re.fullmatch(r"[0-9]{8,24}", ids[0]):
        return ids[0]
    return None


def paid_evidence(text, order_id, cents):
    """要求同一详情页同时具有唯一订单编号、付款证据和一致的订单级实付金额。"""
    lines = text.replace("\xa0", " ").replace("\r", "")
    ids = re.findall(r"(?m)^\s*订单(?:编号|号)\s*[:：]?\s*([0-9]{8,24})\s*$", lines)
    if set(ids) != {order_id}:
        return None
    amounts = re.findall(r"(?m)^\s*(?:订单实付金额|实付金额|实付款|实际支付金额)\s*[:：]?\s*[¥￥]?\s*([0-9]+(?:\.[0-9]{1,2})?)\s*元?\s*$", lines)
    if {Decimal(a) * 100 for a in amounts} != {cents}:
        return None
    if re.search(r"(?m)^\s*(?:支付状态\s*[:：]?\s*)?(?:待付款|待支付|未支付|未付款|付款失败|支付失败|已取消)\s*$", lines):
        return None
    paid = re.search(r"(?m)^\s*(?:(?:订单状态|支付状态|付款状态)\s*[:：]?\s*)?(?:已付款|已支付|付款成功|支付成功)\s*$", lines)
    stamps = re.findall(r"(?m)^\s*(?:付款时间|支付时间)\s*[:：]?\s*(\d{4}[-/]\d{2}[-/]\d{2}\s+\d{2}:\d{2}:\d{2})\s*$", lines)
    if len(set(stamps)) > 1:
        return None
    merchant_time = None
    if stamps:
        try:
            merchant_time = datetime.fromisoformat(stamps[0].replace("/", "-")).replace(tzinfo=CHINA)
        except ValueError:
            return None
    if not paid and not merchant_time:
        return None
    return {"merchant_paid_at": merchant_time.isoformat() if merchant_time else None}


def read_runs(data, task_id=None):
    runs = {}
    path = data / "timing.jsonl"
    if not path.exists():
        return runs
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if task_id is not None and task_id not in line:
                continue
            try:
                event = json.loads(line)
                if (all(isinstance(event[key], str) for key in ("run_id", "task_id", "event", "at", "sku"))
                        and (task_id is None or event["task_id"] == task_id)):
                    runs.setdefault(event["run_id"], []).append(event)
            except (ValueError, KeyError, TypeError):
                continue
    return runs


def duration_ms(begin, end):
    if not begin or not end or not begin.get("process_id") or begin["process_id"] != end.get("process_id"):
        return None
    a, b = begin.get("monotonic_ns"), end.get("monotonic_ns")
    if isinstance(a, int) and isinstance(b, int) and b >= a:
        return round((b - a) / 1_000_000, 3)
    return None


def receipt_db(data):
    db = sqlite3.connect(data / "payment_evidence.sqlite", timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS receipts (
        task_id TEXT, order_ref TEXT, at TEXT, process_id TEXT, monotonic_ns INTEGER,
        merchant_paid_at TEXT, PRIMARY KEY (task_id, order_ref))""")
    return db


def receipts(data):
    if not (data / "payment_evidence.sqlite").is_file():
        return {}
    with closing(receipt_db(data)) as db:
        return {(row["task_id"], row["order_ref"]): dict(row) for row in db.execute("SELECT * FROM receipts")}


def save_receipt(data, task_id, ref, merchant_paid_at, observed_ns, observed_at):
    with closing(receipt_db(data)) as db, db:
        db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                   (task_id, ref, observed_at, PROCESS_ID, observed_ns, merchant_paid_at))


def summarize(events, saved, *, linked=None):
    first = events[0]
    by_type = {e["event"]: e for e in events}
    order = by_type.get("order_matched", {})
    match = order or by_type.get("order_matched_on_recovery", {})
    if linked is None:
        linked = payment_receipts_by_run({first["run_id"]: events}, saved)
    paid = linked.get(first["run_id"], {})
    submitted = by_type.get("dispatch_ready", {})
    final = by_type.get("final", {})
    pending_status = "running" if first.get("process_id") == PROCESS_ID else "unknown"
    submit_to_paid = duration_ms(submitted, paid)
    stages = []
    for event in events:
        row = {k: event.get(k) for k in ("event", "at", "elapsed_ms")}
        if event["event"] in {"stage_begin", "stage_end"}:
            name = STAGES.get(event.get("stage"), STAGES["unclassified"])[0]
            row["label"] = name + ("开始" if event["event"] == "stage_begin" else "结束")
        stages.append(row)
    if paid:
        stages.append({"event": "payment_observed", "at": paid["at"], "elapsed_ms": duration_ms(first, paid)})
    return {
        "task_id": first["task_id"], "run_id": first["run_id"], "sku": first.get("sku"),
        "scheduled_at": first.get("scheduled_at"), "started_at": first.get("at"), "mode": first.get("mode"),
        "platform": first.get("platform"), "python_version": first.get("python_version"),
        "submitted_at": submitted.get("at"), "order_at": order.get("at"), "finished_at": final.get("at"),
        "paid_observed_at": paid.get("at"), "merchant_paid_at": paid.get("merchant_paid_at"),
        "submit_to_order_ms": duration_ms(submitted, order), "sale_to_order_ms": order.get("sale_offset_ms"),
        "run_to_order_ms": duration_ms(first, order), "run_to_paid_ms": duration_ms(first, paid),
        "submit_to_paid_ms": submit_to_paid, "paid_duration_clock": "monotonic" if submit_to_paid is not None else None,
        "status": "paid_verified" if paid else final.get("status", pending_status),
        "can_verify_payment": bool(match.get("order_ref") and not paid), "events": stages,
    }


async def verify_open_detail(app, data, events, pages):
    match = next((e for e in reversed(events) if e["event"] in ORDER_EVENTS), {})
    task = app.state.store.get(events[0]["task_id"])
    result = (task or {}).get("result") or {}
    oid, total = result.get("order_id"), result.get("total_cents")
    if (not oid or not isinstance(total, int) or result.get("outcome") != "created"
            or result.get("sku") != events[0].get("sku") or match.get("order_ref") != order_ref(events[0]["task_id"], oid)):
        return False
    for page in pages:
        if detail_order_id(page.url) != oid:
            continue
        try:
            text = await page.locator("body").inner_text(timeout=1000)
        except BrowserError:
            continue
        evidence = paid_evidence(text, oid, total)
        if evidence is not None and detail_order_id(page.url) == oid:
            save_receipt(data, task["id"], match["order_ref"], evidence["merchant_paid_at"],
                         time.monotonic_ns(), datetime.now(CHINA).isoformat(timespec="milliseconds"))
            return True
    return False


def install_performance(app, data_dir):
    data = Path(data_dir)
    router = APIRouter()

    def detail_pages():
        context = app.state.browser.context
        return [p for p in context.pages if not p.is_closed() and detail_order_id(p.url)] if context else []

    @router.get("/performance")
    async def page():
        return FileResponse(Path(__file__).with_name("performance.html"), headers={"Cache-Control": "no-store"})

    @router.get("/api/performance")
    async def performance():
        recorded = receipts(data)
        runs = read_runs(data)
        linked = payment_receipts_by_run(runs, recorded)
        return {"runs": [summarize(events, recorded, linked=linked) for events in reversed(runs.values())]}

    @router.get("/api/tasks/{task_id}/performance")
    def task_performance(task_id: str):
        # A read-only WAL snapshot avoids holding the engine's Python lock
        # while scanning history. Store.events() only exposes the last 300 rows.
        uri = (data / "assistant.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute("SELECT id,status,config,message FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "找不到这个任务")
            task = dict(row)
            task["config"] = json.loads(task["config"])
            logs = list(db.execute(
                "SELECT id, time, message FROM events WHERE task_id=? ORDER BY id", (task_id,)))
        return build_task_profile(task, logs, read_runs(data, task_id), receipts(data), PROCESS_ID)

    @router.post("/api/performance/{run_id}/verify-payment")
    async def verify(run_id: str):
        runs = read_runs(data)
        events = runs.get(run_id)
        if not events:
            raise HTTPException(404, "找不到这次运行")
        recorded = receipts(data)
        if summarize(events, recorded, linked=payment_receipts_by_run(runs, recorded))["paid_observed_at"]:
            return {"message": "已核验这笔订单，保留首次观测时间。"}
        if await verify_open_detail(app, data, events, detail_pages()):
            return {"message": "已核对订单编号、实付金额及付款状态，首次观测时间已记录。"}
        raise HTTPException(409, "请在工作台的京东浏览器打开同一订单详情，确认页面显示订单编号、实付金额及付款结果。")

    # 上游在末尾以 / 挂载静态前端。新增路由需要排在该挂载之前。
    mount = next(r for r in app.router.routes if isinstance(r, Mount) and r.path == "")
    app.router.routes.remove(mount)
    app.include_router(router)
    app.router.routes.append(mount)

    async def observe():
        while True:
            await asyncio.sleep(1)
            try:
                pages = detail_pages()
                if not pages:
                    continue
                recorded = receipts(data)
                for events in read_runs(data).values():
                    if summarize(events, recorded)["can_verify_payment"]:
                        await verify_open_detail(app, data, events, pages)
            except (OSError, ValueError, sqlite3.Error, BrowserError):
                LOGGER.debug("本轮付款核验未完成", exc_info=False)

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(asgi_app):
        async with original_lifespan(asgi_app) as state:
            watcher = asyncio.create_task(observe())
            try:
                yield state
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher
    app.router.lifespan_context = lifespan
