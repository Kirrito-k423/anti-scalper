"""用京东网页上的订单列表、详情和本次白条报价核验同一笔订单。"""

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError

from assistant.models import CHINA, NeedsHuman
from assistant.protection import AccessLimited, check_access, check_page_access
from performance import detail_order_id, paid_evidence
from order_history import BANNER, READ_ROWS, ROWS, SELECTORS


# JD's list timestamps have second resolution. Later purchases stay outside
# this original window even when recovery runs the next day.
CLOCK_SKEW = timedelta(seconds=5)
CREATION_DELAY = timedelta(seconds=60)
POLL_DELAYS = (0, 2, 5, 10)
ID = r"[0-9]{8,24}"
MONEY = r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?)"
LABELLED_ID = re.compile(r"(?m)^[ \t]*(?:订单编号|订单号|子单号)\s*[:：]?\s*(" + ID + r")[ \t]*$")
AMOUNTS = re.compile(
    r"(?m)^\s*(订单实付金额|实付金额|实际支付金额|实付款|应付总额|订单应付金额|应付金额)"
    r"\s*[:：]?\s*[￥¥]?\s*" + MONEY + r"\s*元?\s*$"
)
CHANNEL = re.compile(r"(?m)^[ \t]*(?:支付方式|付款方式|支付渠道|支付工具)[ \t]*[:：]?[ \t]*\n?[ \t]*([^\n]+)$")
BAITIAO = re.compile(r"(?:京东白条|京东白条支付|白条支付|白条)(?:[（(](?:不分期|[0-9]+期(?:免息)?)[）)])?")
CLOSED = re.compile(
    r"(?m)^\s*(?:(?:订单状态|交易状态|支付状态|付款状态)\s*[:：]?\s*)?"
    r"(?:已取消|已关闭|已作废|订单已取消|订单取消|订单关闭|交易关闭|退款成功|已退款)\s*$"
)
PENDING = re.compile(
    r"(?m)^\s*(?:(?:订单状态|交易状态|支付状态|付款状态)\s*[:：]?\s*)?"
    r"(?:待付款|等待付款|等待支付|待支付|未支付|未付款)\s*$"
)


@dataclass(frozen=True)
class Detail:
    credit_order: bool = False
    pending: bool = False
    paid: bool = False
    merchant_paid_at: str | None = None


def detail_evidence(text, order_id, cents, periods, receipt_discount=0):
    """A cancelled or contradictory detail cannot corroborate an order."""
    text = text.replace("\xa0", " ").replace("\r", "")
    if CLOSED.search(text):
        raise NeedsHuman("京东详情显示订单已取消、关闭或退款。")
    ids = set(LABELLED_ID.findall(text))
    if ids and ids != {order_id}:
        raise NeedsHuman("京东详情显示的订单号与候选记录冲突。")
    amounts = set()
    for label, value in AMOUNTS.findall(text):
        amount = Decimal(value.replace(",", "")) * 100
        # Some JD pages show the pre-incentive amount due next to the net
        # amount actually paid. A gross amount never proves a payment.
        if amount != cents and not ("应付" in label and receipt_discount > 0 and amount == cents + receipt_discount):
            raise NeedsHuman("京东详情的应付或实付金额与本次白条报价不一致。")
        amounts.add(amount)
    channels = {label.strip() for label in CHANNEL.findall(text)}
    credit = bool(channels) and all(BAITIAO.fullmatch(label) for label in channels)
    for label in channels:
        term = re.search(r"([0-9]+)期|不分期", label)
        if credit and term and (int(term[1]) if term[1] else 1) != periods:
            raise NeedsHuman("京东详情的白条期数与提交时选择的期数不一致。")
    if any(re.search("微信|银行卡|储蓄卡|信用卡|组合支付|混合支付|余额支付|先享后付", label) for label in channels):
        raise NeedsHuman("京东详情的付款方式与本次白条方案不一致。")
    if ids != {order_id} or cents not in amounts:
        return Detail()
    normalized = LABELLED_ID.sub(lambda match: f"订单编号：{match[1]}", text)
    normalized = AMOUNTS.sub(lambda match: match[0].replace(",", ""), normalized)
    paid = paid_evidence(normalized, order_id, cents)
    pending = bool(PENDING.search(text))
    if paid is not None and pending:
        raise NeedsHuman("京东详情同时显示待付款和已支付信息，付款状态存在冲突。")
    return Detail(credit, pending, paid is not None,
                  paid.get("merchant_paid_at") if paid else None)


