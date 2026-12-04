"""按运行还原互斥的阶段区间；旁路 HTTP 观测只作为独立证据。"""

from datetime import datetime, timedelta
from math import isfinite
import re


START_MESSAGE = "正在检查京东会话、商品与预约资格"
TERMINAL = {"failed", "stopped", "interrupted", "waiting_human", "succeeded", "exception"}
# 这里的“前置”指可在开售前通过正常页面准备。最终价格、资格、配送和库存仍随结算页变化。
PRE = "可在开售前准备，具体取决于平台当时开放的页面。"
NOW = "需要当前页面或本次订单的结果。"
UNKNOWN = "现有边界未进一步拆分这段工作。"
WAIT = "定时等待单列，不计入可优化的页面操作。"
STAGES = {
    "prepare": ("会话与商品准备", "movable", PRE),
    "reserve": ("确认预约", "movable", PRE),
    "baseline": ("记录现有订单", "movable", PRE),
    "prepare_cart": ("准备购物车", "movable", PRE),
    "prepare_checkout": ("提前准备结算页", "movable", PRE),
    "wait_for_start": ("等待计划时刻", "wait", WAIT),
    "retry_wait": ("等待下一次页面检查", "wait", "页面尚未就绪，引擎在下一次检查前等待。"),
    "checkout": ("开售后检查结算", "required", NOW),
    "submit": ("执行提交调用", "required", NOW),
    "enter_payment": ("确认收银台", "required", NOW),
    "lock_order": ("退出收银台并保留订单", "required", NOW),
    "verify": ("核对订单", "required", NOW),
    "refresh_cart": ("刷新购物车", "required", "刷新后才可确认当时可选状态。"),
    "cart_settle_button": ("定位结算入口", "required", NOW),
    "read_checkout": ("读取结算页", "required", NOW),
    "recheck_checkout": ("提交前复核结算页", "required", NOW),
    "ensure_manual_payment": ("选择付款方式", "required", NOW),
    "baitiao_terms": ("核对白条期数和服务费", "required", "可以提前读取方案，提交前仍须核对当时的期数、费用与应付总额。"),
    "check_manual_payment": ("核对付款方式", "required", NOW),
    "exit_payment_dialog": ("退出付款弹窗", "required", NOW),
    "read_orders": ("读取订单列表", "required", NOW),
    "locate_cart_item": ("定位购物车商品", "required", NOW),
    "check_fields": ("核对结算字段", "required", NOW),
    "locate_submit": ("定位提交入口", "required", NOW),
    "unchecked_verify": ("读取本次返回的订单号", "required", "本次跳过了商品、数量、地址和金额核对。"),
    "unchecked_checkout": ("检查当前提交入口", "required", "本次未执行商品或金额核对。"),
    "before_window": ("准备及等待开售", "unknown", UNKNOWN),
    "final_checks": ("提交前的页面检查", "required", NOW),
    "after_click": ("发起页面提交", "required", "此处记录浏览器调用时间。请求响应可能与后续页面操作重叠。"),
    "post_cashier": ("处理收银台并核对订单", "required", NOW),
    "payment_observation": ("等待付款结果可见", "required", "包含人工付款和本机发现该详情页的等待。"),
    "parallel": ("并行操作", "unknown", "多个操作在此期间并行，按实际经过时间计一次。"),
    "unclassified": ("未细分区间", "unknown", UNKNOWN),
}


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo is not None else None
    except ValueError:
        return None


def _ms(start, stop):
    return round((stop - start).total_seconds() * 1000, 3) if start and stop else None


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _phase(phases, stage, start, stop, sale, clock, parent=None, outcome=None):
    if stop <= start:
        return
    label, placement, note = STAGES.get(stage, STAGES["unclassified"])
    if parent in {"prepare_cart", "baseline", "prepare_checkout", "prepare"} and stage in STAGES:
        placement, note = "movable", PRE
    bounds = [start, stop]
    if placement == "movable" and sale is not None and start < sale < stop:
        bounds.insert(1, sale)
    for a, b in zip(bounds, bounds[1:]):
        positioned = placement == "movable" and sale is not None and b <= sale
        place = "prepared" if positioned else placement
        if (phases and phases[-1]["id"] == stage and phases[-1]["placement"] == place
                and phases[-1].get("stage_outcome") == outcome and phases[-1]["end_ms"] == a):
            row = phases[-1]
            row["end_ms"], row["duration_ms"] = b, round(b - row["start_ms"], 3)
        else:
            phases.append({"id": stage, "label": label, "start_ms": a, "end_ms": b,
                           "duration_ms": round(b - a, 3), "clock": clock, "placement": place, "stage_outcome": outcome,
                           "note": "这个区间已在计划开售前执行。" if positioned else note})


