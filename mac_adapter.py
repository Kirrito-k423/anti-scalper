"""补充上游尚未识别的京东电脑商品页状态。"""

from urllib.parse import urlsplit

from playwright.async_api import Error, TimeoutError
from assistant.adapters import jd
from assistant.protection import restriction_reason


_upstream_product = jd.desktop_product


async def _desktop_product(page, sku):
    try:
        return await _upstream_product(page, sku)
    except TimeoutError:
        url = urlsplit(page.url)
        # 上游对该限定版另有规格等待，保留其超时含义。
        if sku == "100327520619" or url.scheme != "https" or url.hostname != "item.jd.com" or url.path != f"/{sku}.html":
            raise
        try:
            title = page.locator(".page-right-information .sku-title-name:visible")
            panels = page.locator(".page-right-RightBtns:visible")
            actions = panels.locator(".bottom-btns-root:visible")
            texts = await panels.all_inner_texts()
            has_title = any(text.strip() for text in await title.all_inner_texts())
            if has_title and texts and all(text.strip() == "找同款" for text in texts) and await actions.count():
                body = await page.locator("body").inner_text(timeout=500)
                if urlsplit(page.url) == url and not restriction_reason(page.url, body):
                    raise jd.NeedsHuman("京东商品操作区仅显示「找同款」，当前页面没有可用的购买入口。")
        except Error:
            pass  # 页面关闭或导航时保留原超时。
        raise


def install_product_adapter():
    jd.desktop_product = _desktop_product
