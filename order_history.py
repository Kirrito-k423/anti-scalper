"""读取京东订单列表中的普通订单、拆单子单以及父单横幅。"""

import re
from datetime import datetime, timedelta

from playwright.async_api import TimeoutError as BrowserTimeout

from assistant.adapters.jd import JDAdapter, SELECTORS, money_cents
from assistant.models import CHINA, NeedsHuman
from assistant.protection import AccessLimited, check_access, check_page_access


BANNER = '[class^="splitBanner-"]'
ROWS = f'{SELECTORS["order_cards"]}, {BANNER}'
EMPTY = r"没有相关订单|暂无订单|还没有订单"
ORDER_ID = r"[0-9]{8,}"
STAMP = r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}"

# Read a consistent list snapshot before a candidate detail can navigate away.
# Only extract order facts. In particular, product titles and tracking URLs
# need not leave the page.
READ_ROWS = r"""(nodes, s) => {
    const text = n => (n?.innerText || '').trim();
    const fields = (root, selector) => [...root.querySelectorAll(selector)];
    const labeledValues = (root, labelSel, valueSel, validLabel) =>
        fields(root, labelSel).filter(n => /^(订单编号|订单号|子单号)\s*[:：]?$/.test(text(n)))
            .map(n => validLabel(text(n)) && n.nextElementSibling?.matches(valueSel) ? text(n.nextElementSibling) : '');
    return nodes.flatMap((n, index) => {
        if (n.matches(s.banner)) {
            const ids = fields(n, '[class^="infoGroup-"]').flatMap(group =>
                labeledValues(group, '[class^="label-"]', '[class^="value-"]', label => !label.startsWith('子单号')));
            const children = n.nextElementSibling;
            const childCards = children ? [children, ...fields(children, s.order_cards)] : [];
            const hasChildren = children && !children.matches(s.banner) && !children.querySelector(s.banner)
                && childCards.some(card => card.matches(s.order_cards) && card.querySelector('[class*="splitOrderHeader-"]'));
            return [{index, banner: true, hasChildren: Boolean(hasChildren), ids}];
        }
        if (n.querySelector(s.order_cards)) return [];
        const splitHeader = n.querySelector('[class*="splitOrderHeader-"]');
        const header = splitHeader || n.querySelector('[class^="header-"], .tr-th, .order-hd, .order-head, thead, [data-testid="order-header"]');
        const metas = fields(header || n, '[class^="orderMetas-"]');
        const ids = [];
        const acceptsLabel = label => !splitHeader || label.startsWith('子单号');
        for (const meta of metas) {
            if (meta.querySelector('[class^="metaLabel-"]')) {
                ids.push(...labeledValues(meta, '[class^="metaLabel-"]', '[class^="metaValue-"]', acceptsLabel));
            } else {
                // Earlier orderMetas cards put the number directly below a plain-text label.
                const match = /^(订单号|订单编号|子单号)\s*[:：]?\s*([0-9]{8,})$/.exec(text(meta));
                if (match) ids.push(acceptsLabel(match[1]) ? match[2] : '');
            }
        }
        if (!metas.length && header) {
            // Older headers have a text label next to the number without orderMetas.
            // A product title or shipment number in the order body is never ID evidence.
            for (const m of text(header).matchAll(/(?:^|\n)\s*(订单编号|订单号|子单号)\s*[:：]?\s*([0-9]{8,})(?=\s|$)/g))
                ids.push(acceptsLabel(m[1]) ? m[2] : '');
        }
        if (splitHeader && !ids.length) ids.push('');
        if (n.hasAttribute('data-order-id')) ids.push(n.getAttribute('data-order-id'));
        const attr = /^(?:tb-|order-)?([0-9]{8,})$/.exec(n.id);
        if (attr) ids.push(attr[1]);
        const skus = new Set();
        for (const a of fields(n, 'a[href]')) {
            let url;
            try { url = new URL(a.href, document.baseURI); } catch { continue; }
            if (url.hostname === 'item.jd.com') {
                const sku = /^\/([0-9]{8,16})\.html$/.exec(url.pathname);
                if (sku) skus.add(sku[1]);
                continue;
            }
            if (url.origin === location.origin || /(^|\.)jd\.com$/.test(url.hostname)) {
                for (const [name, value] of url.searchParams) {
                    if (name.toLowerCase() === 'orderid') ids.push(value);
                }
            }
        }
        const cardText = text(n);
        const time = n.querySelector(s.order_time);
        const states = fields(n, '[class^="statusText-"], .order-status, .status, [data-testid="order-status"]');
        const cancelled = states.some(el => /^(?:已取消|订单取消|订单已取消|交易关闭|交易已关闭|订单关闭|已关闭|已作废)$/.test(text(el)));
        return [{index, banner: false, ids, skus: [...skus], stamp: time?.title || text(time),
                 prices: fields(n, s.order_total).map(text), quantities: fields(n, s.quantity).map(text),
                 cancelled, pending: /待付款|等待付款|等待支付|立即付款/.test(cardText)}];
    });
}"""