def _base(run_id, mode, status, source, clock, started, scheduled, sale_offset):
    return {"run_id": run_id, "mode": mode, "status": status, "source": source, "clock": clock,
            "started_at": started, "scheduled_at": scheduled, "sale_offset_ms": sale_offset,
            "duration_ms": None, "measured_ms": 0, "phases": [], "observations": [], "notes": [],
            "open_phase": None}


def _checked_stage(stage, profile):
    if profile.get("check_mode") == "unchecked" and stage in {"checkout", "verify"}:
        return "unchecked_" + stage
    return stage


def _observe(profile, label, value, note, start=None):
    if _number(value) and value >= 0:
        row = {"label": label, "value_ms": value, "note": note}
        if _number(start) and start >= 0:
            row.update(start_ms=start, end_ms=round(start + value, 3))
        profile["observations"].append(row)


def _http(profile, headers, body, start):
    _observe(profile, "请求到响应头", headers, "从观察到本次提交请求开始累计，可能与页面操作重叠。", start)
    _observe(profile, "请求到取证结束", body, "与响应头共用同一请求起点，已包含等候响应头的时间。", start)
    if _number(headers) and _number(body) and body >= headers >= 0:
        _observe(profile, "响应头后继续取证", body - headers, "两个累计观测的差值，包含读取响应和处理结果。",
                 round(start + headers, 3) if _number(start) and start >= 0 else None)


def _observations(profile, events, logs):
    checkout, submit, samples = [], [], []
    for event in events:
        if _number(event.get("engine_checkout_ms")):
            checkout.append(event["engine_checkout_ms"])
        if _number(event.get("engine_submit_ms")):
            submit.append(event["engine_submit_ms"])
        if event.get("event") == "http_response_sample":
            samples.append((event.get("headers_ms"), event.get("body_ms"), event.get("request_elapsed_ms")))
    messages = [row["message"] for row in logs]
    if not checkout:
        checkout = [int(m[1]) for text in messages if (m := re.search(r"本次结算检查 (\d+) 毫秒", text))]
    if not submit:
        submit = [int(m[1]) for text in messages if (m := re.search(r"(?:含提交前复核|页面操作耗时) (\d+) 毫秒", text))]
    if not samples:
        samples = [(int(m[1]), int(m[2]), None) for text in messages
                   if (m := re.search(r"响应头 (\d+) 毫秒，取证 (\d+) 毫秒", text))]
    for value in checkout:
        _observe(profile, "引擎记录的本次结算检查", value, "引擎单独测量的调用耗时，可能已包含在图中。")
    for value in submit:
        _observe(profile, "引擎记录的提交调用", value, "包含浏览器端调用，与请求探针并行。")
    for headers, body, start in samples:
        _http(profile, headers, body, start)


