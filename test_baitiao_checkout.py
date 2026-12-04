"""用真实 Chromium 与本地拦截页面验证白条方案。没有联网或真实借款。"""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from playwright.async_api import ElementHandle, Error as BrowserError, Locator, async_playwright

from local_platform import UPSTREAM, configure_browser_cache
import sys

configure_browser_cache()
sys.path.insert(0, str(UPSTREAM))
from assistant.adapters.jd import JDUrls
from assistant.models import CHINA, NeedsHuman, Product
from baitiao_checkout import BaitiaoJDAdapter, _terms
from baitiao_config import BaitiaoTaskConfig


URL = "https://trade.jd.com/shopping/order/getOrderInfo.action"
CART = "https://cart.jd.com/cart_index"
SKU = "123456789012"
CHECKOUT = """<meta charset="utf-8">
<div data-testid="checkout-goods"><a href="https://item.jd.com/123456789012.html">样例水</a><span data-testid="quantity">1</span></div>
<div data-testid="shipping-address">测试小区</div>
<div class="payment-channel"><div class="notNewJdpay-test">
<label class="modePaymentLi-test"><input type="checkbox" checked>京东白条国家贴息<br>消费信贷服务</label>
<div id="single" class="modePayment_main-test highlighting-test"><span class="planFeeInfo-test">不分期</span><br><span class="planFeeDoc-test">0服务费</span><br>减0.37元</div>
<div id="three" class="modePayment_main-test"><span class="planFeeInfo-test">¥6.51×3期</span><br><span class="planFeeDoc-test">0服务费</span><br>减0.37元</div>
</div><div><label class="modePaymentLi-test"><input type="checkbox">银行卡</label></div></div>
<div class="payment-summary-item">商品总额<br>含商品金额<br>￥19.90</div>
<div class="payment-action"><div class="payment-action-total"><div class="priceInfo"><span class="price">19.53</span></div></div><button class="btn-primary">打白条</button></div>
<script>window.submits=0;document.querySelector('button').onclick=()=>window.submits++;
for(const row of document.querySelectorAll('.modePayment_main-test'))row.onclick=()=>{document.querySelector('.highlighting-test').classList.remove('highlighting-test');row.classList.add('highlighting-test')};</script>"""


@pytest_asyncio.fixture
async def flow(tmp_path):
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chromium")
        context = await browser.new_context(service_workers="block")
        page = await context.new_page()
        cart = f'<meta charset="utf-8"><section data-rowgid="r"><input type="checkbox" checked><a href="https://item.jd.com/{SKU}.html">样例</a></section><button onclick="location.href=\'{URL}\'">去结算 (1)</button>'
        content = {"checkout": CHECKOUT}

        async def fixture(route):
            if route.request.url in (URL, CART):
                await route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=cart if route.request.url == CART else content["checkout"],
                )
            elif route.request.url in (f"https://item.jd.com/{SKU}.html", "https://item.jd.com/100000000000.html"):
                await route.fulfill(content_type="text/html", body="Local product detail")
            else:
                await route.abort()

        await context.route("**/*", fixture)
        await page.goto(CART)

        async def ensure():
            return context

        adapter = BaitiaoJDAdapter(SimpleNamespace(ensure=ensure), tmp_path, JDUrls(cart=CART))
        adapter.page, adapter.cart_ready = page, True
        adapter.baitiao_task_id = "sandbox-task"
        adapter.baitiao_submit_intent = lambda: "synthetic-intent"
        adapter.before_dispatch = lambda: None
        config = BaitiaoTaskConfig(
            product=Product(sku=SKU, title="样例", url="https://example.invalid"),
            baitiao_periods=3,
            scheduled_at=datetime.now(CHINA) - timedelta(seconds=1),
            window_seconds=120,
            max_total_cents=2000,
            address_hint="测试小区",
        )
        try:
            yield adapter, config, page, content
        finally:
            await adapter.aclose()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("periods", [1, 3])
