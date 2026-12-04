"""在正常网页结算中选择并核验用户指定的零服务费白条期数。"""

import asyncio
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import expect

from assistant.adapters.checkout_proof import MATCHES
from assistant.adapters.jd import SubmitProbe, check_page_access, money_cents
from assistant.models import CHINA, NeedsHuman
from payment_menu import PaymentMenuJDAdapter, expand_payment_methods


CHECKOUT_PATH = "/shopping/order/getOrderInfo.action"
METHODS = '.payment-channel [class*="modePaymentLi-"]:visible'
PLANS = '[class*="modePayment_main-"]:visible'
BUTTON = ".payment-action button.btn-primary:visible"
AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?"
METHOD_NAME = re.compile(r"^\s*(?:京东白条|白条支付)(?:\s|国家贴息|$)")
FORBIDDEN = re.compile(
    r"开通白条|激活白条|立即开通|立即激活|确认借款|同意.{0,12}(?:协议|授权)|组合支付|混合支付|首付(?:款|金额|[：:¥￥0-9])|刷脸验证|人脸识别|短信验证码"
)

# Read the selected option, price, fee and independent order summary together.
# This same snapshot is checked again in the browser at the actual click event.
_READ_OFFER = r"""() => {
  const rendered = e => !!e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const all = (root, selector) => [...root.querySelectorAll(selector)].filter(rendered);
  if (location.origin!=='https://trade.jd.com' || location.pathname!=='/shopping/order/getOrderInfo.action' ||
      new RegExp(FORBIDDEN_PATTERN).test(document.body.innerText)) return null;
  const channels=all(document,'.payment-channel');
  if (channels.length!==1) return null;
  const channel=channels[0], methods=all(channel,'[class*="modePaymentLi-"]').filter(e=>new RegExp(METHOD_PATTERN).test(e.innerText));
  if (methods.length!==1 || channel.querySelectorAll('input:is([type=checkbox],[type=radio]):checked').length!==1) return null;
  const boxes=methods[0].querySelectorAll('input:is([type=checkbox],[type=radio])');
  if(boxes.length!==1 || !boxes[0].checked || boxes[0].disabled) return null;
  const scope=methods[0].parentElement;
  if (!scope.className.includes('notNewJdpay-')) return null;
  const cards=all(scope,'[class*="modePayment_main-"]').filter(e=>e.className.split(/\s+/).some(c=>c.startsWith('highlighting-')));
  const prices=all(document,'.payment-action-total .priceInfo .price');
  if(cards.length!==1 || prices.length!==1) return null;
  const info=all(cards[0],'[class*="planFeeInfo-"]'), fee=all(cards[0],'[class*="planFeeDoc-"]');
  if(info.length!==1 || fee.length!==1) return null;
  return [info[0].innerText,fee[0].innerText,cards[0].innerText,prices[0].innerText,
          all(document,'.payment-summary-item').map(e=>e.innerText)];
}""".replace("FORBIDDEN_PATTERN", json.dumps(FORBIDDEN.pattern)).replace(
    "METHOD_PATTERN", json.dumps(METHOD_NAME.pattern)
)

