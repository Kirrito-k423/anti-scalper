# 京东本地工作台

Release 应用的启动方式及数据位置见[桌面版指南](desktop/START-HERE.md)。本页介绍 Windows x64 和 macOS 的源码安装。工作台使用独立 Chromium 登录本人的京东账号，默认核对 SKU、件数、收货地址关键字与含运费总额。默认付款方式为手动扫码。也可为单个任务指定零服务费白条方案，京东可能在提交时直接记账。

## 从源码启动

安装 Python 3.12、Git 和 Node.js 24.x（或 22.12 及以上的 22.x），确认终端可运行 Git 和 npm。Windows 可用 Python 启动器的 `py -3.12`，Mac 也可使用 uv 提供 Python 3.12。[Python](https://www.python.org/downloads/) · [Git](https://git-scm.com/downloads) · [Node.js](https://nodejs.org/)

1. 将 GitHub 源码包完整解压至本人有写权限的本机目录，例如 Windows 的 `%USERPROFILE%\checkout-workbench`。GitHub、PyPI、npm 和 Playwright 的官方浏览器下载需要联网。
2. **Windows** 双击 `start.cmd`。**macOS** 双击 `start.command`，也可以在解压目录的终端执行 `zsh start.command`。首次启动会取回固定版本源码，建立项目独立 Python 环境、构建前端并安装匹配的 Chromium。网络中断后，可再次运行原入口。
3. 打开终端显示的工作台地址 `http://127.0.0.1:18765/`，输入同一窗口给出的本机访问码，点击「打开京东登录」并在独立浏览器中登录。保留终端窗口。按 Ctrl+C 退出。

在需要代理的网络，可先在当前终端配置，再从该终端运行启动入口。例如本机 Mac 使用 `export HTTPS_PROXY=http://127.0.0.1:7890` 和 `export NO_PROXY=127.0.0.1,localhost`。Windows PowerShell 对应 `$env:HTTPS_PROXY="http://127.0.0.1:7890"`、`$env:NO_PROXY="127.0.0.1,localhost"` 和 `.\start.cmd`。代理地址按该台电脑的实际配置填写。

## 购买与验收

1. 用普通有货商品核对完整流程。解析精确 SKU，确认规格及收货地区，选择**页面提交**与**普通核对**，设定 1 件、可识别的地址关键字、含运费的最高实付金额。保存并检查后，再启用此次购买。
2. 在「我的订单」核对本次新增订单的订单号、商品、件数和金额。提交后结果不明时，先查询已有订单。本人完成付款后，在同一订单号的官方订单详情核对实付金额及支付状态。
3. 点击商品名或运行动态右侧的箭头，在任务详情查看分段柱状图、各步用时及可提前做的准备。登录后也可打开 `http://127.0.0.1:18765/performance` 比较不同任务的记录。等待场次时保留终端，电脑需保持联网；Mac 合盖或 Windows 手动休眠会中断执行。

## 两个平台的复查命令

在解压目录运行。安装自检可以离线进行。浏览器回归启动本地模拟商店，使用临时账号数据。历史脚本名 `verify_mac.py` 在 Windows 也会选择本机安装的 Chromium。

| 用途 | Windows PowerShell | macOS |
| --- | --- | --- |
| 检查固定源码、依赖与浏览器 | `.\.venv\Scripts\python.exe install_local.py --check` | `.venv/bin/python install_local.py --check` |
| 复查模拟下单、防重复、计时与性能页 | `.\.venv\Scripts\python.exe verify_mac.py` | `.venv/bin/python verify_mac.py` |
| 在模拟店走一遍购买流程并保存本机计时样例 | `.\.venv\Scripts\python.exe test_checkout_e2e.py --sample e2e-sample.json` | `.venv/bin/python test_checkout_e2e.py --sample e2e-sample.json` |

随包的 `e2e-sample.json` 记录了一次本地模拟运行。上表最后一条命令使用相同文件名保存新样例；如需保留原记录，可将参数改为 `my-e2e-sample.json`。

上游固定在提交 `7ce45dad6dac9b82f180da8498d65347661fd907`。Python 和前端依赖分别取自该版本的 `requirements.lock.txt` 和 `frontend/package-lock.json`，浏览器随 Playwright 1.64.1 使用 Chromium 1248。Windows 与 macOS 安装、启动和模拟下单的验证记录见 [GitHub Actions](https://github.com/Kirrito-k423/anti-scalper/actions/workflows/native-release.yml)。[上游源码](https://github.com/EndermanMY/Shopping_assistant/tree/7ce45dad6dac9b82f180da8498d65347661fd907)

登录会话、访问码、订单记录和性能数据保存在本目录的 `.local-data/`。日常启动使用原目录。新电脑解压源码包后单独登录京东；浏览器和依赖在新机安装。源码包含启动代码、测试、本地模拟样例及本文。