async def test_checkout_selects_explicit_zero_fee_and_clicks_once(flow, periods):
    adapter, config, page, _ = flow
    cfg = config.model_copy(update={"baitiao_periods": periods})
    checked = await adapter.checkout(cfg)
    assert checked.total_cents == 1953
    assert await page.locator(".highlighting-test").get_attribute("id") == ("single" if periods == 1 else "three")
    await adapter.submit(cfg)
    assert await page.evaluate("window.submits") == 1
    with pytest.raises(NeedsHuman, match="已经尝试提交"):
        await adapter.submit(cfg)
    assert await page.evaluate("window.submits") == 1
    assert adapter._receipt_path().exists()
    with pytest.raises(NeedsHuman):
        await adapter.enter_payment(cfg)
    assert not adapter.payment_entered


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fee", "footnote", "period", "amount", "other_payment", "button", "verify"])
async def test_changed_terms_or_authentication_stops_before_credit_click(flow, change):
    adapter, cfg, page, _ = flow
    await adapter.checkout(cfg)
    js = {
        "fee": "document.querySelector('#three .planFeeDoc-test').innerText='含服务费¥0.08/期'",
        "footnote": "document.querySelector('#three').append('每期另收0.08元服务费')",
        "period": "document.querySelector('#single').click()",
        "amount": "document.querySelector('.price').innerText='21.00'",
        "other_payment": "document.querySelectorAll('.payment-channel input')[1].checked=true",
        "button": "document.querySelector('.btn-primary').innerText='立即开通'",
        "verify": "document.body.prepend('请输入短信验证码')",
    }
    await page.evaluate(js[change])
    with pytest.raises(NeedsHuman):
        await adapter.submit(cfg)
    assert await page.evaluate("window.submits") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "document.querySelector('#three .planFeeDoc-test').innerText='含服务费¥0.08/期'",
        "document.querySelector('[data-testid=checkout-goods] a').href='https://item.jd.com/100000000000.html'",
        "document.body.append('请同意新增借款协议')",
        "Date.now=()=>Number.MAX_SAFE_INTEGER",
    ],
)
async def test_baitiao_changes_between_final_read_and_actual_click(flow, change):
    adapter, cfg, page, _ = flow
    await adapter.checkout(cfg)
    # Simulate a rerender between the final assertion and the eventual browser click.
    await page.evaluate(
        "document.querySelector('.btn-primary').addEventListener('pointerdown',()=>{" + change + "},{once:true})"
    )
    with pytest.raises(NeedsHuman):
        await adapter.submit(cfg)
    assert await page.evaluate("window.submits") == 0
    saved = json.loads(adapter._receipt_path().read_text())
    assert saved["dispatch_state"] == "click_guard_blocked"
    assert saved["dispatch_guard_event"] in {"mousedown", "pointerup", "mouseup", "click"}
    assert saved["dispatch_guard_reason"] in {"offer", "checkout", "window"}


@pytest.mark.asyncio
async def test_verification_dialog_opened_by_the_merchant_stays_available(flow):
    adapter, cfg, page, content = flow
    content["checkout"] = CHECKOUT.replace('<div class="payment-action">',
        '<form><button type="submit" id="verify" hidden>确认</button><div class="payment-action">').replace(
        '<button class="btn-primary">打白条</button></div>',
        '<button type="button" class="btn-primary">打白条</button></div></form>') + """
    <script>
      document.querySelector('.btn-primary').onclick=()=>{
        window.submits++;
        const dialog=document.createElement('section');
        dialog.setAttribute('role','dialog');
        dialog.innerText='请在京东完成验证';
        document.body.append(dialog);
        document.querySelector('form').requestSubmit(document.querySelector('#verify'));
      };
      document.querySelector('form').onsubmit=ev=>{ev.preventDefault();window.openVerification=true};
    </script>"""
    await adapter.checkout(cfg)
    await adapter.submit(cfg)
    assert await page.get_by_role("dialog").is_visible()
    assert await page.evaluate("window.submits===1 && window.openVerification===true")
    assert json.loads(adapter._receipt_path().read_text())["dispatch_state"] == "click_returned"


