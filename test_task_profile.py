from datetime import datetime, timedelta
import json

from fastapi.testclient import TestClient

from assistant import app as upstream
from assistant.models import Product, TaskConfig
from performance import install_performance
from task_profile import START_MESSAGE, build_task_profile


T0 = datetime.fromisoformat("2026-12-04T10:00:00+08:00")


def at(ms):
    return (T0 + timedelta(milliseconds=ms)).isoformat(timespec="microseconds")


def row(ms, msg, id=1):
    return {"time": at(ms), "message": msg, "id": id}


def event(ms, name, **fields):
    return {"at": at(ms), "event": name, "run_id": "R", "task_id": "T", "sku": "1234567890",
            "scheduled_at": at(10), "process_id": "P", "monotonic_ns": int(ms * 1e6),
            "mode": "purchase", **fields}


def task(status="succeeded"):
    return {"id": "T", "status": status, "config": {"scheduled_at": at(10)}, "message": "private"}


def profile(events, logs=(), status="succeeded", saved=None, pid="P"):
    return build_task_profile(task(status), logs, {"R": events}, saved or {}, pid)["runs"][0]


def test_nested_split_at_sale_exclusive_and_http_not_added():
    raw = [
        event(0, "start"),
        event(0, "stage_begin", stage="prepare_cart", span_id=1),
        event(2, "stage_begin", stage="locate_cart_item", span_id=2, parent_span_id=1),
        event(12, "stage_end", stage="locate_cart_item", span_id=2, stage_outcome="ok"),
        event(15, "stage_end", stage="prepare_cart", span_id=1, stage_outcome="ok"),
        event(15, "execution_window", sale_offset_ms=5),
        event(16, "submit_intent", engine_checkout_ms=33),
        event(17, "submit_returned"),
        event(18, "final", status="succeeded"),
        event(800, "http_response_sample", headers_ms=733, body_ms=755),
    ]
    p = profile(raw)
    assert p["clock"] == "monotonic"
    assert p["measured_ms"] == p["duration_ms"] == 18
    early, late = [s for s in p["phases"] if s["id"] == "locate_cart_item"]
    assert (early["start_ms"], early["end_ms"], early["placement"]) == (2, 10, "prepared")
    assert (late["start_ms"], late["end_ms"], late["placement"]) == (10, 12, "movable")
    assert all(a["end_ms"] == b["start_ms"] for a, b in zip(p["phases"], p["phases"][1:]))
    assert [o["value_ms"] for o in p["observations"]] == [33, 733, 755, 22]
    assert p["phases"][-1]["id"] == "unclassified"
    assert p["phases"][-1]["duration_ms"] == 3


def test_live_interrupted_and_draft_do_not_acquire_finished_time():
    raw = [event(0, "start"), event(3, "stage_begin", stage="prepare", span_id=1)]
    live = profile(raw, status="preparing")
    assert live["open_phase"] and live["duration_ms"] is None
    old = profile(raw, status="interrupted", pid="new-process")
    assert old["open_phase"] is None and old["duration_ms"] is None and old["status"] == "interrupted"
    assert build_task_profile(task("draft"), [], {}, {}, "P")["runs"] == []


def test_overlapping_siblings_and_separate_http_clock_are_counted_once():
    raw = [event(0, "start"), event(0, "stage_begin", stage="verify", span_id=1),
           event(2, "stage_begin", stage="read_orders", span_id=2, parent_span_id=1),
           event(4, "stage_begin", stage="read_orders", span_id=3, parent_span_id=1),
           event(7, "stage_end", stage="read_orders", span_id=2),
           event(8, "stage_end", stage="read_orders", span_id=3),
           event(10, "stage_end", stage="verify", span_id=1), event(10, "final", status="failed"),
           event(14, "http_response_sample", request_elapsed_ms=3, headers_ms=3, body_ms=5)]
    p = profile(raw)
    assert p["measured_ms"] == 10 and p["status"] == "failed"
    assert [(s["start_ms"], s["end_ms"]) for s in p["phases"] if s["id"] == "parallel"] == [(4, 7)]
    assert [(o["start_ms"], o["end_ms"]) for o in p["observations"]] == [(3, 6), (3, 8), (6, 8)]