def payment_receipts_by_run(runs, saved):
    """Link verified receipts to the exact order seen by each run, including recovery."""
    paid = {}
    purchases = {}
    fallback = {}
    for run_id, events in runs.items():
        if not events:
            continue
        head = events[0]
        matched = {e["order_ref"] for e in events if e.get("order_ref")
                   and e["event"] in ("order_matched", "order_matched_on_recovery")}
        if len(matched) == 1:
            receipt = saved.get((head["task_id"], next(iter(matched))))
            if receipt:
                paid[run_id] = receipt
        if head.get("mode") != "purchase":
            continue
        # Two purchase attempts can share a task after a rearm. Claim all IDs
        # seen on either attempt so a duplicate candidate cannot pay both.
        candidates = {e["order_ref"] for e in events if e["event"] == "order_candidate" and e.get("order_ref")}
        for ref in candidates | matched:
            purchases.setdefault((head["task_id"], ref), set()).add(run_id)
        if matched or len(candidates) != 1 or any(e.get("signal") == "conflict" for e in events):
            continue
        ready = next((i for i, e in enumerate(events) if e["event"] == "dispatch_ready"), None)
        if ready is not None and any(e["event"] == "order_candidate" and e.get("order_ref")
                                     for e in events[ready + 1:]):
            fallback[run_id] = ((head["task_id"], next(iter(candidates))), events[ready])
    for run_id, (key, dispatch) in fallback.items():
        receipt = saved.get(key)
        if purchases[key] != {run_id} or not receipt:
            continue
        if receipt.get("process_id") and receipt["process_id"] == dispatch.get("process_id"):
            start, end = dispatch.get("monotonic_ns"), receipt.get("monotonic_ns")
            if type(start) is not int or type(end) is not int:
                continue
        else:
            start, end = _date(dispatch.get("at")), _date(receipt.get("at"))
        if start is not None and end is not None and end >= start:
            paid[run_id] = receipt
    return paid


def _timed(events, logs, task_status, latest, paid, process_id):
    first = next((e for e in events if e["event"] == "start"), None)
    head = first or events[0]
    stamp, scheduled = _date(head["at"]), _date(head.get("scheduled_at"))
    mode = head.get("mode", "purchase")
    same_clock = first and first.get("process_id") and isinstance(first.get("monotonic_ns"), int)
    rows = []
    if same_clock:
        for e in events:
            tick = e.get("monotonic_ns")
            if e.get("process_id") == first["process_id"] and isinstance(tick, int) and tick >= first["monotonic_ns"]:
                rows.append((round((tick - first["monotonic_ns"]) / 1_000_000, 3), e))
        rows.sort(key=lambda item: item[0])
    # At execution_window the engine re-anchors scheduled time to the monotonic clock.
    sale = next((round(x - e["sale_offset_ms"], 3) for x, e in rows
                 if e["event"] == "execution_window" and _number(e.get("sale_offset_ms"))), None)
    if sale is None and mode == "purchase" and first:
        sale = _ms(stamp, scheduled)
    final = next(((x, e) for x, e in rows if e["event"] == "final"), None)
    status = final[1].get("status", "unknown") if final else (
        task_status if latest and (head.get("process_id") == process_id or task_status in TERMINAL) else "unknown")
    profile = _base(head["run_id"], mode, status, "timing", "monotonic" if same_clock else "unknown",
                    first and first["at"], head.get("scheduled_at"), sale)
    profile["check_mode"] = head.get("check_mode", "normal")
    profile["submission_mode"] = head.get("submission_mode", "page")
    if profile["check_mode"] == "unchecked":
        profile["notes"].append("本次跳过条件核对。返回订单号和进入收银台都无法证明商品或付款结果。")
    _observations(profile, events, logs)
    if not rows:
        profile["notes"].append("本次缺少同一进程的开始时标，无法还原各阶段耗时。")
        return profile
    # Keep async network diagnostics out of the primary running timeline.
    points = [(x, e) for x, e in rows if e["event"] not in
              {"http_response_sample", "order_candidate", "cleanup_exception"} and (not final or x <= final[0])]
    if not points:
        return profile
    open_spans = {}
    outcomes = {e.get("span_id"): e.get("stage_outcome") for _, e in points if e["event"] == "stage_end"}
    fallback = "before_window" if mode == "purchase" else "verify"
    fine = any(e["event"] == "stage_begin" for _, e in points)
    previous = 0.0
    for at, event in points:
        stage, parent, outcome = ("unclassified" if fine else fallback), None, None
        if open_spans:
            parents = {s.get("parent_span_id") for s in open_spans.values()}
            leaves = [key for key in open_spans if key not in parents]
            if len(leaves) == 1:
                leaf = open_spans[leaves[0]]
                stage = leaf.get("stage", "unclassified")
                outcome = outcomes.get(leaves[0])
                root = next((s for s in open_spans.values() if s.get("parent_span_id") not in open_spans), leaf)
                parent = root.get("stage") if root is not leaf else None
            else:
                stage = "parallel"
        _phase(profile["phases"], _checked_stage(stage, profile), previous, at, sale, "monotonic", parent, outcome)
        kind, span = event["event"], event.get("span_id")
        if kind == "stage_begin" and span is not None:
            open_spans[span] = event
        elif kind == "stage_end":
            open_spans.pop(span, None)
        fallback = {"execution_window": "checkout", "submit_intent": "final_checks", "submit_call": "final_checks",
                    "dispatch_ready": "after_click", "submit_returned": "enter_payment", "submit_exception": "enter_payment",
                    "cashier_entered": "post_cashier", "order_matched": "unclassified"}.get(kind, fallback)
        previous = at
    if final:
        profile["duration_ms"] = final[0]
    elif open_spans and status not in TERMINAL and head.get("process_id") == process_id:
        stage = _checked_stage(next(reversed(open_spans.values())).get("stage"), profile)
        profile["open_phase"] = STAGES.get(stage, STAGES["unclassified"])[0]
    if not final:
        profile["notes"].append("本次缺少结束时标，图截止到最后一个已记录的事件。")
    if not fine:
        profile["notes"].append("此版本只记录阶段边界，准备、等待和页面细项无法完全拆分。")
    if paid:
        profile["status"] = "paid_verified"
        if final and paid.get("process_id") == first["process_id"] and isinstance(paid.get("monotonic_ns"), int):
            end = round((paid["monotonic_ns"] - first["monotonic_ns"]) / 1_000_000, 3)
            if end >= final[0]:
                _phase(profile["phases"], "payment_observation", final[0], end, sale, "monotonic")
                profile["duration_ms"] = end
        else:
            profile["notes"].append("同一订单已核实付款。付款观测与运行缺少共同计时边界。")
    profile["measured_ms"] = round(sum(p["duration_ms"] for p in profile["phases"]), 3)
    return profile


