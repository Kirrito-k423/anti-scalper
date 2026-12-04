"""订单付款状态与本地性能接口的回归，用临时数据库和离线输入。"""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from assistant.app import create_app

from performance import detail_order_id, install_performance, paid_evidence, read_runs, receipts, save_receipt, summarize, verify_open_detail
from timing import order_ref

OID = "123456789123"
SKU = "10000000001"
URL = "https://details.jd.com/normal/item.action?orderid=" + OID
TEXT = f"订单编号：{OID}\n支付状态：已支付\n实付金额：¥0.32"


@pytest.mark.parametrize("text", [
    TEXT.replace(OID, "999999999999"), TEXT + "\n订单号：999999999999",
    TEXT.replace("0.32", "0.33"), TEXT.replace("实付金额", "商品到手价"),
    TEXT.replace("已支付", "待支付"), TEXT + "\n支付状态：未支付",
    TEXT.replace("支付状态：已支付", "打开收银台"), TEXT.replace("已支付", "待发货"),
])
def test_paid_receipt_requires_matching_proof(text):
    assert paid_evidence(text, OID, 32) is None


def test_paid_receipt_explicit_confirmation_and_merchant_time():
    assert paid_evidence(TEXT, OID, 32) == {"merchant_paid_at": None}
    with_time = TEXT.replace("支付状态：已支付", "支付时间：2026-12-04 00:01:15")
    assert paid_evidence(with_time, OID, 32)["merchant_paid_at"] == "2026-12-04T00:01:15+08:00"
    assert not paid_evidence(with_time.replace("12-04", "15-04"), OID, 32)


@pytest.mark.parametrize("url", [
    URL.replace("https:", "http:"), URL.replace("details.jd.com", "details.jd.com.example.com"),
    URL.replace("details.jd.com", "details.jd.com@untrusted.invalid"), URL.replace("item.action", "all.action"),
    URL + "&orderid=111111111111", URL.replace("orderid=", "other="),
])
def test_only_specific_official_order_page(url):
    assert detail_order_id(URL) == OID
    assert detail_order_id(url) is None


def observations():
    def event(name, ms):
        return {"run_id": "r", "task_id": "t", "sku": SKU, "event": name, "process_id": "p",
                "at": "2026-12-04T00:00:00+08:00", "monotonic_ns": ms * 1_000_000, "elapsed_ms": ms}
    return [event("start", 0), event("dispatch_ready", 1000),
            dict(event("order_matched", 1200), order_ref=order_ref("t", OID), sale_offset_ms=205)]


def test_recovery_preserves_unknown_clock_and_first_observation(tmp_path):
    events = observations()
    ref = events[-1]["order_ref"]
    save_receipt(tmp_path, "t", ref, None, 1_300_000_000, "first")
    save_receipt(tmp_path, "t", ref, None, 9_800_000_000, "duplicate")
    result = summarize(events, receipts(tmp_path))
    assert result["paid_observed_at"] == "first" and result["submit_to_paid_ms"] is None
    assert result["submit_to_order_ms"] == 200 and result["sale_to_order_ms"] == 205
    recorded = receipts(tmp_path)
    recorded["t", ref]["process_id"] = "p"
    assert summarize(events, recorded)["submit_to_paid_ms"] == 300
    recovered = [dict(events[0], mode="reconcile"), dict(events[-1], event="order_matched_on_recovery")]
    assert summarize(recovered, {})["submit_to_order_ms"] is None
    assert summarize(recovered, {})["order_at"] is None


def test_timing_log_partial_tail_and_authenticated_routes(tmp_path):
    rows = observations()
    with (tmp_path / "timing.jsonl").open("w", encoding="utf-8") as f:
        f.write("\n".join(json.dumps(e) for e in rows) + '\n{"run')
    assert read_runs(tmp_path)["r"] == rows
    app = create_app(tmp_path)
    install_performance(app, tmp_path)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/performance").status_code == 200
        assert client.get("/api/performance").status_code == 401
        assert client.post("/api/auth/login", json={"code": app.state.access.code}).status_code == 200
        assert client.get("/api/performance").json()["runs"][0]["submit_to_order_ms"] == 200
        assert client.post("/api/performance/r/verify-payment").status_code == 409
        assert client.post("/api/performance/absent/verify-payment").status_code == 404
        assert not receipts(tmp_path)


