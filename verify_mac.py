"""在京东模拟商店复跑普通结算、订单核验和防重用例。"""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from playwright.async_api import BrowserType
from playwright.sync_api import sync_playwright
from local_platform import UPSTREAM, configure_browser_cache


CASES = [
    "test_real_browser_runs_exact_sku_only",
    "test_full_chain_adds_exact_product_and_reports_order_after_payment",
    "test_real_browser_prevents_wrong_orders",
    "test_existing_target_pending_order_blocks_new_submit",
    "test_uncertain_result_does_not_submit_again_on_resume",
    "test_cashier_order_id_must_match_created_order",
    "test_lost_submit_response_verifies_without_another_click",
    "test_restart_keeps_payment_evidence_and_only_verifies",
    "test_unknown_result_resume_only_verifies",
    "test_success_has_durable_intent_before_click",
    "test_find_similar_product_state",
    "test_timing",
    "test_performance",
    "test_task_profile",
]


def main():
    sys.path.insert(0, str(UPSTREAM))
    from assistant import browser_runtime

    configure_browser_cache()
    with sync_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
    if not executable.is_file():
        raise SystemExit(f"请先安装本项目锁定的 Chromium，当前缺少 {executable}")

    # 上游测试分别查找 Windows 浏览器包和独立 Headless Shell。
    # 两套测试夹具共用 Playwright 锁定的同一份 Chromium。
    launch = BrowserType.launch

    async def launch_chromium(self, *args, **kwargs):
        kwargs.setdefault("executable_path", str(executable))
        return await launch(self, *args, **kwargs)

    with (
        TemporaryDirectory(prefix="jd-mock-") as tmp,
        patch.object(BrowserType, "launch", launch_chromium),
        patch.object(browser_runtime, "bundled_executable", return_value=executable),
    ):
        return pytest.main([
            "-q", "--tb=short", "-p", "no:cacheprovider", "--basetemp", tmp,
            "-c", str(UPSTREAM / "pyproject.toml"),
            str(UPSTREAM / "tests/test_core.py"),
            str(UPSTREAM / "tests/test_browser_flow.py"),
            str(Path(__file__).with_name("test_mac_adapter.py")),
            str(Path(__file__).with_name("test_timing.py")),
            str(Path(__file__).with_name("test_performance.py")),
            str(Path(__file__).with_name("test_task_profile.py")),
            "-k", " or ".join(CASES),
        ])


if __name__ == "__main__":
    raise SystemExit(main())