async def open_list_detail(browser, page, orders_url, order_id, popups):
    """Follow the detail control belonging to this order on JD's own listing."""
    parts = urlsplit(orders_url)
    if (parts.scheme, parts.netloc) != ("https", "order.jd.com"):
        return None
    await page.goto(orders_url, wait_until="domcontentloaded", timeout=7000)
    await check_page_access(browser, page)
    cards = page.locator(ROWS)
    try:
        await cards.first.wait_for(state="attached", timeout=3000)
    except BrowserError:
        return None
    rows = await cards.evaluate_all(READ_ROWS, dict(SELECTORS, banner=BANNER))
    matches = [row for row in rows if not row["banner"] and set(row["ids"]) == {order_id}]
    if len(matches) != 1:
        return None
    card = cards.nth(matches[0]["index"])
    action = card.get_by_text("订单详情", exact=True)
    if await action.count() != 1 or not await action.is_visible():
        return None
    source_url = page.url
    await action.click(timeout=3000)
    # The merchant can navigate this tab or open a new one. Subscribe on the
    # source tab so unrelated tabs never supply an order or get closed here.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if len(popups) > 1:
            raise NeedsHuman("订单详情同时打开了多个窗口，未能唯一核实。")
        target = popups[0] if popups else page
        oid = detail_order_id(target.url)
        if oid:
            if oid != order_id:
                raise NeedsHuman("订单详情链接指向了其他订单号。")
            return target
        if target.url != "about:blank" and (popups or target.url != source_url):
            return target
        await asyncio.sleep(.1)
    return None


async def read_detail(browser, order_id, cents, periods, orders_url=None, receipt_discount=0):
    """Read an official single-order detail; never interact with a payment control."""
    if not re.fullmatch(ID, order_id):
        raise NeedsHuman("候选订单号格式不明确。")
    check_access(browser)
    context = await browser.ensure()
    page = await context.new_page()
    popups = []
    def opened(popup):
        popups.append(popup)
    page.on("popup", opened)
    keep = None
    target = page
    try:
        selected = await open_list_detail(browser, page, orders_url, order_id, popups) if orders_url else None
        if selected is None:
            await page.goto(f"https://details.jd.com/normal/item.action?orderid={order_id}",
                            wait_until="domcontentloaded", timeout=7000)
        else:
            target = selected
        text = await check_page_access(browser, target)
        if detail_order_id(target.url) != order_id:
            return Detail()
        if not LABELLED_ID.search(text) or not AMOUNTS.search(text):
            try:
                await target.wait_for_function("""() => {
                    const text = document.body.innerText;
                    return /订单编号|订单号|子单号/.test(text) && /实付款|实付金额|实际支付金额|应付总额|应付金额/.test(text);
                }""", timeout=2500)
            except BrowserError:
                pass
            text = await check_page_access(browser, target)
        if detail_order_id(target.url) != order_id:
            return Detail()
        return detail_evidence(text, order_id, cents, periods, receipt_discount)
    except AccessLimited:
        keep = target
        raise
    except BrowserError:
        return Detail()
    finally:
        page.remove_listener("popup", opened)
        for tab in [*popups, page]:
            if tab is not keep and not tab.is_closed():
                await tab.close()


