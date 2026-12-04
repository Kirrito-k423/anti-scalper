"""构建 Windows x64 或 macOS Universal 的 Checkout Workbench 原生启动器。"""

import argparse
import io
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from local_platform import PIN


ROOT = Path(__file__).resolve().parent
PAYLOAD = (
    "install_local.py", "local_platform.py", "mac_adapter.py", "run_local.py",
    "performance.html", "performance.py", "task_profile.py", "timing.py", "test_checkout_e2e.py",
    "TaskTimingChart.tsx", "task_timing.css", "PaymentSettings.tsx",
    "baitiao_config.py", "baitiao_checkout.py", "payment_menu.py", "test_baitiao_config.py",
    "test_baitiao_checkout.py", "test_payment_ui.py", "order_history.py", "test_order_history.py",
    "credit_reconcile.py", "test_credit_reconcile.py", "credit_followup.py", "test_credit_followup.py",
    "task_archive.py", "test_task_archive.py",
)
DOCUMENTS = ("LICENSE", "THIRD_PARTY_NOTICES.md", "desktop/START-HERE.md")


def write_zip(archive, name, data, mode=0o644):
    entry = ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (0o100000 | mode) << 16
    archive.writestr(entry, data, compress_type=ZIP_DEFLATED)


def build_go(work, version, target, arch, output):
    env = dict(os.environ, GOOS=target, GOARCH=arch, CGO_ENABLED="0",
               GOWORK="off", GOTOOLCHAIN="local", GOFLAGS="")
    subprocess.run([
        "go", "build", "-trimpath", "-buildvcs=false",
        "-ldflags", f"-s -w -buildid= -X main.version={version} -X main.upstreamPin={PIN}",
        "-o", str(output), ".",
    ], env=env, cwd=work, check=True)


def build_windows(work, version, stage):
    build_go(work, version, "windows", "amd64", stage / "CheckoutWorkbench.exe")
    return "windows-x64"


def build_mac(work, version, stage):
    contents = stage / "CheckoutWorkbench.app/Contents"
    binary = contents / "MacOS/CheckoutWorkbench"
    binary.parent.mkdir(parents=True)
    binaries = []
    for arch in ("amd64", "arm64"):
        output = work / ("launcher-" + arch)
        build_go(work, version, "darwin", arch, output)
        binaries.append(output)
    subprocess.run(["lipo", "-create", *binaries, "-output", binary], check=True)
    numeric = version[1:].split("-")[0]
    metadata = {"CFBundleName": "Checkout Workbench", "CFBundleDisplayName": "Checkout Workbench",
                "CFBundleExecutable": binary.name, "CFBundleIdentifier": "io.github.checkout-workbench.desktop",
                "CFBundlePackageType": "APPL", "CFBundleShortVersionString": numeric,
                "CFBundleVersion": numeric, "CFBundleInfoDictionaryVersion": "6.0"}
    (contents / "Info.plist").write_bytes(plistlib.dumps(metadata))
    resources = contents / "Resources"
    resources.mkdir()
    script = resources / "start.command"
    script.write_text('#!/bin/zsh\nexec /usr/bin/caffeinate -i "${0:A:h:h}/MacOS/CheckoutWorkbench" --console\n', encoding="utf-8")
    script.chmod(0o755)
    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", str(contents.parent)], check=True)
    subprocess.run(["codesign", "--verify", "--strict", str(contents.parent)], check=True)
    return "macos-universal"


def build(args):
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?", args.version):
        raise SystemExit("版本格式应为 v0.1.0 或 v0.1.0-rc.1。")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="checkout-build-") as name:
        work = Path(name)
        for file in ("main.go", "go.mod"):
            shutil.copyfile(ROOT / "desktop" / file, work / file)
        with ZipFile(work / "runtime.zip", "w") as archive:
            for file in PAYLOAD:
                write_zip(archive, file, (ROOT / file).read_bytes())
        targets = ("windows", "macos") if args.target == "all" else (args.target,)
        for target in targets:
            stage = work / target
            stage.mkdir()
            suffix = (build_windows if target == "windows" else build_mac)(work, args.version, stage)
            bundle = io.BytesIO()
            with ZipFile(bundle, "w") as archive:
                for path in sorted(stage.rglob("*")):
                    if path.is_file():
                        mode = 0o755 if path.stat().st_mode & 0o111 or path.suffix == ".exe" else 0o644
                        write_zip(archive, path.relative_to(stage).as_posix(), path.read_bytes(), mode)
                for file in DOCUMENTS:
                    write_zip(archive, Path(file).name, (ROOT / file).read_bytes())
            output = args.output_dir / f"checkout-workbench-{args.version}-{suffix}.zip"
            with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as tmp:
                tmp.write(bundle.getvalue())
            os.replace(tmp.name, output)
            print(output, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--target", choices=("windows", "macos", "all"), default="all")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist/release")
    build(parser.parse_args())
