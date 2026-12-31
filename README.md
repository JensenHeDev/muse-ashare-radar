# Muse·回澜 — A 股量化看盘与前瞻模拟系统 (`muse-ashare-radar` · `v4.0.1`)

**「Muse·回澜」**是一套面向 **5–8 万元个人实盘资金** 的 A 股「四维共振 + 主线趋势低吸 + T+0 闲置现金 ETF 跨资产轮动」自动化复盘、风控盯盘与前瞻模拟系统（顺势接回澜、1R 棘轮锁利、三态牛熊自适应、T+0 六宝盘活闲置现金）。

核心能力包括：
1. **每日四维共振复盘与邮件推送**：大盘量能情绪、涨停连板与板块梯队、龙虎榜资金、持仓前复权技术诊断与巨潮近 10 日公告排雷；
2. **`v4.0.1` 双核策略引擎**：主核保留 `v3.3.0 (V4_01)` 三态牛熊 + 上证 `MA10` 闸门 + 分板 ATR 自适应止损 + 1R 自动保本棘轮 + 满期浮盈 ≥3% 豁免时间止损；副核新增 **T+0 六宝（黄金/纳指/标普500/恒生/中概互联/国债）闲置现金跨资产轮动**（仅动用 50% 闲置现金，严格 `MA20 + MA60` 斜率向上过滤，免印花税、T+0 秒卖优先给个股腾现金，内置 QDII 溢价率 >3% 排雷与货币 ETF 打底提示）；
3. **65,000 元本地零后视镜模拟账户**：与真实持仓彻底隔离，支持 `14:50` 尾盘实时锁价（有卖出才发紧急提醒邮件）+ `17:15` 盘后终版自动结算，随复盘邮件附带实时模拟盘看板；
4. **7 年离线回测与 Walk-Forward 验真工具箱**：支持随时重测当年表现或按季度滚动检查策略是否退化。

---

## 一、目录结构与文件说明