# At actual event delivery a page can have rerendered after Playwright's last
# actionability check. This listener may cancel a changed action; it never
# creates a click, submits a form or changes the platform's handlers.
_CLICK_GUARD = r"""(button, [checkedOrder, checkedOffer, windowStart, windowEnd]) => {
  const matchesCheckedOrder = CHECKOUT_MATCHES;
  const readOffer = READ_OFFER;
  const rendered = e => !!e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const snapshot = () => {
    const elements = [...document.querySelectorAll('.payment-channel, .payment-summary-item, .payment-action, .goods-list, .sku-item, [data-testid="checkout-goods"], [data-testid="shipping-address"], [class^="consignee-item-"]')].filter(rendered);
    const channel = document.querySelector('.payment-channel');
    return JSON.stringify([location.href, elements.map(e=>e.innerText),
      [...(channel?.querySelectorAll('input') ?? [])].map(e=>[e.type,e.checked]),
      [...(channel?.querySelectorAll('[class*="modePayment_main-"]') ?? [])].map(e=>[e.innerText,e.className.includes('highlighting-')]),
      button.innerText.trim(),button.disabled]);
  };
  const initial = snapshot(); let blocked=false;
  const offerJSON = JSON.stringify(checkedOffer);
  const valid = () => Date.now()>=windowStart && Date.now()<windowEnd && button.isConnected && rendered(button) && !button.disabled && JSON.stringify(readOffer())===offerJSON &&
    matchesCheckedOrder(checkedOrder,true) &&
    ['打白条','提交订单'].includes(button.innerText.trim()) && snapshot()===initial &&
    ![...document.querySelectorAll('[role="dialog"],[aria-modal="true"]')].some(rendered);
  const guard = e => {
    if (!(button.contains(e.target) || (e.type==='submit' && (e.submitter===button || e.target===button.form)))) return;
    if (blocked || !valid()) {blocked=true; e.preventDefault(); e.stopImmediatePropagation();}
  };
  const types=['pointerdown','mousedown','pointerup','mouseup','click','submit'];
  for(const type of types) window.addEventListener(type,guard,true);
  return {valid:()=>!blocked && valid(), cancel:()=>{blocked=true}, blocked:()=>blocked, remove:()=>{for(const t of types) window.removeEventListener(t,guard,true)}};
}""".replace("CHECKOUT_MATCHES", MATCHES).replace("READ_OFFER", _READ_OFFER)


def _checkout_url(url):
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == "trade.jd.com" and parts.path == CHECKOUT_PATH


def _amount(text):
    return money_cents(text.replace(",", ""))


@dataclass(frozen=True)
class Terms:
    periods: int
    total: int
    installments: tuple
    discount: int
    summary: tuple


def _card_details(info, fee, card_text):
    info = re.sub(r"\s+", "", info)
    fee = re.sub(r"\s+", "", fee)
    zero = r"(?:0(?:\.0{1,2})?)"
    service = r"(?:分期)?(?:服务费|手续费)"
    if not re.fullmatch(
        rf"(?:{zero}元?{service}|免{service}|{service}全免|(?:含)?{service}[:：]?[¥￥]?{zero}元?(?:/期)?)", fee
    ):
        raise NeedsHuman("该白条方案未明确显示零分期服务费，已停止。")
    # The card can carry a fee footnote outside its main fee label.
    card = re.sub(r"\s+", "", card_text)
    if FORBIDDEN.search(card) or re.search(r"起|约[¥￥\d]|最低|最高|以实际为准", card):
        raise NeedsHuman("白条方案含附加条件或估算金额，已停止。")
    if re.search(r"服务费|手续费|另收|费用|利率|利息|计息", card.replace(fee, "", 1)):
        raise NeedsHuman("白条方案另有费用说明，已停止。")
    for amount in re.findall(rf"{service}[:：]?[¥￥]?({AMOUNT})", card):
        if _amount(amount):
            raise NeedsHuman("白条方案另有服务费，已停止。")
    discounts = re.findall(rf"(?:立减|减)[¥￥]?({AMOUNT})元", card)
    if len(discounts) > 1:
        raise NeedsHuman("白条优惠不唯一，已停止。")
    # Accept only the disclosed price, fee, optional full repayment schedule,
    # explicit total and one unconditional discount. Unknown card qualifications
    # can materially change the cost, even when they contain no currency symbol.
    rest = card.replace(info, "", 1).replace(fee, "", 1)
    rest = re.sub(rf"(?:立减|减)[¥￥]?{AMOUNT}元", "", rest)
    rest = re.sub(rf"第\d+期[:：]?[¥￥]{AMOUNT}元?", "", rest)
    repay = rf"(?:到期应还(?:款)?|本单应还(?:总额)?|还款总额|合计应还)[:：]?[¥￥]({AMOUNT})元?"
    explicit = re.findall(repay, rest)
    rest = re.sub(repay, "", rest)
    if len(explicit) > 1 or re.sub(r"免息|已选中|已选", "", rest):
        raise NeedsHuman("白条卡片有未核实的还款条件或金额，已停止。")
    return (_amount(discounts[0]) if discounts else 0, _amount(explicit[0]) if explicit else None)