def _legacy_marker(message):
    if message.startswith(("正在准备购物车入口", "正在将精确规格加入购物车")):
        return "prepare_cart"
    if message.startswith(("无需条件核对模式：等待", "开抢提醒已设置，已在购物车等待",
                           "无需预约，已在购物车等待", "预约已确认，已在购物车等待",
                           "结算页已准备", "结算页核验已完成", "提前准备尚未就绪")):
        return "wait_for_start"
    if message.startswith("正在提前"):
        return "prepare_checkout"
    if message.startswith(("已到设定时间", "已到实际抢购开始时间")):
        return "checkout"
    if "本次结算检查 " in message and message.endswith("正在提交一次订单"):
        return "submit"
    if message.startswith("提交动作结束"):
        return "enter_payment"
    if message.startswith("已进入付款界面，正在锁单"):
        return "lock_order"
    if message.startswith(("正在读取本次页面提交", "正在查看订单号", "检测到历史提交记录")):
        return "verify"
    if message.startswith("商品需要预约，正在"):
        return "reserve"
    return None


def _final_status(message):
    if message.startswith("抢购成功，锁单成功"):
        return "succeeded"
    if message.startswith(("已创建订单 ", "页面操作或网络请求失败", "已停止后续购买，请核对本次订单")):
        return "waiting_human"
    if message.startswith("本场次尝试窗口结束"):
        return "failed"
    if message == "任务已停止，未提交订单":
        return "stopped"
    return None


