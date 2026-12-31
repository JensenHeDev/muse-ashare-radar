"""雷达全局配置、伪概念过滤、ST/板块过滤与 U 型分时量能权重曲线。"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

from fetch_ashare_radar import is_noise_concept as _base_is_noise_concept

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
CACHE_DIR = OUTPUT_DIR / "cache"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DB_PATH = OUTPUT_DIR / "intraday_radar.db"
STRATEGY_PARAMS_PATH = BASE_DIR / "strategy_params.json"
CONFIG_PATH = BASE_DIR / "config.json"
PAPER_ACCOUNT_PATH = OUTPUT_DIR / "paper_account.json"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
FAST_LOOP_SEC = 5
SLOW_LOOP_SEC = 30
TRAIL_RECORD_INTERVAL_SEC = 300  # 5 minutes

# 五大核心指数（腾讯代码 -> 展示信息）
CORE_INDICES: list[dict[str, str]] = [
    {"code": "000001", "tx": "sh000001", "name": "上证指数"},
    {"code": "399001", "tx": "sz399001", "name": "深证成指"},
    {"code": "399006", "tx": "sz399006", "name": "创业板指"},
    {"code": "000300", "tx": "sh000300", "name": "沪深300"},
    {"code": "000688", "tx": "sh000688", "name": "科创50"},
]

# 扩充的伪概念/宽泛非产业标签黑名单
EXTRA_NOISE_CONCEPTS: tuple[str, ...] = (
    "国企改革",
    "央企国企改革",
    "地方国企",
    "标普道琼斯",
    "中字头",
    "茅指数",
    "宁组合",
    "专精特新",
    "股权转让",
    "超跌",
    "次新股",
    "注册制次新",
    "季报",
    "年报",
    "中报",
    "业绩",
    "同花顺漂亮100",
    "同花顺果指数",
    "同花顺出海50",
    "同花顺中特估",
    "上证180",
    "上证380",
    "深证100",
    "中证500",
    "中证1000",
    "创业板综",
    "证金",
    "汇金",
    "社保重仓",
    "QFII重仓",
    "北向重仓",
    "高股息",
    "破净",
    "高质押",
    "昨日首板",
    "昨日二板",
    "昨日炸板",
    "容量核心",
    "容量活跃核心",
    "其他",
)

# 涨跌幅分布直方图区间定义
BREADTH_BINS: list[tuple[str, float, float, str]] = [
    ("<-7", -999.0, -7.0, "down"),
    ("-7~-5", -7.0, -5.0, "down"),
    ("-5~-3", -5.0, -3.0, "down"),
    ("-3~-1", -3.0, -1.0, "down"),
    ("-1~0", -1.0, 0.0, "down"),
    ("0", 0.0, 0.0001, "flat"),
    ("0~1", 0.0001, 1.0, "up"),
    ("1~3", 1.0, 3.0, "up"),
    ("3~5", 3.0, 5.0, "up"),
    ("5~7", 5.0, 7.0, "up"),
    (">7", 7.0, 999.0, "up"),
]


def is_noise_concept_ext(name: str) -> bool:
    """过滤非产业/宽泛统计类伪概念（复用 fetch_ashare_radar.is_noise_concept 并扩充）。"""
    s = str(name or "").strip()
    if not s or len(s) <= 1:
        return True
    if _base_is_noise_concept(s):
        return True
    return any(kw in s for kw in EXTRA_NOISE_CONCEPTS)


def is_st_stock(name: str) -> bool:
    """判断是否为 ST / *ST / 退市警示股。"""
    s = str(name or "").strip().upper()
    if not s:
        return False
    return ("ST" in s) or ("退" in s) or s.startswith("N") or s.startswith("C")


def is_bj_stock(code: str) -> bool:
    """判断是否为北交所股票（4/8/920 开头）。"""
    c = str(code or "").strip().zfill(6)
    return c.startswith(("4", "8", "920"))


def is_kcb_stock(code: str) -> bool:
    """判断是否为科创板股票（688/689 开头）。"""
    c = str(code or "").strip().zfill(6)
    return c.startswith(("688", "689"))


def is_clean_a_stock(code: str, name: str = "", exclude_kcb: bool = False) -> bool:
    """过滤 ST/*ST、北交所（及可选科创板），返回干净的主板/创业板标的。"""
    c = str(code or "").strip().zfill(6)
    if not c.isdigit() or len(c) != 6:
        return False
    if is_bj_stock(c):
        return False
    if exclude_kcb and is_kcb_stock(c):
        return False
    if name and is_st_stock(name):
        return False
    return c.startswith(("00", "30", "60", "68"))


def _build_u_curve_cumulative_weights() -> list[float]:
    """构建 A 股 240 分钟 U 型分时累计成交额占比曲线 W(t) ∈ (0, 1]。

    特征（符合 A 股近 10 日实测统计）：
    - 开盘 30 分钟 (09:30-10:00) 约占全天 25%~27%；
    - 上午收盘 (11:30, 第 120 分钟) 约占全天 58%~60%；
    - 午后 13:00-14:30 平缓推进；
    - 尾盘 30 分钟 (14:30-15:00) 翘尾约占全天 17%~19%。
    """
    raw: list[float] = []
    for m in range(1, 241):
        # 上午 1..120, 下午 121..240
        if m <= 120:
            # 开盘高权重指数衰减
            w = 1.0 + 3.2 * math.exp(-((m - 1) / 14.0)) + 0.35 * math.exp(-((120 - m) / 18.0))
        else:
            pm = m - 120  # 1..120
            # 下午开盘小脉冲 + 尾盘 30 分钟翘尾
            w = 0.72 + 0.55 * math.exp(-((pm - 1) / 12.0)) + 1.85 * math.exp(-((120 - pm) / 16.0))
        raw.append(w)
    total = sum(raw)
    cum: list[float] = []
    acc = 0.0
    for w in raw:
        acc += w / total
        cum.append(round(min(1.0, acc), 6))
    cum[-1] = 1.0
    return cum


U_CURVE_WEIGHTS: list[float] = _build_u_curve_cumulative_weights()


def trading_minute_index(now: dt.datetime | None = None) -> int:
    """将当前时间映射为 A 股盘中第几分钟（0=开盘前, 1..120=上午, 121..240=下午, 240=收盘后）。"""
    t = now or dt.datetime.now()
    hhmm = t.hour * 60 + t.minute
    am_start = 9 * 60 + 30
    am_end = 11 * 60 + 30
    pm_start = 13 * 60
    pm_end = 15 * 60
    if hhmm < am_start:
        return 0
    if hhmm <= am_end:
        return max(1, hhmm - am_start)
    if hhmm < pm_start:
        return 120
    if hhmm <= pm_end:
        return min(240, 120 + (hhmm - pm_start))
    return 240


def get_u_curve_weight(minute_idx: int) -> float:
    """获取第 minute_idx 分钟 (1..240) 的 U 型累计成交额权重 W(t)。"""
    if minute_idx <= 0:
        return U_CURVE_WEIGHTS[0]
    if minute_idx >= 240:
        return 1.0
    return U_CURVE_WEIGHTS[minute_idx - 1]


def is_trading_time(now: dt.datetime | None = None) -> bool:
    """判断当前是否处于 A 股交易时段（工作日 09:15-11:30 或 13:00-15:00）。"""
    t = now or dt.datetime.now()
    if t.weekday() >= 5:
        return False
    hhmm = t.hour * 60 + t.minute
    return (9 * 60 + 15 <= hhmm <= 11 * 60 + 30) or (13 * 60 <= hhmm <= 15 * 60)


def load_json_safe(path: Path, default: Any = None) -> Any:
    """安全读取 JSON 文件，失败时返回 default。"""
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def load_strategy_params() -> dict[str, Any]:
    return load_json_safe(STRATEGY_PARAMS_PATH, {}) or {}


def load_user_config() -> dict[str, Any]:
    return load_json_safe(CONFIG_PATH, {}) or {}


def load_paper_account() -> dict[str, Any]:
    return load_json_safe(PAPER_ACCOUNT_PATH, {}) or {}
