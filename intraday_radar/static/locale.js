// Only translate UI strings and known analytics messages. Names, groups, filing
// titles and the original wire values must survive language changes unchanged.
const RadarLocale = (() => {
  'use strict';
  const english = {
    "Muse·回澜 盘中实时雷达": "Muse Huilan · Intraday radar",
    "回澜": "Muse",
    "实时总览": "Live overview",
    "总览": "Overview",
    "三列流光共振台": "Theme and signal flow",
    "流光": "Flow",
    "多日情绪周期": "Sentiment history",
    "周期": "History",
    "持仓风控与 T+0 六宝": "Position risk and T+0 ETFs",
    "风控": "Risk",
    "加载中...": "Loading…",
    "仅回澜低吸": "Pullbacks only",
    "结构震荡": "Range-bound",
    "今日实时情绪综合分 (0-100)": "Live market sentiment score (0–100)",
    "情绪": "Mood",
    "初始化": "Starting",
    "等待指数行情...": "Waiting for index quotes…",
    "距离下次刷新倒计时": "Seconds until refresh",
    "立即刷新行情": "Refresh quotes now",
    "刷新": "Refresh",
    "重点信号与持仓警戒语音播报": "Read priority signals and position alerts aloud",
    "语音关": "Voice off",
    "WebSocket 连接中": "Connecting to WebSocket",
    "今日情绪温度计": "Market sentiment",
    "情绪分": "Score",
    "封板率": "Seal rate",
    "晋级率": "Advance rate",
    "热": "Hot",
    "暖": "Warm",
    "温": "Mild",
    "凉": "Cool",
    "冷": "Cold",
    "平均溢价": "Avg. return",
    "红盘率": "Gainers",
    "连板晋级率": "Advancing",
    "大面股数": "Big losses",
    "炸板率": "Reopened",
    "涨停 --": "Limit up --",
    "炸板 --": "Reopened --",
    "跌停 --": "Limit down --",
    "连板溢价 --": "Streak return --",
    "首板溢价 --": "Day 1 return --",
    "等待盘中情绪数据...": "Waiting for sentiment data…",
    "昨日首板今日溢价分时": "Yesterday’s first limit-ups · intraday return",
    "昨日首板": "Day 1 stocks",
    "今日红盘": "Gaining",
    "晋级涨停": "Limit up again",
    "昨日首板个股明细 (": "Yesterday’s first limit-ups (",
    "▼ 展开": "▼ Expand",
    "股票": "Stock",
    "题材": "Theme",
    "涨幅": "Change",
    "进度": "Progress",
    "状态": "Status",
    "沪深两市实时成交额 (U型预估)": "SH + SZ turnover · U-curve",
    "量能比 --": "Ratio --",
    "全天预估 --": "Forecast --",
    "较昨同期 --": "vs. prior day --",
    "近10日成交额柱状图 (万亿)": "10-day turnover (CNY tn)",
    "10日均量 --": "10D avg. --",
    "全市场涨跌幅分布": "Market breadth",
    "中位数 --": "Median --",
    "上涨": "Up",
    "平盘": "Flat",
    "下跌": "Down",
    "连板梯队 & 晋级率瀑布": "Limit-up streaks and advances",
    "最高 --B · 连板 --只": "Peak --B · Streaks --",
    "Top 3 封单强度": "Top 3 buy queues at the limit",
    "题材火车头梯队": "Theme leaders",
    "点击题材跳转流光过滤": "Select a theme to filter Flow",
    "暂无题材火车头数据": "No theme leaders yet",
    "题材三维四象限气泡图": "Theme map",
    "扩散视角": "Breadth",
    "资金视角": "Inflow",
    "异动视角": "Activity",
    "轮动轨迹": "Trails",
    "点击任意气泡即可跳转至「三列流光共振台」高亮该题材": "Select a bubble to highlight its theme in Flow.",
    "气泡大小=扩散/强度 · Top2 脉动光圈 · 虚线=盘中轮动轨迹": "Size shows strength · Rings mark the top two · Dashes trace rotation",
    "回澜低吸池 (默认)": "Pullbacks (default)",
    "双窗点火池": "Dual-window inflow",
    "已过滤题材:": "Theme",
    "✕ 清除": "✕ Clear",
    "当前全局风控闸门为防守/仅回澜模式，双窗点火播报已硬熔断拦截，仅供参考观察，严禁追高。": "Risk controls block momentum alerts. Monitor only and avoid chasing rallies.",
    "回澜低吸监控池": "Pullback watch",
    "主线扩散题材": "Leading themes",
    "涨停梯队池": "Limit-up stocks",
    "本轮共振精选交易卡 (0–5只高信噪比)": "Signal matches · up to 5 stocks",
    "点击任意卡片查看分板 ATR 止损与 1R 保本计划": "Open a card for the ATR stop and 1R breakeven trigger",
    "多日情绪周期复盘 (情绪分 · 涨停家数 · 最高连板)": "Sentiment cycle",
    "重新加载历史": "Reload history",
    "情绪分 (0-100)": "Sentiment (0–100)",
    "涨停家数": "Limit-ups",
    "最高连板": "Longest streak",
    "历史情绪明细": "Session history",
    "0 个交易日": "0 sessions",
    "日期": "Date",
    "周期阶段": "Phase",
    "涨停数": "Limit-ups",
    "上证涨跌": "SSE change",
    "实盘 / 模拟持仓 ATR 动态风控": "ATR risk · live and paper positions",
    "0 只持仓": "0 positions",
    "持仓股数": "Shares",
    "成本价": "Cost",
    "现价": "Last",
    "盈亏%": "P&L %",
    "ATR 止损 ◄— 现价 —► 1R 保本": "ATR stop ◄— Last —► 1R breakeven",
    "止损 / 1R": "Stop / 1R",
    "风控状态": "Risk",
    "T+0 六宝避险与跨境 ETF 轮动": "T+0 rotation · six defensive and overseas ETFs",
    "重点信号流水": "Signals",
    "持仓警戒": "Position alerts",
    "仅重点": "Priority only",
    "暂无信号": "No signals",
    "信号与警戒": "Signals & alerts",
    "当前现价 / 涨幅": "Price / Change",
    "分时均线 (VWAP) 偏离": "Distance from VWAP",
    "分板 ATR 止损价": "ATR stop by board",
    "1R 保本目标价": "1R breakeven trigger",
    "6.5万口径建议股数": "Shares on CNY 65,000",
    "巨潮公告排雷": "CNINFO filing check",
    "复制 6 位代码": "Copy 6-digit code",
    "关闭": "Close",
    "已复制": "Copied",
    "设置": "Settings",
    "显示语言": "Display language",
    "跟随浏览器": "Browser default",
    "当前浏览器会记住你的选择。": "This browser remembers your choice.",
    "Muse·回澜 盘中实时看盘雷达": "Muse Huilan · A-share radar",
    "▲ 收起": "▲ Collapse",
    "语音开": "Voice on",
    "语音播报已开启": "Voice alerts on",
    "浏览器不支持语音播报": "Voice alerts are unavailable in this browser.",
    "语音播报失败": "Unable to play voice alert.",
    "无法保存偏好，本次切换仍有效": "Language changed for this session only.",
    "复制失败，请手动复制": "Copy failed. Select the code to copy it.",
    "行情加载失败，正在重试": "Quotes unavailable. Retrying…",
    "历史数据加载失败": "Could not load history.",
    "个股详情加载失败": "Could not load stock details.",
    "正在加载多日情绪历史...": "Loading history…",
    "正在刷新实时数据...": "Refreshing quotes…",
    "WebSocket 实时已连接": "WebSocket connected",
    "WebSocket 连接异常": "WebSocket error",
    "WebSocket 断开，正在重连...": "WebSocket disconnected. Reconnecting…",
    "全局风控模式": "Market risk controls",
    "重点信号": "Priority signal",
    "触及ATR止损位": "ATR stop hit",
    "临近ATR止损位": "Approaching ATR stop",
    "已达1R保本位": "1R breakeven reached",
    "进攻": "Attack",
    "防守切T+0": "Defensive · T+0",
    "防守空仓 / 切T+0": "Cash / T+0",
    "双模式进攻": "Both strategies on",
    "牛市主升": "Bull market",
    "熊市防御": "Bear market",
    "盘中实时": "Live",
    "盘后快照": "After hours",
    "历史回放": "Replay",
    "离线演示 · 合成数据": "Offline demo · Synthetic data",
    "盘中情绪指标实时滚动计算中": "Calculating sentiment…",
    "暂无分时情绪序列": "No sentiment series",
    "暂无昨日首板分时溢价序列": "No intraday returns",
    "暂无分时量能曲线": "No turnover series",
    "━ 今日累计": "━ Today",
    "┄ 昨日同期": "┄ Yesterday",
    "预估": "Est.",
    "暂无全市场分布直方图": "No breadth data",
    "暂无题材四象限气泡数据": "No theme data",
    "齐涨 (主线共振)": "Broad rally",
    "独走 (龙头拉升)": "Leader-led",
    "广而弱 (待催化)": "Broad, weak",
    "低迷": "Sluggish",
    "齐涨": "Broad rally",
    "独走": "Leader-led",
    "广而弱": "Broad, weak",
    "资金强度分 →": "Inflow →",
    "异动活跃分 →": "Activity →",
    "净扩散分 →": "Breadth →",
    "中位涨幅%": "Median %",
    "双窗资金点火池": "Dual-window inflow",
    "首板": "1B",
    "龙": "Leader",
    "霸": "Top",
    "自选": "Watchlist",
    "自选|回澜": "Watch + pullback",
    "双窗点火": "Dual-window inflow",
    "回澜低吸": "Pullback",
    "回澜共振": "Pullback match",
    "龙一卡位": "New leader",
    "近10日无异常": "No flags in 10 days",
    "近10日无风险公告": "No risk filings in 10 days",
    "含重要催化公告": "Material catalyst filing",
    "无异常": "No flags",
    "暂无行情": "No quote",
    "均线多头": "Bullish alignment",
    "多头排列": "Bullish alignment",
    "空头排列": "Bearish alignment",
    "按 6.5 万元实盘口径动态计算分板 ATR 止损与 1R 保本位。": "ATR stops and 1R triggers use board rules and a CNY 65,000 account.",
    "冰点": "Freeze",
    "二冰点": "Repeat freeze",
    "高潮": "Peak",
    "启动": "Recovery",
    "退潮": "Fading",
    "震荡": "Range",
    "暂无多日情绪历史序列": "No sentiment history",
    "安全": "Normal",
    "临近止损": "Near stop",
    "触及止损!": "Stop hit!",
    "达1R保本": "1R reached",
    "防守切 T+0 激活中": "T+0 defense active",
    "常规备选监控": "Standby",
    "防守态或空仓期可关注下方趋势向上且无高溢价的 T+0 避险/跨境 ETF。": "When defensive or in cash, watch rising T+0 ETFs with low premiums.",
    "剩余闲置现金建议停泊场内货币ETF(511990/511880, T+0)或1天期逆回购": "Cash alternatives include T+0 money market ETFs (511990/511880) and overnight reverse repos.",
    "剩余闲置现金建议停泊场内货币ETF(511990/511880, T+0)": "Cash alternatives include T+0 money market ETFs (511990/511880).",
    "优选": "Preferred",
    "溢价回避": "High premium",
    "观察": "Watch",
    "多头": "Bullish",
    "走弱": "Weakening",
    "黄金": "Gold",
    "国债": "Treasuries",
    "能源": "Energy",
    "科技": "Technology",
    "宽基": "Broad market",
    "消费": "Consumer",
    "商品避险": "Commodities",
    "美股科技": "US tech",
    "美股宽基": "US equities",
    "港股宽基": "HK equities",
    "港美中概": "Chinese ADRs & HK",
    "利率避险": "Fixed income",
    "信号": "Signal",
    "触及 ATR 止损位！": "ATR stop hit!",
    "临近 ATR 止损位": "Near ATR stop",
    "达到 1R 保本目标": "1R breakeven reached",
    "持仓运行正常": "Position normal",
    "无涨停": "No limit-ups",
    "封单集中在首板（切低避高），高位接力承接偏弱": "Buy queues favor first limit-ups. Longer streaks have weak support.",
    "资金抱团高位连板（接力友好），聚焦核心辨识度": "Buying is concentrated in longer streaks. Watch the leaders.",
    "连板样本较少，关注主线首板发酵": "Few streaks. Watch first limit-ups in leading themes.",
    "情绪未达进攻阈值": "Sentiment below the attack threshold",
    "已复制代码": "Copied code",
    "均溢价": "Avg.",
    "封板": "Sealed",
    "交易中": "Trading",
    "暂无昨日首板明细": "No first limit-ups from yesterday",
    "涨停": "Limit up",
    "炸板": "Reopened",
    "跌停": "Limit down",
    "连板溢价": "Streak return",
    "首板溢价": "Day 1 return",
    "量能比": "Ratio",
    "10日偏离": "vs. 10D",
    "全天预估": "Forecast",
    "较昨同期": "vs. prior day",
    "10日均量": "10D avg.",
    "万亿": "tn CNY",
    "中位数": "Median",
    "最高": "Peak",
    "连板": "Streaks",
    "梯队结构平稳": "Stable streak distribution",
    "暂无晋级瀑布数据": "No advances yet",
    "暂无封单数据": "No queue data",
    "空间板": "Top streak",
    "封单": "Queue",
    "首封": "First seal",
    "开板": "Reopens",
    "暂无题材火车头": "No theme leaders",
    "监控池": "Watching",
    "主线命中": "Matches",
    "前排封单": "Top queues",
    "当前监控池暂无标的": "Watch pool is empty",
    "暂无扩散题材": "No themes yet",
    "封": "Queue",
    "暂无涨停梯队": "No limit-ups yet",
    "止损": "Stop",
    "建议": "Size",
    "本轮暂无同时满足主线共振与风控闸门的精选标的": "No matches passed both theme and risk checks.",
    "共振逻辑：": "Signal rationale · ",
    "均线结构：": "Moving averages · ",
    "个交易日": "sessions",
    "暂无多日历史数据 (/api/history)": "No session history (/api/history)",
    "只持仓": "positions",
    "当前无持仓记录": "No positions",
    "均线": "MA",
    "20日动量": "20D momentum",
    "溢价": "Premium",
    "暂无 T+0 六宝数据": "No T+0 ETF data",
    "警戒": "Alerts",
    "闸门拦截": "Blocked",
    "暂无符合条件的信号流水": "No matching signals",
    "现": "Last ",
    "止": "Stop ",
    "当前无持仓警戒": "No position alerts",
    "X分": "X score",
    "中位涨幅": "Median change",
    "点击跳转三列流光高亮该题材": "Select to filter Flow by theme",
    "成交": "Turnover",
    "只": "",
    "股": " shares",
    "次": "",
    "亿": " ×100M CNY",
    "分": " pts",
    "板": " hits",
    "开": " reopens",
    "1进2": "1 → 2",
    "2进3": "2 → 3",
    "3进4": "3 → 4",
    "4进5+": "4 → 5+",
    "主线观察": "Theme watch",
    "活跃主线": "Active themes",
    "其他": "Other",
    "细分主线": "Subtheme",
    "细分题材": "Subtheme"
  };

  const storageKey = 'muse.radar.language';
  const valid = value => ['auto', 'zh', 'en'].includes(value) ? value : 'auto';
  let preference = 'auto';
  try { preference = valid(localStorage.getItem(storageKey)); } catch (_) {}
  function detect() {
    if (preference !== 'auto') return preference;
    const languages = navigator.languages?.length ? navigator.languages : [navigator.language];
    const match = languages.find(tag => /^(zh|en)(-|$)/i.test(tag));
    return /^zh/i.test(match || '') ? 'zh' : 'en';
  }
  let language = detect();
  const tr = key => language === 'en' && Object.hasOwn(english, key) ? english[key] : key;
  function choose(value, save) {
    preference = valid(value);
    language = detect();
    if (save) {
      try { localStorage.setItem(storageKey, preference); } catch (_) { return false; }
    }
    return true;
  }

  // Templates emitted by analytics.py, also used by saved snapshots. Match
  // complete messages so that names embedded in the captures stay verbatim.
  function analysis(value) {
    if (language === 'zh' || !value) return value;
    const text = String(value);
    if (Object.hasOwn(english, text)) return tr(text);
    let m;
    if ((m = text.match(/^情绪(.+?)\(([\d.]+)分\)，大面率(.+?)、跌停(\d+)只，亏钱效应扩散，严控出手$/)))
      return tr(m[1]) + ' (' + m[2] + ') · Large losses ' + m[3] + ', ' + m[4] + ' limit-downs. Losses are spreading. Limit new risk.';
    if ((m = text.match(/^情绪(.+?)\(([\d.]+)分\)，封板率(.+?)、晋级率(.+?)，宜低吸主线忌追高$/)))
      return tr(m[1]) + ' (' + m[2] + ') · Seal rate ' + m[3] + ', advance rate ' + m[4] + '. Watch pullbacks in leading themes. Avoid chasing.';
    if ((m = text.match(/^情绪(.+?)\(([\d.]+)分\)，昨板溢价(.+?)、封板率(.+?)，短线接力环境偏暖$/)))
      return tr(m[1]) + ' (' + m[2] + ') · Prior limit-ups ' + m[3] + ', seal rate ' + m[4] + '. Short-term momentum is firm.';
    if ((m = text.match(/^情绪([\d.]+)>65且大面率([\d.]+)%<15%，站稳MA10，解锁回澜低吸\+双窗点火$/)))
      return 'Sentiment ' + m[1] + ' > 65, large losses ' + m[2] + '% < 15%, above MA10. Both strategies enabled.';
    if (text.endsWith('，已熔断追高点火，切入T+0六宝观察'))
      return text.split('，')[0].split('；').map(s => s.replace(/^情绪分(.+)<30冰点熔断$/, 'Sentiment $1 < 30')
        .replace('熊市态跌破上证MA10', 'SSE below MA10 in a bear market').replace(/^跌停(\d+)只>15$/, '$1 limit-downs > 15'))
        .join(', ') + '. Momentum alerts blocked. Monitor T+0 ETFs.';
    if (text.endsWith('；屏蔽追高脉冲，仅跟踪主线回澜低吸'))
      return text.split('；')[0].split('，').map(s => s.replace(/^体制=(.+)$/, (_, label) => tr(label))
        .replace('情绪=', 'sentiment ').replace('上证弱于MA10', 'SSE below MA10').replace(/^大面率(.+)偏高$/, 'high loss rate $1'))
        .join(', ') + '. Momentum alerts blocked. Watch pullbacks only.';
    if ((m = text.match(/^(.+)断档，梯队脱节$/))) return 'Missing streak transitions · ' + m[1].split('、').map(tr).join(', ');
    if ((m = text.match(/^连板家数(\d+)只，梯队衔接较顺畅$/))) return m[1] + ' stocks with consecutive limit-ups. Streaks are well distributed.';
    if ((m = text.match(/^主线聚焦(.+)（右上齐涨象限），中枢X=(.+)\/Y=(.+)$/))) return 'Broad rally · ' + m[1] + ' · Center X=' + m[2] + ' / Y=' + m[3];
    if (text.startsWith('板块轮动分散，中枢X=')) return text.replace('板块轮动分散，中枢', 'Scattered rotation · Center ');
    if ((m = text.match(/^(.+)命中主线「(.+)」，涨幅(.+)低位企稳$/))) return (m[1] === '回澜' ? 'Pullback' : tr(m[1])) + ' · ' + m[2] + ' · Stabilizing at ' + m[3];
    if ((m = text.match(/^双窗点火\(20s\+(.+)万\/3m\+(.+)万\)共振「(.+)」$/))) return 'Inflow · 20s +' + m[1] + ' / 3m +' + m[2] + ' (CNY 10k) · ' + m[3];
    if ((m = text.match(/^同(\d+)B卡位超越(.+)（封单(.+)亿 \/ 首封(.+)）$/))) return m[1] + 'B · Overtook ' + m[2] + ' · Queue ' + m[3] + tr('亿') + ' · First seal ' + m[4];
    return text.replace(/^首(\d+)(?=·|$)/, '1B×$1');
  }

  function bindStatic(root) {
    // Capture only the original page, before the first API response.
    const bindings = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      const initial = node.data;
      const key = initial.trim();
      if (Object.hasOwn(english, key)) bindings.push(() => {
        if (node.isConnected) node.data = initial.replace(key, tr(key));
      });
    }
    for (const el of root.querySelectorAll('[title], [aria-label]')) {
      for (const attr of ['title', 'aria-label']) {
        const key = el.getAttribute(attr);
        if (key && Object.hasOwn(english, key)) bindings.push(() => el.setAttribute(attr, tr(key)));
      }
    }
    const title = document.title;
    return () => {
      document.documentElement.lang = language === 'zh' ? 'zh-CN' : 'en';
      document.title = tr(title);
      bindings.forEach(update => update());
    };
  }
  return { tr, analysis, bindStatic, choose, get language() { return language; }, get preference() { return preference; } };
})();
