"""Verify a native release in a fresh directory on a Windows or macOS runner."""

import argparse
import hashlib
import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://127.0.0.1:18765"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def release_archive(version):
    require(re.fullmatch(r"v\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version), "Invalid release version")
    if sys.platform == "win32":
        target = "windows-x64"
        require(platform.machine().lower() in {"amd64", "x86_64"}, "Expected a native Windows x64 runner")
    elif sys.platform == "darwin":
        target = "macos-universal"
    else:
        raise RuntimeError("Native smoke test needs Windows or macOS")
    return ROOT / "dist" / "release" / f"checkout-workbench-{version}-{target}.zip"


def download(version, archive):
    repo = os.environ["GITHUB_REPOSITORY"]
    release = json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/releases/tags/{version}"]))
    assets = [asset for asset in release["assets"] if asset["name"] == archive.name]
    require(len(assets) == 1, f"Expected one release asset named {archive.name}")
    digest = assets[0].get("digest") or ""
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", digest), "GitHub did not provide an asset SHA-256 digest")
    archive.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["gh", "release", "download", version, "--repo", repo, "--pattern", archive.name,
                    "--dir", str(archive.parent), "--clobber"], check=True)
    with archive.open("rb") as source:
        require("sha256:" + hashlib.file_digest(source, "sha256").hexdigest() == digest, "Release asset digest mismatch")
    print(f"Verified GitHub asset {archive.name} ({digest})", flush=True)


def unpack(archive, destination):
    if sys.platform == "darwin":
        subprocess.run(["ditto", "-x", "-k", str(archive), str(destination)], check=True)
        bundle = destination / "CheckoutWorkbench.app"
        executable = bundle / "Contents/MacOS/CheckoutWorkbench"
        arches = subprocess.check_output(["lipo", "-archs", str(executable)], text=True).split()
        require({"arm64", "x86_64"}.issubset(arches), "Release must contain both macOS architectures")
        subprocess.run(["codesign", "--verify", "--strict", "--verbose=1", str(bundle)], check=True)
    else:
        with ZipFile(archive) as package:
            package.extract("CheckoutWorkbench.exe", destination)
        executable = destination / "CheckoutWorkbench.exe"
    return executable


def verify_server(executable, env, directory):
    with closing(socket.socket()) as sock:
        require(sock.connect_ex(("127.0.0.1", 18765)) != 0, "Smoke-test port is already in use")
    http = build_opener(ProxyHandler({}))
    # The real launcher prints a one-time local access code. Keep this service's output out of CI logs.
    process = subprocess.Popen([executable, "--console"], cwd=directory, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=os.name != "nt")
    try:
        deadline = time.monotonic() + 90
        while True:
            require(process.poll() is None, f"Launcher exited before health verification ({process.returncode})")
            try:
                with http.open(ORIGIN + "/api/health", timeout=3) as response:
                    health = json.load(response)
                break
            except (OSError, URLError):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Timed out waiting for the workbench health response")
                time.sleep(0.3)
        require(health.get("ok") is True, "Workbench health check failed")
        for path, marker in [("/", b"checkout-task-timing"), ("/performance", b"/api/performance")]:
            with http.open(ORIGIN + path, timeout=5) as response:
                require(marker in response.read(), f"Missing UI response for {path}")
        for path in ["/api/performance", "/api/tasks/fixture/performance"]:
            try:
                http.open(ORIGIN + path, timeout=5).close()
            except HTTPError as exc:
                require(exc.code == 401, f"Expected authentication challenge, got {exc.code}")
            else:
                raise RuntimeError(f"Anonymous timing request allowed for {path}")
        print("Verified loopback health, both UI pages and session protection", flush=True)
    finally:
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], check=True,
                               stdout=subprocess.DEVNULL)
            else:
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=20)


def test(version, archive):
    # An isolated home and a different working directory exercise the distributed payload.
    with tempfile.TemporaryDirectory(prefix="native release ", dir=os.environ.get("RUNNER_TEMP")) as temp:
        workspace = Path(temp)
        executable = unpack(archive, workspace / "app")
        home = workspace / "app state"
        sample = workspace / "offline-sample.json"
        env = dict(os.environ, CHECKOUT_WORKBENCH_HOME=str(home), CHECKOUT_E2E_SAMPLE=str(sample))
        args = {"cwd": workspace, "env": env}
        reported = subprocess.check_output([executable, "--version"], timeout=30, **args).decode("utf-8").strip()
        require(reported == "CheckoutWorkbench " + version, f"Unexpected launcher version: {reported}")
        subprocess.run([executable, "--self-test"], check=True, timeout=60, **args)
        subprocess.run([executable, "--install-only"], check=True, timeout=1200, **args)
        verify_server(executable, env, workspace)
        subprocess.run([executable, "--e2e"], check=True, timeout=240, **args)
        data = json.loads(sample.read_text(encoding="utf-8"))
        require(data["source"] == "local_fixture" and data["submitted_orders"] == 1
                and data["after_order"] == "succeeded" and data["after_fixture_paid_detail"] == "paid_verified"
                and data["real_payments"] == 0, "Offline checkout evidence did not match")
        summary = [f"### {platform.system()} · {version}", "",
                   f"Verified native archive `{archive.name}` and one simulated checkout (zero real payments).", "",
                   "| Offline timing | Observed ms |", "|---|---:|"]
        for title, field in [("Sale to confirmed order", "sale_to_order_ms"),
                             ("Submit to confirmed order", "submit_to_order_ms"),
                             ("Submit to observed payment", "submit_to_paid_observation_ms")]:
            duration = data[field]
            require(isinstance(duration, (int, float)) and duration >= 0, "Missing timing evidence for " + field)
            summary.append(f"| {title} | {duration:.3f} |")
        report = "\n".join(summary) + "\n"
        with archive.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        report += f"\nArchive SHA-256: `{digest}`\n"
        print(report)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as target:
                target.write(report)
        if os.environ.get("GITHUB_OUTPUT"):
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as target:
                target.write("archive=" + archive.relative_to(ROOT).as_posix() + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["download", "test"])
    options = parser.parse_args()
    release_version = os.environ["RELEASE_VERSION"]
    archive_path = release_archive(release_version)
    if options.operation == "download":
        download(release_version, archive_path)
    else:
        test(release_version, archive_path)