```text
muse-ashare-radar/
├── 根目录（生产核心程序与配置，Windows 定时任务直接指向此处）
│   ├── fetch_ashare_radar.py       # 主引擎：行情采集、四维分析、v3.3候选筛选、持仓动态盯盘、MD/HTML报告与邮件推送
│   ├── paper_trader.py             # 6.5万本地前瞻模拟账户引擎（14:50尾盘锁价 / 17:15结算 / 补账 / 重置 / 查账）
│   ├── holdings_sync.py            # 可选 IMAP 名单同步，状态单独保存在本地
│   ├── strategy_evolution.py       # 策略参数加载、T+1/T+3 验真持久化台账与因子归因建议引擎
│   ├── config.json                 # 实盘持仓名单、邮箱 SMTP 配置与输出目录设置
│   ├── strategy_params.json        # v3.3.0 策略参数中心（选股阈值、三态牛熊、月度日历、动态止盈止损、参考资金）
│   ├── holdings_sync_state.json    # 持仓同步幂等状态记录（由 holdings_sync.py 自动维护）
│   ├── run_radar.bat               # Windows 一键双击运行入口
│   ├── requirements.txt            # Python 依赖清单
│   └── README.md                   # 本文档（项目与目录说明）
│
├── backtest/                       # 离线回测与动态止盈止损研究脚本（与实盘台账完全隔离）
│   ├── backtest_strategy.py        # 2026 年度单年快速回测引擎（已同步 v3.3.0 三态牛熊、谨慎月半仓与动态出场口径）
│   ├── backtest_dynamic_exits.py   # 2020–2026 七年全周期预计算引擎与多类动态出场仿真器
│   ├── run_exit_round1.py          # 第一轮研究：MFE/MAE 诊断 + 32 组单因子动态出场消融
│   ├── run_exit_round2.py          # 第二轮研究：ATR 止损机理拆解 + 24 组组合精调
│   ├── run_exit_round3.py          # 第三轮研究：回撤体检、集中度检验、等风险控仓与滚动熔断对照
│   ├── run_exit_round4_validation.py # 第四轮终验：5年严格 Walk-Forward 滚动前推 + 5×5 参数高原 + 跨板块/去极值压测
│   ├── run_v34_research.py         # v3.4 候选方向对照实验（RS20/下影线/行业动量/熊市MA20提前复苏/双重半仓叠乘 7年+跨档位验真）
│   ├── run_gpt_hypotheses.py       # GPT 三项预注册假设 (H1/H2/H3) 独立复现与验证引擎
│   └── run_etf_overlay_research.py # v4.0 闲置现金 T+0 ETF 跨资产轮动 7 年与近 3 年回测引擎
│
├── tests/                          # 自动化单元测试集（依赖见 requirements-dev.txt）
│   ├── test_strategy_engine.py     # 择时闸门、三态牛熊、板块过滤、Top400+热点行业兜底、v3.3 动态计划、持仓三情景/空仓视角与 [🎯交易计划] 模板测试
│   ├── test_paper_trader.py        # 模拟盘撮合、1R保本、TP1减半、14:50 零后视镜锁价、幂等与盘中只读测试
│   └── test_holdings_sync.py       # 邮件持仓同步解析、优先级、幂等与空持仓边界测试
│
├── docs/                           # 技术架构、UI 规格与历史回测报告归档
│   ├── 系统技术架构与v3.3策略总结.md # 系统全链路技术总结文档（架构、公式、实验数据、模拟盘设计）
│   ├── backtest_dynamic_exits_report.md # v3.3.0 动态止盈止损四轮消融与 Walk-Forward 完整报告
│   ├── backtest_2026_report.md     # v3.0.0 -> v3.2.0 跨牛熊策略演进基线报告
│   └── A股看盘台-V3邮件同款UI重构规格书-20261130.md # 邮件与看盘台 UI 视觉规格书
│
└── output/                         # 本地运行产物（禁止提交）
    ├── muse_report_YYYYMMDD.md     # 每日 Markdown 战报（可直接投喂给 Muse Space）
    ├── muse_report_YYYYMMDD.json   # 每日完整结构化 JSON 数据包
    ├── paper_account.json          # 65,000 元本地模拟账户实时账本（资金、持仓、挂单、净值曲线、成交记录）
    ├── paper_tail.log              # 14:50 尾盘锁价与卖出提醒邮件运行日志
    ├── strategy_ledger.json        # 盘后候选池 T+1 / T+3 验真持久化台账（运行盘后终版后自动累计）
    └── cache/                      # 离线回测静态数据缓存
        ├── backtest_cache_2020_2026.json # 2019-09 ~ 2026-12 baostock 真实成交额前复权日 K（195 只核心股）
        ├── backtest_cache_2023_2026.json # 2023–2026 历史缓存
        ├── backtest_cache_2025_2026.json # 2025–2026 历史缓存
        ├── backtest_cache_2026.json      # 2026 年度腾讯日 K 缓存
        └── stock_industry_cache.json     # 新浪个股行业分类缓存
```

---

## 二、快速上手与配置说明

### 1. 安装依赖（Python 3.10+）

```bash
pip install -r requirements.txt
```

### 2. 先用离线演示体验看盘台

```bash
python -m intraday_radar.server --demo
```

打开 <http://127.0.0.1:8765/>。演示使用合成行情、虚构持仓和模拟信号，无需账户与配置，不接入行情或本地数据库。省略 `--demo` 将启动真实行情服务并读取本地数据。请仅在本机使用。历史回放 `--replay` 可能读取私人快照，不能代替安全演示。

### 3. 按需配置常规模式

首次使用报告功能时，将 [config.example.json](config.example.json) 复制为 `config.json`。已有配置请保留，切勿上传。默认不发送邮件、不同步持仓、不读取自选库。启用对应功能前请检查以下设置。

- `email.enabled` 控制 SMTP 推送，`holdings_sync.enabled` 单独控制 IMAP 同步。两者都需要显式设为 `true`。推荐通过环境变量 `MUSE_EMAIL_SENDER` 和 `MUSE_EMAIL_PASSWORD` 提供登录信息。停用同步时，已有同步名单仍可作为报告的本地后备。
- `eastmoney_watchlist.enabled` 与 `db_path` 需同时配置。仅以只读方式打开指定自选库。查询行情时会向数据源发送证券代码。若行情服务需要额外的 ut 参数，请在本地设置 `MUSE_EASTMONEY_UT`。
- 策略参数 `paper_eastmoney.enabled` 默认关闭，模拟交易默认遵守市场环境门控。仅在研究中有意取消门控时才将 `respect_regime_gate` 设为 `false`。
- 推送与附件可能包含账户、持仓和分组数据。请确认收件人与 Webhook 目的地可信，勿公开 `output/`、数据库、生成的报告或日志。

