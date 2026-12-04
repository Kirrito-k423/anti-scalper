"""准备固定版本的上游、Python 依赖、前端和浏览器。"""

import argparse
import hashlib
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
OVERLAY_DIR = Path(__file__).resolve().parent
OVERLAY_FILES = ("TaskTimingChart.tsx", "task_timing.css", "PaymentSettings.tsx")
DETAIL_ANCHOR = '<div className="detail-actions">'
DETAIL_COMPONENT = '<TaskTimingChart key={selected.id} taskId={selected.id} taskStatus={selected.status} />'
COMPONENT_IMPORT = "import TaskTimingChart from './TaskTimingChart';"
PAYMENT_IMPORT = "import { PaymentSettings, useTaskPayment, paymentLabel, creditOrderLabel, creditReconcileOnly } from './PaymentSettings';"
# Small anchors pin the integration to the exact upstream React source. Each
# replacement must match once so a changed upstream cannot silently drop a field.
PAYMENT_PATCHES = (
    ("type Config = { product: Product;", "type Config = { product: Product; baitiao_periods?: number | null;"),
    ("type Order = { outcome:", "type Order = { settlement_state?: string; merchant_paid_at?: string | null; outcome:"),
    ("  const [useApi, setUseApi] = useState(", "  const payment = useTaskPayment(editing?.config.baitiao_periods);\n  const [useApi, setUseApi] = useState("),
    ("if (!product || source !== parsedSource)", "const paymentError = payment.validate(useApi, skipChecks, ignorePrice, cap); if (paymentError) { setError(paymentError); return; } if (!product || source !== parsedSource)"),
    ("const config: Config = { product, quantity: 1,", "const config: Config = { ...payment.payload, product, quantity: 1,"),
    ('<div className="form-two"><div><label htmlFor="sale-time">',
     '<PaymentSettings payment={payment} clearOverrides={() => { setUseApi(false); setSkipChecks(false); setIgnorePrice(false); }} />\n    <div className="form-two"><div><label htmlFor="sale-time">'),
    ('<label className="reset-confirm" htmlFor="use-api">', '{payment.periods === null && <><label className="reset-confirm" htmlFor="use-api">'),
    ('<label htmlFor="address">', '</>}\n    <label htmlFor="address">'),
    ('<div><dt>提交方式</dt>', '<div><dt>付款方式</dt><dd>{paymentLabel(selected.config.baitiao_periods)}</dd></div><div><dt>提交方式</dt>'),
    ('<strong>{selected.result.outcome', '<strong>{selected.config.baitiao_periods != null ? creditOrderLabel(selected.result) : selected.result.outcome'),
    ('{labels[selected.status]}', "{selected.config.baitiao_periods != null && selected.result && ['waiting_human', 'succeeded'].includes(selected.status) ? creditOrderLabel(selected.result) : labels[selected.status]}"),
    ('"场次已过期" : labels[task.status]', '''"场次已过期" : task.config.baitiao_periods != null && task.result && ['waiting_human', 'succeeded'].includes(task.status) ? creditOrderLabel(task.result) : labels[task.status]'''),
    ('<dt>提交接口返回订单号</dt><dd>{selected.submission_order_id}（待交叉核验）',
     '''<dt>{selected.config.baitiao_periods != null ? '本次识别的订单号' : '提交接口返回订单号'}</dt><dd>{selected.submission_order_id}{selected.result?.outcome !== 'created' && '（待确认）'}'''),
    (" && !task.submission_order_id && !task.result?.order_id", " && !creditReconcileOnly(task) && !task.submission_order_id && !task.result?.order_id"),
    (" && !selected.submission_order_id && !selected.result?.order_id", " && !creditReconcileOnly(selected) && !selected.submission_order_id && !selected.result?.order_id"),
    ('{resetTarget && <Modal title="重置到抢购前"', '{resetTarget && !creditReconcileOnly(tasks.find(task => task.id === resetTarget.id) ?? resetTarget) && <Modal title="重置到抢购前"'),
    ("该任务已有提交记录，恢复时仅查询订单。请核对京东订单列表后再安排新的购买任务。",
     "{creditReconcileOnly(selected) ? '恢复时，工作台会再次查询本次白条订单。' : '该任务已有提交记录，恢复时仅查询订单。请核对京东订单列表后再安排新的购买任务。'}"),
    ('{selected.result.payment_entered &&',
     '''{selected.config.baitiao_periods != null ? <>{selected.result.outcome !== 'created' && selected.result.order_id && <p>{selected.result.message}</p>}{selected.result.settlement_state === 'paid_verified' && selected.result.merchant_paid_at && <p>京东付款时间 {stamp(selected.result.merchant_paid_at, true)}（北京时间）</p>}</> : <>{selected.result.payment_entered &&'''),
    ('支付页退出状态需人工核对。</p>}', '支付页退出状态需人工核对。</p>}</>}'),
    ('到点按所选条件策略提交后进入付款界面，锁单并核对订单号。付款由你完成。',
     "{payment.periods === null ? '到点提交并核对订单号，付款由你完成。' : '到点按所选白条方案提交，工作台自动查询订单和付款结果。'}"),
    ("本地运行 · 京东优先 · 付款由你完成", "本地运行 · 京东工作台"),
    ("按所选策略准备结算及页面提交 · 下单成功后由你付款", "按任务配置核对结算、提交订单及付款方式"),
    ("预约 → 加购 → 提前核对结算 → 到点提交 → 付款界面 → 锁单并显示订单号。", "预约、加购并核对结算，在目标时间按选定的付款方式提交并核验订单。"),
    ("已下单后请手动付款。", "白条任务会自动查询订单及付款结果，扫码任务请在京东支付。"),
)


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