def matching_orders(orders, baseline, config, since, total, expected_id, discount=0):
    until = min(since + CREATION_DELAY, datetime.now(CHINA) + CLOCK_SKEW)
    prices = {total}
    if expected_id and type(discount) is int and discount > 0:
        prices.add(total + discount)
    return [o for o in orders
            if o["id"] not in baseline and (expected_id is None or expected_id == o["id"])
            and o["stamp"] and since - CLOCK_SKEW <= o["stamp"] <= until
            and o["skus"] == {config.product.sku} and o["quantity"] == config.quantity and o["total"] in prices]


async def reconcile(adapter, config, baseline, since, total, discount=0):
    from baitiao_config import BaitiaoOrderResult

    read_baseline = getattr(adapter, "baitiao_saved_baseline", None)
    stored = read_baseline() if read_baseline else None
    if read_baseline and (not isinstance(stored, list) or stored != baseline):
        raise NeedsHuman("未取得本次提交前完整的历史订单记录。")
    last_reason = "京东订单列表暂未显示与本次提交时间、商品、数量和金额一致的新订单。"
    for delay in getattr(adapter, "credit_poll_delays", POLL_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        if adapter.submit_probe is not None:
            adapter.submit_probe.check()
        visible = await adapter._visible_order()
        if visible and not adapter.expected_order_id:
            adapter._api_order(visible)
        if adapter._candidate_conflict:
            raise NeedsHuman("本次提交的回执返回了相互冲突的订单号。")
        expected = adapter.expected_order_id
        if not expected and not isinstance(stored, list):
            raise NeedsHuman("本次提交缺少订单号和可比对的历史订单记录。")
        if expected and expected in baseline:
            raise NeedsHuman("提交回执指向历史订单。")
        orders = await adapter._orders(config, since=since, baseline=baseline)
        matches = matching_orders(orders, baseline, config, since, total, expected, discount)
        if len(matches) > 1:
            raise NeedsHuman("提交时间范围内出现多笔符合条件的订单，无法唯一归属。")
        if not matches:
            if getattr(adapter, "_credit_identity_pending", False):
                raise NeedsHuman("京东收银台正在等待本人完成身份验证，目前还没有已核实的订单。")
            continue
        row = matches[0]
        if row.get("cancelled"):
            raise NeedsHuman("京东显示该笔订单已取消或关闭。")
        detail = await read_detail(adapter.browser, row["id"], total, config.baitiao_periods,
                                   adapter.urls.orders, discount if expected else 0)
        # An API receipt may arrive while the read-only details GET is in flight.
        if adapter.submit_probe is not None:
            adapter.submit_probe.check()
        if adapter._candidate_conflict or adapter.expected_order_id not in (None, row["id"]):
            raise NeedsHuman("本次提交回执与订单列表候选号冲突。")
        if not adapter.expected_order_id:
            if not detail.credit_order:
                last_reason = "已找到符合条件的新增订单，京东详情暂未同时确认订单号、付款方式和金额。"
                continue
            record = getattr(adapter, "baitiao_on_history_order", None)
            if record is None:
                raise NeedsHuman("缺少本次任务的订单回执保存入口。")
            if not record(row["id"]):
                raise NeedsHuman("该订单未能唯一关联至本次提交记录。")
            adapter.expected_order_id = row["id"]
        state = "paid_verified" if detail.paid else "pending_payment" if row["pending"] or detail.pending else "order_verified"
        return BaitiaoOrderResult(
            outcome="created", order_id=row["id"], sku=config.product.sku, total_cents=total,
            message="已自动核实本次订单。", settlement_state=state, url=adapter.urls.orders,
            checkout_quote_cents=total, order_list_cents=row["total"], paid_verified_cents=total if detail.paid else None,
            merchant_paid_at=detail.merchant_paid_at, paid_observed_ns=time.monotonic_ns() if detail.paid else None,
            paid_observed_at=datetime.now(CHINA).isoformat(timespec="milliseconds") if detail.paid else None,
        )
    raise NeedsHuman(last_reason)
