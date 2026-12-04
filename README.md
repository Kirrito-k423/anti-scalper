# Checkout Workbench

在 Windows 或 macOS 上用自己的京东账号购买指定 SKU，并查看从开售、提交到核实订单的用时。工具在提交前核对商品、件数、地址和含运费总额。提交结果不明确时，工作台会先查订单，避免重复购买。

## 下载并启动

| 系统 | 在 Release 中下载 | 解压后打开 |
| --- | --- | --- |
| Windows x64 | `windows-x64.zip` 结尾的压缩包 | `CheckoutWorkbench.exe` |
| macOS，Apple Silicon 或 Intel | `macos-universal.zip` 结尾的压缩包 | `CheckoutWorkbench.app` |

[下载桌面应用](https://github.com/Kirrito-k423/anti-scalper/releases/latest)

首次准备环境需要 **Python 3.12、Git、Node.js 24.x 或 22.12+ 的 22.x 版本**。启动器在本机获取固定版本的购物引擎、构建网页并安装对应的 Chromium。下载需要联网，请保留启动窗口直至出现工作台地址和访问码。将访问码输入本地工作台，然后在独立浏览器中登录京东。macOS 版使用 ad hoc 签名，Windows 版未签名。首次运行与应用数据位置见[桌面版指南](desktop/START-HERE.md)，源码安装和代理设置见[运行指南](RUN.md)。

选择商品后，使用「页面提交」和普通核对模式，设置单件含运费上限、地址关键字和北京时间场次。保存后需手动启用。创建订单后可在京东收银台付款。

## 读取一次购买的耗时

点击商品名，或点击「运行动态」右侧的箭头，在任务详情查看耗时分解。横向堆叠柱按时间列出各步骤，可查看最耗时的环节、哪些准备已经提前完成，以及哪些步骤必须到点执行。旧任务沿用当时保存的日志，缺少起止记录的步骤会注明。

提交请求的「响应头」和「取证完成」从同一个请求起点计算。比如两项读数为 733 ms 和 755 ms，响应头到取证完成约用 22 ms。请求还可能与页面操作同时进行，所以这两项单独列出。需要比较多次运行时，打开本地 `/performance`。

| 指标 | 起点 | 终点 |
| --- | --- | --- |
| 开售到订单 | 配置的开售时间 | 核实新增订单号及商品 |
| 提交到订单 | 最终提交检查通过 | 核实新增订单号及商品 |
| 提交到付款观测 | 最终提交检查通过 | 在独立浏览器中打开的同一订单详情，明确显示匹配的实付金额和付款证据 |

付款观测包含用户操作、页面更新和本机读取的等待。同一进程内的持续时间使用单调时钟；跨进程缺少可比较时间点时，页面显示空值。可在本地复跑完整模拟购买，并用随附样例对照事件顺序。[模拟时间线](e2e-sample.json)

## 从源码构建桌面应用

在 macOS 上安装 Go、Python 3 和 Apple 命令行开发工具，在项目根目录执行以下命令。构建器生成 Windows x64 和 macOS Universal 两份压缩包。

```sh
python3 build_desktop.py --version v0.2.0 --target all --output-dir dist/release
```

两个平台的原生验证覆盖启动器自检、本地服务和模拟购买。[GitHub Actions](https://github.com/Kirrito-k423/anti-scalper/actions)

## 来源与许可

本仓库的桌面启动器、跨平台适配、计时、付款核验和测试采用 MIT 许可。安装器直接从上游获取固定版本的购物引擎。运行数据保存在使用者电脑上。[MIT 许可证](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md) · [上游 Shopping_assistant](https://github.com/EndermanMY/Shopping_assistant/tree/7ce45dad6dac9b82f180da8498d65347661fd907)
