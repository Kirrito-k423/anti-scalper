from unittest.mock import patch

import pytest
from playwright.async_api import Page, TimeoutError, async_playwright

from assistant.adapters import jd
from mac_adapter import install_product_adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(("controls", "other", "expected"), [
    ("<img><span>找同款</span>", "", "no_purchase"),
    ("<button>加入购物车</button>", "", "product"),
    ("加载中", "", "timeout"),
    ("联系客服", "", "timeout"),
    ("找同款 <button>联系客服</button>", "", "timeout"),
    ("", "<aside class='bottom-btns-root'>找同款</aside>", "timeout"),
    ("<span hidden>找同款</span>", "", "timeout"),
    ("找同款", "<p>请完成安全验证</p>", "timeout"),
])
async def test_find_similar_product_state(controls, other, expected):
    html = f"""
        <div class="page-right-information"><h1 class="sku-title-name">测试水</h1></div>
        <div class="page-right-btns">
          <span>数量</span>
          <div class="page-right-RightBtns"><div class="bottom-btns-root">{controls}</div></div>
        </div>{other}
    """
    # 对静态页面缩短上游 15 秒等待，保留真实成功和超时分支。
    wait_for_function = Page.wait_for_function

    async def short_wait(self, expression, **kwargs):
        return await wait_for_function(self, expression, **{**kwargs, "timeout": 200})

    with patch.object(jd, "desktop_product"), patch.object(Page, "wait_for_function", short_wait):
        install_product_adapter()
        async with async_playwright() as playwright:
            async with await playwright.chromium.launch(channel="chromium") as browser:
                page = await browser.new_page()
                await page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
                sku = "123456789012"
                await page.goto(f"https://item.jd.com/{sku}.html")
                if expected == "product":
                    assert (await jd.desktop_product(page, sku)).title == "测试水"
                elif expected == "no_purchase":
                    with pytest.raises(jd.NeedsHuman, match="没有可用的购买入口"):
                        await jd.desktop_product(page, sku)
                else:
                    with pytest.raises(TimeoutError):
                        await jd.desktop_product(page, sku)
