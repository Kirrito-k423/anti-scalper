"""在隔离 Chromium 中使用真实前端、虚构商品和内存接口核验付款配置。"""

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from local_platform import UPSTREAM, configure_browser_cache


def test_payment_form_in_built_workbench():
    configure_browser_cache()
    dist = UPSTREAM / "frontend/dist"
    now = datetime.now(timezone(timedelta(hours=8)))
    scheduled = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    product = {"sku": "123456789012", "title": "离线测试水", "platform": "jd", "spec": "500ml",
               "url": "https://item.jd.com/123456789012.html", "checked_at": now.isoformat()}
    base_config = {"product": product, "scheduled_at": scheduled.isoformat(), "quantity": 1,
                   "window_seconds": 60, "max_total_cents": 300, "address_hint": "测试街道"}
    task = {"id": "fixture-task", "config": base_config, "status": "draft", "created_at": now.isoformat(),
            "updated_at": now.isoformat(), "result": None, "message": ""}
    account = {"browser_open": False, "logged_in": False}
    support = [1, 3, 6, 12, 24]
    writes = []
    deletes = []
    archived = []
    delete_errors = []
    can_rearm = False
    rearm_requests = []
    hold_overview = False
    pending_overviews = []
    blocked_hosts = []
    origin = "http://checkout-ui.invalid"

    def handle(route):
        req = route.request
        url = urlsplit(req.url)
        if f"{url.scheme}://{url.netloc}" != origin:
            blocked_hosts.append(url.hostname)
            return route.abort("blockedbyclient")
        path = url.path
        if path == "/api/overview":
            snapshot = {"tasks": [] if archived else [task], "events": [], "account": account, "lan_urls": [],
                        "busy_task": None, "server_time": now.isoformat()}
            if hold_overview:
                pending_overviews.append((route, snapshot))
                return
            return route.fulfill(json=snapshot)
        if path == "/api/tasks" and url.query == "deleted=true":
            return route.fulfill(json=archived)
        if path == "/api/tasks/fixture-task/restore" and req.method == "POST":
            archived.clear()
            return route.fulfill(json=task)
        if path == "/api/tasks/fixture-task/rearm-unsubmitted":
            if req.method == "GET":
                return route.fulfill(json={"eligible": can_rearm})
            if req.method == "POST":
                rearm_requests.append(req.post_data_json)
                if not can_rearm or req.post_data_json != {"submit_intent": task["submit_intent"]}:
                    return route.fulfill(status=409, json={"detail": "提交记录已变更"})
                task.update(submit_intent=None, result=None, status="draft")
                return route.fulfill(json=task)
        if path == "/api/tasks/fixture-task" and req.method == "DELETE":
            deletes.append(url.query)
            if delete_errors:
                return route.fulfill(status=409, json={"detail": delete_errors.pop()})
            archived.append(task)
            return route.fulfill(json={"ok": True, "released": url.query == "release_attempt=true"})
        if path == "/api/account/status":
            return route.fulfill(json=account)
        if path == "/api/payment-options":
            return route.fulfill(status=200 if support else 404, json={"baitiao_periods": support})
        if path == "/api/products/resolve" and req.method == "POST":
            return route.fulfill(json=product)
        if path == "/api/tasks/fixture-task/performance":
            return route.fulfill(json={"task_id": task["id"], "status": task["status"], "runs": []})
        if (path, req.method) in {("/api/tasks", "POST"), ("/api/tasks/fixture-task", "PUT")}:
            writes.append((req.method, req.post_data_json))
            task["config"] = req.post_data_json
            return route.fulfill(json=task)
        if path == "/":
            return route.fulfill(path=dist / "index.html", content_type="text/html; charset=utf-8")
        if path.startswith("/assets/") and path.endswith((".js", ".css")):
            return route.fulfill(path=dist / "assets" / path.rsplit("/", 1)[1],
                                 content_type="text/css" if path.endswith(".css") else "text/javascript")
        return route.abort("blockedbyclient")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium", headless=True, args=[
            "--disable-background-networking", "--proxy-server=http://127.0.0.1:9",
            "--host-resolver-rules=MAP * ~NOTFOUND",
        ])
        context = browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai", service_workers="block")
        context.route("**/*", handle)
        sockets = []
        context.route_web_socket("**/*", lambda socket: sockets.append(socket))
        page = context.new_page()
        page.goto(origin)
        page.get_by_role("button", name="创建抢购任务", exact=True).click()
        plan = page.get_by_label("付款方式", exact=True)
        expect(plan).to_have_value("")
        page.locator("#product-source").fill(product["sku"])
        page.get_by_role("button", name="解析", exact=True).click()
        page.get_by_text("已解析京东商品", exact=True).wait_for()
        # Chromium normalizes zero seconds away in datetime-local controls.
        page.locator("#sale-time").fill(scheduled.strftime("%Y-%m-%dT%H:%M"))
        page.locator("#use-api").check()
        page.locator("#skip-checks").check()
        plan.select_option("1")
        expect(page.locator("#use-api, #skip-checks, #ignore-price")).to_have_count(0)
        expect(page.get_by_text("可能立即成交并产生应还账单", exact=False)).to_be_visible()
        expect(page.locator("#cap")).to_be_enabled()
        page.get_by_role("button", name="保存任务").click()
        assert not writes
        page.locator("#cap").fill("3.00")
        page.locator("#address").fill("测试街道")
        page.get_by_role("button", name="保存任务").click()
        expect(plan).to_have_count(0)
        method, saved = writes[-1]
        assert method == "POST" and saved["baitiao_periods"] == 1 and saved["max_total_cents"] == 300
        assert all(saved[key] is False for key in ("skip_checks", "ignore_price", "use_api"))

        def details():
            page.get_by_role("button", name="查看任务 " + product["sku"]).click()
            return page.get_by_role("dialog", name="任务详情")

        detail = details()
        expect(detail.get_by_text("京东白条 · 不分期，0 服务费", exact=True)).to_be_visible()
        detail.get_by_role("button", name="修改配置").click()
        expect(plan).to_have_value("1")
        plan.select_option("12")
        page.get_by_role("button", name="保存任务").click()
        expect(plan).to_have_count(0)
        assert writes[-1][0] == "PUT" and writes[-1][1]["baitiao_periods"] == 12
        detail = details()
        expect(detail.get_by_text("京东白条 · 12 期免息，0 服务费", exact=True)).to_be_visible()
        detail.get_by_role("button", name="修改配置").click()
        plan.select_option("")
        page.get_by_role("button", name="保存任务").click()
        expect(plan).to_have_count(0)
        assert writes[-1][1]["baitiao_periods"] is None

        # Historical config and old service: ordinary tasks still round-trip without a credit field.
        support.clear()
        task["config"] = base_config.copy()
        page.reload()
        details().get_by_role("button", name="修改配置").click()
        expect(plan).to_have_value("")
        expect(page.get_by_text("当前工作台仅提供扫码付款。", exact=False)).to_be_visible()
        assert plan.locator("option:disabled").count() == 5
        page.get_by_role("button", name="保存任务").click()
        expect(plan).to_have_count(0)
        assert "baitiao_periods" not in writes[-1][1]

        # Before submission, credit tasks can reset normally. An intent received while the
        # dialog is open must immediately prevent a stale confirmation from resetting it.
        task["config"] = dict(base_config, baitiao_periods=1)
        task.update(status="waiting_human", submit_intent=None, result=None)
        page.reload()
        reset_button = page.get_by_role("button", name="重置任务 " + product["sku"])
        expect(reset_button).to_be_visible()
        detail = details()
        detail.get_by_role("button", name="重置到抢购前").click()
        reset_dialog = page.get_by_role("dialog", name="重置到抢购前")
        expect(reset_dialog).to_be_visible()
        task["submit_intent"] = "offline-fixture-intent-without-order-id"
        sockets[-1].send(json.dumps({"type": "task", "task": task}))
        expect(reset_dialog).to_have_count(0)
        expect(reset_button).to_have_count(0)
        detail = details()
        expect(detail.get_by_role("button", name="重置到抢购前")).to_have_count(0)
        expect(detail.get_by_role("button", name="仅核验订单")).to_be_visible()
        expect(detail.get_by_text("恢复时，工作台会再次查询本次白条订单。", exact=True)).to_be_visible()
        task["config"] = base_config.copy()
        page.reload()
        expect(reset_button).to_be_visible()
        expect(details().get_by_role("button", name="重置到抢购前")).to_be_visible()

        # A created credit order without payment evidence must not acquire a paid label.
        task.update(status="succeeded", result={"outcome": "created", "settlement_state": "order_verified",
                    "order_id": "000000000001", "payment_entered": False, "message": ""})
        task["config"] = dict(base_config, baitiao_periods=6)
        page.reload()
        detail = details()
        expect(detail.locator(".order-result strong")).to_have_text("已下单，付款状态未确认")
        expect(detail.get_by_text("抢购成功，已锁单待付款", exact=True)).to_have_count(0)
        task["result"]["settlement_state"] = "pending_payment"
        page.reload()
        expect(details().locator(".order-result strong")).to_have_text("已下单，京东显示待付款")
        task["result"].update(settlement_state="paid_verified", merchant_paid_at=now.isoformat())
        page.reload()
        detail = details()
        expect(detail.locator(".order-result strong")).to_have_text("白条订单已支付")
        expect(detail.get_by_text("京东付款时间", exact=False)).to_be_visible()
        for oid, message in [(None, "订单列表暂未出现与本次提交匹配的订单。"),
                             ("000000000001", "京东收银台正在等待本人身份验证。")]:
            task.update(status="waiting_human", result={"outcome": "unknown", "settlement_state": "unknown",
                        "order_id": oid, "message": message})
            page.reload()
            result = details().locator(".order-result")
            expect(result.locator("strong")).to_have_text("订单结果未确认")
            expect(result.get_by_text(message, exact=True)).to_be_visible()
        # An uncertain submission can be archived from both detail and list without starting a purchase.
        task["submission_order_id"] = None
        task["result"] = {"outcome": "unknown", "message": "结果未确认"}
        task["submit_intent"] = "unconfirmed-fixture"
        page.reload()
        detail = details()
        expect(detail.get_by_role("button", name="继续未提交的任务")).to_have_count(0)
        detail.get_by_role("button", name="删除任务", exact=True).click()
        confirm_delete = page.get_by_role("dialog", name="删除这条任务？")
        expect(confirm_delete.get_by_text("启用新的同款任务可能会再买一份", exact=False)).to_be_visible()
        expect(page.get_by_role("dialog")).to_have_count(1)
        page.keyboard.press("Escape")
        detail = page.get_by_role("dialog", name="任务详情")
        expect(detail).to_be_visible()
        assert not deletes
        detail.get_by_role("button", name="删除任务", exact=True).click()
        delete_errors.append("任务状态已更新，请重试")
        confirm_delete.get_by_role("button", name="确认删除").click()
        expect(confirm_delete.get_by_role("alert")).to_have_text("任务状态已更新，请重试")
        confirm_delete.get_by_role("button", name="确认删除").click()
        expect(page.get_by_role("dialog")).to_have_count(0)
        expect(page.get_by_role("button", name="查看任务 " + product["sku"])).to_have_count(0)
        page.get_by_role("button", name="已删除任务", exact=True).click()
        deleted_dialog = page.get_by_role("dialog", name="已删除任务")
        expect(deleted_dialog.get_by_text(product["title"])).to_be_visible()
        deleted_dialog.get_by_role("button", name="恢复到列表").click()
        expect(deleted_dialog.get_by_text("没有已删除任务。")).to_be_visible()
        deleted_dialog.get_by_role("button", name="关闭对话框").click()
        # A refresh begun before deletion must not resurrect the stale list when its response arrives.
        hold_overview = True
        with page.expect_request("**/api/overview"):
            page.get_by_role("button", name="刷新任务").click()
        page.get_by_role("button", name="删除任务 " + product["sku"], exact=True).click()
        page.get_by_role("dialog", name="删除这条任务？").get_by_role("button", name="确认删除").click()
        expect(page.get_by_role("button", name="查看任务 " + product["sku"])).to_have_count(0)
        hold_overview = False
        assert len(pending_overviews) == 1
        route, stale = pending_overviews.pop()
        with page.expect_response("**/api/overview"):
            route.fulfill(json=stale)
        expect(page.get_by_role("heading", name="下一件心仪好物，从这里开始")).to_be_visible()
        assert deletes == ["release_attempt=true"] * 3
        # A backend-proven pre-click failure may reuse the same task. No purchase starts on restore.
        archived.clear()
        support[:] = [1, 3, 6, 12, 24]
        task["config"] = dict(base_config, baitiao_periods=1)
        task.update(status="waiting_human", submit_intent="prepared-only",
                    result={"outcome": "unknown", "message": "尚未点击"})
        can_rearm = True
        page.reload()
        detail = details()
        rearm_button = detail.get_by_role("button", name="继续未提交的任务")
        expect(rearm_button).to_be_visible()
        expect(detail.get_by_role("button", name="仅核验订单")).to_have_count(0)
        # A later attempt with the same task ID rejects a stale button.
        task["submit_intent"] = "replacement-intent"
        rearm_button.click()
        expect(page.get_by_text("提交记录已变更", exact=True)).to_be_visible()
        rearm_button.click()
        expect(plan).to_have_value("1")
        expect(page.locator("#address")).to_have_value(base_config["address_hint"])
        assert rearm_requests == [{"submit_intent": "prepared-only"}, {"submit_intent": "replacement-intent"}]
        page.locator("#sale-time").fill(scheduled.strftime("%Y-%m-%dT%H:%M"))
        page.get_by_role("button", name="保存任务").click()
        expect(plan).to_have_count(0)
        assert writes[-1][0] == "PUT"
        # Expired drafts should open scheduling instead of submitting an expired task to the API.
        archived.clear()
        task.update(status="draft", submit_intent=None, result=None)
        task["config"]["scheduled_at"] = (now - timedelta(minutes=10)).isoformat()
        page.reload()
        detail = details()
        expect(detail.get_by_role("button", name="启用任务")).to_have_count(0)
        detail.get_by_role("button", name="修改场次").click()
        expect(page.locator("#sale-time")).to_be_visible()
        page.get_by_role("button", name="关闭对话框").click()
        page.get_by_role("button", name="删除任务 " + product["sku"], exact=True).click()
        expect(page.get_by_role("button", name="查看任务 " + product["sku"])).to_have_count(0)
        assert deletes[-1] == ""
        assert not blocked_hosts
        browser.close()