def frontend_stamp():
    digest = hashlib.sha256()
    for value in (PIN, DETAIL_ANCHOR, DETAIL_COMPONENT, COMPONENT_IMPORT, PAYMENT_IMPORT):
        digest.update(value.encode())
    for anchor, replacement in PAYMENT_PATCHES:
        digest.update(anchor.encode())
        digest.update(replacement.encode())
    for name in OVERLAY_FILES:
        digest.update((OVERLAY_DIR / name).read_bytes())
    return '<meta name="checkout-task-timing" content="' + digest.hexdigest() + '">'


def frontend_ready():
    output = UPSTREAM / "frontend/dist"
    index = output / "index.html"
    if not index.is_file():
        return False
    page = index.read_text(encoding="utf-8")
    assets = re.findall(r'(?:src|href)="/(assets/[^"]+)"', page)
    return frontend_stamp() in page and bool(assets) and all((output / asset).is_file() for asset in assets)


def build_frontend(npm):
    frontend = UPSTREAM / "frontend"
    # Vite and TypeScript resolve the pinned dependencies from the parent project.
    # Building in a copy leaves the upstream checkout and its active UI intact.
    with tempfile.TemporaryDirectory(prefix=".workbench-build-", dir=frontend) as tmp:
        stage = Path(tmp)
        for name in ("index.html", "package.json", "tsconfig.json", "vite.config.ts"):
            shutil.copyfile(frontend / name, stage / name)
        shutil.copytree(frontend / "src", stage / "src")
        main = stage / "src/main.tsx"
        text = main.read_text(encoding="utf-8")
        if text.count(DETAIL_ANCHOR) != 1:
            raise SystemExit("无法定位固定版本工作台的任务详情组件，已保留已有页面。")
        text = text.replace(DETAIL_ANCHOR, DETAIL_COMPONENT + DETAIL_ANCHOR)
        for anchor, replacement in PAYMENT_PATCHES:
            if text.count(anchor) != 1:
                raise SystemExit(f"无法定位固定版本工作台中的付款配置片段 {anchor[:42]!r}，已保留已有页面。")
            text = text.replace(anchor, replacement)
        main.write_text(f"{COMPONENT_IMPORT}\n{PAYMENT_IMPORT}\n{text}", encoding="utf-8")
        for name in OVERLAY_FILES:
            shutil.copyfile(OVERLAY_DIR / name, stage / "src" / name)
        run(npm, "run", "build", cwd=stage)
        output = frontend / "dist"
        (output / "assets").mkdir(parents=True, exist_ok=True)
        built = stage / "dist"
        # Content-hashed assets from previous versions may still be open in a browser.
        for asset in (built / "assets").iterdir():
            os.replace(asset, output / "assets" / asset.name)
        entry = built / "index.html"
        page = entry.read_text(encoding="utf-8")
        if page.count("</head>") != 1:
            raise SystemExit("编译后的页面缺少 HTML 头部，已保留已有入口。")
        entry.write_text(page.replace("</head>", frontend_stamp() + "</head>"), encoding="utf-8")
        os.replace(entry, output / "index.html")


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
            raise SystemExit("任务详情前端需要构建或更新。")
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if not npm:
            raise SystemExit("首次构建需要 Node.js 22.12+ 或 24+ 及 npm。")
        frontend = UPSTREAM / "frontend"
        run(npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", cwd=frontend)
        build_frontend(npm)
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