def _terms(periods, info, fee, card_text, total, summary):
    info = re.sub(r"\s+", "", info)
    discount, explicit_total = _card_details(info, fee, card_text)
    if explicit_total is not None and explicit_total != total:
        raise NeedsHuman("白条方案载明的应还总额与本单应付金额不一致。")
    if periods == 1:
        if info != "不分期":
            raise NeedsHuman("当前白条选项并非指定的不分期方案。")
        installments = (total,)
    else:
        match = re.fullmatch(rf"(?:每期)?[¥￥]({AMOUNT})[×xX*](\d+)期", info)
        term_only = re.fullmatch(r"(\d+)期(?:免息)?", info)
        number = int(match[2]) if match else int(term_only[1]) if term_only else None
        if number != periods:
            raise NeedsHuman("无法确认白条期数和每期准确金额，已停止。")
        schedule = re.findall(rf"(?m)^\s*第\s*(\d+)\s*期\s*[:：]?\s*[¥￥]\s*({AMOUNT})\s*(?:元)?\s*$", card_text)
        if re.search(r"第\s*\d+\s*期", card_text):
            numbers = [int(i) for i, _ in schedule]
            if sorted(numbers) != list(range(1, periods + 1)):
                raise NeedsHuman("白条逐期还款表缺少准确金额或出现重复期数。")
            installments = tuple(_amount(value) for _, value in sorted(schedule, key=lambda item: int(item[0])))
            if match and any(abs(_amount(match[1]) - v) > 1 for v in installments):
                raise NeedsHuman("逐期还款表与方案金额不一致。")
        elif match:
            installments = (_amount(match[1]),) * periods
        else:
            raise NeedsHuman("缺少逐期还款金额。")
        if min(installments) <= 0 or sum(installments) != total:
            raise NeedsHuman("白条各期还款合计与本单含运费应付金额不一致，已停止。")
    # Independently reconcile the price summary. Unknown adjustments (including
    # another tender or a down payment) never become an inferred loan amount.
    subtotal = 0
    goods = 0
    components = []
    for text in summary:
        line = re.sub(r"\s+", "", text)
        match = re.fullmatch(
            rf"(商品总额(?:含商品金额)?|运费|配送费|优惠券|促销优惠|商品优惠)[：:]?(-?)[¥￥]({AMOUNT})(?:元)?",
            line,
        )
        if not match:
            raise NeedsHuman("订单金额明细中有无法核对的项目，已停止。")
        label, sign, price = match.groups()
        value = _amount(price)
        if label.startswith("商品总额"):
            goods += 1
        if label in ("优惠券", "促销优惠", "商品优惠"):
            value = -value
        elif sign:
            raise NeedsHuman("商品或运费金额存在歧义，已停止。")
        components.append((label, value))
        subtotal += value
    if goods != 1 or total <= 0 or subtotal - discount != total:
        raise NeedsHuman("商品、运费、优惠与白条应付总额未能独立对齐，已停止。")
    return Terms(periods, total, installments, discount, tuple(components))