def test_legacy_wall_clock_with_distinct_measurements_and_no_data_leaks():
    logs = [
        row(0, START_MESSAGE),
        row(1, "无需条件核对模式已开启：示例"),
        row(2, "正在准备购物车入口"),
        row(5, "无需条件核对模式：等待设定时间"),
        row(9.525, "已到设定时间，直接执行页面下单"),
        row(43.56, "条件未核对（本次结算检查 33 毫秒），正在提交一次订单"),
        row(158.83, "提交动作结束（页面操作耗时 115 毫秒），正在确认付款界面"),
        row(900, "已进入付款界面，正在锁单"),
        row(901, "正在读取本次页面提交产生的订单号"),
        row(902, "提交 API 响应：private，HTTP 200，响应头 733 毫秒，取证 755 毫秒，状态 candidate"),
        row(904, "抢购成功，锁单成功！订单号：PRIVATE_ID"),
    ]
    p = build_task_profile(task(), logs, {}, {}, "P")["runs"][0]
    assert p["duration_ms"] == p["measured_ms"] == 904 and p["source"] == "legacy"
    assert p["clock"] == "wall" and p["check_mode"] == "unchecked"
    assert [o["value_ms"] for o in p["observations"]] == [33, 115, 733, 755, 22]
    phases = {s["id"]: s for s in p["phases"]}
    assert phases["unchecked_checkout"]["duration_ms"] == 34.035
    assert phases["unchecked_verify"]["label"] == "读取本次返回的订单号"
    assert "PRIVATE_ID" not in json.dumps(p) and "private" not in json.dumps(p)
    logs[4]["time"] = at(-100)
    bad = build_task_profile(task(), logs, {}, {}, "P")["runs"][0]
    assert bad["clock"] == "unknown" and not bad["phases"] and len(bad["observations"]) == 5


def test_mixed_runs_reset_recovery_and_cross_process_paid_observation():
    logs = [row(-5000, START_MESSAGE, 3), row(-4000, "本场次尝试窗口结束"),
            row(-3000, "用户确认本次未生成订单，订单列表检查通过；已重置到抢购前，原提交记录已归档"),
            row(-2999, "本次结算检查 44 毫秒"), row(-0.1, START_MESSAGE, 4)]
    modern = [event(0, "start", mode="reconcile"),
              event(20, "order_matched_on_recovery", order_ref="masked"),
              event(21, "final", status="succeeded")]
    runs = build_task_profile(task(), logs, {"R": modern},
                              {("T", "masked"): {"process_id": "other", "monotonic_ns": 123}}, "P")["runs"]
    assert [r["run_id"] for r in runs] == ["R", "legacy-3"]
    assert runs[0]["sale_offset_ms"] is None and runs[0]["status"] == "paid_verified"
    assert runs[0]["duration_ms"] == 21 and "payment_observation" not in [s["id"] for s in runs[0]["phases"]]
    assert runs[1]["status"] == "failed" and runs[1]["duration_ms"] == 1000
    assert not runs[1]["observations"]


def test_endpoint_for_draft_deleted_and_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(upstream, "lan_ips", lambda: [])
    app = upstream.create_app(tmp_path)
    install_performance(app, tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        item = TaskConfig(product=Product(sku="1234567890", title="水", url="http://localhost/"),
                          scheduled_at=T0, max_total_cents=100, address_hint="仅供测试")
        task_id = app.state.store.create(item)["id"]
        url = f"/api/tasks/{task_id}/performance"
        assert client.get(url).status_code == 401
        client.post("/api/auth/login", json={"code": app.state.access.code}).raise_for_status()
        assert client.get(url).json() == {"task_id": task_id, "status": "draft", "runs": []}
        app.state.store.delete(task_id)
        assert client.get(url).status_code == 200
        assert client.get("/api/tasks/missing/performance").status_code == 404
