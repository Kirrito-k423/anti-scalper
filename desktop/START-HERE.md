# Checkout Workbench

将整个 ZIP 解压到本机。Windows x64 双击 `CheckoutWorkbench.exe`；macOS 双击 `CheckoutWorkbench.app`。Mac 应用会打开终端，Windows 应用会打开控制台。

首次运行需要 Git、Node.js 24.x（或 22.12 及以上的 22.x）及 Python 3.12。已安装 uv 时，启动器可通过 uv 下载 Python 3.12。请确保能从终端运行 Git 和 npm；准备好网络连接。启动器会获取固定版本的上游代码、依赖与 Chromium。macOS 包使用本地 ad hoc 签名，未做 Apple 公证；Windows 包未使用 Authenticode 签名。

完成后，打开窗口打印的本机工作台网址，输入同一个窗口显示的访问码，在独立浏览器中登录京东。默认使用手动扫码。启用零服务费白条任务时，请核对期数和含运费上限；点击「打白条」可能直接记账。京东要求支付验证时由本人完成。关闭工作台时在终端按 Ctrl+C。

| 操作 | 参数 |
| --- | --- |
| 打印发布版本 | `--version` |
| 使用临时目录检查内嵌文件及重复安装，完全离线 | `--self-test` |
| 只准备环境及固定版本依赖 | `--install-only` |
| 在当前终端启动 | `--console` |
| 环境准备好后，离线运行模拟购买与付款状态核验 | `--e2e` |

Mac 命令行入口是 `CheckoutWorkbench.app/Contents/MacOS/CheckoutWorkbench`，Windows PowerShell 入口是 `.\CheckoutWorkbench.exe`。Windows 数据位于 `%LOCALAPPDATA%\CheckoutWorkbench`，Mac 数据位于 `~/Library/Application Support/CheckoutWorkbench`。本机访问码、登录和订单记录保存在其中的 `.local-data`。更新此应用时保留该目录。需要另建隔离环境时，可将 `CHECKOUT_WORKBENCH_HOME` 设成新的绝对路径。
