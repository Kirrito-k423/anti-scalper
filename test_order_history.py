"""用本地 Chromium 页面验证京东普通订单和拆单历史的识别。"""

import sys
from datetime import datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright

from local_platform import UPSTREAM, configure_browser_cache

configure_browser_cache()
sys.path.insert(0, str(UPSTREAM))
from assistant.adapters.jd import JDUrls
from assistant.models import CHINA, NeedsHuman, Product, TaskConfig
from order_history import OrderHistoryJDAdapter


HISTORY = "https://history.example.invalid/orders"
PARENT = "810000000001"
FIRST_CHILD = "810000000002"
SECOND_CHILD = "810000000003"
ORDINARY = "810000000004"
OTHER_PARENT = "810000000005"
TARGET = "920000000001"
OTHER = "920000000002"
STAMP = datetime(2025, 1, 1, 10, 15, 25, tzinfo=CHINA)
ORDINARY_LABEL = "订单号："
CHILD_LABEL = "子单号："


def card(label, order_id, sku, status="已完成", *, extra="", attribute=""):
    header_class = "header-x splitOrderHeader-x" if label == CHILD_LABEL else "header-x"
    return f"""
      <article class="orderCard-x" {attribute}>
        <header class="{header_class}">
          <div class="orderMetas-x">
            <span class="metaLabel-x">{label}</span>
            <span class="metaValue-x">{order_id}</span>
          </div>
          <time class="orderTime-x">{STAMP:%Y-%m-%d %H:%M:%S}</time>
        </header>
        <a href="https://item.jd.com/{sku}.html">示例商品</a>
        <span class="countNum-x">1</span><span class="priceRow-x">¥2.00</span>
        <p>{status}</p>{extra}
      </article>"""


def banner(order_id):
    return f"""<div class="splitBanner-x"><div class="metaSection-x">
      <div class="infoGroup-x"><span class="label-x">订单号</span><span class="value-x">{order_id}</span></div>
      <div class="infoGroup-x"><span class="label-x">订单金额</span><span class="value-x">¥4.00</span></div>
    </div></div>"""


def split_group(child_status="已完成"):
    return f"""
      <section>
        {banner(PARENT)}
        <div>
          {card(CHILD_LABEL, FIRST_CHILD, TARGET, child_status)}
          <div>{card(CHILD_LABEL, SECOND_CHILD, OTHER)}</div>
        </div>
      </section>"""


@pytest_asyncio.fixture
async def history(tmp_path):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chromium")
        context = await browser.new_context(service_workers="block")
        content = {"html": ""}

        async def serve(route):
            if route.request.url == HISTORY and route.request.method == "GET":
                return await route.fulfill(content_type="text/html; charset=utf-8", body=content["html"])
            await route.abort()

        async def ensure():
            return context

        await context.route("**/*", serve)
        adapter = OrderHistoryJDAdapter(SimpleNamespace(ensure=ensure), tmp_path, JDUrls(orders=HISTORY))
        config = TaskConfig(product=Product(sku=TARGET, title="示例商品", url="https://example.invalid"),
                            scheduled_at=STAMP, max_total_cents=200, address_hint="示例")
        try:
            yield adapter, config, content
        finally:
            await context.close()
            await browser.close()


@pytest.mark.asyncio
async def test_ordinary_parent_and_children_have_separate_identities(history):
    adapter, config, content = history
    content["html"] = split_group() + card(ORDINARY_LABEL, ORDINARY, OTHER)
    rows = await adapter._orders()
    orders = {row["id"]: row for row in rows}
    assert len(rows) == 4
    assert set(orders) == {PARENT, FIRST_CHILD, SECOND_CHILD, ORDINARY}
    assert not orders[PARENT]["skus"]
    assert orders[PARENT]["quantity"] is None
    assert orders[PARENT]["total"] is None
    assert orders[PARENT]["stamp"] is None
    assert not orders[PARENT]["pending"]
    for order_id, sku in [(FIRST_CHILD, TARGET), (SECOND_CHILD, OTHER), (ORDINARY, OTHER)]:
        assert orders[order_id]["skus"] == {sku}
        assert orders[order_id]["quantity"] == 1
        assert orders[order_id]["total"] == 200
        assert orders[order_id]["stamp"] == STAMP
    assert set(await adapter.baseline(config)) == set(orders)


@pytest.mark.asyncio
async def test_existing_unpaid_child_order_blocks_repeat(history):
    adapter, config, content = history
    content["html"] = split_group(child_status="等待付款")
    with pytest.raises(NeedsHuman, match="已有该商品的待付款订单"):
        await adapter.baseline(config)


@pytest.mark.asyncio
async def test_unpaid_order_including_target_among_other_products_blocks_repeat(history):
    adapter, config, content = history
    additional_item = f'<a href="https://item.jd.com/{TARGET}.html">第二件商品</a>'
    content["html"] = card(ORDINARY_LABEL, ORDINARY, OTHER, "待付款", extra=additional_item)
    with pytest.raises(NeedsHuman, match="已有该商品的待付款订单"):
        await adapter.baseline(config)
    content["html"] = card(ORDINARY_LABEL, ORDINARY, OTHER, "已完成", extra=additional_item)
    assert await adapter.baseline(config) == [ORDINARY]


@pytest.mark.asyncio
async def test_unpaid_order_with_unidentified_products_still_blocks(history):
    adapter, config, content = history
    content["html"] = card(ORDINARY_LABEL, ORDINARY, "unknown", "待付款")
    with pytest.raises(NeedsHuman, match="无法确认其商品"):
        await adapter.baseline(config)
    content["html"] = card(ORDINARY_LABEL, ORDINARY, OTHER, "待付款")
    assert await adapter.baseline(config) == [ORDINARY]


@pytest.mark.asyncio
async def test_children_of_another_group_do_not_complete_a_partially_loaded_split(history):
    adapter, config, content = history
    incomplete_group = f'<section>{banner(OTHER_PARENT)}<div></div></section>'
    content["html"] = f"<main>{incomplete_group}{split_group()}</main>"
    with pytest.raises(NeedsHuman):
        await adapter.baseline(config)


@pytest.mark.asyncio
async def test_older_modern_order_with_label_only_in_its_header(history):
    adapter, config, content = history
    content["html"] = f"""<article class="orderCard-x">
      <header class="header-x"><span>订单号：</span><span>{ORDINARY}</span></header>
      <a href="https://item.jd.com/{OTHER}.html">示例商品</a><p>已完成</p>
    </article>"""
    assert await adapter.baseline(config) == [ORDINARY]


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable_card", [
    card(CHILD_LABEL, "暂未显示", TARGET),
    card("商品编号：", TARGET, TARGET),
    card(ORDINARY_LABEL, ORDINARY, TARGET, attribute=f'data-order-id="{FIRST_CHILD}"'),
], ids=["missing-child-id", "product-id-only", "contradictory-order-identities"])
async def test_unresolved_order_cannot_be_omitted_from_history(history, unreadable_card):
    adapter, config, content = history
    content["html"] = card(ORDINARY_LABEL, SECOND_CHILD, OTHER) + unreadable_card
    with pytest.raises(NeedsHuman):
        await adapter.baseline(config)
