# Muse·回澜技术指南

[中文首页](../README.md) · [English guide](technical-guide.en.md) · [配置模板](../config.example.json) · [策略参数](../strategy_params.json)

本指南对应当前代码和 `4.0.1` 策略参数。首次安装请从[离线演示](../README.md#启动离线演示)开始。下面的命令均在已激活虚拟环境的项目根目录运行。

![数据流。合成数据只进入演示看盘台，常规模式与报告才访问外部数据和本地文件](assets/architecture.svg)

## 选择运行模式

| 命令 | 启动后发生什么 |
| --- | --- |
| `python -m intraday_radar.server --demo` | [DemoEngine](../intraday_radar/demo.py) 在内存生成合成快照、历史和详情。无需行情、个人配置、账户或 SQLite |
| `python -m intraday_radar.server` | [RadarEngine](../intraday_radar/server.py) 加载可用的配置、策略、模拟账户和近期报告，采集行情并写入 SQLite |
| `python -m intraday_radar.server --replay` | 仍初始化常规引擎，循环播放最多 240 帧本地快照。没有可用帧时可能回到联网采集 |
| `python fetch_ashare_radar.py` | 单次生成报告。会联网，按时段预览或结算模拟账户，按配置同步持仓、发送通知 |

演示与回放不能同时启用。服务默认监听 `127.0.0.1:8765`。端口占用时追加 `--port 8877`，然后访问 [本机 8877](http://127.0.0.1:8877/)。`--open-browser` 自动打开页面。服务只接受回环主机，浏览器请求若携带 Origin，须与服务同源。它没有用户登录机制，请勿反向代理到公网或共享网络。

## 配置和语言

在根目录复制配置模板为 `config.json`，保留已有文件。使用 UTF-8 和标准 JSON。以下是可直接使用的最小报告配置，空持仓仍可生成市场报告。

```json
{
  "language": "zh",
  "trade_date": "",
  "output_dir": "output",
  "holdings": [],
  "webhook_url": "",
  "email": { "enabled": false },
  "holdings_sync": { "enabled": false },
  "eastmoney_watchlist": { "enabled": false, "db_path": "" }
}
```

持仓条目用六位字符串 `code` 保留前导零。可选字段包括 `name`、`cost`、`shares`、`stop_loss`、`buy_date` 和字符串数组 `concepts`。价格、成本和止损按元/股，数量按股。例子仅说明字段格式。

```json
{ "code": "609903", "name": "示例", "cost": 13.0, "shares": 400, "stop_loss": 12.2 }
```

- **看盘台**的「设置 → 显示语言」可选自动、中文、英文。自动模式依次匹配浏览器首个中文或英文偏好，无匹配则用英文。偏好保存在当前站点的 `muse.radar.language`，禁止本地存储时只在本页生效。
- **报告**优先使用 `--lang zh` 或 `--lang en`，其次为 `language`，默认中文。英文版从同一份结构化数据生成精简的 Markdown、HTML 邮件和交易计划。公司名、题材、公告及部分来源原文保留，语言不改变策略计算或 JSON 字段。
- **模拟账户**将语言选项放在子命令之前，如 `python paper_trader.py --lang en status`。终端默认中文，尾盘邮件优先用命令行语言，其次用配置。
- **语音**默认关闭，依赖浏览器和系统语音支持。首次快照只登记已有信号。后续重点信号按标识去重，受限信号不播报。持仓警戒按代码和警戒类别去重。刷新或切换语言不会重复播报已记录事件。

## 交易日与模拟账本

程序按**主机本地时间**判断时段。运行真实行情或定时任务前，请将主机时区设为中国标准时间（UTC+8）。下表给出调度示例，安装项目不会创建计划任务。

| 北京时间 | 手动命令或计划任务参数 | 影响 |
| --- | --- | --- |
| 09:35 或 14:30 | `python fetch_ashare_radar.py --only-trading-day --no-email --no-webhook --no-holdings-sync` | 写当天报告，模拟账户只做盘中预览 |
| 14:50 | `python paper_trader.py tail --only-trading-day --no-email` | 取价并记录模拟尾盘决策，关闭本次卖出提醒 |
| 17:15 | `python fetch_ashare_radar.py --only-trading-day --no-email --no-webhook --no-holdings-sync` | 盘后结算并准备后续模拟挂单，盘后数据可能仍有缺项 |

报告在当日 09:25 至 15:00 前走盘中分支，包含午休。未指定日期时，09:25 前通常选上一交易日。`--date YYYYMMDD` 优先于 `trade_date`，不同于今天的日期按盘后处理，可能写账。`--slot` 只改标签。`--only-trading-day` 检查运行当天，交易日历不可用时可能退回工作日判断。看盘台独立使用工作日 09:15–11:30、13:00–15:00 的时间窗，不排除全部节假日。

报告可用 `--config` 指定文件。默认在 `output/` 写入 `muse_report_YYYYMMDD.md`、同名 JSON 和盘后模拟账本 `paper_account.json`，HTML 用于邮件。同日重跑会覆盖报告，请先归档要保留的版本。自定义 `output_dir` 不会同步改变看盘台或独立模拟账户命令的默认路径。避免多个进程同时结算同一账本。

[模拟引擎](../paper_trader.py)默认初始资金为 65,000 元。`status` 查账，`catchup` 会拉取历史行情并补写漏跑的交易日。**`reset` 会覆盖账本**，备份后才考虑使用。可用 `--capital` 指定本金，`--seed-report` 从报告 JSON 导入候选。模拟成交受行情完整度、费用模型和撮合假设影响。

## 数据如何变成信号

[采集层](../intraday_radar/collectors.py)与[报告程序](../fetch_ashare_radar.py)使用腾讯行情和前复权日线、新浪活跃股、东方财富涨停池和概念数据、巨潮资讯公告等，部分通过 AKShare 获取。行情请求可能携带关注的股票代码，部分来源使用 HTTP。接口限流、停牌或披露延迟时，字段可能为空、沿用旧值或使用备用来源。核对日期和数据模式再看数值。

- 看盘台快循环约 5 秒，慢数据通常约 30 秒更新，耗时会影响间隔。非交易时段页面时间变化不代表行情更新。
- 指数按点，`pct_chg` 按百分数（`2.5` 表示 2.5%），`amount_yi` 按亿元。`net_20s_w`、`net_3m_w` 按万元，表示根据报价变化估算的方向性成交额。量能投影使用日内累计成交权重，有别于已成交金额。
- [盘中门控](../intraday_radar/analytics.py)先判断防守。情绪分低于 30、跌停数超过 15，或熊市且上证未通过 10 日均线检查，任一项成立即进入 `defend`。否则只有情绪分超过 65、牛市或震荡、均线通过且大面率低于 15% 时才进入 `attack`。其余为 `pullback`，只跟踪回落机会。
- 盘中点火提示与模拟挂单分开。公开参数 `paper_eastmoney.enabled=false`、`respect_regime_gate=true`。显示东财筛选结果不会自动开启该来源的模拟订单。导入报告和执行旧挂单时仍检查本地策略。ETF 面板供观察，项目不向券商发送委托。

## 本机接口与存储

| 接口 | 响应或行为 |
| --- | --- |
| `GET /api/snapshot` | 当前快照，含 `data_mode`、`timestamp`、`regime`、`signals` 等 |
| `GET /api/history` | 多日情绪周期 |
| `GET /api/stock/{code}` | 六位股票代码对应的详情，无效或不存在时返回 404 |
| `POST /api/refresh` | 强制更新并广播，响应包含 `ok`、`timestamp`、`snapshot` |
| `WS /ws` | 建连后收到快照，可发送文本 `refresh` 请求新快照 |

[存储层](../intraday_radar/storage.py)使用 `output/intraday_radar.db` 记录快照、题材轨迹与信号。普通模式可能读取 `output/` 内已有报告。演示模式可在浏览器打开 [快照](http://127.0.0.1:8765/api/snapshot) 并检查 `data_mode` 是否为 `demo`。

## 通知和隐私

| 通道 | 启用方式及影响 |
| --- | --- |
| SMTP | `email.enabled=true`。建议用环境变量 `MUSE_EMAIL_SENDER`、`MUSE_EMAIL_PASSWORD` 提供发件账号和应用密码，并核对 `to_email`。盘后另发交易计划。`attach_files=true` 时复盘信可附 Markdown 和原始 JSON |
| 邮箱持仓同步 | `holdings_sync.enabled=true` 单独开启 IMAP。`--no-holdings-sync` 跳过本次收信，仍可能沿用 `holdings_sync_state.json` 的上次名单 |
| Webhook | `webhook_url` 非空会发送日期、Markdown 和完整数据包，可能含持仓。用 `--no-webhook` 单次关闭 |
| 本地自选 | `eastmoney_watchlist.enabled=true` 并指定 `db_path` 才会只读访问本地 `self_stock.db`，相关代码可能用于行情查询 |

`--no-email` 只关闭发信。启用邮件后，`python fetch_ashare_radar.py --send-latest --lang en` 会**实际发信**，不重新抓行情。跨语言重发需要可读取的同名 JSON，重新渲染正文与 Markdown 附件，原文件保持不变。检查收件人和日志确认结果。

请将配置、席位与持仓资料、账本、同步状态、邮件和数据库留在本机。提交或分享截图前检查内容，尤其注意自定义输出目录。

## 检查与排错

```sh
python -m pip install -r requirements-dev.txt
python -B -X utf8 -m unittest discover -s tests
node --test tests/locale.test.js
```

前端测试可用 Node.js 22，无需安装 npm 包。若页面无数据，先核对地址、模式和快照，再检查服务日志。模拟账户与报告不一致时，先比较输出目录和交易日，避免直接重置。

[旧版设计说明](A股看盘台-V3邮件同款UI重构规格书-20261130.md)、[v3.3 策略总结](系统技术架构与v3.3策略总结.md)和[历史回测](backtest_2026_report.md)保留供查阅。历史参数与样本结果不能代表当前行为或未来收益。代码采用 [MIT 许可](../LICENSE)。