class BaitiaoJDAdapter(PaymentMenuJDAdapter):
    baitiao_task_id = None
    baitiao_submit_intent = None
    baitiao_stop_event = None
    _choice = None
    _quote = None
    _candidate_conflict = False

    def _api_order(self, order_id):
        if self._choice is not None and self.expected_order_id and self.expected_order_id != order_id:
            self._candidate_conflict = True
            # The amount evidence for this attempt must not authorize recovery
            # using just the first of two conflicting order IDs.
            self._receipt_path().unlink(missing_ok=True)
            return
        return super()._api_order(order_id)

    async def prepare(self, config):
        self._configure(config)
        return await super().prepare(config)

    def _configure(self, config):
        periods = getattr(config, "baitiao_periods", None)
        if periods is not None:
            if type(periods) is not int or periods not in (1, 3, 6, 12, 24):
                raise NeedsHuman("白条期数无效。")
            if (
                config.use_api
                or config.skip_checks
                or config.ignore_price
                or not config.max_total_cents
                or not config.address_hint
            ):
                raise NeedsHuman("白条任务需要页面提交、地址核对和含运费预算。")
        self._choice = config if periods is not None else None

    async def _checkout(self, config, *, preflight=False):
        self._configure(config)
        return await super()._checkout(config, preflight=preflight)

    async def read_checkout(self, config, *, allow_pending_price=False):
        self._configure(config)
        return await super().read_checkout(config, allow_pending_price=allow_pending_price)

    async def recheck_checkout(self, config, *, allow_pending_price=False):
        self._configure(config)
        return await super().recheck_checkout(config, allow_pending_price=allow_pending_price)

    async def _method_and_plans(self, *, allow_expand=False):
        if not _checkout_url(self.page.url):
            raise NeedsHuman("白条操作需要京东官方订单结算页。")
        rows = self.page.locator(METHODS)
        row = rows.filter(has_text=METHOD_NAME)
        if allow_expand and not await row.count():
            await expand_payment_methods(self.page)
        if await row.count() != 1 or FORBIDDEN.search(await row.inner_text()):
            raise NeedsHuman("找不到唯一已开通的京东白条付款项。")
        if FORBIDDEN.search(await self.page.locator("body").inner_text()):
            raise NeedsHuman("页面显示额外授权、首付、组合支付或身份验证，请本人检查。")
        return row, row.locator('xpath=parent::*[contains(@class,"notNewJdpay-")]').locator(PLANS)

    async def ensure_manual_payment(self):
        if self._choice is None:
            return await super().ensure_manual_payment()
        if self._quote is not None:
            await self.check_manual_payment()
            return
        row, plans = await self._method_and_plans(allow_expand=True)
        box = row.locator("input:is([type=checkbox],[type=radio])")
        if await box.count() != 1:
            raise NeedsHuman("白条付款方式选择控件不唯一。")
        if not await box.is_checked():
            await box.check(timeout=3000)
        periods = self._choice.baitiao_periods
        info = self.page.locator('[class*="planFeeInfo-"]').filter(
            has_text=re.compile(r"^\s*不分期\s*$")
            if periods == 1
            else re.compile(rf"(?:[×xX*]|^)\s*{periods}\s*期(?:免息)?\s*$")
        )
        target = plans.filter(has=info)
        if await target.count() != 1:
            raise NeedsHuman("白条结算页没有唯一匹配指定期数的方案。")
        if "highlighting-" not in (await target.get_attribute("class") or ""):
            # Only a plan selector is actionable here. Do not click linked credit offers.
            target_fee = target.locator('[class*="planFeeDoc-"]:visible')
            if await target_fee.count() != 1 or await target.locator("a,button").count():
                raise NeedsHuman("白条方案包含其他操作，请本人选择。")
            target_info = target.locator('[class*="planFeeInfo-"]:visible')
            if await target_info.count() != 1:
                raise NeedsHuman("白条方案期数不明确。")
            _card_details(await target_info.inner_text(), await target_fee.inner_text(), await target.inner_text())
            await target.click(timeout=3000)
            await expect(target).to_have_class(re.compile("highlighting-"), timeout=3000)
        await self.check_manual_payment()

    async def _visible_terms(self):
        offer = await self.page.evaluate(_READ_OFFER)
        if offer is None:
            raise NeedsHuman("无法确认官方结算页中唯一白条方案、应付金额或授权状态。")
        info, fee, card, price, summary = offer
        total = _amount(price.strip())
        if not self._choice.price_allowed(total):
            raise NeedsHuman("白条含运费应付金额超过预算或未知。")
        return _terms(self._choice.baitiao_periods, info, fee, card, total, summary), offer

    async def check_manual_payment(self):
        if self._choice is None:
            return await super().check_manual_payment()
        terms, offer = await self._visible_terms()
        if self._quote is not None and self._quote != terms:
            raise NeedsHuman("白条金额、费用或所选方案在核对后已变更，已停止。")
        self._quote = terms
        self._approved_offer = offer
        return False  # A credit purchase is never a manual QR cashier.

    def _receipt_path(self):
        if not self.baitiao_task_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", self.baitiao_task_id):
            raise NeedsHuman("未关联可恢复的本地任务，已停止。")
        return self.data / "baitiao-terms" / (self.baitiao_task_id + ".json")

    def _save_quote(self, config):
        path = self._receipt_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        intent = self.baitiao_submit_intent() if self.baitiao_submit_intent else None
        if not intent:
            raise NeedsHuman("缺少本次白条提交标识，已停止。")
        data = dict(sku=config.product.sku, periods=self._quote.periods, total=self._quote.total, intent=intent)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as file:
            tmp = Path(file.name)
            try:
                json.dump(data, file)
                file.flush()
                os.fsync(file.fileno())
            except BaseException:
                file.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    async def submit(self, config):
        self._configure(config)
        if self._choice is None:
            return await super().submit(config)
        if self.submitted_at is not None:
            raise NeedsHuman("本次白条任务已经尝试提交，需先核验订单。")
        if self._quote is None or self.before_dispatch is None:
            raise NeedsHuman("白条缺少结算报价或持久提交保护。")
        await self._guard()
        checked = await self.recheck_checkout(config)
        await self.check_manual_payment()
        if checked.total_cents != self._quote.total:
            raise NeedsHuman("上游结算金额与白条报价不一致。")
        self._save_quote(config)
        action = self.page.locator(BUTTON)
        if await action.count() != 1:
            raise NeedsHuman("最终提交入口不唯一。")
        action = action.filter(has_text=re.compile(r"^\s*(?:打白条|提交订单)\s*$"))
        if await action.count() != 1 or not await action.is_enabled():
            raise NeedsHuman("当前按钮并非本任务已授权的白条订单提交入口。")
        await action.click(trial=True, timeout=2500)
        button = await action.element_handle(timeout=1000)
        if button is None:
            raise NeedsHuman("白条提交按钮已变更。")
        proof = self.checkout_proof
        if proof is None or not await proof.matches(config):
            raise NeedsHuman("提交前商品、数量、收货地址或支付方式已变更。")
        end = (
            min(config.purchase_end, datetime.fromisoformat(config.product.sale_end))
            if config.product.sale_end
            else config.purchase_end
        )
        guard = await button.evaluate_handle(
            _CLICK_GUARD,
            [proof.handle, self._approved_offer, config.purchase_start.timestamp() * 1000, end.timestamp() * 1000],
        )
        stop_watch = None
        try:
            if self.baitiao_stop_event is not None:

                async def watch_stop():
                    await self.baitiao_stop_event.wait()
                    await guard.evaluate("g => g.cancel()")

                stop_watch = asyncio.create_task(watch_stop())
            return await self._dispatch_baitiao(config, button, guard, end)
        finally:
            if stop_watch is not None:
                stop_watch.cancel()
                await asyncio.gather(stop_watch, return_exceptions=True)
            # Successful navigation destroys the old execution context.
            from playwright.async_api import Error

            try:
                await guard.evaluate("g => g.remove()")
                await guard.dispose()
                await button.dispose()
            except Error:
                pass

    async def _dispatch_baitiao(self, config, button, guard, end):
        self.payment_pages_before = set((await self.browser.ensure()).pages)
        await self.check_manual_payment()
        if not await guard.evaluate("g => g.valid()"):
            raise NeedsHuman("白条页面在提交前已变更，已停止。")
        now = datetime.now(CHINA)
        if not config.purchase_start <= now < end or (
            self.baitiao_stop_event and self.baitiao_stop_event.is_set()
        ):
            raise NeedsHuman("不在指定开售窗口内。")
        self.before_dispatch()
        self.submitted_at = datetime.now(CHINA)
        self.submit_probe = SubmitProbe(self.browser, self.page, self._api_order)
        self.submit_probe.start()
        await button.click(timeout=max(1, min(1500, (end - now).total_seconds() * 1000)))
        if _checkout_url(self.page.url):
            if await guard.evaluate("g => g.blocked()"):
                raise NeedsHuman("白条页面在点击时已变更，已阻止提交。")

    async def enter_payment(self, config):
        if getattr(config, "baitiao_periods", None) is None:
            return await super().enter_payment(config)
        # Leave the credit/identity confirmation screen untouched. Engine.run proceeds
        # to its read-only order verification even when no cashier entry was confirmed.
        raise NeedsHuman("白条后续认证或付款由本人处理，正在只读核验订单。")

    async def lock_order(self, config):
        if getattr(config, "baitiao_periods", None) is None:
            return await super().lock_order(config)

    async def _visible_order(self):
        if self.page is None or self.submitted_at is None:
            return None
        context = await self.browser.ensure()
        pages = [self.page] + [
            p for p in context.pages if p is not self.page and p not in self.payment_pages_before
        ]
        found = set()
        for page in pages:
            if page.is_closed():
                continue
            parts = urlsplit(page.url)
            if parts.scheme != "https" or parts.netloc not in ("trade.jd.com", "pcashier.jd.com", "payc.m.jd.com"):
                continue
            text = await check_page_access(self.browser, page)
            cashier = parts.netloc in ("pcashier.jd.com", "payc.m.jd.com") and "收银台" in text
            if cashier or (parts.path != CHECKOUT_PATH and re.search("订单提交成功|下单成功|订单已提交", text)):
                found.update(re.findall(r"订单(?:编号|号)\s*[:：]?\s*(\d{8,})\b", text))
        if len(found) > 1 or (found and self.expected_order_id and self.expected_order_id not in found):
            raise NeedsHuman("订单页面与本次提交返回的订单号不一致。")
        return next(iter(found), None)

    async def verify(self, config, baseline, since=None):
        if getattr(config, "baitiao_periods", None) is None:
            return await super().verify(config, baseline, since)
        from baitiao_config import BaitiaoOrderResult

        self._configure(config)

        def unknown(message):
            return BaitiaoOrderResult(
                outcome="unknown", message=message, order_id=self.expected_order_id, settlement_state="unknown"
            )

        try:
            quote = json.loads(self._receipt_path().read_text(encoding="utf-8"))
            total = quote["total"]
            intent = self.baitiao_submit_intent() if self.baitiao_submit_intent else None
            if (
                not intent
                or intent != quote["intent"]
                or quote["sku"] != config.product.sku
                or quote["periods"] != config.baitiao_periods
                or type(total) is not int
                or not config.price_allowed(total)
                or not since
            ):
                return unknown("缺少本次准确结算证据，请本人查看订单。")
            for attempt in range(3):
                if self.submit_probe is not None:
                    self.submit_probe.check()
                visible = await self._visible_order()
                if visible and not self.expected_order_id:
                    self._api_order(visible)
                if self._candidate_conflict:
                    return unknown("本次提交出现互相矛盾的订单号，请本人核验。")
                if self.expected_order_id:
                    orders = await self._orders(config, since=since, baseline=baseline)
                    matching = [
                        o
                        for o in orders
                        if o["id"] == self.expected_order_id
                        and o["id"] not in baseline
                        and o["skus"] == {config.product.sku}
                        and o["quantity"] == config.quantity
                        and o["total"] == total
                        and o["stamp"]
                        and since - timedelta(seconds=5)
                        <= o["stamp"]
                        <= datetime.now(CHINA) + timedelta(seconds=5)
                    ]
                    if len(matching) == 1:
                        state = "pending_payment" if matching[0]["pending"] else "order_verified"
                        return BaitiaoOrderResult(
                            outcome="created",
                            order_id=self.expected_order_id,
                            sku=config.product.sku,
                            total_cents=total,
                            message="已核对本次白条订单。",
                            settlement_state=state,
                            url=self.urls.orders,
                        )
                if attempt < 2:
                    await asyncio.sleep(1)
        except (OSError, KeyError, TypeError, ValueError, NeedsHuman):
            return unknown("缺少完整白条订单证据或页面需要本人处理。")
        return unknown("尚未在订单列表确认本次白条订单，请本人核验。")
