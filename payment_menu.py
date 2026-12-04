"""兼容京东结算页展开后才挂载的付款方式。"""

import re

from playwright.async_api import TimeoutError as BrowserTimeout

from assistant.models import NeedsHuman
from order_history import OrderHistoryJDAdapter


PAYMENT_ROWS = '[class*="modePaymentLi-"]'
MORE = re.compile(r"^更多(?:付款|支付)方式$")


async def expand_payment_methods(page):
    """只展开当前可见的付款方式菜单，保持已选资金渠道。"""
    channel = page.locator(".payment-channel:visible")
    scope = channel if await channel.count() else page
    toggles = [button for button in await scope.get_by_text(MORE).all() if await button.is_visible()]
    if not toggles:
        return False
    if len(toggles) != 1:
        raise NeedsHuman("有多个展开付款方式的入口，请在结算页确认")
    toggle = toggles[0]
    try:
        await toggle.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
        await toggle.click(timeout=3000)
    except BrowserTimeout:
        raise NeedsHuman("无法展开更多付款方式，请检查当前结算窗口") from None
    return True


class PaymentMenuJDAdapter(OrderHistoryJDAdapter):
    async def ensure_manual_payment(self):
        rows = self.page.locator(PAYMENT_ROWS)
        target = rows.filter(has_text=re.compile(r"^微信支付$"))
        if await target.count() == 1 and await target.is_visible():
            return await super().ensure_manual_payment()

        # 部分结算页只在展开后挂载微信行。保留既有无付款方式列表的旧版结算路径。
        notice = self.page.get_by_text("我知道了", exact=True)
        if await rows.count() and await notice.count() == 1 and await notice.is_visible():
            await notice.click()
        if await expand_payment_methods(self.page):
            try:
                await target.first.wait_for(state="visible", timeout=3000)
            except BrowserTimeout:
                raise NeedsHuman("已展开付款方式，仍找不到微信支付，请检查京东结算页") from None
        return await super().ensure_manual_payment()