@pytest.mark.asyncio
@pytest.mark.parametrize("change_sku", [False, True])
async def test_trial_rerender_refreshes_unchanged_fields_once(flow, monkeypatch, change_sku):
    adapter, cfg, page, content = flow
    content["checkout"] = CHECKOUT.replace("打白条</button>", "打白条<span hidden>其他文字</span></button>").replace(
        "样例水</a>", "样例水</a><span class='title-x'><span class='ellipsis-x'>样例水</span></span>"
    )
    logs = []
    adapter.on_diagnostic = logs.append
    await adapter.checkout(cfg)
    proof = adapter.checkout_proof
    original_click = Locator.click
    trials = []

    async def render_during_trial(locator, *args, **kwargs):
        await original_click(locator, *args, **kwargs)
        if kwargs.get("trial"):
            trials.append(1)
            await page.evaluate("document.querySelector('.ellipsis-x').onclick=()=>{}")
            if change_sku:
                await page.evaluate("document.querySelector('[data-testid=checkout-goods] a').href='https://item.jd.com/100000000000.html'")

    monkeypatch.setattr(Locator, "click", render_during_trial)
    if change_sku:
        with pytest.raises(NeedsHuman):
            await adapter.submit(cfg)
        assert adapter.checkout_proof is proof
        assert await page.evaluate("window.submits") == 0
        assert json.loads(adapter._receipt_path().read_text())["dispatch_state"] == "prepared"
        assert any("尚未调用提交点击" in line for line in logs)
    else:
        await adapter.submit(cfg)
        assert adapter.checkout_proof is not proof
        assert await page.evaluate("window.submits") == 1
        assert json.loads(adapter._receipt_path().read_text())["dispatch_state"] == "click_returned"
    assert len(trials) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["same", "other-destination", "spec", "photo", "row", "second-row"])
async def test_repeated_sku_callback_rerender_uses_verified_product_row(flow, change):
    adapter, cfg, page, content = flow
    before = CHECKOUT.index('<div data-testid="checkout-goods">')
    after = CHECKOUT.index('<div data-testid="shipping-address">')
    row = """<div class="sku-item"><div class="title-sample"><span class="ellipsis-sample">样例水</span></div>
      <div class="sku-sample"><span>500 毫升</span></div><img src="https://images.example.invalid/item.jpg" width="24" height="24">
      <span data-testid="quantity">1</span></div>"""
    content["checkout"] = CHECKOUT[:before] + row + CHECKOUT[after:] + """
      <script>
        window.detailSku = '123456789012'; window.opens = 0;
        function render() {
          const destination = 'https://item.jd.com/' + window.detailSku + '.html';
          document.querySelector('.ellipsis-sample').onclick = () => {window.opens++; window.open(destination)};
        }
        render(); setInterval(render, 8);
        document.querySelector('.btn-primary').addEventListener('pointerdown', render);
      </script>"""
    await adapter.checkout(cfg)
    if change == "other-destination":
        await page.evaluate("detailSku='100000000000'; render()")
    elif change != "same":
        update = {
            "spec": "document.querySelector('.sku-sample span').textContent='1 升'",
            "photo": "document.querySelector('.sku-item img').src='https://images.example.invalid/other.jpg'",
            "row": "r.replaceWith(r.cloneNode(true))",
            "second-row": "r.after(r.cloneNode(true))",
        }[change]
        await page.evaluate("document.querySelector('.btn-primary').addEventListener('pointerdown',()=>{"
                            "const r=document.querySelector('.sku-item');" + update + "},{once:true})")
    if change == "same":
        observed = await page.evaluate("window.opens")
        await adapter.submit(cfg)
        assert await page.evaluate("window.opens") > observed
        assert await page.evaluate("window.submits") == 1
    else:
        with pytest.raises(NeedsHuman):
            await adapter.submit(cfg)
        assert await page.evaluate("window.submits") == 0


@pytest.mark.asyncio
async def test_dispatch_error_preserves_uncertain_click_and_redacts_diagnostics(flow, monkeypatch):
    adapter, cfg, page, _ = flow
    await adapter.checkout(cfg)
    logs = []
    adapter.on_diagnostic = logs.append

    async def failed_click(*args, **kwargs):
        assert json.loads(adapter._receipt_path().read_text())["dispatch_state"] == "click_attempted"
        raise BrowserError("private-url-and-page-text")

    monkeypatch.setattr(ElementHandle, "click", failed_click)
    with pytest.raises(BrowserError):
        await adapter.submit(cfg)
    assert await page.evaluate("window.submits") == 0
    assert any("浏览器错误" in line and "已尝试点击" in line for line in logs)
    assert all("private-url-and-page-text" not in line for line in logs)
    with pytest.raises(NeedsHuman, match="已经尝试提交"):
        await adapter.submit(cfg)


