# Muse·回澜 · A 股看盘与模拟交易

**简体中文** · [English](README.en.md) · [技术指南](docs/technical-guide.zh.md) · [MIT](LICENSE)

![Muse·回澜，A 股盘中雷达与盘后复盘](docs/assets/cover.svg)

盘中看到一个题材走强，怎样判断是少数个股拉升，还是板块集体走强？在总览点选题材气泡，进入「流光」查看连板梯队、个股信号和市场限制。收盘后，用同一天的报告和模拟账本核对当时的判断。

看盘台在本机运行。**首次体验只需安装 Python 依赖**，演示使用合成数据，无需账户、行情连接或个人配置。

## 启动离线演示

在项目根目录使用 Python 3.10 或更高版本，推荐 3.12。首次安装依赖通常需要联网。

```sh
python -m venv .venv
```

PowerShell 执行 `.\.venv\Scripts\Activate.ps1`，macOS 或 Linux 执行 `source .venv/bin/activate`。激活后运行下列命令。

```sh
python -m pip install -r requirements.txt
python -m intraday_radar.server --demo --open-browser
```

访问 [127.0.0.1:8765](http://127.0.0.1:8765/)，确认页面显示演示模式。用 `Ctrl+C` 停止服务。Windows 也可执行 `.\run_intraday_radar.bat --demo`，直接双击该脚本会启动常规模式。

## 试着追踪一个题材

1. 在**总览**看情绪分、涨跌分布与量能曲线，点选四象限中的题材气泡。
2. 在**流光**查看筛选结果，点开个股详情。若点火信号受限，先看顶部的市场模式与原因。
3. 在**周期**对照多日情绪，在**风控**查看示例持仓、止损距离和 ETF 面板。

![离线演示英文总览，展示市场情绪、量能和题材四象限](docs/assets/overview-en.png)

![离线演示中文流光视图，展示题材、个股和信号](docs/assets/flow-zh.png)

两张截图均来自离线演示。设置 → 显示语言可选跟随浏览器、简体中文或 English。切换会立即生效，报告语言单独设置。

## 从演示转到日常使用

| 用途 | 在项目根目录运行 | 数据与副作用 |
| --- | --- | --- |
| 常规看盘 | `python -m intraday_radar.server` | 可能联网，读取本地资料并记录快照 |
| 历史回放 | `python -m intraday_radar.server --replay` | 使用本地录制，缺帧时可能联网 |
| 生成英文报告 | `python fetch_ashare_radar.py --lang en --no-email --no-webhook --no-holdings-sync` | 需要配置和行情，盘后可更新模拟账本 |
| 查询模拟账户 | `python paper_trader.py --lang zh status` | 读取本地模拟持仓与挂单 |

首次生成报告前，将 [config.example.json](config.example.json) 复制为 `config.json`。若已有配置，请保留原文件并按需合并字段。默认语言为中文，邮件、邮箱持仓同步和本地东财自选库均默认关闭。Webhook 地址留空即停用。

报告默认写入 `output/`，同一交易日再次运行会覆盖当天的 Markdown 和 JSON。**需要完全离线时使用 `--demo`**。关闭通知只影响相应通道。

## 数据、风险与开发

![演示、常规行情和报告如何流向看盘台与本地账本](docs/assets/architecture.svg)

- [技术指南](docs/technical-guide.zh.md)涵盖数据源、时间和价格单位、市场门控、接口、通知及测试。[English guide](docs/technical-guide.en.md)
- [公开策略参数](strategy_params.json)的版本为 `4.0.1`。东财信号用于模拟下单的开关默认关闭，市场门控默认保留。
- 请勿公开配置、账户、数据库、报告或带有真实持仓的截图。MIT 许可覆盖项目代码，外部数据仍受各来源条款约束。

仅供学习和研究。行情可能延迟或缺失，模拟撮合与真实成交有差异。项目不连接券商下单，信号和回测结果不构成投资建议或收益承诺。
