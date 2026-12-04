"""离线浏览器验收。另存样例用 python test_checkout_e2e.py --sample e2e-sample.json。"""

import argparse
import asyncio
import json
import os
import platform
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

if __name__ == "__main__":
    import pytest

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path, help="另存本次匿名离线样例")
    args = parser.parse_args()
    if args.sample:
        os.environ["CHECKOUT_E2E_SAMPLE"] = str(args.sample.resolve())
    from local_platform import UPSTREAM
    sys.path.insert(0, str(UPSTREAM))
    suite = [Path(__file__).resolve().with_name(name) for name in
             ("test_checkout_e2e.py", "test_baitiao_config.py", "test_baitiao_checkout.py",
              "test_payment_ui.py", "test_order_history.py", "test_credit_reconcile.py",
              "test_credit_followup.py", "test_task_archive.py")]
    raise SystemExit(pytest.main(["-q", *map(str, suite)]))

import httpx
import pytest
from playwright.async_api import async_playwright

from local_platform import PIN, UPSTREAM, configure_browser_cache

configure_browser_cache()
sys.path.insert(0, str(UPSTREAM))
from assistant import app as upstream
from assistant.adapters.jd import JDUrls
from assistant.models import CHINA
from tests.conftest import config
from tests.test_browser_flow import mock_shop

from baitiao_config import create_checkout_app
from payment_menu import PaymentMenuJDAdapter, expand_payment_methods
from performance import install_performance
from timing import install_timing


async def check_task_chart(browser, client):
    """从实际构建的工作台打开任务和日志入口，所有读取均限于本次模拟任务。"""
    context = await browser.new_context(locale="zh-CN", viewport={"width": 1200, "height": 850},
                                        service_workers="block")
    try:
        async def local_workbench(route):
            req = route.request
            url = urlsplit(req.url)
            if req.method != "GET" or url.netloc != "127.0.0.1":
                return await route.abort()
            resource = url.path + (("?" + url.query) if url.query else "")
            response = await client.get(resource)
            await route.fulfill(status=response.status_code, body=response.content,
                                content_type=response.headers.get("content-type", "application/octet-stream"))

        await context.route("**/*", local_workbench)
        await context.route_web_socket("**/*", lambda ws: None)
        page = await context.new_page()
        await page.goto("http://127.0.0.1/")
        await page.locator(".task-product").click()
        chart = page.get_by_role("region", name="任务耗时分解")
        await chart.locator("[data-timing-bar]").first.wait_for()
        assert await chart.locator("[data-timing-segment]").count() >= 2
        await page.get_by_role("button", name="关闭对话框").click()

        await page.set_viewport_size({"width": 390, "height": 844})
        await page.get_by_role("button", name="查看相关任务").first.click()
        bar = chart.locator("[data-timing-bar]").first
        await bar.wait_for()
        assert await bar.evaluate("bar => bar.clientWidth > 0")
        assert await chart.evaluate("chart => chart.scrollWidth <= chart.clientWidth + 1")
    finally:
        await context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("toggle_label", ["更多付款方式", "更多支付方式"])
async def test_lazy_payment_menu_keeps_selected_channel_until_selection(toggle_label):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True)
        context = await browser.new_context(offline=True)
        page = await context.new_page()
        await page.set_content("""
          <main class="payment-channel">
            <div class="modePaymentLi-test"><label><input type="checkbox" checked>京东白条</label></div>
            <button id="more"></button>
          </main>
          <script>
            document.querySelector('#more').onclick = event => {
              event.target.hidden = true;
              setTimeout(() => {
                document.querySelector('main').insertAdjacentHTML('beforeend',
                  '<div class="modePaymentLi-test"><label><input type="checkbox">微信支付</label></div>');
                document.querySelector('main').onchange = event => {
                  for (const box of document.querySelectorAll('input')) box.checked = box === event.target;
                };
              }, 40);
            };
          </script>""")
        await page.locator("#more").evaluate("(el, label) => el.textContent = label", toggle_label)
        # Opening the menu alone must never switch funding sources.
        assert await expand_payment_methods(page)
        await page.get_by_label("微信支付").wait_for()
        assert await page.get_by_label("京东白条").is_checked()
        # Repeat from the actual collapsed state through the production adapter.
        await page.locator(".modePaymentLi-test").last.evaluate("el => el.remove()")
        await page.locator("#more").evaluate("el => el.hidden = false")
        adapter = PaymentMenuJDAdapter(None, Path("."))
        adapter.page = page
        await adapter.ensure_manual_payment()
        assert await adapter.check_manual_payment()
        assert not await page.get_by_label("京东白条").is_checked()
        await browser.close()