- `buy_date` 为可选字段；填上买入日期后，每日战报会自动追踪持仓天数并提示是否达到满期换股或“浮盈 ≥ 3% 豁免时间止损”。
- `strategy_params.json` 中的 `reference_capital_yuan` 默认为 `65000.0`（对应 5–8 万实盘参考口径，可按需修改）。

---

## 三、日常运行与常用命令速查

### 1. 实盘复盘与邮件推送
```bash
# 一键运行（自动判断盘中只读预览 / 盘后终版结算 + 发邮件）
python fetch_ashare_radar.py
# 或直接双击 run_radar.bat

# 重发最近一份已生成的报告邮件（盘后终版自动同步发 [🎯交易计划] + [A股复盘] 两封，不重拉行情）
python fetch_ashare_radar.py --send-latest

# 仅交易日运行（定时任务使用，节假日自动跳过）
python fetch_ashare_radar.py --only-trading-day
```

### 2. 65,000 元本地模拟账户 (`paper_trader.py`)
```bash
# 查看当前模拟账户总资产、持仓、浮盈亏与明日挂单
python paper_trader.py status

# 14:50 尾盘零后视镜锁价（有卖出触发才发紧急邮件提醒，无卖出静默）
python paper_trader.py tail --only-trading-day

# 漏跑几天后自动拉腾讯日 K 补齐缺口交易日账本
python paper_trader.py catchup

# 重置模拟账户本金（可附带 --seed-report 从某日战报导入首批挂单）
python paper_trader.py reset --capital 65000 --seed-report output/muse_report_20261201.json
```

### 3. 离线回测与单元测试
```bash
# 运行单元测试
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v

# 运行 2026 年度 6.5 万口径快速回测
python backtest/backtest_strategy.py --capital 65000

# 每季度运行一次 5 年 Walk-Forward 滚动前推 + 5×5 参数高原稳定性体检
python backtest/run_exit_round4_validation.py
```

---

## 四、Windows 可选定时任务示例

安装不会自动创建任务。下表以中国市场时间为例，需自行配置系统时区、调度和邮件权限。

| 工作日时点 | Windows 任务名 | 自动执行动作 |
| :---: | :--- | :--- |
| **`09:35`** | `MuseAShareRadar` | 开盘竞价与低吸观察：发送完整 `[A股复盘]`（模拟盘只读预览，不改账本） |
| **`14:30`** | `MuseAShareRadar` | 尾盘前持仓与动态水位预览：发送完整 `[A股复盘]`（模拟盘只读预览，不改账本） |
| **`14:50`** | `MuseASharePaperTail` | **零后视镜尾盘锁价**：按 14:50 实时价锁死尾盘出场决策；**仅触发卖出时发送 `[⏰14:50尾盘卖出提醒]`** |
| **`17:15`** | `MuseAShareRadar` | **盘后终版双封推送**：尊重 14:50 锁价、结算模拟盘并生成明日挂单，同步发送 **`[🎯交易计划]`**（30 秒精简行动简报）+ **`[A股复盘]`**（全量四维数据 + `.md/.json` 附件供 Muse Space 读取） |

---

## 五、三类邮件职责分工（建议配 Gmail 标签/弹窗规则）

| 邮件前缀 | 发送时机 | 核心用途 |
| :--- | :--- | :--- |
| **`[🎯交易计划]`** *(有切换时置顶 `[🚨]`)* | 每日 **17:15 盘后** | **手机 30 秒做决策**：牛熊信号切换横幅 + MA10 闸门与仓位上限 + 持仓动态水位/三情景指令与「空仓视角」6 项客观体检 + 明日 `v3.3` 候选表（含 6.5 万参考手数与仓位上限提示）+ 动态资金模拟盘看板（无大附件，建议设重要提醒） |
| **`[A股复盘]`** | 每日 `09:35 / 14:30 / 17:15` | **全量四维数据档案**：大盘量能情绪、连板与概念梯队、龙虎榜、持仓全技术指标与公告 + `.md/.json` 附件（17:15 盘后终版自动隐藏已拆入 `[🎯交易计划]` 的重复卡片，专供深度复盘与 Muse Space 自动解析） |
| **`[⏰14:50尾盘卖出提醒]`** | **按需触发**（平时 0 封） | 仅当 14:50 模拟盘真触发尾盘卖出时立即推送，留出 14:51–14:57 尾盘跟单窗口 |
