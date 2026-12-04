"""生成仅含工作台适配代码、说明与测试的小型源码包。"""

import os
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parent
FILES = (
    "LICENSE", "THIRD_PARTY_NOTICES.md", "desktop/START-HERE.md",
    "RUN.md", "start.cmd", "start.command", "local_platform.py", "install_local.py",
    "run_local.py", "mac_adapter.py", "verify_mac.py", "test_mac_adapter.py",
    "timing.py", "test_timing.py", "performance.py", "test_performance.py",
    "task_profile.py", "test_task_profile.py", "TaskTimingChart.tsx", "task_timing.css",
    "PaymentSettings.tsx", "baitiao_config.py", "baitiao_checkout.py", "payment_menu.py",
    "test_baitiao_config.py", "test_baitiao_checkout.py", "test_payment_ui.py",
    "order_history.py", "test_order_history.py",
    "credit_reconcile.py", "test_credit_reconcile.py", "credit_followup.py", "test_credit_followup.py",
    "task_archive.py", "test_task_archive.py",
    "performance.html", "test_checkout_e2e.py", "e2e-sample.json", "package_local.py",
)


def main():
    output = ROOT / "dist" / "checkout-workbench.zip"
    missing = [name for name in FILES if not (ROOT / name).is_file()]
    if missing:
        raise SystemExit("缺少打包文件 " + ", ".join(missing))
    output.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as file:
        temp = Path(file.name)
    try:
        with ZipFile(temp, "w") as archive:
            for name in FILES:
                content = (ROOT / name).read_bytes()
                if name == "start.cmd":
                    content = content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
                entry = ZipInfo("checkout-workbench/" + name)
                entry.create_system = 3
                mode = 0o755 if name == "start.command" else 0o644
                entry.external_attr = (0o100000 | mode) << 16
                archive.writestr(entry, content, compress_type=ZIP_DEFLATED)
        with ZipFile(temp) as archive:
            if archive.testzip() is not None:
                raise SystemExit("ZIP 完整性检查失败。")
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    print(output)


if __name__ == "__main__":
    main()