@pytest.mark.asyncio
async def test_checkout_and_paid_detail(config, mock_shop, tmp_path, monkeypatch):
    shop, origin = mock_shop
    shop.update(total=300, inCart=False, modernCheckout=True, modernOrders=True)
    urls = JDUrls(product=origin + "/?stage=product&sku={sku}", cart=origin + "/?stage=cart",
                  orders=origin + "/?stage=orders")
    data = tmp_path / "isolated-data"
    monkeypatch.setattr(upstream, "lan_ips", lambda: [])
    from baitiao_checkout import BaitiaoJDAdapter
    app = create_checkout_app(data, lambda: BaitiaoJDAdapter(app.state.browser, data, urls))
    install_timing(app, data)
    install_performance(app, data)

    detail_url = ""
    detail_status = "待付款"
    detail_cents = 300
    intercepted_details = []
    forwarded_origins = set()
    refused = set()

    async def offline_route(route):
        url = route.request.url
        parts = urlsplit(url)
        if f"{parts.scheme}://{parts.netloc}" == origin:
            forwarded_origins.add(origin)
            await route.continue_()
        elif detail_url and url == detail_url:
            intercepted_details.append(detail_status)
            content = (f"<article><p>订单编号：{shop['orders'][0]['id']}</p>"
                       f"<p>订单实付金额：￥{detail_cents / 100:.2f}</p>"
                       f"<p>支付状态：{detail_status}</p></article>")
            await route.fulfill(content_type="text/html; charset=utf-8", body=content)
        elif parts.hostname == "item.jd.com" and parts.path == f"/{config.product.sku}.html":
            await route.fulfill(content_type="text/html", body="<p>Local fixture item</p>")
        else:
            refused.add(parts.hostname)
            await route.abort("blockedbyclient")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            channel="chromium", headless=True,
            args=["--disable-background-networking", "--proxy-server=http://127.0.0.1:9",
                  "--proxy-bypass-list=127.0.0.1;localhost",
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost"],
        )
        context = await browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai",
                                            service_workers="block")
        await context.route("**/*", offline_route)
        app.state.browser.context = context
        # Fresh ephemeral context, with only fake local login markers.
        await context.add_cookies([{"name": key, "value": "fixture", "url": "https://www.jd.com/"}
                                   for key in ("thor", "pin")])
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1", trust_env=False) as client:
                (await client.post("/api/auth/login", json={"code": app.state.access.code})).raise_for_status()
                cfg = config.model_copy(update={"scheduled_at": datetime.now(CHINA) + timedelta(seconds=2),
                                                "max_total_cents": 300, "window_seconds": 35})
                resp = await client.post("/api/tasks", json=cfg.model_dump(mode="json"))
                resp.raise_for_status()
                task_id = resp.json()["id"]
                (await client.post(f"/api/tasks/{task_id}/start")).raise_for_status()
                await asyncio.wait_for(app.state.engine.job, timeout=50)
                task = (await client.get(f"/api/tasks/{task_id}")).json()
                assert task["status"] == "succeeded", task["message"]
                assert len(shop["orders"]) == shop["submits"] == 1
                assert task["result"]["order_id"] == shop["orders"][0]["id"]
                assert task["result"]["sku"] == cfg.product.sku and task["result"]["total_cents"] == 300

                # Background journaling may finish a few milliseconds after the engine.
                async with asyncio.timeout(5):
                    while True:
                        runs = (await client.get("/api/performance")).json()["runs"]
                        if runs and runs[0]["finished_at"]:
                            break
                        await asyncio.sleep(0.02)
                before = runs[0]
                assert before["status"] == "succeeded" and before["can_verify_payment"]
                assert before["paid_observed_at"] is None and before["submit_to_paid_ms"] is None
                names = [e["event"] for e in before["events"]]
                assert names.count("submit_call") == names.count("dispatch_ready") == names.count("order_matched") == 1
                assert names.index("cashier_entered") < names.index("order_matched")
                verify_path = f"/api/performance/{before['run_id']}/verify-payment"
                assert (await client.post(verify_path)).status_code == 409

                detail_url = f"https://details.jd.com/normal/item.action?orderid={shop['orders'][0]['id']}"
                detail = await context.new_page()
                await detail.goto(detail_url)
                assert (await client.post(verify_path)).status_code == 409
                detail_status, detail_cents = "已支付", 250
                await detail.reload()
                assert (await client.post(verify_path)).status_code == 409
                detail_cents = 300
                await detail.reload()
                (await client.post(verify_path)).raise_for_status()
                after = (await client.get("/api/performance")).json()["runs"][0]
                assert after["status"] == "paid_verified" and not after["can_verify_payment"]
                assert after["order_at"] == before["order_at"]
                assert after["paid_duration_clock"] == "monotonic"
                assert after["submit_to_paid_ms"] >= before["submit_to_order_ms"] >= 0
                assert after["events"][-1]["event"] == "payment_observed"
                (await client.post(verify_path)).raise_for_status()
                again = (await client.get("/api/performance")).json()["runs"][0]
                assert again["paid_observed_at"] == after["paid_observed_at"]
                await check_task_chart(browser, client)
                assert (await client.post(f"/api/tasks/{task_id}/start")).status_code == 409
                assert shop["submits"] == 1 and shop.get("/cancel-order", 0) == 0
                assert intercepted_details == ["待付款", "已支付", "已支付"]
                assert forwarded_origins == {origin} and not refused
        await browser.close()

    sample = {
        "source": "local_fixture", "platform": "macOS" if sys.platform == "darwin" else platform.system(),
        "arch": platform.machine(), "python_version": platform.python_version(),
        "browser": "Chromium", "upstream_commit": PIN, "observed_at": after["paid_observed_at"],
        "scheduled_at": after["scheduled_at"], "duration_clock": after["paid_duration_clock"],
        "submitted_orders": shop["submits"], "real_payments": 0, "fixture_amount_cents": shop["total"],
        "after_order": before["status"], "after_fixture_paid_detail": after["status"],
        "payment_verification": {"without_detail": "rejected", "pending": "rejected",
                                 "different_amount": "rejected", "matched_paid_detail": "accepted"},
        "sale_to_order_ms": after["sale_to_order_ms"], "submit_to_order_ms": after["submit_to_order_ms"],
        "run_to_order_ms": after["run_to_order_ms"], "submit_to_paid_observation_ms": after["submit_to_paid_ms"],
        "run_to_paid_observation_ms": after["run_to_paid_ms"], "stages": after["events"],
    }
    path = Path(os.environ["CHECKOUT_E2E_SAMPLE"]) if "CHECKOUT_E2E_SAMPLE" in os.environ else tmp_path / "e2e-sample.json"
    path.write_text(json.dumps(sample, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["zero-fee", "fee-quoted", "lost-receipt-paid"])
async def test_baitiao_task_through_workbench_api(config, mock_shop, tmp_path, monkeypatch, scenario):
    """真实任务入口、浏览器选择与提交、订单列表核验均走本地模拟店。"""
    from baitiao_checkout import BaitiaoJDAdapter
    from test_baitiao_checkout import CHECKOUT, SKU, URL

    shop, origin = mock_shop
    shop.update(total=1953, modernOrders=True)
    urls = JDUrls(product=origin + "/?stage=product&sku={sku}", cart=origin + "/?stage=cart",
                  orders=origin + "/?stage=orders")
    data = tmp_path / "isolated-data"
    monkeypatch.setattr(upstream, "lan_ips", lambda: [])
    app = create_checkout_app(data, lambda: BaitiaoJDAdapter(app.state.browser, data, urls))
    checkout = CHECKOUT.replace(SKU, config.product.sku)
    if scenario == "fee-quoted":
        checkout = checkout.replace("0服务费", "含服务费¥0.08/期")
    lost_receipt = scenario == "lost-receipt-paid"
    detail_reads = []
    checkout += """<script>document.querySelector('.btn-primary').onclick=async () => {
        const response=await fetch('/local-fixture-order', {method:'POST'}).catch(()=>null);
        if(response?.ok) location.assign('/local-fixture-receipt');
    };</script>"""

    async def local_only(route):
        parts = urlsplit(route.request.url)
        if route.request.url == URL:
            await route.fulfill(content_type="text/html; charset=utf-8", body=checkout)
        elif parts.hostname == "trade.jd.com" and parts.path == "/local-fixture-order":
            assert route.request.method == "POST"
            shop["submits"] += 1
            new_order = {"id": str(123456789012 + shop["submits"]),
                         "time": datetime.now(CHINA).strftime("%Y-%m-%d %H:%M:%S")}
            shop["orders"].append(new_order)
            if lost_receipt:
                return await route.abort("connectionreset")
            await route.fulfill(json=new_order)
        elif parts.hostname == "trade.jd.com" and parts.path == "/local-fixture-receipt":
            assert not lost_receipt
            await route.fulfill(content_type="text/html; charset=utf-8",
                                body=f"<p>订单提交成功</p><p>订单号：{shop['orders'][-1]['id']}</p>")
        elif lost_receipt and shop["orders"] and route.request.url == urls.orders:
            order = shop["orders"][0]
            detail = f"https://details.jd.com/normal/item.action?orderid={order['id']}"
            await route.fulfill(content_type="text/html; charset=utf-8", body=f"""
                <article data-order-id="{order['id']}">
                  <a href="https://item.jd.com/{config.product.sku}.html">模拟商品</a>
                  <span data-testid="quantity">1</span><time data-testid="order-time">{order['time']}</time>
                  <span data-testid="order-total">¥19.53</span><p>已支付</p>
                  <a href="{detail}">订单详情</a>
                </article>""")
        elif lost_receipt and shop["orders"] and route.request.url == (
                f"https://details.jd.com/normal/item.action?orderid={shop['orders'][0]['id']}"):
            assert route.request.method == "GET"
            detail_reads.append(route.request.url)
            order = shop["orders"][0]
            await route.fulfill(content_type="text/html; charset=utf-8", body=f"""
                <article><p>订单编号：{order['id']}</p><p>订单实付金额：￥19.53</p>
                  <p>支付方式：京东白条</p><p>支付状态：已支付</p><p>付款时间：{order['time']}</p></article>""")
        elif route.request.url == origin + "/?stage=checkout":
            await route.fulfill(content_type="text/html", body=f"<script>location.replace({json.dumps(URL)})</script>")
        elif f"{parts.scheme}://{parts.netloc}" == origin:
            await route.continue_()
        elif parts.hostname == "item.jd.com" and parts.path == f"/{config.product.sku}.html":
            await route.fulfill(body="Local fixture SKU")
        else:
            await route.abort("blockedbyclient")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium", headless=True, args=[
            "--proxy-server=http://127.0.0.1:9", "--proxy-bypass-list=127.0.0.1;localhost",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
        ])
        context = await browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai", service_workers="block")
        await context.route("**/*", local_only)
        await context.add_cookies([{"name": name, "value": "fixture", "url": "https://www.jd.com/"}
                                   for name in ("thor", "pin")])
        app.state.browser.context = context
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1", trust_env=False) as client:
                (await client.post("/api/auth/login", json={"code": app.state.access.code})).raise_for_status()
                payload = config.model_dump(mode="json")
                payload.update(baitiao_periods=3, max_total_cents=1953,
                               scheduled_at=(datetime.now(CHINA) + timedelta(seconds=2)).isoformat(),
                               window_seconds=35)
                created = await client.post("/api/tasks", json=payload)
                created.raise_for_status()
                task_path = "/api/tasks/" + created.json()["id"]
                (await client.post(task_path + "/start")).raise_for_status()
                await asyncio.wait_for(app.state.engine.job, timeout=48)
                task = (await client.get(task_path)).json()
                if scenario != "fee-quoted":
                    assert shop["submits"] == 1 and task["status"] == "succeeded", task["message"]
                    expected = "paid_verified" if lost_receipt else "pending_payment"
                    assert task["result"]["settlement_state"] == expected
                    assert task["result"]["total_cents"] == 1953
                    assert task["result"]["order_id"] == shop["orders"][0]["id"]
                    if lost_receipt:
                        assert detail_reads and task["result"]["paid_observed_at"]
                        assert (await client.post(task_path + "/resume")).status_code == 409
                    assert (await client.post(task_path + "/start")).status_code == 409
                    assert shop["submits"] == 1
                else:
                    assert task["status"] == "waiting_human" and shop["submits"] == 0, task["message"]
                    assert not task["submit_intent"]
        await browser.close()