@pytest.mark.asyncio
async def test_paid_page_must_match_saved_order_and_immutable_run(tmp_path):
    task = {"id": "t", "result": {"outcome": "created", "sku": SKU, "order_id": OID, "total_cents": 32}}
    app = SimpleNamespace(state=SimpleNamespace(store=SimpleNamespace(get=lambda _: task)))

    class Page:
        url = URL
        def locator(self, _):
            return self
        async def inner_text(self, timeout):
            return TEXT

    run = observations()
    page = Page()
    page.url = URL.replace(OID, "111111111111")
    assert not await verify_open_detail(app, tmp_path, run, [page])
    page.url = URL
    assert await verify_open_detail(app, tmp_path, run, [page])
    assert receipts(tmp_path)["t", order_ref("t", OID)]["merchant_paid_at"] is None
    task["result"]["order_id"] = "111111111111"
    assert not await verify_open_detail(app, tmp_path, run, [page])


@pytest.mark.parametrize("same_process", [True, False])
def test_recovered_receipt_links_to_original_dispatch_only(tmp_path, same_process):
    from task_profile import build_task_profile, payment_receipts_by_run

    ref = order_ref("t", OID)
    base, dispatch, candidate = observations()
    base = dict(base, mode="purchase")
    candidate = dict(candidate, event="order_candidate")
    final = dict(candidate, event="final", status="waiting_human", outcome="unknown")
    purchase = [base, dispatch, candidate, final]
    previous = [dict(e, run_id="prior") for e in (base, dict(dispatch, event="submit_intent"), final)]
    recovery = [dict(base, run_id="later", mode="reconcile"),
                dict(candidate, run_id="later", event="order_matched_on_recovery")]
    runs = {"prior": previous, "r": purchase, "later": recovery}
    saved = {("t", ref): {"at": "2026-12-04T00:01:00+08:00", "process_id": "p" if same_process else "other",
                          "merchant_paid_at": None, "monotonic_ns": 8_000_000_000}}
    linked = payment_receipts_by_run(runs, saved)
    assert set(linked) == {"r", "later"}
    result = summarize(purchase, saved, linked=linked)
    assert result["paid_observed_at"] == saved["t", ref]["at"] and result["status"] == "paid_verified"
    assert result["submit_to_paid_ms"] == (7000 if same_process else None)
    assert result["paid_duration_clock"] == ("monotonic" if same_process else None)
    assert result["order_at"] is None and result["submit_to_order_ms"] is None
    assert not summarize(previous, saved, linked=linked)["paid_observed_at"]
    task = {"id": "t", "config": {"scheduled_at": base["at"]}, "status": "succeeded"}
    chart = build_task_profile(task, [], runs, saved, "p")
    by_id = {row["run_id"]: row for row in chart["runs"]}
    assert by_id["r"]["status"] == "paid_verified" and by_id["prior"]["status"] == "waiting_human"
    assert ("payment_observation" in [s["id"] for s in by_id["r"]["phases"]]) is same_process


def test_candidate_receipt_must_be_unique_and_after_dispatch():
    from task_profile import payment_receipts_by_run

    start, dispatch, matched = observations()
    start["mode"] = "purchase"
    candidate = dict(matched, event="order_candidate")
    saved = {("t", matched["order_ref"]): {"at": matched["at"], "process_id": "p", "monotonic_ns": 2_000_000_000}}
    single = [start, dispatch, candidate]
    for invalid in ([start, candidate], [start, candidate, dispatch],
                    single + [dict(candidate, order_ref="other")],
                    single + [dict(candidate, event="http_response_sample", signal="conflict")]):
        assert not payment_receipts_by_run({"r": invalid}, saved)
    assert not payment_receipts_by_run({"r": single, "other": [dict(e, run_id="other") for e in single]}, saved)
    assert not payment_receipts_by_run({"r": single}, {("another-task", matched["order_ref"]): saved["t", matched["order_ref"]]})
    saved["t", matched["order_ref"]]["monotonic_ns"] = 1
    assert not payment_receipts_by_run({"r": single}, saved)