@pytest.mark.asyncio
async def test_recovery_verifies_only_new_matching_order_and_bound_intent(flow):
    adapter, cfg, page, _ = flow
    await adapter.checkout(cfg)
    await adapter.submit(cfg)
    now = datetime.now(CHINA)
    oid = "90000000012345"
    adapter.expected_order_id = oid
    entry = dict(id=oid, skus={SKU}, quantity=1, total=1953, stamp=now, pending=False)

    async def orders(*a, **kw):
        return [entry]

    adapter._orders = orders
    matched = await adapter.verify(cfg, [], now)
    assert matched.outcome == "created" and matched.settlement_state == "order_verified"
    entry["pending"] = True
    assert (await adapter.verify(cfg, [], now)).settlement_state == "pending_payment"
    adapter.baitiao_submit_intent = lambda: "different-attempt"
    assert (await adapter.verify(cfg, [], now)).outcome == "unknown"
    assert await page.evaluate("window.submits") == 1


@pytest.mark.parametrize(
    ("info", "fee", "total"),
    [
        ("¥6.59×3期", "含服务费¥0.08/期", 1953),
        ("¥6.52×3期", "0服务费", 1953),
        ("¥6.51×6期", "0服务费", 1953),
        ("¥6.51×3期", "免息", 1953),
    ],
)
def test_zero_fee_requires_exact_installment_total_and_explicit_fee(info, fee, total):
    with pytest.raises(NeedsHuman):
        _terms(3, info, fee, info + " " + fee + " 减0.37元", total, ["商品总额 含商品金额 ￥19.90"])


def test_full_schedule_rounding_and_partial_schedule():
    schedule = "3期免息\n0服务费\n第1期 ￥6.52\n第2期 ￥6.52\n第3期 ￥6.51"
    summary = ["商品总额 ￥19.55"]
    assert _terms(3, "3期免息", "0服务费", schedule, 1955, summary).installments == (652, 652, 651)
    with pytest.raises(NeedsHuman):
        _terms(3, "3期免息", "0服务费", schedule.replace("第3期", "第2期"), 1955, summary)


@pytest.mark.parametrize(
    ("periods", "info", "extra"),
    [
        (1, "不分期", "到期应还￥20.53"),
        (3, "¥6.51×3期", "仅限首期"),
        (3, "¥6.51×3期", "另付¥1.00"),
    ],
)
def test_unexplained_financial_terms_never_authorize_credit(periods, info, extra):
    with pytest.raises(NeedsHuman):
        _terms(periods, info, "0服务费", f"{info}\n0服务费\n{extra}", 1953, ["商品总额 ￥19.53"])


@pytest.mark.asyncio
async def test_advertised_fee_stops_before_selecting_installments(flow):
    adapter, cfg, page, content = flow
    content["checkout"] = CHECKOUT.replace(
        '¥6.51×3期</span><br><span class="planFeeDoc-test">0服务费',
        '¥6.59×3期</span><br><span class="planFeeDoc-test">含服务费¥0.08/期',
    )
    with pytest.raises(NeedsHuman, match="零分期服务费"):
        await adapter.checkout(cfg)
    assert await page.locator(".highlighting-test").get_attribute("id") == "single"
    assert await page.evaluate("window.submits") == 0


@pytest.mark.asyncio
async def test_stop_during_final_button_wait_blocks_credit_click(flow, monkeypatch):
    adapter, cfg, page, _ = flow
    event = asyncio.Event()
    adapter.baitiao_stop_event = event
    await adapter.checkout(cfg)
    original = ElementHandle.click

    async def delayed_click(button, *args, **kwargs):
        await button.evaluate("b=>{b.disabled=true; setTimeout(()=>b.disabled=false,260)}")
        asyncio.get_running_loop().call_later(0.03, event.set)
        return await original(button, *args, **kwargs)

    monkeypatch.setattr(ElementHandle, "click", delayed_click)
    with pytest.raises(NeedsHuman):
        await adapter.submit(cfg)
    assert event.is_set() and await page.evaluate("window.submits") == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main(["-q", __file__]))
