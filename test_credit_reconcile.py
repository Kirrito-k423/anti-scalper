"""白条回执丢失、同款重复和跨进程只读核验。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright

from local_platform import configure_browser_cache

configure_browser_cache()

from assistant.models import CHINA, NeedsHuman
from credit_reconcile import Detail, detail_evidence, read_detail, reconcile


OID = "810000000001"
SKU = "910000000001"
PAID = f"订单编号：{OID}\n实付金额：￥19.53\n支付方式：京东白条\n支付状态：已支付\n支付时间：2026-01-01 10:00:01"
WHEN = datetime(2026, 1, 1, 10, tzinfo=CHINA)


def row(oid=OID, **fields):
    return dict(dict(id=oid, skus={SKU}, quantity=1, stamp=WHEN, total=1953, pending=False), **fields)


class Recovery:
    expected_order_id = None
    submit_probe = None
    _candidate_conflict = False
    credit_poll_delays = (0,)
    urls = SimpleNamespace(orders="https://order.jd.com/center/list.action")
    browser = None

    def __init__(self, rows, baseline):
        self.rows, self.baseline = rows, baseline
        self.reads = 0
        self.recorded = []

    async def _visible_order(self):
        return None

    async def _orders(self, *_args, **_kwargs):
        self.reads += 1
        return self.rows

    def baitiao_saved_baseline(self):
        return self.baseline

    def baitiao_on_history_order(self, oid):
        self.recorded.append(oid)
        return True


def run(adapter, discount=0):
    cfg = SimpleNamespace(product=SimpleNamespace(sku=SKU), quantity=1, baitiao_periods=1)
    return reconcile(adapter, cfg, [], WHEN, 1953, discount)


@pytest.mark.asyncio
async def test_delayed_list_order_and_paid_credit_detail(monkeypatch):
    adapter = Recovery([], [])
    adapter.credit_poll_delays = (0, 0)
    async def delayed(*args, **kwargs):
        adapter.reads += 1
        return [] if adapter.reads == 1 else [row()]
    adapter._orders = delayed
    async def detail(*_):
        return detail_evidence(PAID, OID, 1953, 1)
    monkeypatch.setattr("credit_reconcile.read_detail", detail)
    first = await run(adapter)
    assert first.settlement_state == "paid_verified" and first.paid_observed_at
    assert datetime.fromisoformat(first.merchant_paid_at).year == 2026
    again = await run(adapter)
    assert again.order_id == first.order_id and adapter.recorded == [OID]
    assert adapter.reads == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("entries,baseline,reason", [
    ([row(stamp=WHEN + timedelta(hours=1))], [], "暂未显示"),
    ([row(), row("810000000002")], [], "多笔"),
    ([row(cancelled=True)], [], "取消"),
    ([row()], None, "历史订单"),
    ([row()], [OID], "历史订单"),
    ([row(total=2000)], [], "暂未显示"),
    ([row(skus={"999900009999"})], [], "暂未显示"),
    ([row(quantity=2)], [], "暂未显示"),
])
async def test_history_only_checks_original_window_and_matching_data(entries, baseline, reason):
    adapter = Recovery(entries, baseline)
    with pytest.raises(NeedsHuman, match=reason):
        await run(adapter)
    assert adapter.recorded == []


@pytest.mark.asyncio
async def test_detail_without_credit_cannot_bind_missing_api_receipt(monkeypatch):
    adapter = Recovery([row()], [])
    async def detail(*_):
        return detail_evidence(PAID.replace("支付方式：京东白条", "本周白条优惠"), OID, 1953, 1)
    monkeypatch.setattr("credit_reconcile.read_detail", detail)
    with pytest.raises(NeedsHuman, match="付款方式"):
        await run(adapter)
    assert adapter.recorded == []


@pytest.mark.parametrize("change,reason", [
    (("\n支付状态：已支付", "\n订单状态：已取消"), "取消"),
    (("19.53", "19.54"), "报价"),
    ((OID, "810000000002"), "订单号"),
    (("京东白条", "储蓄卡"), "付款方式"),
    (("京东白条", "京东白条（6期）"), "期数"),
])
def test_conflicting_detail_cannot_confirm_a_credit_order(change, reason):
    with pytest.raises(NeedsHuman, match=reason):
        detail_evidence(PAID.replace(*change), OID, 1953, 1)


@pytest.mark.asyncio
async def test_detail_reader_only_uses_read_only_official_page():
    seen = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium")
        try:
            context = await browser.new_context(service_workers="block")
            async def serve(route):
                seen.append((route.request.method, route.request.url))
                await route.fulfill(content_type="text/html; charset=utf-8",
                                    body="".join(f"<div>{line}</div>" for line in PAID.splitlines()))
            async def ensure():
                return context
            await context.route("**/*", serve)
            got = await read_detail(SimpleNamespace(ensure=ensure), OID, 1953, 1)
            assert got.credit_order and got.paid and not got.pending and not context.pages
            assert seen == [("GET", f"https://details.jd.com/normal/item.action?orderid={OID}")]
        finally:
            await browser.close()


def test_unambiguous_child_detail_and_contradictory_status():
    assert detail_evidence(PAID.replace("订单编号", "子单号"), OID, 1953, 1).paid
    with pytest.raises(NeedsHuman, match="冲突"):
        detail_evidence(PAID + "\n订单状态：待付款", OID, 1953, 1)


@pytest.mark.asyncio
async def test_failed_atomic_candidate_claim_stays_unconfirmed(monkeypatch):
    adapter = Recovery([row()], [])
    adapter.baitiao_on_history_order = lambda oid: False
    async def detail(*_):
        return detail_evidence(PAID, OID, 1953, 1)
    monkeypatch.setattr("credit_reconcile.read_detail", detail)
    with pytest.raises(NeedsHuman, match="唯一关联"):
        await run(adapter)
    assert adapter.expected_order_id is None


def test_detail_amount_with_thousands_grouping():
    assert detail_evidence(PAID.replace("19.53", "5,999.00"), OID, 599900, 1).paid
    assert not detail_evidence(PAID.replace("19.53", "5,99.00"), OID, 59900, 1).paid


@pytest.mark.asyncio
async def test_receipt_allows_exact_gross_list_price_without_claiming_payment(monkeypatch):
    adapter = Recovery([row(total=1990, pending=True)], [])
    async def missing_detail(*args):
        return Detail()
    monkeypatch.setattr("credit_reconcile.read_detail", missing_detail)
    with pytest.raises(NeedsHuman, match="暂未显示"):
        await run(adapter, discount=37)
    adapter.expected_order_id = "810000000099"
    with pytest.raises(NeedsHuman, match="暂未显示"):
        await run(adapter, discount=37)
    adapter.expected_order_id = OID
    with pytest.raises(NeedsHuman, match="暂未显示"):
        await run(adapter, discount=36)
    result = await run(adapter, discount=37)
    assert result.settlement_state == "pending_payment"
    assert result.order_list_cents == 1990 and result.checkout_quote_cents == 1953
    assert result.paid_verified_cents is None and result.paid_observed_at is None


ONLINE = (f"订单号：{OID}\n付款成功\n付款方式：在线支付\n付款时间：\n2026-01-01 10:00:01"
          "\n支付优惠：\n¥0.37\n应付总额：¥19.90\n实付款：\n¥19.53")


def test_net_amount_and_merchant_payment_evidence_only():
    verified = detail_evidence(ONLINE, OID, 1953, 1, receipt_discount=37)
    assert verified.paid and not verified.credit_order and verified.merchant_paid_at
    with pytest.raises(NeedsHuman, match="报价"):
        detail_evidence(ONLINE.replace("实付款：\n¥19.53", "实付款：\n¥19.90"), OID, 1953, 1, receipt_discount=37)
    assert not detail_evidence(ONLINE.replace("实付款：\n¥19.53", ""), OID, 1953, 1, receipt_discount=37).paid


@pytest.mark.asyncio
@pytest.mark.parametrize("popup", [True, False], ids=["popup", "same-tab"])
async def test_merchant_detail_from_the_matching_order_card(popup):
    orders_url = "https://order.jd.com/center/list.action"
    detail_url = f"https://details.jd.com/normal/item.action?orderid={OID}&PassKey=mock-only"
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium")
        try:
            context = await browser.new_context(service_workers="block")
            requests = []
            async def serve(route):
                url = route.request.url
                requests.append((route.request.method, url))
                if url == orders_url:
                    action = f"window.open('{detail_url}')" if popup else f"location.href='{detail_url}'"
                    html = (f"<div data-order-id='810000000009'><button>订单详情</button></div>"
                            f"<div data-order-id='{OID}'><button onclick=\"{action}\">订单详情</button></div>")
                elif url == detail_url:
                    html = "".join(f"<div>{line}</div>" for line in ONLINE.splitlines())
                else:
                    return await route.abort()
                await route.fulfill(content_type="text/html; charset=utf-8", body=html)
            async def ensure():
                return context
            await context.route("**/*", serve)
            evidence = await read_detail(SimpleNamespace(ensure=ensure), OID, 1953, 1, orders_url, 37)
            assert evidence.paid and not evidence.credit_order
            assert requests == [("GET", orders_url), ("GET", detail_url)]
            assert not context.pages
        finally:
            await browser.close()
