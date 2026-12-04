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
    raise SystemExit(pytest.main(["-q", str(Path(__file__).resolve())]))

import httpx
import pytest
from playwright.async_api import async_playwright

from local_platform import PIN, UPSTREAM, configure_browser_cache

configure_browser_cache()
sys.path.insert(0, str(UPSTREAM))
from assistant import app as upstream
from assistant.adapters.jd import JDAdapter, JDUrls
from assistant.models import CHINA
from tests.conftest import config
from tests.test_browser_flow import mock_shop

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
async def test_checkout_and_paid_detail(config, mock_shop, tmp_path, monkeypatch):
    shop, origin = mock_shop
    shop.update(total=300, inCart=False, modernCheckout=True, modernOrders=True)
    urls = JDUrls(product=origin + "/?stage=product&sku={sku}", cart=origin + "/?stage=cart",
                  orders=origin + "/?stage=orders")
    data = tmp_path / "isolated-data"
    monkeypatch.setattr(upstream, "lan_ips", lambda: [])
    app = upstream.create_app(data, lambda: JDAdapter(app.state.browser, data, urls))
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
