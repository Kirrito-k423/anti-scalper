"""在本机回环地址启动京东工作台，沿用上游的独立浏览器和订单记录。"""

import os
import socket
import sys
from contextlib import contextmanager

import uvicorn
from local_platform import ROOT, UPSTREAM, configure_browser_cache


HOST = "127.0.0.1"
PORT = 18765


@contextmanager
def keep_windows_awake():
    if os.name != "nt":
        yield
        return
    import ctypes

    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state.argtypes = [ctypes.c_uint32]
    set_state.restype = ctypes.c_uint32
    continuous = 0x80000000
    if not set_state(continuous | 0x00000001):
        print("Windows 未接受防空闲睡眠请求，请检查电源设置。", flush=True)
    try:
        yield
    finally:
        set_state(continuous)


def main():
    if not (UPSTREAM / "frontend" / "dist" / "index.html").is_file():
        sys.exit("缺少工作台前端，请运行本机启动入口或参考 RUN.md 安装。")

    os.umask(0o077)
    configure_browser_cache()
    os.environ["SHOPPING_PORT"] = str(PORT)
    sys.path.insert(0, str(UPSTREAM))
    from assistant import app as upstream_app
    from baitiao_config import create_checkout_app
    from mac_adapter import install_product_adapter
    from performance import install_performance
    from timing import install_timing

    install_product_adapter()

    # 工作台仅监听回环。关闭局域网发现，避免每个请求等待 macOS 解析本机名。
    upstream_app.lan_ips = lambda: []

    # 创建应用会恢复数据库中的中断任务，先持有端口以免重复启动扰动运行中的任务。
    with socket.socket() as listener:
        socket_option = socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR
        listener.setsockopt(socket.SOL_SOCKET, socket_option, 1)
        try:
            listener.bind((HOST, PORT))
            listener.listen()
        except OSError as exc:
            sys.exit(f"无法打开工作台端口 {PORT}，请检查已有的工作台窗口。系统信息为 {exc}")
        data_dir = ROOT / ".local-data"
        app = create_checkout_app(data_dir)
        install_timing(app, data_dir)
        install_performance(app, data_dir)
        print(f"工作台  http://{HOST}:{PORT}/", flush=True)
        print(f"性能记录  http://{HOST}:{PORT}/performance", flush=True)
        print(f"本机访问码  {app.state.access.code}", flush=True)
        print("保留这个终端窗口，按 Ctrl+C 可停止工作台。", flush=True)
        config = uvicorn.Config(app, host=HOST, port=PORT, access_log=False, timeout_graceful_shutdown=4)
        with keep_windows_awake():
            uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    main()
