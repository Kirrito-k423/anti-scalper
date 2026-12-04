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

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout, expect

from assistant.adapters.checkout_proof import MATCHES
from assistant.adapters.jd import SubmitProbe, check_page_access, money_cents
from assistant.models import CHINA, NeedsHuman
from payment_menu import PaymentMenuJDAdapter, expand_payment_methods


CHECKOUT_PATH = "/shopping/order/getOrderInfo.action"
METHODS = '.payment-channel [class*="modePaymentLi-"]:visible'
PLANS = '[class*="modePayment_main-"]:visible'
BUTTON = ".payment-action button.btn-primary:visible"
GUARD_EVENTS = {"pointerdown", "mousedown", "pointerup", "mouseup", "click", "submit", "preflight", "stop"}
GUARD_REASONS = {
    "window": "场次时间已变化", "button": "按钮已替换、隐藏或禁用", "label": "提交按钮文字已变化",
    "dialog": "京东已显示弹窗", "offer": "付款方式或白条报价已变化", "checkout": "结算内容已变化",
    "sku_handler": "商品详情入口已重绘", "stopped": "任务已停止",
    "sku_row": "已核对的商品行、规格或图片已变化",
}
AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?"
METHOD_NAME = re.compile(r"^\s*(?:京东白条|白条支付)(?:\s|国家贴息|$)")
FORBIDDEN = re.compile(
    r"开通白条|激活白条|立即开通|立即激活|确认借款|立即借款|确认授权|同意.{0,12}(?:协议|授权)|"
    r"组合支付|混合支付|首付(?:款|金额|[：:¥￥0-9])|刷脸|人脸(?:识别|认证|验证)|短信验证码|支付密码|交易密码"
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

# For JD's clickable product titles the committed popup URL identifies the SKU.
# Bind that observation to the rendered product row across the detail check.
_SKU_ROW = r"""() => {
  const rows = () => [...document.querySelectorAll('.sku-item')];
  const visible = n => !!n && !!n.getClientRects().length && getComputedStyle(n).visibility === 'visible';
  const titleSelector = '[class^="title-"] [class^="ellipsis-"]';
  const row = rows()[0];
  if (rows().length !== 1 || !visible(row)) return null;
  const titles = () => [...row.querySelectorAll(titleSelector)];
  const title = titles()[0];
  const contents = () => {
    const images = [...row.querySelectorAll('img')].filter(visible);
    const specs = [...row.querySelectorAll('[class^="sku-"]')].flatMap(group =>
      [...group.querySelectorAll('span')].filter(visible).map(el => el.innerText.trim()).filter(Boolean));
    if (images.length !== 1 || !specs.length) return null;
    const img = images[0];
    const src = img.currentSrc || img.src;
    if (!/^https:\/\//i.test(src)) return null;
    return JSON.stringify([row.innerText, specs, src, img.getAttribute('src'), img.getAttribute('srcset')]);
  };
  const initial = contents();
  if (!initial || titles().length !== 1 || !visible(title) || !title.innerText.trim()) return null;
  return () => rows().length === 1 && rows()[0] === row && visible(row) &&
     titles().length === 1 && titles()[0] === title && visible(title) && contents() === initial;
}"""

# At actual event delivery a page can have rerendered after Playwright's last
# actionability check. This listener may cancel a changed action; it never
# creates a click, submits a form or changes the platform's handlers.
_CLICK_GUARD = r"""(button, [checkedOrder, checkedOffer, windowStart, windowEnd]) => {
  const matchesCheckedOrder = CHECKOUT_MATCHES;
  const readOffer = READ_OFFER;
  const rendered = e => !!e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
  const initialLabel = button.innerText.trim(); let blocked=null;
  const offerJSON = JSON.stringify(checkedOffer);
  const problem = () => {
    if (Date.now()<windowStart || Date.now()>=windowEnd) return 'window';
    if (!button.isConnected || !rendered(button) || button.disabled) return 'button';
    if (!['打白条','提交订单'].includes(initialLabel) || button.innerText.trim()!==initialLabel) return 'label';
    if ([...document.querySelectorAll('[role="dialog"],[aria-modal="true"]')].some(rendered)) return 'dialog';
    if (JSON.stringify(readOffer())!==offerJSON) return 'offer';
    if (!matchesCheckedOrder(checkedOrder,false)) return 'checkout';
    if (checkedOrder.creditSkuRow) {
      if (!checkedOrder.creditSkuRow()) return 'sku_row';
    } else if (!matchesCheckedOrder(checkedOrder,true)) return 'sku_handler';
    return null;
  };
  const guard = e => {
    // Keep a follow-up verification dialog or its own submitter independent.
    const ownSubmit = e.type==='submit' && (e.submitter===button ||
      (!e.submitter && button.type==='submit' && e.target===button.form));
    if (!(button.contains(e.target) || ownSubmit)) return;
    const reason = blocked ? blocked.reason : problem();
    if (reason) {
      blocked ??= {event:e.type, reason};
      e.preventDefault(); e.stopImmediatePropagation();
    }
  };
  const types=['pointerdown','mousedown','pointerup','mouseup','click','submit'];
  for(const type of types) window.addEventListener(type,guard,true);
  return {problem:()=>blocked || {event:'preflight', reason:problem()},
    cancel:()=>{blocked ??= {event:'stop',reason:'stopped'}}, blocked:()=>blocked,
    remove:()=>{for(const t of types) window.removeEventListener(t,guard,true)}};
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

    def _save_quote(self, config, dispatch_state, guard_failure=None):
        path = self._receipt_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        intent = self.baitiao_submit_intent() if self.baitiao_submit_intent else None
        if not intent:
            raise NeedsHuman("缺少本次白条提交标识，已停止。")
        data = dict(
            sku=config.product.sku, periods=self._quote.periods, total=self._quote.total, intent=intent,
            installments=list(self._quote.installments), fee_cents=0, discount_cents=self._quote.discount,
            dispatch_state=dispatch_state,
        )
        if guard_failure:
            data["dispatch_guard_event"], data["dispatch_guard_reason"] = guard_failure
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
        self._submit_stage = "复核商品、数量、地址和白条方案"
        try:
            await self._submit_baitiao(config)
        except Exception as exc:
            # Raw browser errors may contain the page text, URL or account data.
            if self.on_diagnostic:
                kind = next((name for cls, name in ((NeedsHuman, "条件检查"), (BrowserTimeout, "浏览器超时"),
                             (BrowserError, "浏览器错误"), (OSError, "本机写入错误")) if isinstance(exc, cls)), "内部错误")
                attempted = "已尝试点击" if self.submitted_at else "尚未调用提交点击"
                self.on_diagnostic(f"白条提交停在「{self._submit_stage}」（{kind}，{attempted}）")
            raise

    async def _submit_baitiao(self, config):
        if self._quote is None or self.before_dispatch is None:
            raise NeedsHuman("白条缺少结算报价或持久提交保护。")
        await self._guard()
        checked = await self.recheck_checkout(config)
        await self.check_manual_payment()
        if checked.total_cents != self._quote.total:
            raise NeedsHuman("上游结算金额与白条报价不一致。")
        self._submit_stage = "保存本次白条报价"
        self._save_quote(config, "prepared")
        self._submit_stage = "定位唯一可见的提交按钮"
        action = self.page.locator(BUTTON)
        if await action.count() != 1:
            raise NeedsHuman("最终提交入口不唯一。")
        if (await action.inner_text()).strip() not in ("打白条", "提交订单") or not await action.is_enabled():
            raise NeedsHuman("当前按钮并非本任务已授权的白条订单提交入口。")
        self._submit_stage = "检查按钮可点击性"
        await action.click(trial=True, timeout=2500)
        self._submit_stage = "核对按钮就绪后的结算内容"
        proof = self.checkout_proof
        if proof is None or not await proof.matches(config, check_handlers=False):
            raise NeedsHuman("提交前商品、数量、收货地址或支付方式已变更。")
        modern = await self.page.locator(".sku-item").count()
        if modern:
            proof = await self._verify_final_product(config)
        elif not await proof.matches(config):
            refreshed = await self.read_checkout(config)
            if refreshed.total_cents != self._quote.total:
                raise NeedsHuman("重读后的结算金额与白条报价不一致。")
            proof = self.checkout_proof
        if proof is None or not await proof.matches(config, check_handlers=False):
            raise NeedsHuman("提交前商品、数量、收货地址或支付方式已变更。")
        button = await action.element_handle(timeout=1000)
        if button is None:
            raise NeedsHuman("白条提交按钮已变更。")
        self._submit_stage = "绑定当前按钮和已核对方案"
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
            try:
                await guard.evaluate("g => g.remove()")
                await guard.dispose()
                await button.dispose()
            except BrowserError:
                pass

    async def _verify_final_product(self, config):
        # Re-open the public product detail after the final actionability trial.
        # Only a strong row snapshot with an exact official destination can
        # replace the upstream check on the identity of the React callback.
        row = await self.page.evaluate_handle(_SKU_ROW)
        popups = []

        def listen(popup):
            popups.append(popup)

        self.page.on("popup", listen)
        try:
            checked = await self.read_checkout(config)
            if checked.total_cents != self._quote.total:
                raise NeedsHuman("重读后的结算金额与白条报价不一致。")
            proof = self.checkout_proof
            if await row.evaluate("matches => matches !== null"):
                if len(popups) != 1:
                    raise NeedsHuman("本次结算未打开唯一的商品详情。")
                url = urlsplit(popups[0].url)
                if (url.scheme, url.netloc, url.path) != ("https", "item.jd.com", f"/{config.product.sku}.html"):
                    raise NeedsHuman("当前商品详情与目标 SKU 不一致。")
                if not await proof.handle.evaluate("""(p, matches) => {
                    if (!matches()) return false;
                    p.creditSkuRow = matches;
                    return true;
                }""", row):
                    raise NeedsHuman("查看商品详情期间商品行、规格或图片已变化。")
            return proof
        finally:
            self.page.remove_listener("popup", listen)
            await row.dispose()

    async def _dispatch_baitiao(self, config, button, guard, end):
        self._submit_stage = "点击前复核白条方案、页面和执行时间"
        self.payment_pages_before = set((await self.browser.ensure()).pages)
        await self.check_manual_payment()
        preflight = await guard.evaluate("g => g.problem()")
        if preflight["reason"]:
            self._record_guard_failure(config, "prepared", preflight)
            raise NeedsHuman("白条页面在提交前已变更，已停止。")
        now = datetime.now(CHINA)
        if not config.purchase_start <= now < end or (
            self.baitiao_stop_event and self.baitiao_stop_event.is_set()
        ):
            raise NeedsHuman("不在指定开售窗口内。")
        self.before_dispatch()
        self.submit_probe = SubmitProbe(self.browser, self.page, self._api_order)
        self.submit_probe.start()
        self._submit_stage = "保存一次点击的派发记录"
        self._save_quote(config, "click_attempted")
        self._submit_stage = "派发一次提交点击"
        self.submitted_at = datetime.now(CHINA)
        await button.click(timeout=max(1, min(1500, (end - now).total_seconds() * 1000)))
        self._submit_stage = "确认页面是否允许此次点击"
        if _checkout_url(self.page.url):
            failure = await guard.evaluate("g => g.blocked()")
            if failure:
                self._record_guard_failure(config, "click_guard_blocked", failure)
                raise NeedsHuman("白条页面在点击时已变更，已阻止提交。")
        if not self._candidate_conflict:
            self._save_quote(config, "click_returned")
        if self.on_diagnostic:
            self.on_diagnostic("白条提交按钮的一次点击已返回，正在等待京东订单回执")

    def _record_guard_failure(self, config, state, failure):
        event, reason = failure.get("event"), failure.get("reason")
        if event not in GUARD_EVENTS or reason not in GUARD_REASONS:
            event, reason = "unknown", "unknown"
        self._submit_stage = f"按钮检查 {event} / {GUARD_REASONS.get(reason, '未知原因')}"
        if not self._candidate_conflict:
            self._save_quote(config, state, (event, reason))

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
            if re.search(r"请输入(?:短信验证码|(?:\s*[0-9]+\s*位(?:数字)?\s*)?支付密码)|请(?:进行|完成)(?:人脸识别|身份验证)|请在京东\s*App\s*中确认", text, re.I):
                self._credit_identity_pending = True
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
        from credit_reconcile import reconcile
        from playwright.async_api import Error as BrowserError

        self._configure(config)

        def unknown(message):
            return BaitiaoOrderResult(
                outcome="unknown", message=message, order_id=self.expected_order_id, settlement_state="unknown"
            )

        dispatch = None
        try:
            quote = json.loads(self._receipt_path().read_text(encoding="utf-8"))
            total = quote["total"]
            discount = quote.get("discount_cents", 0)
            installments = quote["installments"]
            intent = self.baitiao_submit_intent() if self.baitiao_submit_intent else None
            if (
                not intent
                or intent != quote["intent"]
                or quote["sku"] != config.product.sku
                or quote["periods"] != config.baitiao_periods
                or type(total) is not int
                or type(discount) is not int or discount < 0
                or not isinstance(installments, list)
                or len(installments) != config.baitiao_periods
                or any(type(amount) is not int or amount <= 0 for amount in installments)
                or sum(installments) != total
                or quote["fee_cents"] != 0
                or not config.price_allowed(total)
                or not since
            ):
                return unknown("本次提交的免息报价、期数或任务记录不完整。")
            dispatch = quote.get("dispatch_state")
            if dispatch == "prepared":
                return unknown("本次已保存免息方案，工作台在发起提交点击前停止。")
            return await reconcile(self, config, baseline, since, total, discount)
        except NeedsHuman as exc:
            prefix = "白条点击保护已拦截页面变化。" if dispatch == "click_guard_blocked" else ""
            return unknown(prefix + str(exc))
        except BrowserError:
            return unknown("京东订单页面尚未成功加载，无法确认本次订单结果。")
        except (OSError, KeyError, TypeError, ValueError):
            return unknown("本次任务的持久报价或提交记录无法读取。")