def _legacy(logs, task, latest):
    start = logs[0]
    t0 = _date(start["time"])
    mode = "reconcile" if any(r["message"].startswith("检测到历史提交记录") for r in logs) else "purchase"
    schedule = None
    for row in logs:
        match = re.match(r"实际抢购区间 (\S+) 至 .*?提前 (\d+) 毫秒", row["message"])
        if match and (effective := _date(match[1])):
            schedule = effective + timedelta(milliseconds=int(match[2]))
            break
    if schedule is None and latest and task["status"] != "draft":
        schedule = _date((task.get("config") or {}).get("scheduled_at"))
    status = task["status"] if latest else "unknown"
    sale = _ms(t0, schedule) if mode == "purchase" else None
    p = _base(f"legacy-{start['id']}", mode, status, "legacy", "wall", start["time"],
              schedule and schedule.isoformat(), sale)
    p["check_mode"] = ("unchecked" if any("无需条件核对模式已开启" in r["message"] for r in logs)
                       else "ignore_price" if any("已开启无视价格下单" in r["message"] for r in logs) else "unknown")
    p["submission_mode"] = ("page" if any(r["message"] == "本任务使用页面提交" for r in logs) else
                            "api" if any(r["message"].startswith("本任务使用 API 提交") for r in logs) else "unknown")
    if p["check_mode"] == "unchecked":
        p["notes"].append("本次跳过条件核对。终态只说明上游流程已结束，商品与付款结果仍需另行核实。")
    _observations(p, [], logs)
    p["notes"].append("按任务事件的墙钟时间分段，含引擎与日志开销。旧记录无法拆分页面内操作或恢复准确的点击时刻。")
    stamped = [(_ms(t0, _date(row["time"])), row["message"]) for row in logs]
    ticks = [tick for tick, _ in stamped if tick is not None]
    if not t0 or any(b < a for a, b in zip(ticks, ticks[1:])):
        p["clock"] = "unknown"
        p["notes"].append("历史时钟存在缺失或回拨，只列出引擎独立记录的耗时。")
        return p
    current, previous = ("verify" if mode == "reconcile" else "prepare"), 0.0
    for at, message in stamped[1:]:
        if at is None:
            continue
        boundary = _legacy_marker(message)
        end_status = _final_status(message)
        if latest and message == task.get("message") and task["status"] in TERMINAL:
            end_status = task["status"]
        if not boundary and not end_status:
            continue
        _phase(p["phases"], _checked_stage(current, p), previous, at, sale, "wall")
        previous = at
        if end_status:
            p["duration_ms"], p["status"] = at, end_status
            break
        current = boundary
    if p["duration_ms"] is None:
        p["notes"].append("缺少可归属于本次运行的终态日志，完整耗时未知。")
        if latest and status not in TERMINAL and status not in {"draft", "unknown"}:
            p["open_phase"] = STAGES[current][0]
    p["measured_ms"] = round(sum(s["duration_ms"] for s in p["phases"]), 3)
    return p


def build_task_profile(task, task_events, runs, saved, process_id):
    """按 start 日志划分运行，在可唯一配对时为结构化记录补入旧版独立观测。"""
    groups = []
    current = None
    for row in task_events:
        if row["message"] == START_MESSAGE:
            current = []
            groups.append(current)
        if row["message"].startswith(("用户确认本次未生成订单，订单列表检查通过；已重置到抢购前",
                                      "已确认未下单并重置")):
            current = None
        if current is not None:
            current.append(row)
    pending = [(events, _date(events[0]["at"])) for events in runs.values()
               if events and events[0]["task_id"] == task["id"]]
    matches = {}
    for i, logs in enumerate(groups):
        a = _date(logs[0]["time"])
        b = _date(groups[i + 1][0]["time"]) if i + 1 < len(groups) else None
        candidates = [j for j, (_, t) in enumerate(pending) if j not in matches and a and t
                      and a <= t < a + timedelta(seconds=5) and (not b or t < b)]
        if len(candidates) == 1:
            matches[candidates[0]] = i
    profiles = []
    paid_runs = payment_receipts_by_run(runs, saved)
    for i, logs in enumerate(groups):
        if i not in matches.values():
            profiles.append(_legacy(logs, task, i == len(groups) - 1 and current is logs))
    for j, (events, _) in enumerate(pending):
        i = matches.get(j)
        logs = groups[i] if i is not None else []
        latest = (i == len(groups) - 1 and current is logs) if i is not None else j == len(pending) - 1
        profiles.append(_timed(events, logs, task["status"], latest, paid_runs.get(events[0]["run_id"]), process_id))
    if not profiles and task["status"] != "draft":
        empty = _base("legacy-unobserved", "unknown", task["status"], "legacy", "unknown",
                      None, (task.get("config") or {}).get("scheduled_at"), None)
        _observations(empty, [], task_events)
        empty["notes"].append("此任务缺少运行起点，仅展示仍可核实的独立耗时。")
        profiles.append(empty)
    profiles.sort(key=lambda p: (_date(p["started_at"]).timestamp() if _date(p["started_at"]) else 0), reverse=True)
    return {"task_id": task["id"], "status": task["status"], "runs": profiles}
