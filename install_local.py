"""准备固定版本的上游、Python 依赖、前端和浏览器。"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from local_platform import DEPENDENCY_ROOT, PIN, ROOT, UPSTREAM, VENV_PYTHON, configure_browser_cache


REPOSITORY = "https://github.com/EndermanMY/Shopping_assistant.git"


def run(*args, cwd=ROOT, capture=False):
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=capture).stdout


@contextmanager
def install_lock():
    UPSTREAM.parent.mkdir(parents=True, exist_ok=True)
    with (UPSTREAM.parent / ".install.lock").open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                raise SystemExit("无法占用安装锁，请检查同目录的安装进程与写入权限。") from exc
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def check_revision():
    if not UPSTREAM.is_dir():
        raise SystemExit("缺少上游源码，请先运行安装。")
    current = run("git", "-C", str(UPSTREAM), "rev-parse", "HEAD", capture=True).strip()
    if current != PIN:
        raise SystemExit(f"已有上游检出为 {current}，本包需要 {PIN}。请将新包解压到独立目录。")


def ensure_source():
    if not UPSTREAM.exists():
        with tempfile.TemporaryDirectory(dir=UPSTREAM.parent) as stage:
            checkout = Path(stage) / "source"
            run("git", "init", "--quiet", str(checkout))
            run("git", "remote", "add", "origin", REPOSITORY, cwd=checkout)
            run("git", "fetch", "--quiet", "--depth=1", "origin", PIN, cwd=checkout)
            run("git", "checkout", "--quiet", "--detach", PIN, cwd=checkout)
            checkout.rename(UPSTREAM)
    check_revision()


def frontend_ready():
    output = UPSTREAM / "frontend/dist"
    index = output / "index.html"
    if not index.is_file():
        return False
    assets = re.findall(r'(?:src|href)="/(assets/[^"]+)"', index.read_text(encoding="utf-8"))
    return bool(assets) and all((output / asset).is_file() for asset in assets)


def dependencies_ready():
    script = """
from importlib import metadata
from pathlib import Path
import sys
expected = (s.split('==') for s in Path(sys.argv[1]).read_text().splitlines() if s.strip())
try:
    matches = all(metadata.version(name) == version for name, version in expected)
except metadata.PackageNotFoundError:
    matches = False
sys.exit(0 if matches else 1)
"""
    return subprocess.run([VENV_PYTHON, "-c", script, UPSTREAM / "requirements.lock.txt"]).returncode == 0


def browser_ready():
    script = """from pathlib import Path
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    raise SystemExit(0 if Path(p.chromium.executable_path).is_file() else 1)
"""
    return subprocess.run([VENV_PYTHON, "-c", script]).returncode == 0


def setup(*, check_only):
    configure_browser_cache()
    if check_only:
        check_revision()
    else:
        ensure_source()
    if not VENV_PYTHON.is_file():
        if check_only:
            raise SystemExit("缺少 .venv。")
        run(sys.executable, "-m", "venv", str(DEPENDENCY_ROOT / ".venv"))
    version = run(VENV_PYTHON, "-c", "import sys; print(sys.version_info[:2])", capture=True).strip()
    if version != "(3, 12)":
        raise SystemExit("此目录的 .venv 需要 Python 3.12，请在独立目录安装。")
    if not dependencies_ready():
        if check_only:
            raise SystemExit("Python 环境与锁文件不一致。")
        run(VENV_PYTHON, "-m", "ensurepip")
        run(VENV_PYTHON, "-m", "pip", "--disable-pip-version-check", "install", "--only-binary=:all:",
            "--index-url", "https://pypi.org/simple", "-r", UPSTREAM / "requirements.lock.txt")
    if not frontend_ready():
        if check_only:
            raise SystemExit("缺少前端页面或资源。")
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if not npm:
            raise SystemExit("首次构建需要 Node.js 22.12+ 或 24+ 及 npm。")
        frontend = UPSTREAM / "frontend"
        run(npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=frontend)
        run(npm, "run", "build", cwd=frontend)
    if not browser_ready():
        if check_only:
            raise SystemExit("缺少与 Playwright 匹配的 Chromium。")
        os.environ["PLAYWRIGHT_SKIP_BROWSER_GC"] = "1"
        run(VENV_PYTHON, "-m", "playwright", "install", "--no-shell", "chromium")
    print("上游版本、Python 依赖、前端与浏览器均已就绪。", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅核对本机安装")
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        sys.exit("请用 Python 3.12 运行安装程序。")
    try:
        if args.check:
            setup(check_only=True)
        else:
            with install_lock():
                setup(check_only=False)
    except FileNotFoundError as exc:
        sys.exit(f"缺少安装程序或文件，请核对 RUN.md 中的依赖。{exc}")
    except BlockingIOError:
        sys.exit("另一安装进程正在运行，请等待完成。")
    except subprocess.CalledProcessError as exc:
        sys.exit(f"安装步骤退出，状态码 {exc.returncode}。{exc.stderr or ''}")
