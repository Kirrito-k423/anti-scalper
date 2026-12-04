"""项目所用的 Python 和 Playwright 路径。"""

import os
import sys
from pathlib import Path


ROOT = Path(os.environ["CHECKOUT_WORKBENCH_HOME"]).resolve() if os.environ.get("CHECKOUT_WORKBENCH_HOME") else Path(__file__).resolve().parent
PIN = "7ce45dad6dac9b82f180da8498d65347661fd907"
DEPENDENCY_ROOT = ROOT / "dependencies" / PIN if os.environ.get("CHECKOUT_WORKBENCH_HOME") else ROOT
UPSTREAM = DEPENDENCY_ROOT / ".upstream" / "Shopping_assistant"
VENV_PYTHON = DEPENDENCY_ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def configure_browser_cache():
    if sys.platform == "darwin":
        cache = Path.home() / "Library/Caches/ms-playwright"
    elif sys.platform == "win32":
        cache = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "ms-playwright"
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "ms-playwright"
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(cache))