def _order(row):
    ids = set(row["ids"])
    if len(ids) != 1 or not re.fullmatch(ORDER_ID, next(iter(ids))):
        raise NeedsHuman("订单号解析失败，请核对订单列表中普通订单号或拆单的子单号")
    record = dict(id=ids.pop(), skus=set(), stamp=None, total=None, quantity=None, pending=False, cancelled=False)
    if row["banner"]:
        if not row["hasChildren"]:
            raise NeedsHuman("拆单组尚未显示子单明细，请核对订单列表")
        # A parent ID is history evidence only. Its children carry the goods,
        # amounts and states used to decide whether a particular order matches.
        return record

    record.update(skus=set(row["skus"]), pending=row["pending"], cancelled=row["cancelled"])
    if match := re.search(STAMP, row["stamp"]):
        try:
            record["stamp"] = datetime.strptime(match.group(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CHINA)
        except ValueError:
            pass
    for raw in row["prices"]:
        try:
            record["total"] = money_cents(raw)
            break
        except NeedsHuman:
            continue
    quantities = [int(match[1]) for raw in row["quantities"]
                  if (match := re.fullmatch(r"[xX×*]?\s*(\d+)\s*(?:件|个)?", raw))]
    record["quantity"] = sum(quantities) if quantities else None
    return record


class OrderHistoryJDAdapter(JDAdapter):
    async def baseline(self, config):
        orders = await self._orders(config)
        if any(order["pending"] and config.product.sku in order["skus"] for order in orders):
            raise NeedsHuman("订单列表已有该商品的待付款订单，请先核对并付款")
        if any(order["pending"] and not order["skus"] for order in orders):
            raise NeedsHuman("已有待付款订单但无法确认其商品，请先人工核对订单列表")
        return [order["id"] for order in orders]

    async def _orders(self, config=None, since=None, baseline=None):
        check_access(self.browser)
        context = await self.browser.ensure()
        page = await context.new_page()
        restricted = False
        try:
            await page.goto(self.urls.orders, wait_until="domcontentloaded")
            await check_page_access(self.browser, page)
            try:
                await page.wait_for_function(
                    "([cards, empty]) => document.querySelector(cards) || new RegExp(empty).test(document.body.innerText)",
                    arg=[SELECTORS["order_cards"], EMPTY], timeout=10000,
                )
            except BrowserTimeout:
                await check_page_access(self.browser, page)
                raise NeedsHuman("无法读取订单列表，需人工核对后恢复") from None
            body = await check_page_access(self.browser, page)
            nodes = page.locator(ROWS)
            rows = await nodes.evaluate_all(READ_ROWS, dict(SELECTORS, banner=BANNER))
            if not rows or all(row["banner"] for row in rows):
                if not rows and re.search(EMPTY, body):
                    return []
                raise NeedsHuman("订单列表尚未显示订单明细，请核对订单列表")
            orders = [_order(row) for row in rows]
            if config is not None and since is not None:
                for row, order in zip(rows, orders):
                    stamp = order["stamp"]
                    if (order["pending"] and not order["skus"] and stamp and order["id"] not in (baseline or [])
                            and since - timedelta(seconds=5) <= stamp <= datetime.now(CHINA) + timedelta(seconds=5)
                            and config.price_allowed(order["total"])):
                        before = page.url
                        order["skus"] = await self._detail_skus(nodes.nth(row["index"]), page, order["id"])
                        if page.url != before:
                            break
            return orders
        except AccessLimited:
            restricted = True
            self.page = page
            await page.bring_to_front()
            raise
        finally:
            if not restricted:
                await page.close()
