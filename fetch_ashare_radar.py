#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Muse A股量化看盘「四维共振」盘后数据包生成器
数据源：AKShare（东方财富 / 新浪免费公开行情）

输出：
  - output/muse_report_YYYYMMDD.md   直接复制粘贴进 Muse Space 即可生成买卖建议
  - output/muse_report_YYYYMMDD.json 完整结构化数据（支持可选 Webhook 推送）
"""

from __future__ import annotations

import argparse
import datetime as dt
from email.message import EmailMessage
import html as html_lib
import json
import math
import os
import smtplib
import ssl
import sys
import time
import report_locale as locale_output
from pathlib import Path
from typing import Any

import akshare as ak
import numpy as np
import pandas as pd
import requests

# Windows 任务计划程序后台无控制台运行时，sys.stdout/stderr 可能为 None，导致 akshare 内部 tqdm 报 'NoneType' write 错误
os.environ.setdefault("TQDM_DISABLE", "1")
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
elif hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
elif hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from holdings_sync import sync_holdings_before_report
from eastmoney_signals import compute_eastmoney_kline_signals, screen_eastmoney_pool
from watchlist_monitor import scan_eastmoney_watchlist_v4
from paper_trader import (
    preview_intraday as paper_preview_intraday,
    settle_post_close as paper_settle_post_close,
)
from strategy_evolution import (
    build_evolution_report,
    load_strategy_params,
    record_verification_to_ledger,
)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return default
    try:
        s = str(val).replace("%", "").replace(",", "").strip()
        if s in ("", "-", "--", "nan", "None"):
            return default
        return float(s)
    except Exception:
        return default


def safe_int(val: Any, default: int = 0) -> int:
    f = safe_float(val)
    return int(round(f)) if f is not None else default


def pick_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    for c in candidates:
        if c in df.columns:
            return c
    for col in df.columns:
        for c in candidates:
            if c in str(col):
                return col
    return None


def fmt_num(val: float | None, decimals: int = 2, suffix: str = "") -> str:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return "N/A"
    return f"{val:.{decimals}f}{suffix}"


def fmt_signed(val: float | None, decimals: int = 2, suffix: str = "") -> str:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return "N/A"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.{decimals}f}{suffix}"


def fmt_dd(val: float | None, decimals: int = 2) -> str:
    """格式化回撤百分比：为 0 时输出 0.00%（不带负号），大于 0 时输出 -X.XX%。"""
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return "N/A"
    v = abs(float(val))
    if round(v, decimals) == 0.0:
        return f"{0.0:.{decimals}f}%"
    return f"-{v:.{decimals}f}%"


def fmt_trade_date(td: str) -> str:
    s = str(td or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def fmt_gen_time(ts: str) -> str:
    s = str(ts or "").strip().replace("T", " ")
    return s[:16] if len(s) >= 16 else s


def is_trading_day(target_date: dt.date) -> bool:
    """判断指定日期是否为 A 股交易日（自动排除周末与法定节假日）。"""
    try:
        cal_df = ak.tool_trade_date_hist_sina()
        cal_dates = set(pd.to_datetime(cal_df["trade_date"]).dt.date)
        return target_date in cal_dates
    except Exception:
        return target_date.weekday() < 5


def detect_slot_label(now: dt.datetime, trade_date: str) -> tuple[str, bool]:
    """根据运行时间自动识别盘中/盘后时段标签，返回 (时段名, 是否盘中)。"""
    today_str = now.strftime("%Y%m%d")
    if trade_date != today_str:
        return ("盘后复盘", False)
    hhmm = now.hour * 100 + now.minute
    if 925 <= hhmm < 950:
        return ("09:35开盘", True)
    if 950 <= hhmm < 1100:
        return ("10:00早盘", True)
    if 1100 <= hhmm < 1230:
        return ("11:30午盘", True)
    if 1230 <= hhmm < 1400:
        return ("13:30午后", True)
    if 1400 <= hhmm < 1500:
        return ("14:30尾盘", True)
    if hhmm >= 1700:
        return ("17:15盘后终版", False)
    return ("盘后复盘", False)


def resolve_trade_date(date_arg: str | None) -> str:
    """解析目标交易日（YYYYMMDD）。交易日 09:25 后自动取当日实时行情，否则取上一个交易日。"""
    if date_arg:
        cleaned = date_arg.replace("-", "").replace("/", "").strip()
        if len(cleaned) == 8 and cleaned.isdigit():
            return cleaned
        raise ValueError(f"日期格式错误: {date_arg}，请使用 YYYYMMDD（例如 20261127）")

    now = dt.datetime.now()
    today = now.date()
    hhmm = now.hour * 100 + now.minute
    # 09:25 以后（含盘中 10:00/11:30/13:00/14:30 及盘后 15:30）取当日；09:25 前取前一交易日
    target_limit = today if hhmm >= 925 else (today - dt.timedelta(days=1))

    try:
        cal_df = ak.tool_trade_date_hist_sina()
        cal_dates = pd.to_datetime(cal_df["trade_date"]).dt.date
        valid = cal_dates[cal_dates <= target_limit]
        if not valid.empty:
            return valid.iloc[-1].strftime("%Y%m%d")
    except Exception:
        pass

    # 回退：找最近的工作日
    d = target_limit
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.strftime("%Y%m%d")


def is_20cm_stock(code: str) -> bool:
    """创业板 (300/301) 或 科创板 (688/689) 为 20cm 涨跌幅限制。"""
    return code.startswith(("300", "301", "688", "689"))


def is_tradable_code(code: str, cfg: dict[str, Any] | None = None) -> bool:
    """校验股票代码是否在当前账户可交易板块内（默认主板00/60 + 创业板30，剔除科创板688/689与北交所4/8/920）。"""
    c = str(code or "").strip().zfill(6)
    if c.startswith(("688", "689", "4", "8", "920")):
        return False
    prefixes = tuple(str(p) for p in ((cfg or {}).get("allowed_code_prefixes") or ["00", "30", "60"]))
    return c.startswith(prefixes)


def classify_lhb_seat(seat_name: str) -> str:
    """根据营业部名称粗分席位性质。"""
    s = str(seat_name)
    if "机构专用" in s:
        return "机构"
    if "沪股通" in s or "深股通" in s:
        return "北向资金"
    if "拉萨" in s or "东方财富证券股份有限公司西藏" in s:
        return "拉萨散户"
    if any(k in s for k in ("量化", "华鑫证券上海分公司", "中金上海分公司", "瑞银", "高盛")):
        return "疑似量化/外资"
    return "游资/营业部"


INDUSTRY_FULL_NAME_MAP: dict[str, str] = {
    "汽车零部": "汽车零部件",
    "自动化设": "自动化设备",
    "计算机设": "计算机设备",
    "光学光电": "光学光电子",
    "半导体及": "半导体及元件",
    "电子化学": "电子化学品",
    "医疗服务": "医疗服务",
    "生物制品": "生物制品",
    "消费电子": "消费电子",
    "通信设备": "通信设备",
    "电网设备": "电网设备",
    "通用设备": "通用设备",
    "专用设备": "专用设备",
    "装修装饰": "装修装饰",
}


def normalize_industry_name(name: str) -> str:
    s = str(name or "").strip()
    return INDUSTRY_FULL_NAME_MAP.get(s, s)


def to_tx_symbol(code: str) -> str:
    """将 6 位 A 股代码转为腾讯/新浪前缀格式（sh/sz/bj）。"""
    c = str(code).strip().lower()
    if c.startswith(("sh", "sz", "bj")):
        return c
    c = c.zfill(6)
    if c.startswith(("5", "6", "9")):
        return f"sh{c}"
    if c.startswith(("4", "8")):
        return f"bj{c}"
    return f"sz{c}"


def fetch_tencent_quotes(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """通过腾讯 qt.gtimg.cn 批量获取实时/收盘快照（抗东财 push2 限流兜底源）。"""
    if not symbols:
        return {}
    url = "http://qt.gtimg.cn/q=" + ",".join(symbols)
    resp = requests.get(url, timeout=8)
    resp.raise_for_status()
    out: dict[str, dict[str, Any]] = {}
    for line in resp.text.strip().splitlines():
        if "=" not in line or "~" not in line:
            continue
        left, right = line.split("=", 1)
        sym = left.replace("v_", "").strip()
        parts = right.strip().strip(';').strip('"').split("~")
        if len(parts) < 39:
            continue
        close = safe_float(parts[3])
        prev_close = safe_float(parts[4])
        open_p = safe_float(parts[5])
        vol_hand = safe_float(parts[6])
        time_raw = str(parts[30]).strip()
        date_str = time_raw[:8] if len(time_raw) >= 8 and time_raw[:8].isdigit() else ""
        pct_chg = safe_float(parts[32])
        high = safe_float(parts[33])
        low = safe_float(parts[34])
        amt_wan = safe_float(parts[37])
        turnover = safe_float(parts[38])
        out[sym] = {
            "name": parts[1],
            "code": parts[2],
            "date": date_str,
            "close": close,
            "prev_close": prev_close,
            "open": open_p,
            "high": high,
            "low": low,
            "volume_shares": (vol_hand * 100.0) if vol_hand is not None else None,
            "pct_chg": pct_chg,
            "amount_yi": round(amt_wan / 10000.0, 1) if amt_wan is not None else None,
            "amount_yuan": (amt_wan * 10000.0) if amt_wan is not None else None,
            "turnover_rate": turnover,
        }
    return out


def fetch_sina_market_breadth() -> dict[str, Any] | None:
    """通过新浪财经排行接口二分定位零轴，仅需 ~7 次轻量请求获取全市场涨跌平家数（抗东财 push2 限流）。"""
    base = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
    hdr = {"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"}
    total_raw = requests.get(
        f"{base}/Market_Center.getHQNodeStockCount?node=hs_a",
        headers=hdr,
        timeout=6,
    ).json()
    total = safe_int(total_raw, 0)
    if total <= 0:
        return None
    page_size = 100
    max_page = math.ceil(total / page_size)
    cache: dict[int, list[float]] = {}

    def get_page(p: int) -> list[float]:
        if p not in cache:
            r = requests.get(
                f"{base}/Market_Center.getHQNodeData?page={p}&num={page_size}&sort=changepercent&asc=0&node=hs_a",
                headers=hdr,
                timeout=6,
            ).json()
            cache[p] = [safe_float(x.get("changepercent"), 0.0) or 0.0 for x in (r or [])]
        return cache[p]

    lo, hi = 1, max_page
    while lo < hi:
        mid = (lo + hi) // 2
        vals = get_page(mid)
        if vals and vals[-1] > 0:
            lo = mid + 1
        else:
            hi = mid
    vals = get_page(lo)
    up = (lo - 1) * page_size + sum(1 for v in vals if v > 0)

    lo2, hi2 = lo, max_page
    while lo2 < hi2:
        mid = (lo2 + hi2) // 2
        vals2 = get_page(mid)
        if vals2 and vals2[-1] >= 0:
            lo2 = mid + 1
        else:
            hi2 = mid
    vals2 = get_page(lo2)
    non_neg = (lo2 - 1) * page_size + sum(1 for v in vals2 if v >= 0)
    flat = max(0, non_neg - up)
    down = max(0, total - non_neg)
    return {
        "up": up,
        "down": down,
        "flat": flat,
        "up_ratio_pct": round(up / max(up + down + flat, 1) * 100, 1),
        "source": "新浪财经",
    }


def load_prev_report_turnover(output_dir: Path | None, trade_date: str) -> float | None:
    """当指数切腾讯快照缺少昨日成交额时，回退读取本地上一交易日报告的两市总成交额。"""
    if output_dir is None or not output_dir.exists():
        return None
    candidates: list[tuple[str, Path]] = []
    for p in output_dir.glob("muse_report_*.json"):
        stem = p.stem.replace("muse_report_", "")
        if len(stem) == 8 and stem.isdigit() and stem < trade_date:
            candidates.append((stem, p))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    for _, prev_path in candidates[:3]:
        try:
            prev_payload = json.loads(prev_path.read_text(encoding="utf-8"))
            prev_total = safe_float((prev_payload.get("market") or {}).get("total_turnover_yi"))
            if prev_total and prev_total > 0:
                return prev_total
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 模块 1：大盘量能与情绪周期
# ---------------------------------------------------------------------------

def fetch_market_overview(
    trade_date: str,
    output_dir: Path | None = None,
    is_intraday: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "trade_date": trade_date,
        "indices": {},
        "total_turnover_yi": None,
        "turnover_diff_yi": None,
        "breadth": {},
        "sentiment": {},
        "cycle_hint": "数据待补充",
        "errors": [],
    }

    # 1.1 主要指数 & 两市成交额（沪深成交额相加；东财 push2 限流时自动切腾讯兜底）
    index_map = {
        "上证指数": "sh000001",
        "深证成指": "sz399001",
        "创业板指": "sz399006",
        "沪深300": "sh000300",
    }
    sh_amt = sz_amt = None
    sh_prev_amt = sz_prev_amt = None
    failed_indices: dict[str, str] = {}

    # 优先使用腾讯一次性行情快照（零限流、50ms 拿齐四大指数）；仅在回溯历史日期或腾讯缺失时才回退东财
    today_compact = dt.date.today().strftime("%Y%m%d")
    if trade_date >= today_compact:
        try:
            tx_quotes = fetch_tencent_quotes(list(index_map.values()))
            for name, symbol in index_map.items():
                q = tx_quotes.get(symbol)
                if not q or q.get("close") is None:
                    failed_indices[name] = symbol
                    continue
                amt_yi = q.get("amount_yi")
                result["indices"][name] = {
                    "date": q.get("date") or trade_date,
                    "close": round(q["close"], 2),
                    "pct_chg": round(q["pct_chg"], 2) if q.get("pct_chg") is not None else None,
                    "amount_yi": amt_yi,
                    "source": "腾讯",
                }
                if name == "上证指数" and amt_yi is not None:
                    sh_amt = amt_yi
                elif name == "深证成指" and amt_yi is not None:
                    sz_amt = amt_yi
        except Exception:
            failed_indices = dict(index_map)
    else:
        failed_indices = dict(index_map)

    if failed_indices:
        index_fn = getattr(ak, "index_zh_daily_em", None) or getattr(ak, "stock_zh_index_daily_em")
        idx_start = (dt.datetime.strptime(trade_date, "%Y%m%d").date() - dt.timedelta(days=30)).strftime("%Y%m%d")
        still_failed: dict[str, str] = {}
        for name, symbol in failed_indices.items():
            try:
                df = index_fn(symbol=symbol, start_date=idx_start, end_date=trade_date)
                if df is None or df.empty:
                    still_failed[name] = symbol
                    continue
                df["date_str"] = pd.to_datetime(df["date"]).dt.strftime("%Y%m%d")
                sub = df[df["date_str"] <= trade_date].tail(3).reset_index(drop=True)
                if sub.empty:
                    still_failed[name] = symbol
                    continue
                row = sub.iloc[-1]
                prev = sub.iloc[-2] if len(sub) >= 2 else None
                close = safe_float(row.get("close"))
                prev_close = safe_float(prev.get("close")) if prev is not None else None
                pct = ((close - prev_close) / prev_close * 100.0) if (close and prev_close) else None
                amt_yi = (safe_float(row.get("amount")) or 0.0) / 1e8
                prev_amt_yi = (safe_float(prev.get("amount")) or 0.0) / 1e8 if prev is not None else None

                result["indices"][name] = {
                    "date": row["date_str"],
                    "close": round(close, 2) if close else None,
                    "pct_chg": round(pct, 2) if pct is not None else None,
                    "amount_yi": round(amt_yi, 1),
                    "source": "东财",
                }
                if name == "上证指数":
                    sh_amt, sh_prev_amt = amt_yi, prev_amt_yi
                elif name == "深证成指":
                    sz_amt, sz_prev_amt = amt_yi, prev_amt_yi
            except Exception as exc:
                still_failed[name] = symbol
                result["errors"].append(f"指数[{name}]拉取失败: {type(exc).__name__}")
        failed_indices = still_failed

    if sh_amt is not None and sz_amt is not None:
        total = sh_amt + sz_amt
        result["total_turnover_yi"] = round(total, 1)
        # 盘中累计成交额不能直接减昨日全天成交额，避免出现虚假大幅缩量
        if not is_intraday:
            if sh_prev_amt is not None and sz_prev_amt is not None:
                result["turnover_diff_yi"] = round(total - (sh_prev_amt + sz_prev_amt), 1)
            else:
                prev_total = load_prev_report_turnover(output_dir, trade_date)
                if prev_total is not None:
                    result["turnover_diff_yi"] = round(total - prev_total, 1)

    # 1.2 全市场涨跌家数（优先乐咕乐股重试 -> 新浪财经二分兜底 -> 东财 spot_em 兜底）
    breadth_ok = False
    breadth_errs: list[str] = []
    for attempt in range(2):
        try:
            legu_df = ak.stock_market_activity_legu()
            if legu_df is not None and not legu_df.empty:
                kv = {str(r["item"]).strip(): r["value"] for _, r in legu_df.iterrows()}
                up = safe_int(kv.get("上涨"), -1)
                down = safe_int(kv.get("下跌"), -1)
                flat = safe_int(kv.get("平盘"), 0)
                if up >= 0 and down >= 0:
                    result["breadth"] = {
                        "up": up,
                        "down": down,
                        "flat": flat,
                        "up_ratio_pct": round(up / max(up + down + flat, 1) * 100, 1),
                        "source": "乐咕乐股",
                    }
                    breadth_ok = True
                    break
        except Exception as exc:
            if attempt == 0:
                time.sleep(1.2)
            else:
                breadth_errs.append(f"乐咕乐股: {type(exc).__name__}")

    if not breadth_ok:
        try:
            sina_br = fetch_sina_market_breadth()
            if sina_br:
                result["breadth"] = sina_br
                breadth_ok = True
        except Exception as exc:
            breadth_errs.append(f"新浪财经: {type(exc).__name__}")

    if not breadth_ok:
        try:
            spot = ak.stock_zh_a_spot_em()
            pct_col = pick_col(spot, ["涨跌幅"])
            if pct_col:
                pcts = pd.to_numeric(spot[pct_col], errors="coerce").dropna()
                up = int((pcts > 0).sum())
                down = int((pcts < 0).sum())
                flat = int((pcts == 0).sum())
                result["breadth"] = {
                    "up": up,
                    "down": down,
                    "flat": flat,
                    "up_ratio_pct": round(up / max(up + down + flat, 1) * 100, 1),
                    "source": "东财",
                }
                breadth_ok = True
        except Exception as exc:
            breadth_errs.append(f"东财: {type(exc).__name__}")

    if not breadth_ok and breadth_errs:
        result["errors"].append("全市场涨跌家数获取失败: " + "；".join(breadth_errs))

    # 1.3 涨停 / 跌停 / 炸板 / 昨日涨停今日表现
    zt_count = dt_count = zb_count = None
    prev_zt_avg_pct = None

    try:
        zt_df = ak.stock_zt_pool_em(date=trade_date)
        zt_count = 0 if zt_df is None else len(zt_df)
    except Exception as exc:
        result["errors"].append(f"涨停池获取失败: {type(exc).__name__}")

    try:
        zb_df = ak.stock_zt_pool_zbgc_em(date=trade_date)
        zb_count = 0 if zb_df is None else len(zb_df)
    except Exception as exc:
        result["errors"].append(f"炸板池获取失败: {type(exc).__name__}")

    try:
        dt_df = ak.stock_zt_pool_dtgc_em(date=trade_date)
        dt_count = 0 if dt_df is None else len(dt_df)
    except Exception as exc:
        result["errors"].append(f"跌停池获取失败: {type(exc).__name__}")

    try:
        prev_zt_df = ak.stock_zt_pool_previous_em(date=trade_date)
        if prev_zt_df is not None and not prev_zt_df.empty:
            pcol = pick_col(prev_zt_df, ["涨跌幅"])
            if pcol:
                prev_zt_avg_pct = round(float(pd.to_numeric(prev_zt_df[pcol], errors="coerce").mean()), 2)
    except Exception as exc:
        result["errors"].append(f"昨日涨停表现获取失败: {type(exc).__name__}")

    zb_rate = None
    if zt_count is not None and zb_count is not None and (zt_count + zb_count) > 0:
        zb_rate = round(zb_count / (zt_count + zb_count) * 100, 1)

    result["sentiment"] = {
        "zt_count": zt_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate_pct": zb_rate,
        "prev_zt_avg_pct": prev_zt_avg_pct,
    }

    # 1.4 粗略情绪周期定性（供 Muse 参考）
    sh_pct = result["indices"].get("上证指数", {}).get("pct_chg")
    diff_yi = result["turnover_diff_yi"]
    if zt_count is not None:
        if zt_count >= 90 and (diff_yi is None or diff_yi > 0) and (zb_rate is None or zb_rate < 30):
            result["cycle_hint"] = "放量普涨 / 主升发酵（进攻环境，放宽持仓容错，禁止机械割肉）"
        elif zt_count >= 60 and (sh_pct is not None and sh_pct > 0):
            result["cycle_hint"] = "活跃轮动 / 局部主线发酵（重板块梯队，去弱留强）"
        elif zb_rate is not None and zb_rate >= 38:
            result["cycle_hint"] = "高位分歧 / 炸板偏高（警惕兑现，不盲目追高）"
        elif (dt_count is not None and dt_count >= 25) or (zt_count < 30):
            result["cycle_hint"] = "退潮 / 冰点防守期（严控仓位，防守优先）"
        else:
            result["cycle_hint"] = "震荡分化期（聚焦核心主线与低吸承接）"

    # 1.5 中周期指数趋势与三态牛熊体制（6大宽基指数 MA60 宽度 + 上证 MA10/MA20/MA60）
    try:
        result["index_trend"] = fetch_index_trend_snapshot()
    except Exception as exc:
        result["index_trend"] = {}
        result["errors"].append(f"指数中周期趋势获取失败: {type(exc).__name__}")

    return result


# ---------------------------------------------------------------------------
# 模块 2：当日涨停连板梯队 & 细分概念板块梯队
# ---------------------------------------------------------------------------

def fetch_limit_up_ladder(trade_date: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "max_boards": 0,
        "top_leaders": [],
        "ladder_summary": {},
        "hot_industries": [],
        "raw_zt_records": [],
        "errors": [],
    }
    try:
        df = ak.stock_zt_pool_em(date=trade_date)
        if df is None or df.empty:
            return out

        code_col = pick_col(df, ["代码"])
        name_col = pick_col(df, ["名称"])
        boards_col = pick_col(df, ["连板数"])
        ind_col = pick_col(df, ["所属行业"])
        pct_col = pick_col(df, ["涨跌幅"])
        amt_col = pick_col(df, ["成交额"])
        seal_col = pick_col(df, ["封板资金"])
        first_time_col = pick_col(df, ["首次封板时间"])

        records = []
        for _, row in df.iterrows():
            code = str(row.get(code_col, "")).zfill(6) if code_col else ""
            boards = safe_int(row.get(boards_col), 1) if boards_col else 1
            records.append({
                "code": code,
                "name": str(row.get(name_col, "")) if name_col else "",
                "boards": boards,
                "industry": normalize_industry_name(str(row.get(ind_col, ""))) if ind_col else "",
                "pct_chg": safe_float(row.get(pct_col)),
                "amount_yi": round((safe_float(row.get(amt_col)) or 0.0) / 1e8, 2) if amt_col else None,
                "seal_yi": round((safe_float(row.get(seal_col)) or 0.0) / 1e8, 2) if seal_col else None,
                "first_seal_time": str(row.get(first_time_col, "")) if first_time_col else "",
                "is_20cm": is_20cm_stock(code),
            })

        out["raw_zt_records"] = records
        if not records:
            return out

        max_b = max(r["boards"] for r in records)
        out["max_boards"] = max_b
        out["top_leaders"] = [
            f"{r['name']}({r['code']}, {r['boards']}板, {r['industry']})"
            for r in sorted(records, key=lambda x: (-x["boards"], -(x["seal_yi"] or 0)))
            if r["boards"] == max_b
        ][:5]

        # 按 4板+ / 3板 / 2板 / 首板 归类
        buckets = {
            "4板及以上": [r for r in records if r["boards"] >= 4],
            "3板": [r for r in records if r["boards"] == 3],
            "2板": [r for r in records if r["boards"] == 2],
            "首板(1板)": [r for r in records if r["boards"] == 1],
        }
        for label, items in buckets.items():
            items_sorted = sorted(items, key=lambda x: (-x["boards"], -(x["seal_yi"] or 0), -(x["amount_yi"] or 0)))
            limit_show = 8 if label != "首板(1板)" else 10
            out["ladder_summary"][label] = {
                "count": len(items),
                "samples": [
                    f"{x['name']}({x['boards']}板/{x['industry']})" + ("[20cm]" if x["is_20cm"] else "")
                    for x in items_sorted[:limit_show]
                ],
            }

        # 涨停最多的前 6 个行业/方向
        ind_counts: dict[str, list[dict[str, Any]]] = {}
        for r in records:
            ind = r["industry"] or "其他"
            ind_counts.setdefault(ind, []).append(r)

        ranked_inds = sorted(ind_counts.items(), key=lambda kv: -len(kv[1]))[:6]
        for ind, items in ranked_inds:
            top_item = sorted(items, key=lambda x: (-x["boards"], -(x["seal_yi"] or 0)))[0]
            out["hot_industries"].append({
                "industry": ind,
                "zt_count": len(items),
                "leader": f"{top_item['name']}({top_item['boards']}板)",
            })
    except Exception as exc:
        out["errors"].append(f"连板梯队解析失败: {type(exc).__name__}")

    return out


NOISE_CONCEPT_KEYWORDS: tuple[str, ...] = (
    "连续亏损",
    "昨日连板",
    "昨日涨停",
    "昨日触板",
    "ST股",
    "破净股",
    "微盘股",
    "百元股",
    "低价股",
    "高市盈率",
    "含可转债",
    "融资融券",
    "深股通",
    "沪股通",
    "转融券",
    "富时罗素",
    "标准普尔",
    "MSCI",
    "HS300",
    "证金持股",
    "机构重仓",
    "基金重仓",
    "股权激励",
    "拟减持",
    "预亏",
    "预盈",
    "预增",
    "高送转",
    "AB股",
    "AH股",
    "B股",
)


def is_noise_concept(name: str) -> bool:
    s = str(name or "").strip()
    if not s:
        return True
    return any(kw in s for kw in NOISE_CONCEPT_KEYWORDS)


def fetch_concept_boards(target_concepts: list[str], zt_records: list[dict[str, Any]]) -> dict[str, Any]:
    """拉取全市场最强概念 Top 8（过滤非题材统计标签），以及持仓股指定细分概念的当日强弱与梯队。"""
    out: dict[str, Any] = {
        "top_concepts": [],
        "holding_concepts": [],
        "errors": [],
    }
    try:
        df = ak.stock_board_concept_name_em()
        if df is None or df.empty:
            return out

        name_col = pick_col(df, ["板块名称"])
        pct_col = pick_col(df, ["涨跌幅"])
        up_col = pick_col(df, ["上涨家数"])
        down_col = pick_col(df, ["下跌家数"])
        lead_col = pick_col(df, ["领涨股票"])
        lead_pct_col = pick_col(df, ["领涨股票-涨跌幅"])

        if not name_col or not pct_col:
            return out

        df[pct_col] = pd.to_numeric(df[pct_col], errors="coerce")
        valid_top_df = df[~df[name_col].astype(str).map(is_noise_concept)]
        top_df = valid_top_df.sort_values(pct_col, ascending=False).head(8)
        for _, row in top_df.iterrows():
            out["top_concepts"].append({
                "name": str(row.get(name_col, "")),
                "pct_chg": safe_float(row.get(pct_col)),
                "up_count": safe_int(row.get(up_col)) if up_col else None,
                "down_count": safe_int(row.get(down_col)) if down_col else None,
                "leader": str(row.get(lead_col, "")) if lead_col else "",
                "leader_pct": safe_float(row.get(lead_pct_col)) if lead_pct_col else None,
            })

        # 精确/模糊匹配持仓股配置的细分概念
        zt_by_code = {r["code"]: r for r in zt_records}
        seen_concepts = set()
        for concept in target_concepts:
            if not concept or concept in seen_concepts:
                continue
            seen_concepts.add(concept)
            exact = df[df[name_col].astype(str) == concept]
            matched = exact if not exact.empty else df[df[name_col].astype(str).str.contains(concept, na=False)]
            if matched.empty:
                out["holding_concepts"].append({
                    "query": concept,
                    "matched_name": None,
                    "note": "未在东方财富概念列表匹配到该名称，请在 config.json 调整概念关键词",
                })
                continue

            row = matched.iloc[0]
            bname = str(row[name_col])
            item: dict[str, Any] = {
                "query": concept,
                "matched_name": bname,
                "pct_chg": safe_float(row.get(pct_col)),
                "up_count": safe_int(row.get(up_col)) if up_col else None,
                "down_count": safe_int(row.get(down_col)) if down_col else None,
                "leader": str(row.get(lead_col, "")) if lead_col else "",
                "leader_pct": safe_float(row.get(lead_pct_col)) if lead_pct_col else None,
                "tier1_leaders": [],
                "tier2_strong": [],
                "tier3_first_zt": [],
            }

            # 拉取该概念板块成分股，自动划分一/二/三梯队
            try:
                cons = ak.stock_board_concept_cons_em(symbol=bname)
                if cons is not None and not cons.empty:
                    c_code = pick_col(cons, ["代码"])
                    c_name = pick_col(cons, ["名称"])
                    c_pct = pick_col(cons, ["涨跌幅"])
                    c_amt = pick_col(cons, ["成交额"])
                    if c_code and c_name and c_pct:
                        cons[c_pct] = pd.to_numeric(cons[c_pct], errors="coerce")
                        cons_sorted = cons.sort_values(c_pct, ascending=False).head(30)
                        for _, crow in cons_sorted.iterrows():
                            code = str(crow[c_code]).zfill(6)
                            cname = str(crow[c_name])
                            cpct = safe_float(crow[c_pct]) or 0.0
                            camt_yi = round((safe_float(crow.get(c_amt)) or 0.0) / 1e8, 1) if c_amt else None
                            zt_info = zt_by_code.get(code)
                            if zt_info and zt_info["boards"] >= 2:
                                item["tier1_leaders"].append(f"{cname}({code}, {zt_info['boards']}板)")
                            elif zt_info and zt_info["boards"] == 1:
                                if is_20cm_stock(code):
                                    item["tier1_leaders"].append(f"{cname}({code}, 20cm首板)")
                                else:
                                    item["tier3_first_zt"].append(f"{cname}({code}, 首板)")
                            elif cpct >= 7.0:
                                tag = "20cm弹性" if is_20cm_stock(code) else "大阳中军"
                                amt_s = f"/成交{camt_yi}亿" if camt_yi else ""
                                item["tier2_strong"].append(f"{cname}({code}, {fmt_signed(cpct, 2, '%')}, {tag}{amt_s})")
            except Exception as exc:
                out["errors"].append(f"概念[{bname}]成分股梯队拉取失败: {type(exc).__name__}")

            item["tier1_leaders"] = item["tier1_leaders"][:6]
            item["tier2_strong"] = item["tier2_strong"][:6]
            item["tier3_first_zt"] = item["tier3_first_zt"][:6]
            out["holding_concepts"].append(item)
    except Exception as exc:
        out["errors"].append(f"概念板块数据获取失败: {type(exc).__name__}")

    return out


# ---------------------------------------------------------------------------
# 模块 3：龙虎榜资金拆解
# ---------------------------------------------------------------------------

def fetch_lhb_summary(trade_date: str, watch_codes: set[str]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "total_listed": 0,
        "watch_hits": [],
        "top_net_buy": [],
        "errors": [],
    }
    try:
        df = ak.stock_lhb_detail_em(start_date=trade_date, end_date=trade_date)
        if df is None or df.empty:
            return out

        code_col = pick_col(df, ["代码"])
        name_col = pick_col(df, ["名称"])
        reason_col = pick_col(df, ["上榜原因"])
        net_col = pick_col(df, ["龙虎榜净买额"])
        pct_col = pick_col(df, ["涨跌幅"])

        if not code_col or not name_col:
            return out

        df["_code"] = df[code_col].astype(str).str.zfill(6)
        dedup = df.drop_duplicates(subset=["_code"]).copy()
        out["total_listed"] = len(dedup)

        # 全市场龙虎榜净买入前 6
        if net_col:
            dedup["_net"] = pd.to_numeric(dedup[net_col], errors="coerce")
            for _, row in dedup.sort_values("_net", ascending=False).head(6).iterrows():
                out["top_net_buy"].append({
                    "code": row["_code"],
                    "name": str(row[name_col]),
                    "pct_chg": safe_float(row.get(pct_col)),
                    "net_buy_wan": round((safe_float(row.get(net_col)) or 0.0) / 1e4, 1),
                    "reason": str(row.get(reason_col, "")) if reason_col else "",
                })

        # 重点关注标的（持仓股 + 最高空间板等）席位明细
        hits = dedup[dedup["_code"].isin(watch_codes)]
        for _, row in hits.iterrows():
            code = row["_code"]
            hit_info: dict[str, Any] = {
                "code": code,
                "name": str(row[name_col]),
                "pct_chg": safe_float(row.get(pct_col)),
                "net_buy_wan": round((safe_float(row.get(net_col)) or 0.0) / 1e4, 1) if net_col else None,
                "reason": str(row.get(reason_col, "")) if reason_col else "",
                "buy_seats": [],
                "sell_seats": [],
            }
            for flag, key in (("买入", "buy_seats"), ("卖出", "sell_seats")):
                try:
                    seat_df = ak.stock_lhb_stock_detail_em(symbol=code, date=trade_date, flag=flag)
                    if seat_df is not None and not seat_df.empty:
                        sname_col = pick_col(seat_df, ["交易营业部名称", "营业部名称"])
                        b_amt_col = pick_col(seat_df, ["买入金额"])
                        s_amt_col = pick_col(seat_df, ["卖出金额"])
                        for _, srow in seat_df.head(5).iterrows():
                            sname = str(srow.get(sname_col, "")) if sname_col else ""
                            b_wan = round((safe_float(srow.get(b_amt_col)) or 0.0) / 1e4, 1) if b_amt_col else 0.0
                            s_wan = round((safe_float(srow.get(s_amt_col)) or 0.0) / 1e4, 1) if s_amt_col else 0.0
                            tag = classify_lhb_seat(sname)
                            hit_info[key].append(f"[{tag}] {sname} (买{b_wan}万/卖{s_wan}万)")
                except Exception:
                    pass
            out["watch_hits"].append(hit_info)
    except Exception as exc:
        err_msg = str(exc)
        now = dt.datetime.now()
        if "NoneType" in err_msg and trade_date == now.strftime("%Y%m%d") and now.hour < 17:
            out["errors"].append("龙虎榜暂未披露（交易所通常在 16:30–17:00 后陆续公布，建议 17:15 运行终版）")
        else:
            out["errors"].append(f"龙虎榜获取失败: {type(exc).__name__}")

    return out


# ---------------------------------------------------------------------------
# 模块 4：持仓股精准前复权技术指标（内置防呆状态机）
# ---------------------------------------------------------------------------

def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    close = df["close"]
    high = df["high"]
    low = df["low"]
    vol = df["volume"]

    # 均线
    for n in (5, 10, 20, 60, 90):
        df[f"ma{n}"] = close.rolling(n).mean()

    # MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["dif"] = ema12 - ema26
    df["dea"] = df["dif"].ewm(span=9, adjust=False).mean()
    df["macd_hist"] = (df["dif"] - df["dea"]) * 2

    # KDJ (9, 3, 3)
    low_9 = low.rolling(9, min_periods=1).min()
    high_9 = high.rolling(9, min_periods=1).max()
    rsv = (close - low_9) / (high_9 - low_9).replace(0, np.nan) * 100.0
    rsv = rsv.fillna(50.0)
    k_vals, d_vals = [], []
    k_prev, d_prev = 50.0, 50.0
    for r in rsv:
        k_curr = (2.0 / 3.0) * k_prev + (1.0 / 3.0) * r
        d_curr = (2.0 / 3.0) * d_prev + (1.0 / 3.0) * k_curr
        k_vals.append(k_curr)
        d_vals.append(d_curr)
        k_prev, d_prev = k_curr, d_curr
    df["kdj_k"] = k_vals
    df["kdj_d"] = d_vals
    df["kdj_j"] = 3 * df["kdj_k"] - 2 * df["kdj_d"]

    # RSI (6, 14) - Wilder 平滑
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    for n in (6, 14):
        avg_gain = gain.ewm(alpha=1 / n, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1 / n, adjust=False).mean()
        rs = avg_gain / avg_loss.replace(0, np.nan)
        df[f"rsi{n}"] = 100.0 - (100.0 / (1.0 + rs))

    # ATR14
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["atr14"] = tr.rolling(14).mean()

    # 量能倍数（当日成交量 / 前5日均量）
    df["vol_ma5"] = vol.shift(1).rolling(5).mean()
    df["vol_ratio_5d"] = vol / df["vol_ma5"].replace(0, np.nan)

    # 近 20 日区间高低点（不含当日之前的参考 + 含当日）
    df["high_20d"] = high.rolling(20).max()
    df["low_20d"] = low.rolling(20).min()
    return df


_CNINFO_ORGID_MAP: dict[str, str] = {}
_CNINFO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_ANNO_RISK_KEYWORDS = (
    "减持", "立案", "问询", "警示", "停牌", "退市", "违规", "处罚",
    "诉讼", "仲裁", "预亏", "亏损", "终止", "质押", "冻结", "监管函",
)
_ANNO_CATALYST_KEYWORDS = (
    "业绩预告", "业绩快报", "回购", "增持", "中标", "重大合同", "订单",
    "定增", "重组", "并购", "股权激励", "分红", "战略合作", "获批", "专利",
)


def _cninfo_market_prefix(code: str) -> str:
    c = str(code).zfill(6)
    if c.startswith(("8", "4", "920")):
        return "bj"
    if c.startswith(("6", "5", "9")):
        return "sh"
    return "sz"


def _cninfo_orgid(code: str) -> str:
    """查巨潮官方真实 orgId（模块级缓存，失败回退老前缀格式）。"""
    global _CNINFO_ORGID_MAP
    c = str(code).zfill(6)
    if not _CNINFO_ORGID_MAP:
        try:
            r = requests.get(
                "http://www.cninfo.com.cn/new/data/szse_stock.json",
                headers={"User-Agent": _CNINFO_UA},
                timeout=12,
            )
            r.raise_for_status()
            _CNINFO_ORGID_MAP = {
                str(s.get("code", "")).zfill(6): str(s.get("orgId", ""))
                for s in r.json().get("stockList", [])
                if s.get("code") and s.get("orgId")
            }
        except Exception:
            pass
    org = _CNINFO_ORGID_MAP.get(c)
    if org:
        return org
    return f"gs{_cninfo_market_prefix(c)}0{c}"


def fetch_cninfo_announcements(
    code: str,
    trade_date: str,
    days: int = 10,
    limit: int = 5,
) -> list[dict[str, str]]:
    """直连巨潮资讯（cninfo.com.cn）获取持仓股近 N 日官方公告，免 Key、不走东财风控。"""
    c = str(code).zfill(6)
    try:
        end_dt = dt.datetime.strptime(trade_date, "%Y%m%d").date()
    except Exception:
        end_dt = dt.date.today()
    start_dt = end_dt - dt.timedelta(days=days)

    try:
        org_id = _cninfo_orgid(c)
        payload = {
            "stock": f"{c},{org_id}",
            "tabName": "fulltext",
            "pageSize": "20",
            "pageNum": "1",
            "column": "",
            "category": "",
            "plate": "",
            "seDate": f"{start_dt.isoformat()}~{end_dt.isoformat()}",
            "searchkey": "",
            "secid": "",
            "sortName": "",
            "sortType": "",
            "isHLtitle": "false",
        }
        headers = {
            "User-Agent": _CNINFO_UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://www.cninfo.com.cn/new/disclosure",
            "Origin": "https://www.cninfo.com.cn",
        }
        r = requests.post(
            "https://www.cninfo.com.cn/new/hisAnnouncement/query",
            data=payload,
            headers=headers,
            timeout=12,
        )
        r.raise_for_status()
        items = r.json().get("announcements") or []
    except Exception:
        return []

    rows: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    for item in items:
        raw_title = str(item.get("announcementTitle") or "").replace("<em>", "").replace("</em>", "").strip()
        if not raw_title or raw_title in seen_titles:
            continue
        seen_titles.add(raw_title)

        ts = item.get("announcementTime")
        if isinstance(ts, (int, float)):
            date_str = dt.datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
        else:
            date_str = str(ts)[:10] if ts else ""

        title_for_risk = raw_title.replace("解除质押", "").replace("解除冻结", "")
        tag = "常规"
        if any(k in title_for_risk for k in _ANNO_RISK_KEYWORDS):
            tag = "风险关注"
        elif any(k in raw_title for k in _ANNO_CATALYST_KEYWORDS):
            tag = "重要催化"

        anno_id = item.get("announcementId") or ""
        rows.append({
            "date": date_str,
            "title": raw_title,
            "tag": tag,
            "url": f"https://www.cninfo.com.cn/new/disclosure/detail?annoId={anno_id}" if anno_id else "",
        })
        if len(rows) >= limit:
            break
    return rows


def analyze_holding(
    holding: dict[str, Any],
    trade_date: str,
    sh_pct: float | None,
    is_intraday: bool = False,
) -> dict[str, Any]:
    code = str(holding["code"]).zfill(6)
    name = str(holding.get("name", code))
    cost = safe_float(holding.get("cost"))
    shares = safe_int(holding.get("shares"), 0) or None
    pos_pct = safe_float(holding.get("position_pct"))
    stop_loss = safe_float(holding.get("stop_loss"))
    buy_date = str(holding.get("buy_date") or "").strip()
    concepts = holding.get("concepts", [])

    res: dict[str, Any] = {
        "code": code,
        "name": name,
        "is_20cm": is_20cm_stock(code),
        "concepts": concepts,
        "position_info": {
            "shares": shares,
            "cost": cost,
            "position_pct": pos_pct,
            "stop_loss": stop_loss,
            "buy_date": buy_date or None,
            "market_value": None,
            "pnl_yuan": None,
            "pnl_pct": None,
            "dist_to_stop_pct": None,
        },
        "latest": {},
        "indicators": {},
        "levels": {},
        "regime": "",
        "bullish_points": [],
        "bearish_points": [],
        "announcements": [],
        "error": None,
    }

    try:
        end_dt = dt.datetime.strptime(trade_date, "%Y%m%d").date()
        start_dt = end_dt - dt.timedelta(days=260)
        df = None
        data_source = "东财"

        # 优先东财前复权历史；限流时自动切腾讯前复权历史 + 腾讯当日快照拼接
        try:
            hist_fn = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist")
            raw = hist_fn(
                symbol=code,
                period="daily",
                start_date=start_dt.strftime("%Y%m%d"),
                end_date=trade_date,
                adjust="qfq",
            )
            if raw is not None and not raw.empty:
                rename_map = {
                    "日期": "date",
                    "开盘": "open",
                    "收盘": "close",
                    "最高": "high",
                    "最低": "low",
                    "成交量": "volume",
                    "成交额": "amount",
                    "涨跌幅": "pct_chg",
                    "换手率": "turnover_rate",
                }
                df = raw.rename(columns=rename_map)
        except Exception:
            df = None

        if df is None or df.empty:
            tx_sym = to_tx_symbol(code)
            raw_tx = ak.stock_zh_a_hist_tx(
                symbol=tx_sym,
                start_date=start_dt.strftime("%Y%m%d"),
                end_date=trade_date,
                adjust="qfq",
            )
            if raw_tx is None or raw_tx.empty:
                res["error"] = "未获取到前复权历史行情（东财与腾讯均无数据）"
                return res
            df = raw_tx.copy()
            data_source = "腾讯"
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            if "turnover" in df.columns and "turnover_rate" not in df.columns:
                df["turnover_rate"] = pd.to_numeric(df["turnover"], errors="coerce") * 100.0

            # 腾讯历史接口盘后 17:00 前可能滞后 1 个交易日，用实时/收盘快照补齐当日 K 线
            last_date_compact = str(df.iloc[-1]["date"]).replace("-", "")
            if last_date_compact < trade_date and trade_date == dt.datetime.now().strftime("%Y%m%d"):
                try:
                    q = fetch_tencent_quotes([tx_sym]).get(tx_sym)
                    if q and q.get("close") is not None and (not q.get("date") or q["date"] == trade_date):
                        today_row = {
                            "date": f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]}",
                            "open": q.get("open") or q["close"],
                            "close": q["close"],
                            "high": q.get("high") or q["close"],
                            "low": q.get("low") or q["close"],
                            "volume": q.get("volume_shares") or 0.0,
                            "amount": q.get("amount_yuan") or 0.0,
                            "pct_chg": q.get("pct_chg"),
                            "turnover_rate": q.get("turnover_rate"),
                        }
                        df = pd.concat([df, pd.DataFrame([today_row])], ignore_index=True)
                except Exception:
                    pass

        for col in ("open", "close", "high", "low", "volume", "amount", "pct_chg", "turnover_rate"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        if "pct_chg" not in df.columns or pd.isna(df.iloc[-1]["pct_chg"]):
            df["pct_chg"] = df["close"].pct_change() * 100.0

        df = compute_indicators(df)
        try:
            amt_now = safe_float(df.iloc[-1].get("amount"))
            res["eastmoney_signals"] = compute_eastmoney_kline_signals(
                df, amount_yi=(amt_now / 1e8 if amt_now is not None else None)
            )
        except Exception:
            res["eastmoney_signals"] = {}
        row = df.iloc[-1]
        prev = df.iloc[-2] if len(df) >= 2 else row

        close = float(row["close"])
        pct_chg = float(row["pct_chg"])
        ma5 = safe_float(row.get("ma5"))
        ma10 = safe_float(row.get("ma10"))
        ma20 = safe_float(row.get("ma20"))
        ma60 = safe_float(row.get("ma60"))
        ma60_prev10 = safe_float(df.iloc[-11].get("ma60")) if len(df) >= 70 else None
        ma60_up = bool(ma60 is not None and ma60_prev10 is not None and ma60 > ma60_prev10) if (ma60 is not None and ma60_prev10 is not None) else None
        ma90 = safe_float(row.get("ma90"))
        dif = safe_float(row.get("dif"))
        dea = safe_float(row.get("dea"))
        hist = safe_float(row.get("macd_hist"))
        prev_hist = safe_float(prev.get("macd_hist"))
        k_val = safe_float(row.get("kdj_k"))
        d_val = safe_float(row.get("kdj_d"))
        j_val = safe_float(row.get("kdj_j"))
        rsi6 = safe_float(row.get("rsi6"))
        rsi14 = safe_float(row.get("rsi14"))
        atr14 = safe_float(row.get("atr14"))
        vol_ratio = safe_float(row.get("vol_ratio_5d"))
        high_20d = safe_float(row.get("high_20d"))
        low_20d = safe_float(row.get("low_20d"))
        turnover_rate = safe_float(row.get("turnover_rate"))
        amt_yi = round((safe_float(row.get("amount")) or 0.0) / 1e8, 2)

        # 持仓信息（严格与技术面利多/利空解耦）
        if shares:
            res["position_info"]["market_value"] = round(close * shares, 2)
        if cost:
            res["position_info"]["pnl_pct"] = round((close - cost) / cost * 100.0, 2)
            if shares:
                res["position_info"]["pnl_yuan"] = round((close - cost) * shares, 2)
        if stop_loss:
            res["position_info"]["dist_to_stop_pct"] = round((close - stop_loss) / close * 100.0, 2)

        res["latest"] = {
            "date": str(row["date"]),
            "close": round(close, 2),
            "pct_chg": round(pct_chg, 2),
            "relative_to_sh_pct": round(pct_chg - sh_pct, 2) if sh_pct is not None else None,
            "turnover_rate_pct": round(turnover_rate, 2) if turnover_rate is not None else None,
            "amount_yi": amt_yi,
            "source": data_source,
        }
        res["indicators"] = {
            "ma5": round(ma5, 2) if ma5 else None,
            "ma10": round(ma10, 2) if ma10 else None,
            "ma20": round(ma20, 2) if ma20 else None,
            "ma60": round(ma60, 2) if ma60 else None,
            "ma60_up": ma60_up,
            "ma90": round(ma90, 2) if ma90 else None,
            "macd_dif": round(dif, 3) if dif is not None else None,
            "macd_dea": round(dea, 3) if dea is not None else None,
            "macd_hist": round(hist, 3) if hist is not None else None,
            "kdj_k": round(k_val, 1) if k_val is not None else None,
            "kdj_d": round(d_val, 1) if d_val is not None else None,
            "kdj_j": round(j_val, 1) if j_val is not None else None,
            "rsi6": round(rsi6, 1) if rsi6 is not None else None,
            "rsi14": round(rsi14, 1) if rsi14 is not None else None,
            "atr14": round(atr14, 2) if atr14 is not None else None,
            "vol_ratio_5d": round(vol_ratio, 2) if vol_ratio is not None else None,
            "high_20d": round(high_20d, 2) if high_20d else None,
            "low_20d": round(low_20d, 2) if low_20d else None,
        }

        # 严格校验价位顺序：支撑位 < 现价 < 压力位
        level_candidates = [
            ("MA5", ma5),
            ("MA10", ma10),
            ("MA20", ma20),
            ("MA60", ma60),
            ("MA90", ma90),
            ("20日低点", low_20d),
            ("20日高点", high_20d),
        ]
        supports = sorted(
            [(label, val) for label, val in level_candidates if val is not None and val < close * 0.999],
            key=lambda x: -x[1],
        )
        resistances = sorted(
            [(label, val) for label, val in level_candidates if val is not None and val > close * 1.001],
            key=lambda x: x[1],
        )
        res["levels"] = {
            "nearest_support": f"{supports[0][1]:.2f} ({supports[0][0]})" if supports else f"{close * 0.95:.2f} (5%防守参考)",
            "secondary_support": f"{supports[1][1]:.2f} ({supports[1][0]})" if len(supports) >= 2 else None,
            "nearest_resistance": f"{resistances[0][1]:.2f} ({resistances[0][0]})" if resistances else f"{close * 1.08:.2f} (上方无近端均线压制)",
            "secondary_resistance": f"{resistances[1][1]:.2f} ({resistances[1][0]})" if len(resistances) >= 2 else None,
        }

        # 内置防呆状态机（杜绝大阳反包误判破位止损）
        strong_surge_thresh = 10.0 if res["is_20cm"] else 7.0
        above_short_ma = (ma5 is not None and close >= ma5) and (ma10 is not None and close >= ma10)
        above_ma20 = ma20 is not None and close >= ma20
        above_ma60 = ma60 is not None and close >= ma60

        if stop_loss and close <= stop_loss:
            res["regime"] = "触发硬止损红线（纪律优先，禁止补仓摊平）"
        elif pct_chg >= strong_surge_thresh and above_short_ma and not above_ma20:
            res["regime"] = "超跌强反包 / 突破试盘（已站上MA5/MA10，正冲击MA20，严禁机械判定破位止损）"
        elif above_ma20 and above_short_ma and (above_ma60 or pct_chg >= 3.0):
            res["regime"] = "多头趋势 / 主升延续（关注量能配合与沿均线持股）"
        elif above_ma20 and above_short_ma:
            res["regime"] = "多头结构 / 均线蓄势（已站稳MA5/10/20，关注能否放量突破MA60）"
        elif above_short_ma and not above_ma20:
            res["regime"] = "底部修复 / 反弹蓄势（观察能否放量站稳MA20）"
        elif above_ma20 and not above_short_ma:
            res["regime"] = "趋势内回踩洗盘（观察MA20支撑有效性）"
        else:
            res["regime"] = "弱势震荡 / 均线压制（控仓观望，等待放量转强信号）"

        # 客观拆解技术面利多 / 利空（不把个人浮亏算作利空；证据行不硬嵌易过时的瞬时价格）
        if pct_chg >= strong_surge_thresh:
            surge_prefix = "盘中强势拉升" if is_intraday else "当日强势大涨"
            res["bullish_points"].append(f"{surge_prefix} {fmt_signed(pct_chg, 2, '%')}，短线资金强势反包")
        if above_short_ma:
            ma_prefix = "盘中站上" if is_intraday else "站上"
            res["bullish_points"].append(f"{ma_prefix} MA5({ma5:.2f}) 与 MA10({ma10:.2f})，短期均线转强")
        if k_val is not None and d_val is not None and k_val > d_val:
            res["bullish_points"].append(f"KDJ 金叉向上 (K={k_val:.1f} > D={d_val:.1f})")
        if hist is not None and prev_hist is not None and hist > prev_hist:
            if prev_hist < 0 <= hist:
                res["bullish_points"].append(f"MACD 柱线绿转红翻多 ({prev_hist:.3f} → {hist:.3f})")
            elif hist >= 0:
                res["bullish_points"].append(f"MACD 红柱放大 ({prev_hist:.3f} → {hist:.3f})，多头动能增强")
            else:
                res["bullish_points"].append(f"MACD 绿柱缩短 ({prev_hist:.3f} → {hist:.3f})，空头动能边际衰减")
        if vol_ratio is not None and vol_ratio >= 1.2 and pct_chg > 0:
            res["bullish_points"].append(f"放量上涨，量能为前5日均量的 {vol_ratio:.2f} 倍")

        if ma20 is not None and close < ma20:
            gap_pct = (ma20 - close) / close * 100.0
            res["bearish_points"].append(f"上方仍临近 MA20({ma20:.2f}) 压力（距突破还差 {gap_pct:.2f}%）")
        if ma60 is not None and close < ma60:
            res["bearish_points"].append(f"中期仍在 MA60({ma60:.2f}) 下方，需防反弹遇阻")
        if dif is not None and dea is not None and dif < dea:
            res["bearish_points"].append(f"MACD 尚未金叉 (DIF={dif:.3f} < DEA={dea:.3f})，中期趋势待确认")
        if rsi6 is not None and rsi6 >= 80:
            rsi_tip = "谨防盘中冲高兑现" if is_intraday else "次日冲高防短线兑现"
            res["bearish_points"].append(f"短期 RSI6={rsi6:.1f} 偏超买，{rsi_tip}")
        if not above_short_ma and pct_chg < 0:
            break_prefix = "盘中跌破" if is_intraday else "收盘跌破"
            res["bearish_points"].append(f"{break_prefix} MA5/MA10 短期均线，承接偏弱")

    except Exception as exc:
        res["error"] = f"持仓分析失败: {type(exc).__name__}"

    # 补充巨潮近10日官方公告（独立直连官方源，异常时静默降级不影响主流程）
    res["announcements"] = fetch_cninfo_announcements(code, trade_date, days=10, limit=5)

    return res


# ---------------------------------------------------------------------------
# 模块 5：策略纪律与仓位闸门引擎（主线趋势低吸 + 情绪周期择时）
# ---------------------------------------------------------------------------

_REGIME_INDEX_CODES: list[tuple[str, str]] = [
    ("sh000001", "上证指数"),
    ("sz399001", "深证成指"),
    ("sz399006", "创业板指"),
    ("sh000300", "沪深300"),
    ("sh000905", "中证500"),
    ("sh000852", "中证1000"),
    ("sh000688", "科创50"),
]


def fetch_index_trend_snapshot() -> dict[str, Any]:
    """
    拉取 7 大宽基指数近 100 日 K 线（腾讯免限流，含科创50作硬科技风向标），计算：
    1) 上证指数 MA10/MA20/MA60 及 MA60 10日斜率（用于 MA10 闸门与熊市确认）；
    2) 宽基多头宽度 breadth_ma60_pct（7 大宽基中站稳 MA60 且 MA60 向上的占比）。
    """
    from concurrent.futures import ThreadPoolExecutor

    def _one(sym_name: tuple[str, str]) -> tuple[str, dict[str, Any] | None]:
        sym, name = sym_name
        df = fetch_tencent_qfq_kline(sym, count=100)
        if df is None or len(df) < 70:
            return name, None
        closes = df["close"].astype(float)
        c = float(closes.iloc[-1])
        m10 = float(closes.rolling(10).mean().iloc[-1])
        m20 = float(closes.rolling(20).mean().iloc[-1])
        m60_s = closes.rolling(60).mean()
        m60 = float(m60_s.iloc[-1])
        m60_prev = float(m60_s.iloc[-11]) if len(m60_s) >= 71 and not pd.isna(m60_s.iloc[-11]) else m60
        slope = round((m60 / m60_prev - 1.0) * 100.0, 2) if m60_prev > 0 else 0.0
        return name, {
            "close": round(c, 2),
            "ma10": round(m10, 2),
            "ma20": round(m20, 2),
            "ma60": round(m60, 2),
            "ma60_slope_pct": slope,
            "above_ma10": c >= m10,
            "above_ma20": c >= m20,
            "ma60_bull": (c >= m60 and slope > 0),
        }

    details: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=7) as ex:
        for name, info in ex.map(_one, _REGIME_INDEX_CODES):
            if info:
                details[name] = info

    if not details:
        return {}
    sh = details.get("上证指数") or {}
    bull_cnt = sum(1 for v in details.values() if v.get("ma60_bull"))
    breadth_pct = round(bull_cnt / len(details) * 100.0, 1)
    return {
        "sh_close": sh.get("close"),
        "sh_ma10": sh.get("ma10"),
        "sh_ma20": sh.get("ma20"),
        "sh_ma60": sh.get("ma60"),
        "sh_ma60_slope_pct": sh.get("ma60_slope_pct"),
        "sh_above_ma10": sh.get("above_ma10"),
        "sh_above_ma20": sh.get("above_ma20"),
        "breadth_ma60_pct": breadth_pct,
        "bull_indices_count": bull_cnt,
        "total_indices_count": len(details),
        "details": details,
    }


def classify_market_regime(
    index_trend: dict[str, Any] | None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    三态牛熊自动识别（牛市主升 / 结构震荡 / 熊市防御）+ 上证 MA10 闸门。
    严格与 v3.2.0 2020-2026 回测口径一致，避免单靠上证均线一刀切误杀结构牛。
    """
    rcfg = (cfg or {}).get("market_regime") or {}
    enabled = bool(rcfg.get("enabled", True))
    bull_th = float(rcfg.get("bull_breadth_pct", 55.0))
    bear_th = float(rcfg.get("bear_breadth_pct", 30.0))

    tr = index_trend or {}
    sh_c = safe_float(tr.get("sh_close"))
    sh_m10 = safe_float(tr.get("sh_ma10"))
    sh_m20 = safe_float(tr.get("sh_ma20"))
    sh_m60 = safe_float(tr.get("sh_ma60"))
    sh_slope = safe_float(tr.get("sh_ma60_slope_pct"))
    b60 = safe_float(tr.get("breadth_ma60_pct"))

    sh_above_ma10 = (sh_c >= sh_m10) if (sh_c is not None and sh_m10 is not None) else None

    regime_key = "osc"
    if enabled and b60 is not None and sh_c is not None and sh_m20 is not None and sh_m60 is not None and sh_slope is not None:
        if b60 >= bull_th and sh_c >= sh_m20 and sh_slope > 0:
            regime_key = "bull"
        elif b60 < bear_th and sh_c < sh_m60 and sh_slope < 0:
            regime_key = "bear"

    if regime_key == "bull":
        return {
            "regime_key": "bull",
            "regime_label": "牛市主升",
            "sh_above_ma10": sh_above_ma10,
            "breadth_ma60_pct": b60,
            "max_positions": int(rcfg.get("bull_max_positions", 3)),
            "slot_mult": float(rcfg.get("bull_slot_mult", 1.0)),
            "trailing_ma": str(rcfg.get("bull_trailing_ma", "MA10")),
            "max_hold_days": int(rcfg.get("bull_max_hold_days", 15)),
            "tp_rr": 2.0,
            "tp_full_exit": False,
            "rule_note": "牛市主升态：3仓满档，第一止盈减半后余仓放宽至破MA10离场、最长持有15日吃足主升",
        }
    if regime_key == "bear":
        return {
            "regime_key": "bear",
            "regime_label": "熊市防御",
            "sh_above_ma10": sh_above_ma10,
            "breadth_ma60_pct": b60,
            "max_positions": int(rcfg.get("bear_max_positions", 2)),
            "slot_mult": float(rcfg.get("bear_slot_mult", 0.5)),
            "trailing_ma": "MA5",
            "max_hold_days": int(rcfg.get("bear_max_hold_days", 8)),
            "tp_rr": float(rcfg.get("bear_tp_rr", 1.5)),
            "tp_full_exit": bool(rcfg.get("bear_tp_full_exit", True)),
            "rule_note": "熊市防御态：自动降为最多2仓且单票半仓（总仓≤33%），1.5:1第一止盈全出落袋，最长拿8日不恋战",
        }
    return {
        "regime_key": "osc",
        "regime_label": "结构震荡",
        "sh_above_ma10": sh_above_ma10,
        "breadth_ma60_pct": b60,
        "max_positions": int(rcfg.get("osc_max_positions", 3)),
        "slot_mult": 1.0,
        "trailing_ma": str(rcfg.get("osc_trailing_ma", "MA5")),
        "max_hold_days": int(rcfg.get("osc_max_hold_days", 10)),
        "tp_rr": 2.0,
        "tp_full_exit": False,
        "rule_note": "结构震荡态：标准3仓（谨慎月半仓），2:1先减半后余仓破MA5离场，满10日换股",
    }


def compute_dynamic_trade_plan(
    code: str,
    close: float,
    ma5: float,
    ma10: float,
    ma20: float,
    atr14: float | None,
    regime_info: dict[str, Any],
    params: dict[str, Any] | None = None,
    is_caution_month: bool = False,
    env_grade: str = "结构震荡",
    index_ma10_ok: bool | None = True,
) -> dict[str, Any]:
    """
    计算 v3.3.0 (V4_01) 动态交易计划：
    - 止损：分板块 ATR 自适应（主板 1.5×ATR14 / 创业板 2.0×ATR14，带硬上下限；缺 ATR 时自动回退静态 MA20 止损）；
    - 1R 动态保本触发价：浮盈达 1R 后止损永久上移至成本 +0.5%；
    - 第一止盈位：按牛熊体制适配 2.0R（熊市 1.5R 全出），并提示按实际成交价重锚；
    - 条件式时间止损：满体制周期仅淘汰浮盈 <3% 滞涨仓，浮盈 ≥3% 豁免继续追踪（硬上限 22 日）；
    - 按参考实盘资金（默认 65,000 元，5~8 万口径）自动估算 100 股整手建议下单量。
    """
    cfg = params or {}
    dcfg = cfg.get("dynamic_exit") or {}
    dyn_enabled = bool(dcfg.get("enabled", True))
    is20 = is_20cm_stock(code)

    ref_ma_high = max(ma5, ma10)
    ref_ma_low = min(ma5, ma10)
    entry_high = round(min(close, ref_ma_high * 1.01), 2)
    entry_low = round(min(entry_high * 0.985, ref_ma_low * 0.995), 2)
    entry_mid = (entry_low + entry_high) / 2.0

    min_sl_pct = float(dcfg.get("min_sl_pct", 0.03))
    max_sl_pct = float(dcfg.get("max_sl_pct_20cm", 0.12) if is20 else dcfg.get("max_sl_pct_10cm", 0.09))
    sl_atr_k = float(dcfg.get("sl_atr_20cm", 2.0) if is20 else dcfg.get("sl_atr_10cm", 1.5))

    if dyn_enabled and atr14 is not None and atr14 > 0:
        raw_stop = entry_mid - sl_atr_k * atr14
        stop_loss_ref = round(
            min(entry_mid * (1.0 - min_sl_pct), max(raw_stop, entry_mid * (1.0 - max_sl_pct))),
            2,
        )
        stop_formula_note = f"{'创业板2.0' if is20 else '主板1.5'}×ATR14({atr14:.2f})"
    else:
        stop_loss_ref = round(min(ma20 * 0.98, entry_low * 0.97), 2)
        stop_formula_note = "MA20下2%/低吸下3%静态"

    risk_dist = max(entry_mid - stop_loss_ref, entry_mid * min_sl_pct)
    risk_pct = round(risk_dist / entry_mid * 100.0, 1) if entry_mid > 0 else 5.0

    be_trigger_r = float(dcfg.get("be_trigger_r", 1.0))
    be_buffer_pct = float(dcfg.get("be_buffer_pct", 0.005))
    breakeven_trigger = round(entry_mid + be_trigger_r * risk_dist, 2)
    breakeven_stop = round(entry_mid * (1.0 + be_buffer_pct), 2)

    eff_tp_rr = float(regime_info.get("tp_rr", 2.0))
    take_profit_1 = round(max(entry_mid + eff_tp_rr * risk_dist, close * 1.05), 2)
    reward_pct = round((take_profit_1 - entry_mid) / entry_mid * 100.0, 1) if entry_mid > 0 else 10.0
    rr_ratio = round(reward_pct / risk_pct, 1) if risk_pct > 0 else eff_tp_rr

    eff_hold = int(regime_info.get("max_hold_days", 10))
    eff_trail_ma = str(regime_info.get("trailing_ma", "MA5"))
    exempt_enabled = bool(dcfg.get("profit_exempt_time", True))
    exempt_pct_disp = int(round(float(dcfg.get("profit_exempt_pct", 0.03)) * 100))
    hard_max_hold = int(dcfg.get("hard_max_hold_days", 22))
    exempt_note = f"满{eff_hold}日浮盈≥{exempt_pct_disp}%豁免(上限{hard_max_hold}日)" if exempt_enabled else f"满{eff_hold}日换股"

    if regime_info.get("tp_full_exit"):
        trailing_rule = f"1R({breakeven_trigger:.2f})移保本/熊市{eff_tp_rr:.1f}R全出/{exempt_note}"
    else:
        trailing_rule = f"1R({breakeven_trigger:.2f})移保本/达盈减半破{eff_trail_ma}走/{exempt_note}"

    # 按参考资金（默认 6.5 万，5~8 万口径）估算 100 股整手建议下单量
    ref_cap = float(cfg.get("reference_capital_yuan", 65000.0))
    eff_max_pos = max(1, int(regime_info.get("max_positions", 3)))
    eff_slot_mult = float(regime_info.get("slot_mult", 1.0))
    caution_mult = float(cfg.get("seasonal_caution_mult", 0.5)) if is_caution_month else 1.0
    is_bear_regime = (regime_info.get("regime_key") == "bear")

    if env_grade == "防守观望" or index_ma10_ok is False:
        max_pos_hint = "0%(仅观察)"
        suggested_shares = 0
        suggested_amount_yuan = 0.0
        order_hint = "0手(停开新仓)"
    else:
        if is_bear_regime:
            max_pos_hint = "单票≤10%(熊市+谨慎月)" if is_caution_month else "单票≤15%(熊市半仓)"
        elif env_grade == "进攻窗口":
            max_pos_hint = "单票≤15%(谨慎月)" if is_caution_month else "单票≤25%"
        else:
            max_pos_hint = "单票≤10%(谨慎月)" if is_caution_month else "单票≤15%"

        slot_budget = (ref_cap / eff_max_pos) * eff_slot_mult * caution_mult
        lots = int(slot_budget // (entry_mid * 100.0)) if entry_mid > 0 else 0
        suggested_shares = lots * 100
        suggested_amount_yuan = round(suggested_shares * entry_mid, 0)
        if lots >= 1:
            order_hint = f"参考{lots}手({suggested_shares}股≈{suggested_amount_yuan/10000:.2f}万)"
        else:
            order_hint = f"预算{slot_budget/10000:.2f}万不足1手"

    return {
        "entry_low": entry_low,
        "entry_high": entry_high,
        "entry_zone": f"{entry_low:.2f} ~ {entry_high:.2f}",
        "stop_loss_ref": stop_loss_ref,
        "stop_formula_note": stop_formula_note,
        "breakeven_trigger": breakeven_trigger,
        "breakeven_stop": breakeven_stop,
        "take_profit_1": take_profit_1,
        "risk_pct": risk_pct,
        "reward_pct": reward_pct,
        "rr_ratio": rr_ratio,
        "trailing_rule": trailing_rule,
        "max_pos_hint": max_pos_hint,
        "suggested_shares": suggested_shares,
        "suggested_amount_yuan": suggested_amount_yuan,
        "order_hint": order_hint,
    }


def compute_holding_dynamic_exit(
    holding: dict[str, Any],
    regime_info: dict[str, Any],
    params: dict[str, Any] | None = None,
    trade_date: str = "",
) -> dict[str, Any] | None:
    """
    为已有持仓实时计算 v3.3.0 (V4_01) 动态止盈止损盯盘水位与动作提醒：
    - 基于成本价与实时 ATR14 给出分板参考止损、1R 动态保本触发价/保本线、第一止盈位、余仓 MA5/MA10 追踪线；
    - 若配置了 buy_date，自动核算持仓天数与满期浮盈 ≥3% 豁免状态。
    """
    pos = holding.get("position_info") or {}
    lat = holding.get("latest") or {}
    ind = holding.get("indicators") or {}
    cost = safe_float(pos.get("cost"))
    close = safe_float(lat.get("close"))
    if cost is None or cost <= 0 or close is None or close <= 0:
        return None

    code = str(holding.get("code") or "")
    is20 = is_20cm_stock(code)
    cfg = params or {}
    dcfg = cfg.get("dynamic_exit") or {}
    atr14 = safe_float(ind.get("atr14"))
    user_stop = safe_float(pos.get("stop_loss"))

    min_sl_pct = float(dcfg.get("min_sl_pct", 0.03))
    max_sl_pct = float(dcfg.get("max_sl_pct_20cm", 0.12) if is20 else dcfg.get("max_sl_pct_10cm", 0.09))
    sl_atr_k = float(dcfg.get("sl_atr_20cm", 2.0) if is20 else dcfg.get("sl_atr_10cm", 1.5))

    if atr14 is not None and atr14 > 0:
        raw_atr_stop = cost - sl_atr_k * atr14
        atr_stop_ref = round(min(cost * (1.0 - min_sl_pct), max(raw_atr_stop, cost * (1.0 - max_sl_pct))), 2)
    else:
        atr_stop_ref = round(cost * (1.0 - (0.08 if is20 else 0.06)), 2)

    eff_stop = user_stop if (user_stop is not None and user_stop > 0 and user_stop < cost) else atr_stop_ref
    risk_dist = max(cost - eff_stop, cost * min_sl_pct)

    be_trigger_r = float(dcfg.get("be_trigger_r", 1.0))
    be_buffer_pct = float(dcfg.get("be_buffer_pct", 0.005))
    be_trigger_price = round(cost + be_trigger_r * risk_dist, 2)
    be_stop_price = round(cost * (1.0 + be_buffer_pct), 2)

    eff_tp_rr = float(regime_info.get("tp_rr", 2.0))
    tp1_price = round(max(cost + eff_tp_rr * risk_dist, cost * 1.05), 2)
    trail_ma_name = str(regime_info.get("trailing_ma", "MA5")).upper()
    trail_ma_val = safe_float(ind.get(trail_ma_name.lower()))
    eff_hold = int(regime_info.get("max_hold_days", 10))
    exempt_pct = float(dcfg.get("profit_exempt_pct", 0.03)) * 100.0
    hard_max_hold = int(dcfg.get("hard_max_hold_days", 22))

    pnl_pct = round((close - cost) / cost * 100.0, 2)
    gain_r = round((close - cost) / risk_dist, 2) if risk_dist > 0 else 0.0
    be_triggered = close >= be_trigger_price
    tp1_triggered = close >= tp1_price
    is_deep_underwater = close < cost * 0.92
    ma20_val = safe_float(ind.get("ma20"))
    ma60_val = safe_float(ind.get("ma60"))
    lvls = holding.get("levels") or {}
    near_sup = str(lvls.get("nearest_support") or (f"{ma20_val:.2f} (MA20)" if ma20_val else "--"))
    near_res = str(lvls.get("nearest_resistance") or (f"{ma60_val:.2f} (MA60)" if ma60_val else "--"))

    # 可选：若配置了 buy_date，估算已持有交易日（按日历日 × 5/7 近似，至少 1 日）
    hold_days_est = None
    time_status = ""
    buy_date_raw = str(pos.get("buy_date") or "").replace("-", "").strip()
    td_clean = str(trade_date or lat.get("date") or "").replace("-", "").strip()
    if len(buy_date_raw) == 8 and len(td_clean) == 8 and buy_date_raw.isdigit() and td_clean.isdigit():
        try:
            d0 = dt.datetime.strptime(buy_date_raw, "%Y%m%d").date()
            d1 = dt.datetime.strptime(td_clean, "%Y%m%d").date()
            cal_days = max(0, (d1 - d0).days)
            hold_days_est = max(1, int(round(cal_days * 5.0 / 7.0))) if cal_days > 0 else 0
            if hold_days_est >= hard_max_hold:
                time_status = f"已持有约{hold_days_est}日≥硬上限{hard_max_hold}日，建议锁定利润换股"
            elif hold_days_est >= eff_hold:
                if pnl_pct >= exempt_pct:
                    time_status = f"已持有约{hold_days_est}日(满{eff_hold}日)且浮盈{pnl_pct:+.1f}%≥{exempt_pct:.0f}%，触发盈利豁免继续持有(止损抬至{be_stop_price:.2f})"
                else:
                    time_status = f"已持有约{hold_days_est}日(满{eff_hold}日)但浮盈{pnl_pct:+.1f}%<{exempt_pct:.0f}%，属滞涨仓建议时间换股"
        except Exception:
            hold_days_est = None

    alerts: list[str] = []
    if tp1_triggered:
        if regime_info.get("tp_full_exit"):
            alerts.append(
                f"【v3.3达第一止盈】现价 {close:.2f}≥{tp1_price:.2f}（熊市{eff_tp_rr:.1f}R），建议直接全仓落袋"
            )
        else:
            ma_str = f"{trail_ma_name}({trail_ma_val:.2f})" if trail_ma_val else trail_ma_name
            alerts.append(
                f"【v3.3达第一止盈】现价 {close:.2f}≥{tp1_price:.2f}（{eff_tp_rr:.1f}R），建议先减半锁利，余仓止损上移至 {be_stop_price:.2f} 并沿 {ma_str} 追踪"
            )
    elif be_triggered:
        alerts.append(
            f"【v3.3触发1R保本】现价 {close:.2f}≥1R({be_trigger_price:.2f})，建议硬止损永久上移至保本线 {be_stop_price:.2f}（成本+0.5%）"
        )
    if time_status:
        alerts.append(f"【v3.3时间止损】{time_status}")

    ma_disp = f"{trail_ma_name} {trail_ma_val:.2f}" if trail_ma_val else trail_ma_name
    if is_deep_underwater:
        need_pct = round((cost / close - 1.0) * 100.0, 1)
        summary_line = (
            f"现价 {close:.2f}(浮亏{pnl_pct:.1f}%) ｜ 硬止损 {eff_stop:.2f} ｜ "
            f"支撑 {near_sup} ｜ 压力 {near_res} ｜ 回本 {cost:.2f}(差+{need_pct:.1f}%)"
        )
    else:
        summary_line = (
            f"有效止损 {eff_stop:.2f} ｜ 1R保本触发 {be_trigger_price:.2f}(移至 {be_stop_price:.2f}) ｜ "
            f"第一止盈 {tp1_price:.2f}({eff_tp_rr:.1f}R) ｜ 余仓追踪 {ma_disp} ｜ 当前 {gain_r:+.2f}R"
        )
    return {
        "shares": safe_int(pos.get("shares"), 0) or None,
        "market_value": safe_float(pos.get("market_value")) or (round(close * safe_int(pos.get("shares"), 0), 2) if safe_int(pos.get("shares"), 0) > 0 else None),
        "pnl_yuan": safe_float(pos.get("pnl_yuan")) or (round((close - cost) * safe_int(pos.get("shares"), 0), 2) if safe_int(pos.get("shares"), 0) > 0 else None),
        "close": round(close, 2),
        "cost": round(cost, 2),
        "pnl_pct": pnl_pct,
        "is_deep_underwater": is_deep_underwater,
        "near_support": near_sup,
        "near_resistance": near_res,
        "atr_stop_ref": atr_stop_ref,
        "effective_stop": round(eff_stop, 2),
        "risk_dist": round(risk_dist, 2),
        "gain_r": gain_r,
        "be_trigger_price": be_trigger_price,
        "be_stop_price": be_stop_price,
        "be_triggered": be_triggered,
        "tp1_price": tp1_price,
        "tp1_triggered": tp1_triggered,
        "trail_ma_name": trail_ma_name,
        "trail_ma_val": round(trail_ma_val, 2) if trail_ma_val else None,
        "hold_days_est": hold_days_est,
        "time_status": time_status,
        "summary_line": summary_line,
        "alerts": alerts,
    }


def compute_holding_v33_analysis(
    holding: dict[str, Any],
    dyn_exit: dict[str, Any] | None,
    regime_info: dict[str, Any],
    env_grade: str = "结构震荡",
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    基于 v3.3.0 量化铁律，为每只实盘持仓生成极简可执行的买卖决策：
    - 5档彩色动作标签（触发止损 / 减仓锁利 / 控仓防守 / 沿线持股 / 允许低吸）
    - 1行 v3.3 加仓许可核验（明确回答能不能补仓）
    - 3行红/黄/绿条件指令（结合真实持仓股数精确到几百股/几手操作）
    """
    pos = holding.get("position_info") or {}
    lat = holding.get("latest") or {}
    ind = holding.get("indicators") or {}
    annos = holding.get("announcements") or []

    close = safe_float(lat.get("close")) or 0.0
    pct_chg = safe_float(lat.get("pct_chg"))
    cost = safe_float(pos.get("cost"))
    pos_pct = safe_float(pos.get("position_pct"))
    shares = safe_int(pos.get("shares"), 0)
    ma5 = safe_float(ind.get("ma5"))
    ma10 = safe_float(ind.get("ma10"))
    ma20 = safe_float(ind.get("ma20"))
    ma60 = safe_float(ind.get("ma60"))
    rsi6 = safe_float(ind.get("rsi6"))

    reg_key = str(regime_info.get("regime_key") or "osc")
    sh_above_ma10 = regime_info.get("sh_above_ma10")
    bear_full = bool(regime_info.get("tp_full_exit", False))
    has_risk_anno = any(a.get("tag") == "风险关注" for a in annos)

    dx = dyn_exit or {}
    eff_stop = safe_float(dx.get("effective_stop")) or safe_float(pos.get("stop_loss"))
    is_underwater = bool(dx.get("is_deep_underwater", False))
    tp1_price = safe_float(dx.get("tp1_price"))
    tp1_hit = bool(dx.get("tp1_triggered", False))
    be_trig = safe_float(dx.get("be_trigger_price"))
    be_stop = safe_float(dx.get("be_stop_price"))
    be_hit = bool(dx.get("be_triggered", False))
    trail_ma_name = str(dx.get("trail_ma_name") or regime_info.get("trailing_ma") or "MA5").upper()
    trail_ma_val = safe_float(dx.get("trail_ma_val")) or (ma10 if trail_ma_name == "MA10" else ma5)

    # 1. 计算 v3.3 加仓许可核验
    blockers: list[str] = []
    if eff_stop is not None and close > 0 and close <= eff_stop:
        blockers.append("已破止损")
    if pos_pct is not None and pos_pct > 35.0:
        blockers.append(f"仓位{pos_pct:.0f}%超限")
    if is_underwater:
        blockers.append("深套严禁摊平")
    if ma60 is not None and close > 0 and close < ma60:
        blockers.append("未站稳MA60")
    if reg_key == "bear":
        blockers.append("熊市防御态")
    if sh_above_ma10 is False:
        blockers.append("上证破MA10")
    if env_grade == "防守观望":
        blockers.append("情绪防守期")
    if has_risk_anno:
        blockers.append("近10日有风险公告")

    multi_ma_ok = (ma5 is not None and ma10 is not None and ma20 is not None and ma5 >= ma10 >= ma20)
    pullback_ok = (pct_chg is not None and pct_chg <= 0.0 and rsi6 is not None and rsi6 < 58.0)

    add_allowed = (not blockers) and multi_ma_ok and pullback_ok and (pos_pct is None or pos_pct < 25.0)
    if blockers:
        tag_verb = "严禁补仓" if (is_underwater or (pos_pct or 0) > 35.0 or (eff_stop and close <= eff_stop)) else "暂不加仓"
        add_verdict = f"{tag_verb}（{' · '.join(blockers[:2])}）"
        add_short_title = tag_verb
        add_short_sub = " · ".join(blockers[:2])
    elif add_allowed:
        ref_lo = round(min(ma5 or close, ma10 or close) * 0.995, 2)
        ref_hi = round(min(close, max(ma5 or close, ma10 or close) * 1.01), 2)
        add_verdict = f"允许低吸（回踩 {ref_lo:.2f}~{ref_hi:.2f} 补至≤30%）"
        add_short_title = "允许低吸"
        add_short_sub = f"回踩 {ref_lo:.2f}~{ref_hi:.2f}"
    else:
        add_verdict = "暂不加仓（等缩量回踩均线）"
        add_short_title = "暂不加仓"
        add_short_sub = "等缩量回踩均线"

    # 2. 计算具体减仓股数提示（若有 shares）
    lots = shares // 100
    half_sh = (lots // 2) * 100
    reduce_sh_hint = "分批减半"
    if shares > 0:
        if pos_pct is not None and pos_pct > 35.0 and lots >= 3:
            keep_lots = max(1, int(round(lots * (35.0 / pos_pct))))
            cut_lots = max(1, lots - keep_lots)
            step_lots = max(1, cut_lots // 2)
            reduce_sh_hint = f"减 {step_lots*100}~{cut_lots*100} 股 (≤35%)"
        elif half_sh >= 100:
            reduce_sh_hint = f"减半卖 {half_sh} 股（留 {shares - half_sh} 股）"
        else:
            reduce_sh_hint = f"1手({shares}股)全出落袋"

    hold_sh_txt = f"{shares}股" if shares > 0 else "现仓"
    stop_sh_txt = f"{shares}股" if shares > 0 else "仓位"

    # 3. 判定 5 档动作标签 + 生成 3 行精炼情景指令（控制单行不断裂）
    if eff_stop is not None and close > 0 and close <= eff_stop:
        verdict_badge, verdict_level = "触发止损", "danger"
        scenarios = [
            {"color": "#059669", "dot": "▲", "label": "盘中反抽", "text": f"借反抽减/清 {stop_sh_txt}，不幻想"},
            {"color": "#D97706", "dot": "━", "label": "严守纪律", "text": "严禁补仓摊平，保住本金"},
            {"color": "#DC2626", "dot": "▼", "label": f"已破 {eff_stop:.2f}", "text": "按纪律直接止损离场"},
        ]
    elif tp1_hit or (rsi6 is not None and rsi6 >= 80.0):
        verdict_badge, verdict_level = "减仓锁利", "trim"
        tp_act = f"熊市全出 {stop_sh_txt}" if bear_full else reduce_sh_hint
        ma_disp = f"{trail_ma_name}({trail_ma_val:.2f})" if trail_ma_val else trail_ma_name
        be_disp = f"{be_stop:.2f}" if be_stop else "成本线"
        scenarios = [
            {"color": "#059669", "dot": "▲", "label": "达止盈区", "text": tp_act},
            {"color": "#D97706", "dot": "━", "label": "余仓追踪", "text": f"止损移 {be_disp}，沿 {ma_disp} 拿"},
            {"color": "#DC2626", "dot": "▼", "label": "14:50破线", "text": f"破 {ma_disp} 或 {be_disp} 清仓"},
        ]
    elif is_underwater or (pos_pct is not None and pos_pct > 35.0) or (ma60 is not None and close < ma60):
        verdict_badge, verdict_level = "控仓防守", "defend"
        res_parts = str(dx.get("near_resistance") or (f"{ma60:.2f} (MA60)" if ma60 else "--")).split(" ", 1)
        res_px = res_parts[0]
        stop_disp = f"{eff_stop:.2f}" if eff_stop else "止损位"
        scenarios = [
            {"color": "#059669", "dot": "▲", "label": f"反抽 {res_px}", "text": f"逢强{reduce_sh_hint}"},
            {"color": "#D97706", "dot": "━", "label": f"{stop_disp}~{res_px}", "text": f"持 {hold_sh_txt} 观望，严禁补仓"},
            {"color": "#DC2626", "dot": "▼", "label": f"跌破 {stop_disp}", "text": "开盘即走 / 14:50 尾盘止损"},
        ]
    elif add_allowed:
        verdict_badge, verdict_level = "允许低吸", "buy_ok"
        tp_disp = f"{tp1_price:.2f}" if tp1_price else "第一止盈"
        stop_disp = f"{eff_stop:.2f}" if eff_stop else "止损线"
        scenarios = [
            {"color": "#059669", "dot": "▲", "label": f"触 {tp_disp}", "text": f"条件单{'全出' if bear_full else reduce_sh_hint}"},
            {"color": "#D97706", "dot": "━", "label": "缩量回踩", "text": "符合 v3.3，可轻仓补至上限"},
            {"color": "#DC2626", "dot": "▼", "label": f"破 {stop_disp}", "text": "开盘或 14:50 纪律止损"},
        ]
    else:
        verdict_badge, verdict_level = "沿线持股", "hold"
        tp_disp = f"{tp1_price:.2f}" if tp1_price else "第一止盈"
        ma_disp = f"{trail_ma_name}({trail_ma_val:.2f})" if trail_ma_val else trail_ma_name
        stop_disp = f"{be_stop:.2f}" if (be_hit and be_stop) else (f"{eff_stop:.2f}" if eff_stop else "止损线")
        mid_txt = (
            f"已1R保本，持 {hold_sh_txt} 沿 {ma_disp} 拿"
            if be_hit
            else (f"持 {hold_sh_txt}，涨至 {be_trig:.2f} 抬保本" if be_trig else f"沿 {ma_disp} 持股不折腾")
        )
        scenarios = [
            {"color": "#059669", "dot": "▲", "label": f"触 {tp_disp}", "text": f"条件单{'熊市全出' if bear_full else reduce_sh_hint}"},
            {"color": "#D97706", "dot": "━", "label": f"守 {ma_disp}", "text": mid_txt},
            {"color": "#DC2626", "dot": "▼", "label": f"破 {stop_disp}", "text": "14:50 尾盘按纪律离场"},
        ]

    # 4. 空仓视角（假设未买 · v3.3.0 客观开仓体检，严格对齐候选池 6 项硬规则，破除沉没成本锚定）
    cfg = params or {}
    code_str = str(holding.get("code") or "")
    is20 = is_20cm_stock(code_str)
    vol_ratio = safe_float(ind.get("vol_ratio_5d"))
    atr14 = safe_float(ind.get("atr14"))
    ma60_up_flag = ind.get("ma60_up")

    max_rsi6 = float(cfg.get("max_rsi6", 58.0))
    max_vol_ratio = float(cfg.get("max_vol_ratio_5d", 1.8))
    max_pullback_pct = float(cfg.get("max_pullback_pct", 0.0))
    min_pct = float(cfg.get("min_pct_20cm", -4.5) if is20 else cfg.get("min_pct_10cm", -3.5))
    min_ma20_ratio = float(cfg.get("min_ma20_ratio", 0.99))
    max_dist_ma5_pct = float(cfg.get("max_dist_ma5_pct", 2.5))

    above_ma20_ok = bool(ma20 is not None and close > 0 and close >= ma20 * min_ma20_ratio)
    ma_align_ok = bool(multi_ma_ok) and above_ma20_ok
    ma_align_fail = "均线未多头" if not multi_ma_ok else "跌破MA20"

    above_ma60 = bool(ma60 is not None and close > 0 and close >= ma60)
    if ma60 is None:
        ma60_ok, ma60_fail = False, "MA60数据不足"
    elif not above_ma60 and ma60_up_flag is False:
        ma60_ok, ma60_fail = False, "MA60下方且向下"
    elif not above_ma60:
        ma60_ok, ma60_fail = False, f"在MA60下方({ma60:.2f})"
    elif ma60_up_flag is False:
        ma60_ok, ma60_fail = False, "MA60向下"
    elif ma60_up_flag is None:
        ma60_ok, ma60_fail = False, "MA60斜率待确认"
    else:
        ma60_ok, ma60_fail = True, ""

    if pct_chg is None:
        pb_ok, pb_fail = False, "涨跌幅未知"
    elif pct_chg > max_pullback_pct:
        pb_ok, pb_fail = False, f"今日收涨({pct_chg:+.1f}%)"
    elif pct_chg < min_pct:
        pb_ok, pb_fail = False, f"跌幅超限({pct_chg:.1f}%)"
    elif vol_ratio is not None and vol_ratio > max_vol_ratio:
        pb_ok, pb_fail = False, f"放量阴线({vol_ratio:.1f}倍)"
    else:
        pb_ok, pb_fail = True, ""

    dist_ma5 = ((close - ma5) / ma5 * 100.0) if (ma5 is not None and ma5 > 0 and close > 0) else None
    dist_ok = bool(dist_ma5 is not None and dist_ma5 <= max_dist_ma5_pct)
    dist_fail = f"偏离MA5({dist_ma5:+.1f}%)" if dist_ma5 is not None else "MA5偏离未知"

    rsi_ok = bool(rsi6 is not None and rsi6 < max_rsi6)
    rsi_fail = f"RSI6偏高({rsi6:.1f})" if rsi6 is not None else "RSI6未知"

    anno_ok = not has_risk_anno
    anno_fail = "近10日风险公告"

    cs_checks: list[tuple[str, bool, str]] = [
        ("均线多头", ma_align_ok, ma_align_fail),
        ("MA60多头", ma60_ok, ma60_fail),
        ("温和缩量回踩", pb_ok, pb_fail),
        ("贴近MA5", dist_ok, dist_fail),
        ("RSI健康", rsi_ok, rsi_fail),
        ("无公告雷", anno_ok, anno_fail),
    ]
    cs_passed = sum(1 for _, ok, _ in cs_checks if ok)
    cs_total = len(cs_checks)
    cs_missing = [reason for _, ok, reason in cs_checks if not ok]
    if cs_passed == cs_total:
        cs_status = "buy"
        cs_short_title = f"达标可买 · {cs_passed}/{cs_total}"
        cs_headline = f"达标可买（{cs_passed}/{cs_total} 全过 · 勿底部错杀）"
    elif cs_passed == cs_total - 1:
        cs_status = "near"
        cs_short_title = f"临门一脚 · {cs_passed}/{cs_total}"
        cs_headline = f"临门一脚（{cs_passed}/{cs_total} · 仅差{cs_missing[0]}）"
    else:
        cs_status = "skip"
        cs_short_title = f"暂不买 · {cs_passed}/{cs_total}"
        cs_headline = f"暂不买（{cs_passed}/{cs_total} · {' / '.join(cs_missing[:2])}）"

    cs_plan_line = ""
    cs_plan_dict: dict[str, Any] = {}
    if close > 0 and ma5 and ma10 and ma20:
        cs_plan = compute_dynamic_trade_plan(
            code=code_str,
            close=close,
            ma5=ma5,
            ma10=ma10,
            ma20=ma20,
            atr14=atr14,
            regime_info=regime_info,
            params=params,
            env_grade=env_grade,
            index_ma10_ok=sh_above_ma10,
        )
        cs_plan_line = (
            f"低吸 {cs_plan['entry_low']:.2f}~{cs_plan['entry_high']:.2f} · "
            f"ATR损 {cs_plan['stop_loss_ref']:.2f} · 盈 {cs_plan['take_profit_1']:.2f}"
        )
        cs_plan_dict = {
            "entry_zone": f"{cs_plan['entry_low']:.2f}~{cs_plan['entry_high']:.2f}",
            "stop_loss_ref": cs_plan["stop_loss_ref"],
            "take_profit_1": cs_plan["take_profit_1"],
            "rr_ratio": cs_plan["rr_ratio"],
        }

    clean_slate = {
        "status": cs_status,
        "passed": cs_passed,
        "total": cs_total,
        "missing": cs_missing,
        "short_title": cs_short_title,
        "headline": cs_headline,
        "plan_line": cs_plan_line,
        "plan": cs_plan_dict,
    }

    return {
        "verdict_badge": verdict_badge,
        "verdict_level": verdict_level,
        "add_allowed": add_allowed,
        "add_verdict": add_verdict,
        "add_short_title": add_short_title,
        "add_short_sub": add_short_sub,
        "shares": shares or None,
        "scenarios": scenarios,
        "clean_slate": clean_slate,
    }


def detect_regime_transition(
    output_dir: Path | None,
    trade_date: str,
    strategy: dict[str, Any],
    index_trend: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    对比上一期报告的牛熊体制与 MA10 闸门状态，一旦发生切换立即生成高优先级预警（用于邮件标题与顶部横幅）。
    若无历史报告或老报告不含 market_regime 字段，则不误报。
    """
    curr_regime = str(strategy.get("market_regime") or "结构震荡")
    curr_ma10 = strategy.get("index_ma10_ok")
    out: dict[str, Any] = {
        "changed": False,
        "prev_date": "",
        "prev_regime": "",
        "curr_regime": curr_regime,
        "level": "none",  # "danger" | "warn" | "bull" | "improve" | "none"
        "subject_tag": "",
        "headline": "",
        "action": "",
        "ma10_changed": False,
        "ma10_note": "",
    }
    if not output_dir or not output_dir.exists():
        return out

    prev_files = sorted(
        f for f in output_dir.glob("muse_report_*.json")
        if f.stem.replace("muse_report_", "") < str(trade_date)
    )
    if not prev_files:
        return out

    prev_payload: dict[str, Any] = {}
    for pf in reversed(prev_files[-5:]):
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
            if (data.get("strategy") or {}).get("market_regime"):
                prev_payload = data
                out["prev_date"] = pf.stem.replace("muse_report_", "")
                break
        except Exception:
            continue

    if not prev_payload:
        return out

    prev_strat = prev_payload.get("strategy") or {}
    prev_regime = str(prev_strat.get("market_regime") or "")
    prev_ma10 = prev_strat.get("index_ma10_ok")
    out["prev_regime"] = prev_regime

    # 防误报保护：若当日宽基指数日K缺失（breadth_ma60_pct 为 None），严禁触发体制切换预警，并安全沿用上日体制与仓位上限
    reg_info = strategy.get("market_regime_info") or {}
    tr = index_trend or {}
    b60_curr = tr.get("breadth_ma60_pct")
    if b60_curr is None:
        b60_curr = reg_info.get("breadth_ma60_pct")
    if b60_curr is None and prev_regime:
        strategy["market_regime"] = prev_regime
        if prev_strat.get("market_regime_key"):
            strategy["market_regime_key"] = prev_strat["market_regime_key"]
        if isinstance(prev_strat.get("market_regime_info"), dict):
            inherited = dict(prev_strat["market_regime_info"])
            inherited["breadth_ma60_pct"] = None
            strategy["market_regime_info"] = inherited
        if prev_strat.get("suggested_total_position"):
            strategy["suggested_total_position"] = prev_strat["suggested_total_position"]
        out["curr_regime"] = prev_regime
        reasons = strategy.setdefault("reasons", [])
        note = f"宽基指数日K暂缺，已安全沿用上日体制({prev_regime})以防误报切换"
        if note not in reasons:
            reasons.append(note)
        return out

    if prev_ma10 is not None and curr_ma10 is not None and prev_ma10 != curr_ma10:
        out["ma10_changed"] = True
        out["ma10_note"] = (
            "上证今日跌破MA10闸门（暂停开新仓）"
            if curr_ma10 is False
            else "上证今日重新站回MA10闸门（恢复允许低吸）"
        )

    if prev_regime and prev_regime != curr_regime:
        tr = index_trend or {}
        sh_c = tr.get("sh_close")
        b60 = tr.get("breadth_ma60_pct")
        snap = f"（上证 {sh_c}，7大宽基多头占比 {b60}%）" if (sh_c is not None and b60 is not None) else ""
        out["changed"] = True
        if curr_regime == "熊市防御":
            out["level"] = "danger"
            out["subject_tag"] = "[🚨熊市防御切换预警]"
            out["headline"] = f"牛熊体制向下切换：{prev_regime} → 熊市防御{snap}"
            out["action"] = "立即控仓至 ≤33%（最多2仓且单票半仓），已有盈利按1.5:1快止盈、满8日不恋战，停开20cm高弹性新仓！"
        elif curr_regime == "牛市主升":
            out["level"] = "bull"
            out["subject_tag"] = "[🔔牛市主升启动]"
            out["headline"] = f"牛熊体制向上切换：{prev_regime} → 牛市主升{snap}"
            out["action"] = "放开至3仓满档，第一止盈减半后余仓放宽至破MA10持有、最长15日吃足主升浪！"
        elif prev_regime == "牛市主升" and curr_regime == "结构震荡":
            out["level"] = "warn"
            out["subject_tag"] = "[⚠️退出牛市·转震荡]"
            out["headline"] = f"牛熊体制降档切换：牛市主升 → 结构震荡{snap}"
            out["action"] = "主升浪降速，移动止盈由MA10收紧回MA5、持仓上限缩回10日，忌追高！"
        else:
            out["level"] = "improve"
            out["subject_tag"] = "[🔔解除熊市防御·转震荡]"
            out["headline"] = f"牛熊体制修复切换：{prev_regime} → 结构震荡{snap}"
            out["action"] = "脱离熊市防御区，恢复正常3仓节奏（谨慎月仍半仓），精选主线缩量低吸！"
    elif out["ma10_changed"]:
        out["level"] = "warn" if curr_ma10 is False else "improve"
        out["subject_tag"] = "[⚠️破MA10停开仓]" if curr_ma10 is False else "[🔔重返MA10上方]"
        out["headline"] = f"大盘短线闸门切换：{out['ma10_note']}"
        out["action"] = "按 v3.2.0 纪律，上证在MA10下方暂停开新仓，仅维护已有持仓止盈止损。" if curr_ma10 is False else "大盘短线闸门重新打开，可按计划执行缩量低吸。"

    return out


def evaluate_strategy_signals(
    market: dict[str, Any],
    concepts: dict[str, Any],
    holdings: list[dict[str, Any]],
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    基于大盘情绪周期与个股技术/公告/仓位结构，输出客观的「总仓位闸门 + 持仓纪律清单」。
    仅作量化规则体检，严禁把浮亏当技术利空，且保留强阳反包防呆保护。
    """
    st = market.get("sentiment") or {}
    br = market.get("breadth") or {}
    zt = safe_int(st.get("zt_count"))
    dt_cnt = safe_int(st.get("dt_count"))
    zb_rate = safe_float(st.get("zb_rate_pct"))
    prev_zt_avg = safe_float(st.get("prev_zt_avg_pct"))
    up_ratio = safe_float(br.get("up_ratio_pct"))
    turnover_diff = safe_float(market.get("turnover_diff_yi"))
    total_turnover = safe_float(market.get("total_turnover_yi"))

    score = 0
    reasons: list[str] = []

    if zt is not None and dt_cnt is not None:
        if zt >= 60 and dt_cnt <= 10:
            score += 2
            reasons.append(f"赚钱效应强（涨停 {zt} 家 / 跌停 {dt_cnt} 家）")
        elif dt_cnt >= 25 or (zt < 35 and dt_cnt >= 15):
            score -= 2
            reasons.append(f"亏钱效应扩散（涨停 {zt} 家 / 跌停 {dt_cnt} 家）")
        else:
            reasons.append(f"涨跌停中性（涨停 {zt} 家 / 跌停 {dt_cnt} 家）")

    if zb_rate is not None:
        if zb_rate <= 25.0:
            score += 1
            reasons.append(f"封板承接好（炸板率 {zb_rate:.1f}%）")
        elif zb_rate >= 40.0:
            score -= 2
            reasons.append(f"炸板率偏高（{zb_rate:.1f}%），追高易吃面")

    if prev_zt_avg is not None:
        if prev_zt_avg >= 1.5:
            score += 1
            reasons.append(f"接力有正溢价（昨涨停均溢价 {prev_zt_avg:+.2f}%）")
        elif prev_zt_avg <= -0.5:
            score -= 2
            reasons.append(f"接力负反馈（昨涨停均溢价 {prev_zt_avg:+.2f}%）")

    if up_ratio is not None:
        if up_ratio >= 60.0:
            score += 1
        elif up_ratio <= 30.0:
            score -= 1
            reasons.append(f"全市场普跌（上涨占比仅 {up_ratio:.1f}%）")

    if turnover_diff is not None:
        if turnover_diff >= 1000.0:
            score += 1
            reasons.append(f"两市显著放量（{turnover_diff:+.0f}亿）")
        elif turnover_diff <= -1500.0 and (total_turnover is None or total_turnover < 15000.0):
            score -= 1
            reasons.append(f"两市明显缩量（{turnover_diff:+.0f}亿）")

    if score >= 3:
        env_grade = "进攻窗口"
        suggested_pos = "60% ~ 80%"
        strategy_focus = "主线一/二梯队核心回踩 MA5/MA10 低吸，持有趋势主升，不追高潮后排（若账户自高点回撤≥8%，新开单票自动半仓熔断）。"
    elif score <= -2:
        env_grade = "防守观望"
        suggested_pos = "0% ~ 20%（轻仓/空仓）"
        strategy_focus = "退潮/冰点防大面，管住手不开新仓；已有持仓借反抽控仓，严守硬止损。"
    else:
        env_grade = "结构震荡"
        suggested_pos = "30% ~ 50%"
        strategy_focus = "控仓做结构，只做主线容量核心的缩量回踩支撑低吸，逢急拉高抛、忌追高接力（若账户自高点回撤≥8%，新开单票自动半仓熔断）。"

    # 汇总持仓所属概念强弱，用于个股板块共振判断
    concept_pct_map: dict[str, float] = {}
    for hc in (concepts.get("holding_concepts") or []):
        pct = safe_float(hc.get("pct_chg"))
        if pct is None:
            continue
        if hc.get("query"):
            concept_pct_map[str(hc["query"])] = pct
        if hc.get("matched_name"):
            concept_pct_map[str(hc["matched_name"])] = pct

    regime_info = classify_market_regime(market.get("index_trend"), params)
    holding_checks: list[dict[str, Any]] = []
    for h in holdings:
        code = str(h.get("code") or "")
        name = str(h.get("name") or code)
        if h.get("error"):
            holding_checks.append({
                "code": code,
                "name": name,
                "action_hint": "行情数据异常，暂不作交易动作判断",
                "alerts": [str(h["error"])],
            })
            continue

        pos = h.get("position_info") or {}
        lat = h.get("latest") or {}
        ind = h.get("indicators") or {}
        regime = str(h.get("regime") or "")
        close = safe_float(lat.get("close"))
        pct_chg = safe_float(lat.get("pct_chg"))
        ma5 = safe_float(ind.get("ma5"))
        ma10 = safe_float(ind.get("ma10"))
        ma20 = safe_float(ind.get("ma20"))
        rsi6 = safe_float(ind.get("rsi6"))
        pos_pct = safe_float(pos.get("position_pct"))
        stop_loss = safe_float(pos.get("stop_loss"))

        alerts: list[str] = []
        if pos_pct is not None and pos_pct > 35.0:
            alerts.append(f"单票集中度偏高（当前 {pos_pct:.0f}%，建议单票上限 ≤35%）")

        # v3.3.0 (V4_01) 持仓动态止盈止损盯盘 + 买卖三情景分析
        dyn_exit = compute_holding_dynamic_exit(h, regime_info, params)
        if dyn_exit:
            pos["dynamic_exit"] = dyn_exit
            alerts.extend(dyn_exit.get("alerts") or [])
        v33_analysis = compute_holding_v33_analysis(h, dyn_exit, regime_info, env_grade=env_grade, params=params)

        # 20cm 高弹性持仓股专属波段纪律提示（O6：浮盈≥10%自动提保本 + 高点回撤12%追踪 + 熊市禁开20cm）
        pnl_pct = safe_float(pos.get("pnl_pct"))
        if is_20cm_stock(code):
            if pnl_pct is not None and pnl_pct >= 10.0:
                alerts.append(f"20cm专属保本线已触发（当前浮盈 {pnl_pct:+.1f}%≥10%）：建议止损上移至成本+1%保本，不中途减半，以高点回撤12%追踪止盈")
            if regime_info.get("regime_key") == "bear":
                alerts.append("当前为熊市防御态：按20cm波段纪律禁开20cm高弹性新仓，已有20cm仓位严守MA20防守线")

        annos = h.get("announcements") or []
        risk_annos = [a for a in annos if a.get("tag") == "风险关注"]
        cat_annos = [a for a in annos if a.get("tag") == "重要催化"]
        if risk_annos:
            alerts.append(f"近10日含 {len(risk_annos)} 条「风险关注」公告，优先核查基本面")
        elif cat_annos:
            alerts.append(f"近10日含 {len(cat_annos)} 条「重要催化」公告，留意事件驱动延续性")

        # 板块共振提示
        c_pcts = [concept_pct_map[c] for c in (h.get("concepts") or []) if c in concept_pct_map]
        if c_pcts:
            best_c = max(c_pcts)
            if best_c >= 2.0:
                alerts.append(f"关联细分概念强势共振（最强板块 {best_c:+.2f}%）")
            elif best_c <= -2.0:
                alerts.append(f"关联细分概念走弱（最强板块 {best_c:+.2f}%），防补跌拖累")

        # 策略动作定性（严格遵循防呆原则）
        if stop_loss is not None and close is not None and close <= stop_loss:
            action_hint = "触发硬止损红线 → 纪律优先，逢反抽/直接减仓离场，严禁补仓摊平"
        elif "强反包" in regime:
            action_hint = "强阳反包试盘 → 严禁误判破位止损；次日观察能否放量站稳 MA20，回踩 MA5 不破可持有"
        elif rsi6 is not None and rsi6 >= 80.0:
            action_hint = f"短线超买（RSI6={rsi6:.1f}）→ 顺势持股但防急拉兑现，偏离 MA5 过远可分批高抛降成本"
        elif "多头趋势" in regime or "多头结构" in regime:
            if close is not None and ma10 is not None and ma20 is not None and ma20 <= close <= ma10 * 1.02:
                action_hint = "多头回踩低吸区 → 关注 MA10/MA20 缩量承接，未破位则沿趋势持有"
            else:
                action_hint = "多头趋势延续 → 沿 MA5/MA10 持股，不破关键均线不轻易下车"
        elif "趋势内回踩洗盘" in regime:
            action_hint = "回踩 MA20 关键位 → 观察缩量止跌承接，有效跌破 MA20 则果断减仓防守"
        elif "底部修复" in regime:
            action_hint = "底部修复蓄势 → 观察能否放量突破 MA20；若大盘偏弱则逢压力位做T降成本"
        else:
            if pct_chg is not None and pct_chg < 0:
                action_hint = "弱势均线压制 → 控仓观望、不左侧盲目加仓，等待放量站回 MA5/MA10 再评估"
            else:
                action_hint = "弱势震荡修复 → 仅视作反抽观察，逢上方均线压力以控仓/降成本为主"

        holding_checks.append({
            "code": code,
            "name": name,
            "action_hint": action_hint,
            "dynamic_exit": dyn_exit,
            "v33_analysis": v33_analysis,
            "eastmoney_signals": h.get("eastmoney_signals") or {},
            "alerts": alerts,
        })

    sh_above_ma10 = regime_info.get("sh_above_ma10")
    if sh_above_ma10 is False:
        reasons.append("上证已跌破MA10闸门（按纪律暂停开新仓，等站回MA10再动）")
    elif sh_above_ma10 is True:
        reasons.append("上证站稳MA10闸门上方（允许按计划低吸）")

    if regime_info["regime_key"] == "bear" and env_grade != "防守观望":
        suggested_pos = "15% ~ 30%（熊市防御半仓）"
        strategy_focus = f"【{regime_info['regime_label']}】{regime_info['rule_note']}。" + strategy_focus
    elif regime_info["regime_key"] == "bull" and env_grade == "进攻窗口":
        suggested_pos = "70% ~ 90%（牛市主升）"
        strategy_focus = f"【{regime_info['regime_label']}】{regime_info['rule_note']}。"
    elif sh_above_ma10 is False and env_grade != "防守观望":
        suggested_pos = "≤ 30%（上证破MA10停开新仓）"
        strategy_focus = "上证位于MA10下方，按回测铁律暂停开新仓，仅维护已有持仓止盈止损。"

    return {
        "model_name": "Muse·回澜 v4.0（主线趋势低吸 + 动态ATR + T+0 ETF轮动）",
        "env_score": score,
        "env_grade": env_grade,
        "market_regime": regime_info["regime_label"],
        "market_regime_key": regime_info["regime_key"],
        "market_regime_info": regime_info,
        "index_ma10_ok": sh_above_ma10,
        "suggested_total_position": suggested_pos,
        "strategy_focus": strategy_focus,
        "reasons": reasons,
        "holding_checks": holding_checks,
    }


# ---------------------------------------------------------------------------
# 模块 6：每日主线趋势低吸候选池 + 上期候选次日自动验真闭环
# ---------------------------------------------------------------------------

def fetch_tencent_qfq_kline(code: str, count: int = 45) -> pd.DataFrame | None:
    """3 级抗限流日K采集：腾讯 proxy 前复权 -> 腾讯 ifzq 前复权 -> 新浪日K兜底。"""
    sym = to_tx_symbol(code)
    tx_urls = (
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={sym},day,,,{count},qfq",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{count},qfq",
    )
    for url in tx_urls:
        try:
            r = requests.get(url, headers={"User-Agent": _CNINFO_UA}, timeout=8)
            if r.status_code != 200:
                continue
            data = r.json().get("data", {}).get(sym, {})
            rows = data.get("qfqday") or data.get("day") or []
            if not rows or len(rows) < 20:
                continue
            parsed = []
            for item in rows:
                if len(item) < 6:
                    continue
                parsed.append({
                    "date": str(item[0]),
                    "open": safe_float(item[1]),
                    "close": safe_float(item[2]),
                    "high": safe_float(item[3]),
                    "low": safe_float(item[4]),
                    "volume": safe_float(item[5]),
                })
            df = pd.DataFrame(parsed).dropna(subset=["close", "volume"])
            if len(df) >= 20:
                return df
        except Exception:
            continue

    # 第 3 级兜底：新浪财经日 K（独立域名，完全绕开腾讯 WAF）
    try:
        sina_url = (
            "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_k=/"
            f"CN_MarketDataService.getKLineData?symbol={sym}&scale=240&ma=no&datalen={count}"
        )
        r = requests.get(sina_url, headers={"User-Agent": _CNINFO_UA, "Referer": "https://finance.sina.com.cn/"}, timeout=8)
        if r.status_code == 200 and "_k=(" in r.text:
            body = r.text.split("_k=(", 1)[1].rsplit(");", 1)[0]
            rows = json.loads(body)
            parsed = [
                {
                    "date": str(x["day"]),
                    "open": safe_float(x.get("open")),
                    "close": safe_float(x.get("close")),
                    "high": safe_float(x.get("high")),
                    "low": safe_float(x.get("low")),
                    "volume": safe_float(x.get("volume")),
                }
                for x in rows
                if isinstance(x, dict) and x.get("day")
            ]
            df = pd.DataFrame(parsed).dropna(subset=["close", "volume"])
            if len(df) >= 20:
                return df
    except Exception:
        pass
    return None


def verify_prev_candidates(
    output_dir: Path,
    trade_date: str,
    offset: int = 1,
) -> dict[str, Any] | None:
    """
    自动查找历史第 offset 个交易日报告中的候选池（offset=1 为 T+1 次日验真，offset=3 为 T+3 波段验真），
    拉取腾讯最新行情做触发验真与胜率统计。
    """
    if not output_dir.exists() or offset < 1:
        return None

    matched_reports: list[tuple[str, dict[str, Any]]] = []
    for fp in sorted(output_dir.glob("muse_report_*.json"), reverse=True):
        stem_date = fp.stem.replace("muse_report_", "")
        if not (len(stem_date) == 8 and stem_date.isdigit() and stem_date < trade_date):
            continue
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        prev_items = ((data.get("candidates") or {}).get("items")) or []
        if prev_items:
            matched_reports.append((stem_date, data))
            if len(matched_reports) >= offset:
                break

    if len(matched_reports) < offset:
        return None

    prev_date, prev_payload = matched_reports[offset - 1]

    prev_items = (prev_payload.get("candidates") or {}).get("items") or []
    prev_env = ((prev_payload.get("strategy") or {}).get("env_grade")) or "未知"
    symbols = [to_tx_symbol(str(x["code"])) for x in prev_items if x.get("code")]
    try:
        quotes = fetch_tencent_quotes(symbols)
    except Exception:
        quotes = {}

    reviewed: list[dict[str, Any]] = []
    pcts: list[float] = []
    up_cnt = 0
    triggered_cnt = 0
    tp_hit_cnt = 0
    stop_hit_cnt = 0

    for item in prev_items:
        code = str(item.get("code", "")).zfill(6)
        name = str(item.get("name", code))
        sym = to_tx_symbol(code)
        q = quotes.get(sym)
        prev_close = safe_float(item.get("close"))
        entry_high = safe_float(item.get("entry_high"))
        stop_ref = safe_float(item.get("stop_loss_ref"))
        tp1_ref = safe_float(item.get("take_profit_1"))

        if not q or q.get("close") is None:
            reviewed.append({
                "code": code,
                "name": name,
                "board": item.get("board", ""),
                "prev_close": prev_close,
                "today_close": None,
                "t1_pct": None,
                "tp_hit": False,
                "trigger_status": "行情暂缺",
            })
            continue

        today_close = safe_float(q.get("close"))
        today_low = safe_float(q.get("low")) or today_close
        today_high = safe_float(q.get("high")) or today_close
        t1_pct = (
            round((today_close - prev_close) / prev_close * 100.0, 2)
            if (today_close is not None and prev_close and prev_close > 0)
            else safe_float(q.get("pct_chg"))
        )

        if t1_pct is not None:
            pcts.append(t1_pct)
            if t1_pct > 0:
                up_cnt += 1

        tp_hit = bool(tp1_ref is not None and today_high is not None and today_high >= tp1_ref)
        if stop_ref is not None and today_close is not None and today_close <= stop_ref:
            status = "跌破参考止损（证伪）"
            stop_hit_cnt += 1
        elif tp_hit:
            tp_hit_cnt += 1
            if entry_high is not None and today_low is not None and today_low <= entry_high:
                triggered_cnt += 1
                status = "低吸触发且达第一止盈（可减仓锁利）"
            else:
                status = "达第一止盈目标（强势拉升）"
        elif entry_high is not None and today_low is not None and today_low <= entry_high:
            triggered_cnt += 1
            if t1_pct is not None and t1_pct >= 1.5:
                status = "触发低吸且走强"
            elif t1_pct is not None and t1_pct >= 0:
                status = "触发低吸承接收红"
            else:
                status = "触发低吸震荡（未破止损）"
        else:
            if t1_pct is not None and t1_pct >= 2.0:
                status = "直接高开走强（未给低吸）"
            else:
                status = "高位震荡（未触及低吸区）"

        reviewed.append({
            "code": code,
            "name": name,
            "board": item.get("board", ""),
            "prev_close": prev_close,
            "today_close": today_close,
            "today_low": today_low,
            "today_high": today_high,
            "t1_pct": t1_pct,
            "tp_hit": tp_hit,
            "trigger_status": status,
        })

    valid_n = len(pcts)
    best = max((x for x in reviewed if x.get("t1_pct") is not None), key=lambda x: x["t1_pct"], default=None)
    worst = min((x for x in reviewed if x.get("t1_pct") is not None), key=lambda x: x["t1_pct"], default=None)

    return {
        "prev_date": prev_date,
        "prev_env_grade": prev_env,
        "total": len(prev_items),
        "valid_count": valid_n,
        "up_count": up_cnt,
        "win_rate_pct": round(up_cnt / valid_n * 100.0, 1) if valid_n else None,
        "avg_pct": round(sum(pcts) / valid_n, 2) if valid_n else None,
        "triggered_count": triggered_cnt,
        "tp_hit_count": tp_hit_cnt,
        "stop_hit_count": stop_hit_cnt,
        "best_stock": f"{best['name']}({best['t1_pct']:+.2f}%)" if best else None,
        "worst_stock": f"{worst['name']}({worst['t1_pct']:+.2f}%)" if worst else None,
        "items": reviewed,
    }


def fetch_sina_active_pool(limit: int = 80, sort: str = "amount", pages: int = 1) -> list[dict[str, Any]]:
    """直连新浪行情中心获取全市场活跃A股（支持多页与按 amount/changepercent 排序，抗东财 push2 限流）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, max(1, int(pages)) + 1):
        url = (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"Market_Center.getHQNodeData?page={page}&num={limit}&sort={sort}&asc=0&node=hs_a"
        )
        try:
            r = requests.get(
                url,
                headers={"User-Agent": _CNINFO_UA, "Referer": "https://finance.sina.com.cn/"},
                timeout=10,
            )
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list):
                continue
            for item in rows:
                code = str(item.get("code") or "").zfill(6)
                name = str(item.get("name") or "").strip()
                pct = safe_float(item.get("changepercent"))
                amt = safe_float(item.get("amount")) or 0.0
                price = safe_float(item.get("trade"))
                if not code or not name or pct is None or code in seen:
                    continue
                seen.add(code)
                out.append({
                    "code": code,
                    "name": name,
                    "pct_chg": round(pct, 2),
                    "amount_yi": round(amt / 1e8, 2),
                    "price": price,
                })
        except Exception:
            continue
    return out


_DEFAULT_SEASONAL_CALENDAR: list[dict[str, Any]] = [
    {
        "months": [1, 2],
        "phase": "春季躁动（流动性充裕+业绩真空期）",
        "keywords": ["AI", "人工智能", "算力", "机器人", "半导体", "芯片", "科技", "软件", "通信", "计算机", "电子", "农业", "农林牧渔", "种业", "预增"],
        "tip": "全年较易出趋势主升窗口，适合积极做主线低吸，2月下旬注意风格切换",
    },
    {
        "months": [3],
        "phase": "两会政策窗口",
        "keywords": ["新质生产力", "消费", "基建", "建筑", "建材", "军工", "国防", "医药", "生物", "医疗", "高端制造"],
        "tip": "利好兑现前做预期，会议期间严防兑现回落，控制仓位",
    },
    {
        "months": [4],
        "phase": "财报季排雷月（年报+一季报）",
        "keywords": ["高股息", "红利", "银行", "煤炭", "石油", "公用事业", "电力", "出海", "家电", "保险", "白酒", "绩优"],
        "tip": "严避无业绩小微纯题材股，坚守MA60+巨潮公告排雷，绩优容量核心胜率偏高",
    },
    {
        "months": [5, 6],
        "phase": "五穷六绝（业绩真空+存量博弈）",
        "keywords": ["电力", "公用事业", "水电", "火电", "核电", "绿电", "电网", "特高压", "燃气", "水务", "家电", "空调", "啤酒", "饮料", "旅游", "中报"],
        "tip": "赚钱效应偏弱，5月降预期控仓、6月防低胜率磨人，只做缩量低吸不追高",
    },
    {
        "months": [7, 8],
        "phase": "中报业绩浪+暑期行情",
        "keywords": ["光模块", "CPO", "算力", "通信", "半导体", "芯片", "电子", "消费电子", "新能源", "锂电", "储能", "光伏", "军工", "国防", "中报", "业绩"],
        "tip": "7月为全年黄金胜率窗口，重点结合巨潮业绩预告/快报催化做右侧趋势",
    },
    {
        "months": [9, 10],
        "phase": "金九银十+三季报窗口",
        "keywords": ["消费电子", "华为", "苹果", "汽车", "新能源车", "半导体", "政策", "券商", "金融", "三季报"],
        "tip": "节前常有避险缩量，10月出手偏少，节后防范高开假突破",
    },
    {
        "months": [11, 12],
        "phase": "跨年行情+机构调仓结账",
        "keywords": ["高股息", "红利", "银行", "公用事业", "煤炭", "跨年", "消费", "食品", "零售", "算力", "AI", "并购", "重组"],
        "tip": "11月下旬~12月中旬公募排名博弈，高位抱团股易剧烈震荡，主动收紧仓位与止盈",
    },
]


def get_seasonal_profile(trade_date: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """根据交易日期获取当月 A 股日历节奏、高频主题关键词与风控提示。"""
    digits = "".join(ch for ch in str(trade_date or "") if ch.isdigit())
    month = int(digits[4:6]) if len(digits) >= 6 else dt.date.today().month
    c = cfg or {}
    enabled = bool(c.get("seasonal_enabled", True))
    bonus = int(c.get("seasonal_theme_bonus", 6)) if enabled else 0
    caution_months = set(int(x) for x in (c.get("seasonal_caution_months") or [3, 5, 10, 11, 12]))
    calendar = c.get("seasonal_calendar") or _DEFAULT_SEASONAL_CALENDAR
    for item in calendar:
        if month in (item.get("months") or []):
            return {
                "enabled": enabled,
                "month": month,
                "phase": str(item.get("phase") or ""),
                "keywords": list(item.get("keywords") or []),
                "tip": str(item.get("tip") or ""),
                "bonus": bonus,
                "is_caution_month": month in caution_months,
            }
    return {
        "enabled": enabled,
        "month": month,
        "phase": "",
        "keywords": [],
        "tip": "",
        "bonus": 0,
        "is_caution_month": month in caution_months,
    }


def match_seasonal_theme(
    board: str,
    name: str,
    profile: dict[str, Any] | None,
    extra_text: str = "",
) -> list[str]:
    """检查标的所属板块/行业/名称是否契合当月高频主线主题，返回命中的关键词列表。"""
    if not profile or not profile.get("enabled"):
        return []
    haystack = f"{board or ''} {name or ''} {extra_text or ''}".upper()
    matched: list[str] = []
    for kw in (profile.get("keywords") or []):
        k = str(kw).strip()
        if k and k.upper() in haystack and k not in matched:
            matched.append(k)
    return matched


def screen_mainline_candidates(
    concepts: dict[str, Any],
    strategy: dict[str, Any],
    holdings_cfg: list[dict[str, Any]],
    trade_date: str,
    limit: int | None = None,
    params: dict[str, Any] | None = None,
    lhb: dict[str, Any] | None = None,
    ladder: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    每日「主线趋势低吸」自动初筛候选池（Top 5~8）：
    参数由 strategy_params.json 驱动，支持基于验真台账的长期因子归因优化。
    主源：东财前 3 强主线概念成分股；东财 push2 限流时自动切换「新浪全市场成交前400活跃回踩池 + 涨停热点行业匹配 + 龙虎榜净买主力池」。
    """
    cfg = params or load_strategy_params(BASE_DIR)
    eff_limit = int(limit if limit is not None else cfg.get("candidate_limit", 8))
    min_amount_yi = float(cfg.get("min_amount_yi", 3.0))
    max_rsi6 = float(cfg.get("max_rsi6", 80.0))
    max_pct_10cm = float(cfg.get("max_pct_10cm", 8.5))
    max_pct_20cm = float(cfg.get("max_pct_20cm", 12.0))
    min_pct_10cm = float(cfg.get("min_pct_10cm", -3.5))
    min_pct_20cm = float(cfg.get("min_pct_20cm", -4.5))
    min_ma20_ratio = float(cfg.get("min_ma20_ratio", 0.99))
    require_multi_ma = bool(cfg.get("require_multi_ma", False))
    require_stock_ma60 = bool(cfg.get("require_stock_ma60", False))
    require_ma60_up = bool(cfg.get("require_ma60_up", False))
    require_pullback_day = bool(cfg.get("require_pullback_day", False))
    max_pullback_pct = float(cfg.get("max_pullback_pct", 0.0))
    max_dist_ma5_pct = float(cfg.get("max_dist_ma5_pct", 99.0))
    max_vol_ratio_5d = float(cfg.get("max_vol_ratio_5d", 99.0))
    env_grade = str((strategy or {}).get("env_grade") or "结构震荡")
    regime_info = (strategy or {}).get("market_regime_info") or classify_market_regime(None, cfg)
    index_ma10_ok = (strategy or {}).get("index_ma10_ok")
    if env_grade == "防守观望":
        env_warning = "当前为防守观望期，以下候选池仅作次日验证与观察跟踪，不建议开新仓！"
    elif index_ma10_ok is False:
        env_warning = "上证指数已跌破 MA10 闸门，按 v3.2.0 纪律暂停开新仓，以下候选池仅作观察与次日验真！"
    else:
        env_warning = ""
    seasonal_profile = get_seasonal_profile(trade_date, cfg)
    out: dict[str, Any] = {
        "env_grade": env_grade,
        "env_warning": env_warning,
        "seasonal": seasonal_profile,
        "source_boards": [],
        "excluded_by_anno": 0,
        "items": [],
        "eastmoney_picks": [],
        "errors": [],
    }

    held_codes = {str(h.get("code", "")).zfill(6) for h in holdings_cfg if h.get("code")}
    top_boards = [
        b["name"] for b in (concepts.get("top_concepts") or [])
        if b.get("name") and not is_noise_concept(str(b["name"]))
    ][:3]
    out["source_boards"] = top_boards

    pool: dict[str, dict[str, Any]] = {}
    for rank, bname in enumerate(top_boards):
        try:
            cons = ak.stock_board_concept_cons_em(symbol=bname)
            if cons is None or cons.empty:
                continue
            c_code = pick_col(cons, ["代码"])
            c_name = pick_col(cons, ["名称"])
            c_pct = pick_col(cons, ["涨跌幅"])
            c_amt = pick_col(cons, ["成交额"])
            c_price = pick_col(cons, ["最新价"])
            if not (c_code and c_name and c_pct and c_amt):
                continue

            for _, crow in cons.iterrows():
                code = str(crow[c_code]).zfill(6)
                cname = str(crow[c_name]).strip()
                if not is_tradable_code(code, cfg):
                    continue
                if any(bad in cname.upper() for bad in ("ST", "退")):
                    continue
                amt_yuan = safe_float(crow.get(c_amt)) or 0.0
                amt_yi = round(amt_yuan / 1e8, 2)
                if amt_yi < min_amount_yi:
                    continue
                pct = safe_float(crow.get(c_pct))
                if pct is None:
                    continue
                # 不追涨停高潮，且在 require_pullback_day 启用时前置过滤收阴回踩标的，避免浪费 K 线拉取名额
                max_pct = max_pct_20cm if is_20cm_stock(code) else max_pct_10cm
                min_pct = min_pct_20cm if is_20cm_stock(code) else min_pct_10cm
                eff_max_pct = min(max_pct, max_pullback_pct) if require_pullback_day else max_pct
                if not (min_pct <= pct <= eff_max_pct):
                    continue

                if code not in pool or amt_yi > pool[code]["amount_yi"]:
                    pool[code] = {
                        "code": code,
                        "name": cname,
                        "board": bname,
                        "board_rank": rank,
                        "pct_chg": round(pct, 2),
                        "amount_yi": amt_yi,
                        "price": safe_float(crow.get(c_price)),
                        "is_held": code in held_codes,
                    }
            time.sleep(0.15)
        except Exception as exc:
            out["errors"].append(f"候选池概念[{bname}]成分股拉取失败: {type(exc).__name__}")

    # 兜底/补充：若东财概念限流导致主池不足 12 只，自动切换/补充「新浪全市场成交前240活跃回踩池 + 龙虎榜」（全免东财 push2）
    if len(pool) < 12:
        fallback_sources: list[str] = list(out.get("source_boards") or [])
        lhb_top = (lhb or {}).get("top_net_buy") or []
        if lhb_top:
            lhb_syms = [to_tx_symbol(str(x["code"])) for x in lhb_top if x.get("code")]
            try:
                lhb_q = fetch_tencent_quotes(lhb_syms)
            except Exception:
                lhb_q = {}
            lhb_added = 0
            for item in lhb_top:
                code = str(item.get("code") or "").zfill(6)
                cname = str(item.get("name") or code).strip()
                if not is_tradable_code(code, cfg) or any(b in cname.upper() for b in ("ST", "退")):
                    continue
                q = lhb_q.get(to_tx_symbol(code)) or {}
                pct = safe_float(q.get("pct_chg"))
                if pct is None:
                    pct = safe_float(item.get("pct_chg"))
                amt_yi = safe_float(q.get("amount_yi")) or 10.0
                max_pct = max_pct_20cm if is_20cm_stock(code) else max_pct_10cm
                min_pct = min_pct_20cm if is_20cm_stock(code) else min_pct_10cm
                eff_max_pct = min(max_pct, max_pullback_pct) if require_pullback_day else max_pct
                if pct is None or not (min_pct <= pct <= eff_max_pct) or amt_yi < min_amount_yi:
                    continue
                if code not in pool:
                    pool[code] = {
                        "code": code,
                        "name": cname,
                        "board": "龙虎榜低吸主力",
                        "board_rank": 0,
                        "pct_chg": round(pct, 2),
                        "amount_yi": round(amt_yi, 2),
                        "price": safe_float(q.get("close")),
                        "is_held": code in held_codes,
                    }
                    lhb_added += 1
            if lhb_added > 0 and "龙虎榜低吸主力" not in fallback_sources:
                fallback_sources.append("龙虎榜低吸主力")

        # 读取本地行业缓存 + 当日涨停集中度 Top3 行业，用于东财限流时精准提权主线行业回调股
        ind_cache: dict[str, str] = {}
        ind_cache_path = BASE_DIR / "output" / "cache" / "stock_industry_cache.json"
        if ind_cache_path.exists():
            try:
                raw_ic = json.loads(ind_cache_path.read_text(encoding="utf-8"))
                if isinstance(raw_ic, dict):
                    ind_cache = {str(k).zfill(6): str(v or "") for k, v in raw_ic.items()}
            except Exception:
                ind_cache = {}

        hot_inds = [
            str(x.get("industry") or "").replace("Ⅱ", "").replace("Ⅲ", "").strip()
            for x in ((ladder or {}).get("hot_industries") or [])[:3]
            if x.get("industry")
        ]

        def _match_hot_ind(stock_code: str, stock_name: str) -> str:
            if not hot_inds:
                return ""
            s_ind = ind_cache.get(stock_code, "")
            hay = f"{s_ind} {stock_name}".upper()
            for hi in hot_inds:
                key = hi[:2].upper()
                if key and (key in hay or (s_ind and s_ind[:2].upper() in hi.upper())):
                    return hi
            return ""

        # 拉取新浪全市场成交额前 400 只活跃股（5页），前置筛出当日收阴回踩容量核心（免东财 push2）
        sina_amt_rows = fetch_sina_active_pool(limit=80, sort="amount", pages=5)
        if sina_amt_rows:
            if "全市场成交容量回踩池(Top400)" not in fallback_sources:
                fallback_sources.append("全市场成交容量回踩池(Top400)")
            hot_ind_hits = 0
            for sr in sina_amt_rows:
                code = sr["code"]
                cname = sr["name"]
                if not is_tradable_code(code, cfg) or any(b in cname.upper() for b in ("ST", "退")):
                    continue
                pct = sr["pct_chg"]
                amt_yi = sr["amount_yi"]
                max_pct = max_pct_20cm if is_20cm_stock(code) else max_pct_10cm
                min_pct = min_pct_20cm if is_20cm_stock(code) else min_pct_10cm
                eff_max_pct = min(max_pct, max_pullback_pct) if require_pullback_day else max_pct
                if not (min_pct <= pct <= eff_max_pct) or amt_yi < min_amount_yi:
                    continue
                matched_hi = _match_hot_ind(code, cname)
                if matched_hi:
                    hot_ind_hits += 1
                if code not in pool:
                    pool[code] = {
                        "code": code,
                        "name": cname,
                        "board": f"热点行业[{matched_hi}]" if matched_hi else "容量活跃核心",
                        "board_rank": 0 if matched_hi else 1,
                        "pct_chg": pct,
                        "amount_yi": amt_yi,
                        "price": sr.get("price"),
                        "is_held": code in held_codes,
                    }
            if hot_ind_hits > 0 and "涨停热点行业回踩兜底" not in fallback_sources:
                fallback_sources.insert(0, "涨停热点行业回踩兜底")

        # 若未开启阴线回踩约束，才补充涨幅榜强势中军
        if not require_pullback_day:
            sina_str_rows = fetch_sina_active_pool(limit=80, sort="changepercent", pages=1)
            if sina_str_rows:
                if "强势趋势中军" not in fallback_sources:
                    fallback_sources.append("强势趋势中军")
                for sr in sina_str_rows:
                    code = sr["code"]
                    cname = sr["name"]
                    if not is_tradable_code(code, cfg) or any(b in cname.upper() for b in ("ST", "退")):
                        continue
                    pct = sr["pct_chg"]
                    amt_yi = sr["amount_yi"]
                    max_pct = max_pct_20cm if is_20cm_stock(code) else max_pct_10cm
                    if not (1.5 <= pct <= max_pct) or amt_yi < max(min_amount_yi, 5.0):
                        continue
                    if code not in pool:
                        pool[code] = {
                            "code": code,
                            "name": cname,
                            "board": "强势趋势中军",
                            "board_rank": 1,
                            "pct_chg": pct,
                            "amount_yi": amt_yi,
                            "price": sr.get("price"),
                            "is_held": code in held_codes,
                        }
        if fallback_sources:
            out["source_boards"] = fallback_sources

    if not pool:
        out["scanned_count"] = 0
        return out

    # 按来源分组均匀抽取预筛名单（最多 80 只，优先热点行业/龙虎榜），并发拉取腾讯 80 日前复权 K 线
    by_board: dict[str, list[dict[str, Any]]] = {}
    for cand in pool.values():
        by_board.setdefault(cand["board"], []).append(cand)
    pre_list: list[dict[str, Any]] = []
    max_pre = 80
    per_board_pre = max(16, max_pre // max(1, len(by_board)))
    ordered_boards = sorted(by_board.items(), key=lambda kv: min(x["board_rank"] for x in kv[1]))
    for _, b_items in ordered_boards:
        b_items.sort(key=lambda x: x["amount_yi"], reverse=True)
        pre_list.extend(b_items[:per_board_pre])
    pre_list = pre_list[:max_pre]
    out["scanned_count"] = len(pre_list)
    scored: list[dict[str, Any]] = []

    from concurrent.futures import ThreadPoolExecutor

    kline_map: dict[str, pd.DataFrame | None] = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(fetch_tencent_qfq_kline, c["code"], 80): c["code"] for c in pre_list}
        for fut, code_k in futs.items():
            try:
                kline_map[code_k] = fut.result()
            except Exception:
                kline_map[code_k] = None

    for cand in pre_list:
        df = kline_map.get(cand["code"])
        if df is None or len(df) < 20:
            continue

        closes = df["close"].astype(float)
        vols = df["volume"].astype(float)
        close = float(closes.iloc[-1])
        ma5 = float(closes.tail(5).mean())
        ma10 = float(closes.tail(10).mean())
        ma20 = float(closes.tail(20).mean())
        ma60_series = closes.rolling(60).mean()
        ma60 = float(ma60_series.iloc[-1]) if len(closes) >= 60 and not np.isnan(ma60_series.iloc[-1]) else None
        ma60_prev10 = float(ma60_series.iloc[-11]) if len(closes) >= 70 and not np.isnan(ma60_series.iloc[-11]) else None

        # 计算 ATR14（供 v3.3.0 分板波动率自适应止损使用）
        atr14 = None
        if {"high", "low", "close"}.issubset(df.columns) and len(df) >= 15:
            highs = df["high"].astype(float)
            lows = df["low"].astype(float)
            prev_c_s = closes.shift(1)
            tr_s = pd.concat(
                [(highs - lows), (highs - prev_c_s).abs(), (lows - prev_c_s).abs()],
                axis=1,
            ).max(axis=1)
            atr_val = tr_s.rolling(14).mean().iloc[-1]
            if not np.isnan(atr_val) and float(atr_val) > 0:
                atr14 = round(float(atr_val), 3)

        # 可选开关：谨慎月屏蔽 20cm（默认关闭，保持标准 V4_01）
        dcfg = cfg.get("dynamic_exit") or {}
        if bool(dcfg.get("no_20cm_in_caution", False)) and seasonal_profile.get("is_caution_month") and is_20cm_stock(cand["code"]):
            continue

        # 必须站稳 MA20 多头结构
        if close < ma20 * min_ma20_ratio:
            continue
        if require_multi_ma and not (ma5 >= ma10 >= ma20):
            continue
        if require_stock_ma60 and (ma60 is None or close < ma60):
            continue
        if require_ma60_up and (ma60 is None or ma60_prev10 is None or ma60 <= ma60_prev10):
            continue

        # 计算 RSI6（拒绝高位超买）
        delta = closes.diff()
        gain = delta.clip(lower=0.0).rolling(6).mean()
        loss = (-delta.clip(upper=0.0)).rolling(6).mean()
        rs6 = gain.iloc[-1] / loss.iloc[-1] if (loss.iloc[-1] and loss.iloc[-1] > 0) else 99.0
        rsi6 = round(100.0 - 100.0 / (1.0 + rs6), 1)
        if rsi6 >= max_rsi6:
            continue

        prev5_vol = float(vols.iloc[-6:-1].mean()) if len(vols) >= 6 else float(vols.mean())
        vol_ratio = round(float(vols.iloc[-1]) / prev5_vol, 2) if prev5_vol > 0 else 1.0
        if vol_ratio > max_vol_ratio_5d:
            continue

        dist_ma5 = (close - ma5) / ma5 * 100.0
        dist_ma10 = (close - ma10) / ma10 * 100.0
        if dist_ma5 > max_dist_ma5_pct:
            continue
        if require_pullback_day and cand["pct_chg"] > max_pullback_pct:
            continue

        score = 0
        tags: list[str] = []
        if -2.0 <= dist_ma5 <= 3.5 or -2.0 <= dist_ma10 <= 3.0:
            score += 35
            tags.append("贴近MA5/MA10低吸区")
        elif close >= ma5:
            score += 15
            tags.append("沿MA5强势运行")

        if ma5 >= ma10 >= ma20:
            score += 20
            tags.append("均线多头排列")
        else:
            score += 8
            tags.append("站稳MA20")

        if 0.7 <= vol_ratio <= 2.2:
            score += 15
            tags.append(f"量能健康({vol_ratio:.1f}倍)")

        if cand["amount_yi"] >= 10.0:
            score += 15
            tags.append(f"容量核心({cand['amount_yi']:.1f}亿)")
        elif cand["amount_yi"] >= 5.0:
            score += 8

        score += max(0, 15 - cand["board_rank"] * 5)

        seasonal_hits = match_seasonal_theme(cand["board"], cand["name"], seasonal_profile)
        seasonal_hit = bool(seasonal_hits)
        if seasonal_hit and seasonal_profile.get("bonus", 0) > 0:
            score += int(seasonal_profile["bonus"])
            tags.append(f"契合{seasonal_profile['month']}月主题({seasonal_hits[0]})")

        # 计算 v3.3.0 (V4_01) 完整动态交易计划：低吸区 + 分板ATR止损 + 1R保本触发 + 第一止盈 + 条件式时间止损 + 6.5万口径手数
        is_caution = bool(seasonal_profile.get("is_caution_month"))
        plan = compute_dynamic_trade_plan(
            code=cand["code"],
            close=close,
            ma5=ma5,
            ma10=ma10,
            ma20=ma20,
            atr14=atr14,
            regime_info=regime_info,
            params=cfg,
            is_caution_month=is_caution,
            env_grade=env_grade,
            index_ma10_ok=index_ma10_ok,
        )

        scored.append({
            "code": cand["code"],
            "name": cand["name"],
            "board": cand["board"],
            "is_held": cand["is_held"],
            "score": score,
            "market_regime": regime_info.get("regime_label", "结构震荡"),
            "seasonal_theme_hit": seasonal_hit,
            "seasonal_theme_matched": "/".join(seasonal_hits[:2]),
            "close": round(close, 2),
            "pct_chg": cand["pct_chg"],
            "amount_yi": cand["amount_yi"],
            "ma5": round(ma5, 2),
            "ma10": round(ma10, 2),
            "ma20": round(ma20, 2),
            "atr14": round(atr14, 2) if atr14 is not None else None,
            "rsi6": rsi6,
            "vol_ratio_5d": vol_ratio,
            "entry_low": plan["entry_low"],
            "entry_high": plan["entry_high"],
            "entry_zone": plan["entry_zone"],
            "stop_loss_ref": plan["stop_loss_ref"],
            "stop_formula_note": plan["stop_formula_note"],
            "breakeven_trigger": plan["breakeven_trigger"],
            "breakeven_stop": plan["breakeven_stop"],
            "take_profit_1": plan["take_profit_1"],
            "risk_pct": plan["risk_pct"],
            "reward_pct": plan["reward_pct"],
            "rr_ratio": plan["rr_ratio"],
            "trailing_rule": plan["trailing_rule"],
            "max_pos_hint": plan["max_pos_hint"],
            "suggested_shares": plan["suggested_shares"],
            "suggested_amount_yuan": plan["suggested_amount_yuan"],
            "order_hint": plan["order_hint"],
            "reason": " + ".join(tags[:3]),
            "anno_note": "近10日无风险公告",
            "eastmoney_signals": compute_eastmoney_kline_signals(
                kline_map.get(cand["code"]), amount_yi=cand["amount_yi"]
            ),
        })

    scored.sort(key=lambda x: (x["score"], x["amount_yi"]), reverse=True)

    # 巨潮官方公告排雷 + 单一来源/板块上限控制（每类最多 3 只，防止单一行业扎堆）
    max_per_board = int(cfg.get("max_per_board", 3))
    board_counts: dict[str, int] = {}
    final_items: list[dict[str, Any]] = []
    for item in scored:
        b = item["board"]
        if board_counts.get(b, 0) >= max_per_board:
            continue
        annos = fetch_cninfo_announcements(item["code"], trade_date, days=10, limit=5)
        if any(a.get("tag") == "风险关注" for a in annos):
            out["excluded_by_anno"] += 1
            continue
        if any(a.get("tag") == "重要催化" for a in annos):
            item["anno_note"] = "含重要催化公告"
        final_items.append(item)
        board_counts[b] = board_counts.get(b, 0) + 1
        if len(final_items) >= eff_limit:
            break

    out["items"] = final_items
    out["eastmoney_picks"] = screen_eastmoney_pool(
        kline_map, {c["code"]: c for c in pre_list}, limit=12
    )
    return out


def scan_market_active_eastmoney_picks(
    trade_date: str,
    strategy: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    extra_picks: list[dict[str, Any]] | None = None,
    max_pool: int = 300,
    max_picks: int = 12,
) -> dict[str, Any]:
    """扫描全市场成交额 Top 300 活跃股并合并自选/候选池，生成东财精选启动池与模拟盘挂单。"""
    cfg = params or load_strategy_params(BASE_DIR)
    pe_cfg = cfg.get("paper_eastmoney") or {}
    max_orders = int(pe_cfg.get("max_orders") or 5)
    reg_info = (strategy or {}).get("market_regime_info") or classify_market_regime(None, cfg)
    env_grade = str((strategy or {}).get("env_grade") or "结构震荡")
    index_ma10_ok = (strategy or {}).get("index_ma10_ok", True)
    seas = get_seasonal_profile(trade_date, cfg)
    is_caution = bool(seas.get("is_caution_month", False))

    pool_rows = fetch_sina_active_pool(limit=max_pool)
    active_meta: dict[str, dict[str, Any]] = {}
    for sr in pool_rows:
        code = str(sr.get("code") or "").zfill(6)
        cname = str(sr.get("name") or "")
        if not is_tradable_code(code, cfg) or "ST" in cname.upper():
            continue
        amt_yi = safe_float(sr.get("amount_yi")) or 0.0
        if amt_yi < 1.5:
            continue
        active_meta[code] = {
            "code": code,
            "name": cname,
            "board": "全市场活跃",
            "pct_chg": safe_float(sr.get("pct_chg")) or 0.0,
            "amount_yi": amt_yi,
        }

    kline_map: dict[str, pd.DataFrame | None] = {}
    if active_meta:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = {ex.submit(fetch_tencent_qfq_kline, code, 65): code for code in active_meta}
            for fut, code_k in futs.items():
                try:
                    kline_map[code_k] = fut.result()
                except Exception:
                    kline_map[code_k] = None

    market_picks = screen_eastmoney_pool(kline_map, active_meta, limit=60)
    merged_map: dict[str, dict[str, Any]] = {}
    for item in (market_picks + (extra_picks or [])):
        c_code = str(item.get("code") or "").zfill(6)
        if not c_code:
            continue
        if c_code not in merged_map or float(item.get("score") or 0.0) > float(merged_map[c_code].get("score") or 0.0):
            merged_map[c_code] = item

    all_hits = list(merged_map.values())
    all_hits.sort(
        key=lambda x: (
            bool(x.get("passed_indicator_filter", True)),
            float(x.get("score") or 0.0),
            x.get("screener_type") == "20日突破",
            float(x.get("amount_yi") or 0.0),
        ),
        reverse=True,
    )

    # 筛选通过主副图二次打分过滤的标的，生成模拟盘动态交易计划挂单
    trade_orders: list[dict[str, Any]] = []
    for p in all_hits:
        if not p.get("passed_indicator_filter", True):
            continue
        close = float(p.get("close") or 0.0)
        if close <= 0:
            continue
        plan = compute_dynamic_trade_plan(
            code=p["code"],
            close=close,
            ma5=float(p.get("ma5") or close),
            ma10=float(p.get("ma10") or close),
            ma20=float(p.get("ma20") or close),
            atr14=p.get("atr14"),
            regime_info=reg_info,
            params=cfg,
            is_caution_month=is_caution,
            env_grade=env_grade,
            index_ma10_ok=index_ma10_ok,
        )
        trade_orders.append({
            "code": p["code"],
            "name": p["name"],
            "board": p.get("board") or p.get("screener_type") or "东财精选",
            "close": round(close, 2),
            "pct_chg": round(float(p.get("pct_chg") or 0.0), 2),
            "amount_yi": round(float(p.get("amount_yi") or 0.0), 2),
            "entry_low": plan["entry_low"],
            "entry_high": plan["entry_high"],
            "entry_zone": plan["entry_zone"],
            "stop_loss_ref": plan["stop_loss_ref"],
            "breakeven_trigger": plan["breakeven_trigger"],
            "breakeven_stop": plan["breakeven_stop"],
            "take_profit_1": plan["take_profit_1"],
            "rr_ratio": plan["rr_ratio"],
            "order_hint": plan["order_hint"],
            "screener_type": p.get("screener_type", ""),
            "filter_reason": p.get("filter_reason", ""),
            "signal_source": "eastmoney",
            "bypass_regime_gate": pe_cfg.get("enabled") is True and pe_cfg.get("respect_regime_gate") is False,
        })
        if len(trade_orders) >= max_orders:
            break

    return {
        "scanned_market_count": len(active_meta),
        "total_hits": len(all_hits),
        "picks": all_hits[:max_picks],
        "trade_orders": trade_orders,
    }


def compute_etf_overlay_plan(
    trade_date: str,
    params: dict[str, Any] | None = None,
    available_cash: float | None = None,
) -> dict[str, Any]:
    """
    Muse·回澜 v4.0 副核：T+0 五宝（黄金/纳指/标普500/恒生/中概互联）闲置现金跨资产轮动计划。
    规则：严格 MA20 + MA60 斜率向上 + 20日动量 > 0，取动量第 1 名停泊 50% 闲置现金；全不达标则空仓持币。
    """
    cfg = params or load_strategy_params(BASE_DIR)
    ecfg = cfg.get("etf_overlay") or {}
    if not ecfg.get("enabled", False):
        return {"enabled": False, "target": None, "runner_up": None, "items": [], "action_summary": "未启用"}

    pool_cfg = ecfg.get("pool") or []
    idle_alloc_pct = float(ecfg.get("idle_alloc_pct", 0.50))
    min_order_yuan = float(ecfg.get("min_order_yuan", 3000.0))
    rebalance_days = int(ecfg.get("rebalance_days", 5))
    mom_days = int(ecfg.get("mom_days", 20))
    max_premium_pct = float(ecfg.get("max_premium_pct", 3.0))
    cash_park_hint = str(ecfg.get("cash_park_hint") or "剩余闲置现金建议停泊场内货币ETF(511990/511880, T+0)")
    ref_cap = float(cfg.get("reference_capital_yuan", 65000.0))
    eff_cash = float(available_cash) if available_cash is not None else ref_cap

    from concurrent.futures import ThreadPoolExecutor

    kline_map: dict[str, pd.DataFrame | None] = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(fetch_tencent_qfq_kline, str(item["code"]).zfill(6), 90): str(item["code"]).zfill(6) for item in pool_cfg if item.get("code")}
        for fut, code_k in futs.items():
            try:
                kline_map[code_k] = fut.result()
            except Exception:
                kline_map[code_k] = None

    # 兜底：若 web.ifzq.gtimg.cn 短时限流/501，自动回退到本地 etf_cache_2020_2026.json + 腾讯 qt 实时快照
    missing_codes = [c for c, df in kline_map.items() if df is None or len(df) < 70]
    if missing_codes:
        etf_cache_fp = BASE_DIR / "output" / "cache" / "etf_cache_2020_2026.json"
        if etf_cache_fp.exists():
            try:
                raw_ec = json.loads(etf_cache_fp.read_text(encoding="utf-8"))
                tx_q = fetch_tencent_quotes([to_tx_symbol(c) for c in missing_codes])
                td_iso = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:8]}" if len(trade_date) == 8 else trade_date
                for c in missing_codes:
                    rows = (raw_ec.get(c) or {}).get("rows") or []
                    if len(rows) >= 70:
                        tail = rows[-90:]
                        parsed = [
                            {"date": str(r[0]), "open": float(r[1]), "close": float(r[2]), "high": float(r[3]), "low": float(r[4]), "volume": float(r[5])}
                            for r in tail if len(r) >= 6
                        ]
                        q = tx_q.get(to_tx_symbol(c)) or {}
                        q_close = safe_float(q.get("close"))
                        if q_close and q_close > 0 and parsed and parsed[-1]["date"] < td_iso:
                            parsed.append({"date": td_iso, "open": q_close, "close": q_close, "high": q_close, "low": q_close, "volume": 0.0})
                        kline_map[c] = pd.DataFrame(parsed)
            except Exception:
                pass

    items: list[dict[str, Any]] = []
    errors: list[str] = []
    for meta in pool_cfg:
        code = str(meta.get("code") or "").zfill(6)
        name = str(meta.get("name") or code)
        cat = str(meta.get("category") or "T+0 ETF")
        is_qdii = bool(meta.get("is_qdii", False))
        df = kline_map.get(code)
        if df is None or len(df) < 70:
            errors.append(f"{name}({code}) 日K不足")
            continue
        closes = df["close"].astype(float)
        close = float(closes.iloc[-1])
        prev_c = float(closes.iloc[-2]) if len(closes) >= 2 else close
        pct_chg = round((close / prev_c - 1.0) * 100.0, 2) if prev_c > 0 else 0.0
        ma20 = float(closes.tail(20).mean())
        ma60_s = closes.rolling(60).mean()
        ma60 = float(ma60_s.iloc[-1])
        ma60_prev10 = float(ma60_s.iloc[-11]) if len(closes) >= 70 else float("nan")
        ma60_up = (not np.isnan(ma60_prev10)) and (ma60 > ma60_prev10)
        base_mom_c = float(closes.iloc[-(mom_days + 1)]) if len(closes) > mom_days else float(closes.iloc[0])
        mom20 = round((close / base_mom_c - 1.0) * 100.0, 2) if base_mom_c > 0 else 0.0

        above_ma20 = close >= ma20
        above_ma60 = close >= ma60
        qualified = above_ma20 and above_ma60 and ma60_up and (mom20 > 0)
        missing = []
        if not above_ma20:
            missing.append("破MA20")
        if not above_ma60:
            missing.append("破MA60")
        if not ma60_up:
            missing.append("MA60向下")
        if mom20 <= 0:
            missing.append("动量≤0")

        budget = eff_cash * idle_alloc_pct
        lots = int(budget // (close * 100.0)) if (close > 0 and budget >= min_order_yuan) else 0
        shares = lots * 100
        amt_yuan = round(shares * close, 2)
        items.append({
            "code": code,
            "name": name,
            "category": cat,
            "is_t0": bool(meta.get("is_t0", True)),
            "is_qdii": is_qdii,
            "alternatives": [str(a).zfill(6) for a in (meta.get("alternatives") or [])],
            "close": round(close, 3),
            "pct_chg": pct_chg,
            "ma20": round(ma20, 3),
            "ma60": round(ma60, 3),
            "ma60_up": ma60_up,
            "mom20_pct": mom20,
            "qualified": qualified,
            "status_note": "达标(MA20+MA60多头)" if qualified else ("未达标: " + "/".join(missing)),
            "suggested_shares": shares,
            "suggested_amount_yuan": amt_yuan,
            "order_hint": f"参考{lots}手({shares}份≈{amt_yuan/10000:.2f}万)" if lots >= 1 else "闲置现金不足起投线",
        })

    items.sort(key=lambda x: (x["qualified"], x["mom20_pct"]), reverse=True)
    qual_list = [x for x in items if x["qualified"]]
    target = qual_list[0] if qual_list else None
    runner_up = qual_list[1] if len(qual_list) >= 2 else None

    if target:
        alts = target.get("alternatives") or []
        alt_str = f"；同指数低溢价替代：{'/'.join(alts)}" if alts else ""
        qdii_warn = f"（下单前核对IOPV溢价率≤{max_premium_pct:.0f}%{alt_str}）" if target["is_qdii"] else f"（无QDII溢价风险{alt_str}）"
        action_summary = (
            f"停泊首选 **{target['name']}({target['code']})** [20日动量 {target['mom20_pct']:+.2f}% ｜ "
            f"现价 {target['close']:.3f} ｜ 守MA20({target['ma20']:.3f})/MA60({target['ma60']:.3f})]{qdii_warn}"
        )
    else:
        action_summary = "轮动池全部未达标（破MA20/MA60或动量≤0），明日闲置资金全部空仓退守货币ETF/现金"

    return {
        "enabled": True,
        "trade_date": trade_date,
        "name": str(ecfg.get("name") or "T+0六宝闲置现金跨资产轮动"),
        "idle_alloc_pct": idle_alloc_pct,
        "rebalance_days": rebalance_days,
        "max_premium_pct": max_premium_pct,
        "cash_park_hint": cash_park_hint,
        "available_cash_ref": round(eff_cash, 2),
        "qualified_count": len(qual_list),
        "target": target,
        "runner_up": runner_up,
        "items": items,
        "action_summary": action_summary,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 生成 Muse Space 专用 Markdown 报告
# ---------------------------------------------------------------------------

def _summarize_paper_status(
    paper: dict[str, Any],
    reg_info: dict[str, Any] | None,
    etf_ov: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reg = reg_info or {}
    etf = etf_ov or {}
    held_cnt = len(paper.get("positions") or [])
    max_pos_cap = max(1, int(reg.get("max_positions") or 3))
    max_hold_days = int(reg.get("max_hold_days") or 10)
    reg_label = str(reg.get("regime_label") or "结构震荡")
    pend_cnt = len(paper.get("pending_orders") or [])
    rem_slots = max(0, max_pos_cap - held_cnt)

    if rem_slots == 0:
        slot_summary = f"持仓 {held_cnt}/{max_pos_cap} 仓（已满额，需先卖出腾仓）"
    elif pend_cnt > 0:
        slot_summary = f"持仓 {held_cnt}/{max_pos_cap} 仓 · 明日挂单 {pend_cnt} 只（最多新开 {min(pend_cnt, rem_slots)} 仓）"
    else:
        slot_summary = f"持仓 {held_cnt}/{max_pos_cap} 仓 · 明日无新挂单"

    quiet_reason = ""
    if not (paper.get("today_events") or []):
        parts: list[str] = []
        if held_cnt >= max_pos_cap:
            parts.append(f"已满 {held_cnt}/{max_pos_cap} 仓（{reg_label}），持仓未触发止损/止盈/满{max_hold_days}日换股")
        elif held_cnt > 0:
            parts.append(f"持仓未触发止损/止盈/满{max_hold_days}日换股，昨日挂单未触及低吸价")
        else:
            parts.append("昨日挂单未触及低吸价或处于观望窗口")
        if etf.get("enabled"):
            etf_total = len(etf.get("items") or [])
            etf_qual = int(etf.get("qualified_count") or 0)
            if not etf.get("target") and etf_total > 0:
                parts.append(f"T+0 ETF {etf_qual}/{etf_total} 达标")
            elif paper.get("etf_position"):
                parts.append("T+0 ETF 维持持仓")
        quiet_reason = "今日无成交：" + "；".join(parts)

    return {
        "held_cnt": held_cnt,
        "max_pos_cap": max_pos_cap,
        "max_hold_days": max_hold_days,
        "rem_slots": rem_slots,
        "pend_cnt": pend_cnt,
        "slot_summary": slot_summary,
        "quiet_reason": quiet_reason,
    }


def render_markdown_report(payload: dict[str, Any], *, language: str = "zh") -> str:
    if language == "en":
        return locale_output.english_report(payload)[1]
    td = payload["trade_date"]
    mkt = payload["market"]
    lad = payload["ladder"]
    con = payload["concepts"]
    lhb = payload["lhb"]
    holdings = payload["holdings"]
    is_intraday = bool(payload.get("is_intraday"))
    slot_label = str(payload.get("slot_label") or "盘后复盘")
    sync_note = (payload.get("holdings_sync") or {}).get("summary_note")

    lines: list[str] = []
    if is_intraday:
        lines.append(f"# A股四维共振盘中数据包（{td} · {slot_label}）")
    else:
        lines.append(f"# A股四维共振盘后数据包（{td}）")
    lines.append("")
    if sync_note:
        lines.append(f"> **持仓同步**：{sync_note}")
        lines.append("")
    reg_trans = (payload.get("strategy") or {}).get("regime_transition") or {}
    if reg_trans.get("changed") or reg_trans.get("ma10_changed"):
        icon = "🚨" if reg_trans.get("level") == "danger" else ("⚠️" if reg_trans.get("level") == "warn" else "🔔")
        lines.append(f"> {icon} **{reg_trans.get('subject_tag', '【体制切换预警】')} {reg_trans.get('headline', '')}**")
        if reg_trans.get("action"):
            lines.append(f"> **立刻执行动作**：{reg_trans['action']}")
        lines.append("")
    lines.append("> **给 Muse Space 的分析指令**：以下为脚本拉取的精准前复权与真实行情数据。请严格按「大盘量能 → 连板与板块梯队 → 龙虎榜资金 → 个股量价」四维共振框架给出分情景操作建议（强承接突破 / 回踩不破支撑 / 弱势退潮）。严禁把浮亏当技术利空，严禁把强阳反包误判为破位止损，且所有价位必须满足 `压力位 > 现价 > 支撑位`。")
    lines.append("")

    # 模块 1
    lines.append("## 一、大盘量能与情绪周期")
    idx_parts = []
    for name, info in mkt.get("indices", {}).items():
        idx_parts.append(f"**{name}** {fmt_num(info.get('close'))} ({fmt_signed(info.get('pct_chg'), 2, '%')}, 成交{fmt_num(info.get('amount_yi'), 1, '亿')})")
    if idx_parts:
        lines.append("- 主要指数：" + " ｜ ".join(idx_parts))
    if is_intraday and mkt.get("turnover_diff_yi") is None:
        lines.append(f"- 两市成交额：**{fmt_num(mkt.get('total_turnover_yi'), 1, '亿元')}**（盘中实时累计，收盘后对比昨日）")
    else:
        lines.append(
            f"- 两市成交额：**{fmt_num(mkt.get('total_turnover_yi'), 1, '亿元')}**"
            f"（较前日 **{fmt_signed(mkt.get('turnover_diff_yi'), 1, '亿元')}**）"
        )
    br = mkt.get("breadth", {})
    if br:
        lines.append(f"- 涨跌家数：涨 **{br.get('up')}** / 跌 **{br.get('down')}** / 平 {br.get('flat')}（上涨占比 {br.get('up_ratio_pct')}%）")
    st = mkt.get("sentiment", {})
    lines.append(
        f"- 短线情绪：涨停 **{st.get('zt_count')}** 家 ｜ 跌停 **{st.get('dt_count')}** 家 ｜ "
        f"炸板 **{st.get('zb_count')}** 家（炸板率 {fmt_num(st.get('zb_rate_pct'), 1, '%')}）｜ "
        f"昨日涨停今日均溢价 **{fmt_signed(st.get('prev_zt_avg_pct'), 2, '%')}**"
    )
    lines.append(f"- 情绪周期参考：**{mkt.get('cycle_hint')}**")
    lines.append("")

    # 策略纪律与仓位闸门
    strat = payload.get("strategy") or {}
    if strat:
        lines.append(f"## 策略纪律与仓位闸门（{strat.get('model_name', '主线趋势低吸')}）")
        reg_lbl = strat.get("market_regime") or "结构震荡"
        reg_info = strat.get("market_regime_info") or {}
        ma10_ok = strat.get("index_ma10_ok")
        ma10_txt = "站稳MA10(允许开仓)" if ma10_ok is True else ("跌破MA10(停开新仓)" if ma10_ok is False else "待确认")
        b60_txt = f"｜ 宽基MA60多头占比 {reg_info.get('breadth_ma60_pct')}%" if reg_info.get("breadth_ma60_pct") is not None else ""
        lines.append(
            f"- 牛熊体制：**{reg_lbl}**（{ma10_txt}{b60_txt}）｜ "
            f"短线情绪：**{strat.get('env_grade', '结构震荡')}**（{strat.get('env_score', 0):+d}分）｜ "
            f"建议总仓位上限：**{strat.get('suggested_total_position', '30% ~ 50%')}**"
        )
        if reg_info.get("rule_note"):
            lines.append(f"- 体制执行规则：{reg_info['rule_note']}")
        lines.append(f"- 核心策略主轴：{strat.get('strategy_focus', '')}")
        if strat.get("reasons"):
            lines.append("- 择时依据：" + "；".join(strat["reasons"]))
        for chk in (strat.get("holding_checks") or []):
            lines.append(f"- 持仓纪律 **{chk.get('name')} ({chk.get('code')})**：{chk.get('action_hint')}")
            dyn_ex = chk.get("dynamic_exit") or {}
            if dyn_ex.get("summary_line"):
                lines.append(f"  - v3.3 动态出场参考：{dyn_ex['summary_line']}")
            if chk.get("alerts"):
                lines.append("  - 风控/催化提示：" + "；".join(chk["alerts"]))
        lines.append("")

    # 模块 2
    lines.append("## 二、当日涨停连板梯队 & 板块一/二/三梯队")
    lines.append(f"- 市场最高空间板：**{lad.get('max_boards')} 连板** -> " + ("、".join(lad.get("top_leaders", [])) or "无"))
    for label, info in lad.get("ladder_summary", {}).items():
        samples = "、".join(info.get("samples", [])) or "无"
        lines.append(f"- **{label}**（{info.get('count', 0)}家）：{samples}")
    if lad.get("hot_industries"):
        hot_str = " ｜ ".join(f"{x['industry']}({x['zt_count']}家, 龙头:{x['leader']})" for x in lad["hot_industries"])
        lines.append(f"- 涨停集中方向 Top6：{hot_str}")
    lines.append("")

    if con.get("top_concepts"):
        lines.append("### 当日涨幅最强概念板块 Top 8")
        for c in con["top_concepts"]:
            lines.append(
                f"- **{c['name']}** {fmt_signed(c.get('pct_chg'), 2, '%')} "
                f"(涨{c.get('up_count')}/跌{c.get('down_count')}，领涨：{c.get('leader')} {fmt_signed(c.get('leader_pct'), 2, '%')})"
            )
        lines.append("")

    if con.get("holding_concepts"):
        lines.append("### 持仓股关联细分概念梯队拆解")
        for hc in con["holding_concepts"]:
            if not hc.get("matched_name"):
                lines.append(f"- **{hc['query']}**：{hc.get('note')}")
                continue
            lines.append(
                f"- **{hc['matched_name']}** {fmt_signed(hc.get('pct_chg'), 2, '%')} "
                f"(涨{hc.get('up_count')}/跌{hc.get('down_count')}，领涨：{hc.get('leader')} {fmt_signed(hc.get('leader_pct'), 2, '%')})"
            )
            lines.append(f"  - 一梯队（连板/20cm涨停核心）：{'、'.join(hc.get('tier1_leaders') or ['暂无'])}")
            lines.append(f"  - 二梯队（趋势中军/大阳弹性）：{'、'.join(hc.get('tier2_strong') or ['暂无'])}")
            lines.append(f"  - 三梯队（主板首板跟风）：{'、'.join(hc.get('tier3_first_zt') or ['暂无'])}")
        lines.append("")

    # 模块 3
    lines.append("## 三、龙虎榜资金拆解")
    lines.append(f"- 当日全市场龙虎榜上榜数：{lhb.get('total_listed', 0)} 家")
    if lhb.get("watch_hits"):
        lines.append("### 持仓股 / 重点标的龙虎榜席位")
        for hit in lhb["watch_hits"]:
            lines.append(
                f"- **{hit['name']} ({hit['code']})** {fmt_signed(hit.get('pct_chg'), 2, '%')} ｜ "
                f"龙虎榜净买 **{fmt_signed(hit.get('net_buy_wan'), 1, '万')}** ｜ 原因：{hit.get('reason')}"
            )
            if hit.get("buy_seats"):
                lines.append("  - 买前五：" + "；".join(hit["buy_seats"]))
            if hit.get("sell_seats"):
                lines.append("  - 卖前五：" + "；".join(hit["sell_seats"]))
    else:
        lines.append("- 持仓股当日未上龙虎榜。" if holdings else "- 当前无持仓股（空仓状态）。")

    if lhb.get("top_net_buy"):
        top_lhb = " ｜ ".join(
            f"{x['name']}({fmt_signed(x.get('pct_chg'), 1, '%')}, 净买{fmt_signed(x.get('net_buy_wan'), 0, '万')})"
            for x in lhb["top_net_buy"]
        )
        lines.append(f"- 全市场龙虎榜净买前6：{top_lhb}")
    lines.append("")

    # 模块 4
    lines.append("## 四、持仓股精准前复权技术诊断")
    if not holdings:
        lines.append("- 当前无持仓股（空仓状态，仅输出大盘、连板与龙虎榜复盘数据）。")
        lines.append("")
    for h in holdings:
        lines.append(f"### {h['name']} ({h['code']}) {'[20cm创业/科创]' if h['is_20cm'] else '[10cm主板]'}")
        if h.get("error"):
            lines.append(f"- 错误：{h['error']}")
            continue

        lat = h["latest"]
        pos = h["position_info"]
        ind = h["indicators"]
        lvl = h["levels"]

        lines.append(
            f"- 现价：**{fmt_num(lat.get('close'))}** ({fmt_signed(lat.get('pct_chg'), 2, '%')}) ｜ "
            f"跑赢/跑输上证：{fmt_signed(lat.get('relative_to_sh_pct'), 2, 'pct')} ｜ "
            f"换手：{fmt_num(lat.get('turnover_rate_pct'), 2, '%')} ｜ 成交额：{fmt_num(lat.get('amount_yi'), 2, '亿')}"
        )
        if any(pos.get(k) is not None for k in ("shares", "cost", "position_pct", "stop_loss")):
            sh_part = f"持股 {pos['shares']}股 (市值 {pos['market_value']/10000:.2f}万) ｜ " if pos.get("shares") and pos.get("market_value") else (f"持股 {pos['shares']}股 ｜ " if pos.get("shares") else "")
            pnl_y_part = f" / {fmt_signed(pos.get('pnl_yuan'), 0, '元')}" if pos.get("pnl_yuan") is not None else ""
            lines.append(
                f"- 持仓风控（仅用于仓位管理，不作技术利空）：{sh_part}成本 {fmt_num(pos.get('cost'))} ｜ "
                f"仓位 {fmt_num(pos.get('position_pct'), 0, '%')} ｜ 浮盈亏 {fmt_signed(pos.get('pnl_pct'), 2, '%')}{pnl_y_part} ｜ "
                f"硬止损 {fmt_num(pos.get('stop_loss'))} (距止损 {fmt_num(pos.get('dist_to_stop_pct'), 2, '%')})"
            )
        lines.append(f"- 关联细分概念：{', '.join(h.get('concepts') or ['未配置'])}")
        lines.append(f"- **状态定性**：**{h['regime']}**")
        lines.append(
            f"- 严格价位区间：**支撑位 {lvl.get('nearest_support')}** < 现价 {fmt_num(lat.get('close'))} < **压力位 {lvl.get('nearest_resistance')}**"
        )
        lines.append(
            f"- 核心指标：MA5/10/20/60 = {fmt_num(ind.get('ma5'))} / {fmt_num(ind.get('ma10'))} / {fmt_num(ind.get('ma20'))} / {fmt_num(ind.get('ma60'))} ｜ "
            f"MACD(DIF/DEA/柱) = {fmt_num(ind.get('macd_dif'), 3)} / {fmt_num(ind.get('macd_dea'), 3)} / {fmt_num(ind.get('macd_hist'), 3)}"
        )
        lines.append(
            f"- 摆动与量能：KDJ(K/D/J) = {fmt_num(ind.get('kdj_k'), 1)} / {fmt_num(ind.get('kdj_d'), 1)} / {fmt_num(ind.get('kdj_j'), 1)} ｜ "
            f"RSI6/14 = {fmt_num(ind.get('rsi6'), 1)} / {fmt_num(ind.get('rsi14'), 1)} ｜ "
            f"5日量比 = {fmt_num(ind.get('vol_ratio_5d'), 2, '倍')} ｜ ATR14 = {fmt_num(ind.get('atr14'), 2)}"
        )
        lines.append("- 技术面利多：" + ("；".join(h["bullish_points"]) if h["bullish_points"] else "暂无显著共振利多"))
        lines.append("- 技术面压力/风险：" + ("；".join(h["bearish_points"]) if h["bearish_points"] else "暂无明显均线压制"))
        annos = h.get("announcements") or []
        if annos:
            lines.append("- 近期官方公告（巨潮近10日）：")
            for a in annos:
                tag_prefix = f"[{a['tag']}] " if a.get("tag") and a["tag"] != "常规" else ""
                lines.append(f"  - {a.get('date', '')} {tag_prefix}{a.get('title', '')}")
        else:
            lines.append("- 近期官方公告（巨潮近10日）：暂无新公告")
        lines.append("")

    # 汇总接口异常提示（如有）
    cands = payload.get("candidates") or {}
    prev_rev = cands.get("prev_review")
    prev_rev_t3 = cands.get("prev_review_t3")
    cand_items = cands.get("items") or []
    if prev_rev or prev_rev_t3 or cand_items or cands.get("source_boards") or cands.get("scanned_count") is not None:
        lines.append("## 五、每日主线趋势低吸候选池 & 自动验真")
        if prev_rev:
            rev_mode = f"盘中实时验真 · {slot_label}" if is_intraday else "T+1 收盘终验"
            lines.append(
                f"### 上期候选池{rev_mode}（{prev_rev.get('prev_date')} → {td}｜上期环境：{prev_rev.get('prev_env_grade')}）"
            )
            lines.append(
                f"- 整体表现：共 **{prev_rev.get('total', 0)}** 只 ｜ 上涨 **{prev_rev.get('up_count', 0)}** 只（胜率 **{fmt_num(prev_rev.get('win_rate_pct'), 1, '%')}**）｜ "
                f"平均涨跌 **{fmt_signed(prev_rev.get('avg_pct'), 2, '%')}** ｜ 触发低吸 **{prev_rev.get('triggered_count', 0)}** 只 ｜ "
                f"达第一止盈 **{prev_rev.get('tp_hit_count', 0)}** 只 ｜ 触发止损 **{prev_rev.get('stop_hit_count', 0)}** 只"
            )
            for rv in (prev_rev.get("items") or []):
                lines.append(
                    f"  - **{rv.get('name')} ({rv.get('code')})** [{rv.get('board')}]："
                    f"基准 {fmt_num(rv.get('prev_close'))} → 现价 {fmt_num(rv.get('today_close'))} "
                    f"({fmt_signed(rv.get('t1_pct'), 2, '%')}) ｜ 判定：**{rv.get('trigger_status')}**"
                )
            lines.append("")

        if prev_rev_t3:
            lines.append(
                f"### T+3 波段回溯验真（{prev_rev_t3.get('prev_date')} → {td}）"
            )
            lines.append(
                f"- 3日波段表现：共 **{prev_rev_t3.get('total', 0)}** 只 ｜ 上涨 **{prev_rev_t3.get('up_count', 0)}** 只（胜率 **{fmt_num(prev_rev_t3.get('win_rate_pct'), 1, '%')}**）｜ "
                f"3日均涨跌 **{fmt_signed(prev_rev_t3.get('avg_pct'), 2, '%')}** ｜ 最强 {prev_rev_t3.get('best_stock') or '无'} ｜ 最弱 {prev_rev_t3.get('worst_stock') or '无'}"
            )
            lines.append("")

        if cand_items:
            boards_str = " / ".join(cands.get("source_boards") or [])
            pool_stage = "盘中动态观察池（以盘后定稿为准）" if is_intraday else "盘后定稿观察池（明日自动验真）"
            lines.append(f"### 今日主线趋势低吸{pool_stage}（Top {len(cand_items)}｜主线来源：{boards_str}）")
            if cands.get("env_warning"):
                lines.append(f"> ⚠️ **{cands['env_warning']}**")
            seas = cands.get("seasonal") or {}
            if seas.get("phase"):
                kw_preview = " / ".join((seas.get("keywords") or [])[:6])
                caution_badge = " ⚠️日历谨慎月" if seas.get("is_caution_month") else ""
                lines.append(
                    f"- 月度日历节奏：{seas.get('month')}月「{seas.get('phase')}」{caution_badge} ｜ 重点关注：{kw_preview} ｜ {seas.get('tip')}"
                )
            if cands.get("excluded_by_anno"):
                lines.append(f"- 巨潮排雷：已自动剔除 {cands['excluded_by_anno']} 只近10日含风险关注公告标的")
            for idx_c, c in enumerate(cand_items, 1):
                held_tag = " [已持仓]" if c.get("is_held") else ""
                be_str = f" ｜ 1R保本 **{fmt_num(c.get('breakeven_trigger'))}**→{fmt_num(c.get('breakeven_stop'))}" if c.get("breakeven_trigger") else ""
                ord_str = f" ｜ {c['order_hint']}" if c.get("order_hint") else ""
                sl_note = f"({c['stop_formula_note']})" if c.get("stop_formula_note") else ""
                lines.append(
                    f"{idx_c}. **{c['name']} ({c['code']})**{held_tag} [{c['board']}] ｜ "
                    f"现价 {fmt_num(c.get('close'))} ({fmt_signed(c.get('pct_chg'), 2, '%')}) ｜ 成交 {fmt_num(c.get('amount_yi'), 1, '亿')} ｜ "
                    f"低吸区 **{c.get('entry_zone')}** ｜ 第一止盈 **{fmt_num(c.get('take_profit_1'))}** (盈亏比{fmt_num(c.get('rr_ratio'), 1)}:1){be_str} ｜ "
                    f"ATR止损 **{fmt_num(c.get('stop_loss_ref'))}**{sl_note} ｜ {c.get('trailing_rule', '余仓不破MA5/MA10持有')} ｜ {c.get('max_pos_hint', '')}{ord_str} ｜ "
                    f"{c.get('reason')}（{c.get('anno_note')}）"
                )
            lines.append("")
        elif cands.get("source_boards") or cands.get("scanned_count") is not None:
            scanned = cands.get("scanned_count", 0)
            boards_str = " / ".join(cands.get("source_boards") or ["全市场活跃池"])
            lines.append(f"### 今日主线趋势低吸观察池（0 只达标｜已扫描 {scanned} 只回踩标的｜来源：{boards_str}）")
            lines.append("- 今日全市场无标的满足 v3.3.0 全部严格条件（多头排列 + 站稳向上MA60 + 缩量阴线回踩 + RSI6<58 + 无公告雷），宁缺毋滥，空仓观望。")
            lines.append("")

        evo = cands.get("evolution") or {}
        if evo:
            ov = evo.get("overall_t1") or {}
            t3 = evo.get("overall_t3") or {}
            lines.append(f"### 策略进化台账（参数 v{evo.get('params_version', '1.0.0')}｜累计 {evo.get('sample_count', 0)} 条收盘样本）")
            if ov.get("count", 0) > 0:
                t3_str = (
                    f" ｜ T+3 胜率 {fmt_num(t3.get('win_rate_pct'), 1, '%')} / 均涨跌 {fmt_signed(t3.get('avg_pct'), 2, '%')}"
                    if t3.get("count", 0) > 0
                    else ""
                )
                lines.append(
                    f"- 历史累计：T+1 胜率 **{fmt_num(ov.get('win_rate_pct'), 1, '%')}** / 均涨跌 **{fmt_signed(ov.get('avg_pct'), 2, '%')}**{t3_str}"
                )
            for sg in (evo.get("suggestions") or []):
                lines.append(f"- 优化追踪：{sg}")
            lines.append("")

    etf_ov = payload.get("etf_overlay") or {}
    if etf_ov.get("enabled") and etf_ov.get("items"):
        lines.append(f"## 六、v4.0 闲置现金 T+0 ETF 跨资产轮动（{etf_ov.get('qualified_count', 0)}/{len(etf_ov.get('items') or [])} 达标｜闲置投入 {int(etf_ov.get('idle_alloc_pct', 0.5)*100)}%）")
        lines.append(f"- 执行结论：{etf_ov.get('action_summary', '')}")
        if etf_ov.get("runner_up"):
            ru = etf_ov["runner_up"]
            lines.append(f"- 溢价超限顺延备选：**{ru['name']}({ru['code']})**（20日动量 {ru['mom20_pct']:+.2f}% ｜ 现价 {ru['close']:.3f}）")
        lines.append(f"- 现金打底纪律：{etf_ov.get('cash_park_hint', '')}；主策略触发个股买入时，盘中秒卖 T+0 ETF 优先给个股腾现金。")
        for it in etf_ov["items"]:
            mark = "✅" if it.get("qualified") else "⏸"
            ord_s = f" ｜ {it['order_hint']}" if (it.get("qualified") and etf_ov.get("target") and it["code"] == etf_ov["target"]["code"]) else ""
            lines.append(
                f"  - {mark} **{it['name']} ({it['code']})** [{it['category']}]：现价 {it['close']:.3f} ({fmt_signed(it.get('pct_chg'), 2, '%')}) ｜ "
                f"20日动量 **{it['mom20_pct']:+.2f}%** ｜ MA20 {it['ma20']:.3f} / MA60 {it['ma60']:.3f} ｜ {it['status_note']}{ord_s}"
            )
        lines.append("")

    wl_mon = payload.get("watchlist_monitor") or {}
    if wl_mon.get("enabled"):
        wl_buys = wl_mon.get("buy_signals") or []
        wl_s2 = wl_mon.get("stage2_watch") or []
        lines.append(
            f"## 东方财富自选池 v{wl_mon.get('version', '4.0.1')} 自动监控"
            f"（共 {wl_mon.get('total_watchlist_codes', 0)} 只可交易A股 ｜ 活跃扫描 {wl_mon.get('active_scanned_count', 0)} 只 ｜ "
            f"触发买点 **{len(wl_buys)}** 只 ｜ Stage-2蓄势 **{wl_mon.get('stage2_total_count', len(wl_s2))}** 只）"
        )
        if wl_buys:
            lines.append("- **今日触发 v4.0.1 低吸买点**：")
            for w in wl_buys:
                g_tag = f" [{'/'.join(w['groups'][:2])}]" if w.get("groups") else ""
                r_tag = " ⭐双向共振" if w.get("is_resonance") else ""
                s_tag = " [当月主线]" if w.get("seasonal_hit") else ""
                ez_s = f" ｜ 低吸区 **{w['entry_zone']}**" if w.get("entry_zone") else ""
                oh_s = f" ｜ {w['order_hint']}" if w.get("order_hint") else ""
                lines.append(
                    f"  - 🎯 **{w['name']} ({w['code']})**{g_tag}{r_tag}{s_tag}：收 {w['close']:.2f} ({fmt_signed(w.get('pct_chg'), 2, '%')}) ｜ "
                    f"额 {w['amount_yi']:.1f}亿 ｜ RSI6 {w['rsi6']} / 量比 {w['vol_ratio']}{ez_s} ｜ "
                    f"ATR止损 **{w['stop_loss_ref']:.2f}** (-{w['sl_pct']}%) ｜ 1R保本 {w['breakeven_trigger']:.2f} ｜ 第一止盈 {w['take_profit_1']:.2f}{oh_s}"
                )
        else:
            lines.append("- 今日自选池 **0 只** 满足全部严格回踩买点条件。")
        if wl_s2:
            lines.append("- **Stage-2 多头蓄势最强 Top 5（重点盯回踩 / 降温）**：")
            for w in wl_s2[:5]:
                g_tag = f" [{'/'.join(w['groups'][:2])}]" if w.get("groups") else ""
                miss_s = "、".join(w.get("missing") or [])
                mom_s = f" ｜ 20日 {w['mom20_pct']:+.1f}%" if w.get("mom20_pct") is not None else ""
                lines.append(
                    f"  - 👀 **{w['name']} ({w['code']})**{g_tag}：收 {w['close']:.2f} ({fmt_signed(w.get('pct_chg'), 2, '%')}) ｜ "
                    f"额 {w['amount_yi']:.1f}亿{mom_s} ｜ RSI6 {w['rsi6']} ｜ 待满足：{miss_s}"
                )
        lines.append("")

    paper = payload.get("paper_account") or {}
    if paper and paper.get("equity") is not None:
        init_k = paper.get("initial_capital", 65000.0) / 10000.0
        p_meta = _summarize_paper_status(
            paper,
            (payload.get("strategy") or {}).get("market_regime_info"),
            payload.get("etf_overlay"),
        )
        lines.append(f"## 六、{init_k:.1f} 万本地模拟账户实时看板（v3.3.0 前瞻验真）")
        lines.append(
            f"- 账户净值：**{paper['equity']:.2f} 元**（本金 {paper['initial_capital']:.0f} 元 ｜ "
            f"净盈亏 **{fmt_signed(paper.get('net_pnl_yuan'), 2, '元')} / {fmt_signed(paper.get('total_return_pct'), 2, '%')}** ｜ "
            f"最大回撤 **{fmt_dd(paper.get('max_dd_pct'))}**）"
        )
        wr_s = f"{paper['win_rate_pct']:.1f}%" if paper.get("win_rate_pct") is not None else "暂无"
        lines.append(
            f"- 仓位结构：{p_meta['slot_summary']} ｜ 可用现金 {paper['cash']:.2f} 元 ｜ 持仓市值 {paper['market_value']:.2f} 元（仓位 {paper['position_ratio_pct']:.1f}%）｜ "
            f"已平仓 {paper.get('closed_trades_count', 0)} 笔（胜率 {wr_s}）｜ 模式：{paper.get('mode_note', '')}"
        )
        p_pos = paper.get("positions") or []
        if p_pos:
            lines.append("- 当前模拟持仓：")
            for p in p_pos:
                tag = " [已减半追踪]" if p.get("tp1_done") else ""
                lines.append(
                    f"  - **{p['name']} ({p['code']})**{tag}：{p['shares']}股 ｜ 成本 {p['buy_price']:.2f} → 现价 {p['last_price']:.2f} "
                    f"({fmt_signed(p.get('pnl_pct'), 2, '%')} / {fmt_signed(p.get('pnl_yuan'), 0, '元')}) ｜ "
                    f"止损 {p['stop_loss']:.2f} ｜ 1R保本 {fmt_num(p.get('be_trigger'))} ｜ 第一止盈 {p['tp1']:.2f} ｜ 持有{p['hold_days']}/{p_meta['max_hold_days']}日"
                )
        else:
            lines.append("- 当前模拟持仓：空仓")
        p_ev = paper.get("today_events") or []
        if p_ev:
            lines.append("- 今日模拟成交：")
            for e in p_ev:
                pnl_t = f"（盈亏 {fmt_signed(e.get('pnl_yuan'), 0, '元')} / {fmt_signed(e.get('pnl_pct'), 2, '%')}）" if e.get("action") == "SELL" else ""
                lines.append(
                    f"  - [{e.get('action')}] **{e.get('name')} ({e.get('code')})** {e.get('shares')}股 @ {e.get('price'):.2f}{pnl_t} ｜ {e.get('reason', '')}"
                )
        elif p_meta["quiet_reason"]:
            lines.append(f"- {p_meta['quiet_reason']}")
        p_ord = paper.get("pending_orders") or []
        if p_ord:
            ord_s = " ；".join(
                f"{o['name']}({o['code']}) 低吸≤{o['entry_high']:.2f}/损{o['stop_loss_ref']:.2f}/盈{o['take_profit_1']:.2f}"
                for o in p_ord[:5]
            )
            lines.append(f"- 明日待撮合挂单（{len(p_ord)}只）：{ord_s}")
        lines.append("")

    all_errors = (
        mkt.get("errors", [])
        + lad.get("errors", [])
        + con.get("errors", [])
        + lhb.get("errors", [])
        + cands.get("errors", [])
    )
    if all_errors:
        lines.append("## 附：接口采集提示")
        for e in all_errors:
            lines.append(f"- {e}")
        lines.append("")

    return "\n".join(lines)


def render_html_report(payload: dict[str, Any], compact_archive: bool = False, *, language: str = "zh") -> str:
    """渲染手机/桌面 Gmail 均清晰美观的金融卡片式 HTML 盘后战报（A 股红涨绿跌）；compact_archive=True 时隐藏已拆入 [🎯交易计划] 的重复板块。"""
    if language == "en":
        return locale_output.english_report(payload, compact=compact_archive)[2]
    esc = html_lib.escape
    td = esc(str(payload.get("trade_date", "")))
    gen_at = esc(str(payload.get("generated_at", "")))
    mkt = payload.get("market") or {}
    lad = payload.get("ladder") or {}
    con = payload.get("concepts") or {}
    lhb = payload.get("lhb") or {}
    holdings = payload.get("holdings") or []

    def chg_color(val: float | None) -> str:
        if val is None:
            return "#64748B"
        if val > 0:
            return "#DC2626"
        if val < 0:
            return "#059669"
        return "#64748B"

    def chg_bg(val: float | None) -> str:
        if val is None:
            return "#F1F5F9"
        if val > 0:
            return "#FEF2F2"
        if val < 0:
            return "#ECFDF5"
        return "#F1F5F9"

    # 1. 指数三栏卡片
    idx_cells = []
    for name in ("上证指数", "深证成指", "创业板指"):
        d = (mkt.get("indices") or {}).get(name) or {}
        pct = d.get("pct_chg")
        c = chg_color(pct)
        bg = chg_bg(pct)
        idx_cells.append(
            f"""<td style="width:33.3%;padding:4px;vertical-align:top;">
              <div style="background:{bg};border:1px solid #E2E8F0;border-radius:10px;padding:10px 8px;text-align:center;">
                <div style="font-size:12px;color:#475569;font-weight:600;">{esc(name)}</div>
                <div style="font-size:17px;font-weight:700;color:{c};margin:4px 0 2px;">{esc(fmt_signed(pct, 2, '%'))}</div>
                <div style="font-size:12px;color:#334155;">{esc(fmt_num(d.get('close')))}</div>
                <div style="font-size:11px;color:#64748B;margin-top:2px;">成交 {esc(fmt_num(d.get('amount_yi'), 0, '亿'))}</div>
              </div>
            </td>"""
        )

    # 涨跌家数进度条（空数据时优雅降级，不显示假的 0/0/0 与 50%）
    b = mkt.get("breadth") or {}
    has_breadth = (
        isinstance(b, dict)
        and b.get("up") is not None
        and b.get("down") is not None
        and (safe_int(b.get("up"), 0) + safe_int(b.get("down"), 0) + safe_int(b.get("flat"), 0) > 0)
    )
    if has_breadth:
        up_cnt = safe_int(b.get("up"), 0)
        down_cnt = safe_int(b.get("down"), 0)
        flat_cnt = safe_int(b.get("flat"), 0)
        up_ratio = float(b.get("up_ratio_pct") if b.get("up_ratio_pct") is not None else (up_cnt / max(up_cnt + down_cnt + flat_cnt, 1) * 100.0))
        down_ratio = max(0.0, 100.0 - up_ratio)
        breadth_html = f"""<div style="margin-top:8px;font-size:12px;color:#475569;">
          涨 <strong style="color:#DC2626;">{up_cnt}</strong> 家 / 跌 <strong style="color:#059669;">{down_cnt}</strong> 家 / 平 {flat_cnt} 家（上涨占比 <strong>{up_ratio:.1f}%</strong>）
        </div>
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:5px;border-radius:4px;overflow:hidden;">
          <tr>
            <td style="width:{up_ratio:.1f}%;height:7px;background:#EF4444;"></td>
            <td style="width:{down_ratio:.1f}%;height:7px;background:#10B981;"></td>
          </tr>
        </table>"""
    else:
        breadth_html = '<div style="margin-top:8px;font-size:12px;color:#64748B;">全市场涨跌家数暂缺（接口临时限流，请以实时行情为准）</div>'

    s = mkt.get("sentiment") or {}
    diff_yi = mkt.get("turnover_diff_yi")
    diff_color = chg_color(diff_yi)

    # 2. 持仓股卡片（放在最核心靠前位置，手机一眼看重点）
    holding_cards = []
    for h in holdings:
        if h.get("error"):
            holding_cards.append(
                f"""<div style="background:#FFF7ED;border:1px solid #FDBA74;border-radius:10px;padding:12px;margin-bottom:10px;font-size:13px;color:#9A3412;">
                  <strong>{esc(str(h.get('name')))} ({esc(str(h.get('code')))})</strong>：{esc(str(h['error']))}
                </div>"""
            )
            continue

        lat = h.get("latest") or {}
        ind = h.get("indicators") or {}
        pos = h.get("position_info") or {}
        lvl = h.get("levels") or {}
        pct = lat.get("pct_chg")
        pnl = pos.get("pnl_pct")
        c = chg_color(pct)
        pnl_c = chg_color(pnl)
        tag_20 = '<span style="background:#DBEAFE;color:#1D4ED8;font-size:11px;padding:2px 6px;border-radius:4px;margin-left:6px;">20cm</span>' if h.get("is_20cm") else ""
        concept_tags = "".join(
            f'<span style="display:inline-block;background:#F1F5F9;color:#334155;font-size:11px;padding:2px 7px;border-radius:12px;margin:2px 4px 2px 0;">{esc(str(x))}</span>'
            for x in (h.get("concepts") or [])
        )
        bull_html = "".join(
            f'<div style="font-size:12px;color:#1E293B;margin:3px 0;">• {esc(str(pt))}</div>'
            for pt in (h.get("bullish_points") or ["暂无显著共振利多"])
        )
        bear_html = "".join(
            f'<div style="font-size:12px;color:#475569;margin:3px 0;">• {esc(str(pt))}</div>'
            for pt in (h.get("bearish_points") or ["暂无明显均线压制"])
        )

        has_pos_risk = any(pos.get(k) is not None for k in ("cost", "position_pct", "stop_loss"))
        pos_risk_html = (
            f"""<div style="font-size:12px;color:#475569;background:#F8FAFC;border-radius:8px;padding:8px 10px;margin:8px 0;">
                <strong>持仓风控（不作技术利空）：</strong>成本 {esc(fmt_num(pos.get('cost')))} ｜ 仓位 {esc(fmt_num(pos.get('position_pct'), 0, '%'))} ｜ 浮盈亏 <span style="color:{pnl_c};font-weight:700;">{esc(fmt_signed(pnl, 2, '%'))}</span> ｜ 硬止损 {esc(fmt_num(pos.get('stop_loss')))} (距止损 {esc(fmt_num(pos.get('dist_to_stop_pct'), 2, '%'))})
              </div>"""
            if has_pos_risk
            else ""
        )

        annos = h.get("announcements") or []
        if annos:
            anno_items = []
            for a in annos:
                tag = a.get("tag") or "常规"
                if tag == "风险关注":
                    badge = '<span style="background:#FEE2E2;color:#991B1B;padding:1px 5px;border-radius:4px;font-weight:700;font-size:10px;margin-right:4px;">风险关注</span>'
                elif tag == "重要催化":
                    badge = '<span style="background:#DBEAFE;color:#1E40AF;padding:1px 5px;border-radius:4px;font-weight:700;font-size:10px;margin-right:4px;">重要催化</span>'
                else:
                    badge = ""
                title_esc = esc(str(a.get("title", "")))
                url = str(a.get("url") or "")
                title_html = (
                    f'<a href="{esc(url)}" style="color:#1E293B;text-decoration:none;">{title_esc}</a>'
                    if url
                    else title_esc
                )
                anno_items.append(
                    f'<div style="font-size:12px;color:#334155;line-height:1.5;margin:3px 0;">'
                    f'<span style="color:#64748B;font-size:11px;margin-right:4px;">{esc(str(a.get("date", "")))}</span>'
                    f'{badge}{title_html}</div>'
                )
            anno_html = (
                f'<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;margin-top:8px;">'
                f'<div style="font-size:12px;font-weight:700;color:#334155;margin-bottom:4px;">近期官方公告（巨潮近10日）</div>'
                f'{"".join(anno_items)}</div>'
            )
        else:
            anno_html = '<div style="font-size:11px;color:#94A3B8;margin-top:8px;">近期官方公告（巨潮近10日）：暂无新公告</div>'

        holding_cards.append(
            f"""<div style="background:#FFFFFF;border:1px solid #CBD5E1;border-radius:12px;padding:14px;margin-bottom:12px;">
              <table width="100%" cellpadding="0" cellspacing="0" border="0">
                <tr>
                  <td style="vertical-align:top;">
                    <div style="font-size:16px;font-weight:700;color:#0F172A;">{esc(str(h.get('name')))} <span style="font-size:13px;color:#64748B;font-weight:500;">{esc(str(h.get('code')))}</span>{tag_20}</div>
                    <div style="margin-top:4px;">{concept_tags}</div>
                  </td>
                  <td style="text-align:right;vertical-align:top;white-space:nowrap;">
                    <div style="font-size:20px;font-weight:800;color:{c};">{esc(fmt_num(lat.get('close')))}</div>
                    <div style="font-size:13px;font-weight:700;color:{c};">{esc(fmt_signed(pct, 2, '%'))} <span style="font-size:11px;color:#64748B;font-weight:400;">(超额 {esc(fmt_signed(lat.get('relative_to_sh_pct'), 2, 'pct'))})</span></div>
                  </td>
                </tr>
              </table>

              <div style="background:#EFF6FF;border-left:4px solid #2563EB;border-radius:6px;padding:8px 10px;margin:10px 0;font-size:12px;color:#1E3A8A;line-height:1.5;">
                <strong>状态定性：</strong>{esc(str(h.get('regime', '')))}
              </div>

              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:8px 0;border-collapse:separate;border-spacing:4px 0;">
                <tr>
                  <td style="width:33.3%;background:#ECFDF5;border-radius:8px;padding:8px;text-align:center;">
                    <div style="font-size:11px;color:#047857;">最近支撑位</div>
                    <div style="font-size:13px;font-weight:700;color:#065F46;margin-top:2px;">{esc(str(lvl.get('nearest_support', 'N/A')))}</div>
                  </td>
                  <td style="width:33.3%;background:#F8FAFC;border:1px solid #CBD5E1;border-radius:8px;padding:8px;text-align:center;">
                    <div style="font-size:11px;color:#475569;">当前现价</div>
                    <div style="font-size:14px;font-weight:800;color:{c};margin-top:2px;">{esc(fmt_num(lat.get('close')))}</div>
                  </td>
                  <td style="width:33.3%;background:#FEF2F2;border-radius:8px;padding:8px;text-align:center;">
                    <div style="font-size:11px;color:#B91C1C;">最近压力位</div>
                    <div style="font-size:13px;font-weight:700;color:#991B1B;margin-top:2px;">{esc(str(lvl.get('nearest_resistance', 'N/A')))}</div>
                  </td>
                </tr>
              </table>

              <table width="100%" cellpadding="6" cellspacing="0" border="0" style="font-size:12px;color:#334155;background:#F8FAFC;border-radius:8px;margin:8px 0;">
                <tr>
                  <td style="border-bottom:1px solid #E2E8F0;"><strong>MA5/10/20/60：</strong>{esc(fmt_num(ind.get('ma5')))} / {esc(fmt_num(ind.get('ma10')))} / {esc(fmt_num(ind.get('ma20')))} / {esc(fmt_num(ind.get('ma60')))}</td>
                </tr>
                <tr>
                  <td style="border-bottom:1px solid #E2E8F0;"><strong>MACD：</strong>DIF {esc(fmt_num(ind.get('macd_dif'), 3))} ｜ DEA {esc(fmt_num(ind.get('macd_dea'), 3))} ｜ 柱 {esc(fmt_num(ind.get('macd_hist'), 3))}</td>
                </tr>
                <tr>
                  <td style="border-bottom:1px solid #E2E8F0;"><strong>KDJ / RSI：</strong>K {esc(fmt_num(ind.get('kdj_k'), 1))} / D {esc(fmt_num(ind.get('kdj_d'), 1))} / J {esc(fmt_num(ind.get('kdj_j'), 1))} ｜ RSI6 {esc(fmt_num(ind.get('rsi6'), 1))}</td>
                </tr>
                <tr>
                  <td><strong>量能与风控：</strong>5日量比 {esc(fmt_num(ind.get('vol_ratio_5d'), 2, '倍'))} ｜ 换手 {esc(fmt_num(lat.get('turnover_rate_pct'), 2, '%'))} ｜ 成交 {esc(fmt_num(lat.get('amount_yi'), 2, '亿'))} ｜ ATR14 {esc(fmt_num(ind.get('atr14'), 2))}</td>
                </tr>
              </table>

              {pos_risk_html}

              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:8px;">
                <tr>
                  <td style="background:#FEF2F2;border-radius:8px;padding:8px 10px;vertical-align:top;">
                    <div style="font-size:12px;font-weight:700;color:#B91C1C;margin-bottom:4px;">技术面利多</div>
                    {bull_html}
                  </td>
                </tr>
                <tr><td style="height:6px;"></td></tr>
                <tr>
                  <td style="background:#FFFBEB;border-radius:8px;padding:8px 10px;vertical-align:top;">
                    <div style="font-size:12px;font-weight:700;color:#B45309;margin-bottom:4px;">技术面压力 / 风险</div>
                    {bear_html}
                  </td>
                </tr>
              </table>

              {anno_html}
            </div>"""
        )

    if not holding_cards:
        holding_cards.append(
            '<div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:12px;padding:14px;font-size:13px;color:#475569;">当前无持仓股（空仓状态），本次战报仅聚焦大盘量能、连板梯队与龙虎榜主线。</div>'
        )

    # 3. 连板梯队表格
    ladder_rows = []
    for label in ("4板及以上", "3板", "2板", "首板(1板)"):
        info = (lad.get("ladder_summary") or {}).get(label) or {}
        cnt = info.get("count", 0)
        samples = "、".join(info.get("samples") or []) if info.get("samples") else "无"
        ladder_rows.append(
            f"""<tr>
              <td style="padding:7px 8px;border-bottom:1px solid #E2E8F0;font-weight:700;color:#0F172A;white-space:nowrap;width:82px;">{esc(label)}</td>
              <td style="padding:7px 6px;border-bottom:1px solid #E2E8F0;font-weight:700;color:#DC2626;white-space:nowrap;width:46px;">{cnt}家</td>
              <td style="padding:7px 8px;border-bottom:1px solid #E2E8F0;color:#475569;font-size:12px;line-height:1.45;">{esc(samples)}</td>
            </tr>"""
        )

    hot_ind_pills = "".join(
        f'<span style="display:inline-block;background:#FEF2F2;border:1px solid #FECACA;color:#991B1B;font-size:12px;padding:4px 8px;border-radius:6px;margin:3px 4px 3px 0;"><strong>{esc(str(x.get("industry")))}</strong> {x.get("zt_count", 0)}家 · {esc(str(x.get("leader", "")))}</span>'
        for x in (lad.get("hot_industries") or [])
    )

    # 4. 持仓细分概念梯队
    concept_cards = []
    for hc in (con.get("holding_concepts") or []):
        if hc.get("error"):
            concept_cards.append(f'<div style="font-size:12px;color:#64748B;margin:4px 0;">• {esc(str(hc.get("query")))}：{esc(str(hc["error"]))}</div>')
            continue
        hc_pct = hc.get("pct_chg")
        hc_c = chg_color(hc_pct)
        t1 = "、".join(hc.get("tier1_leaders") or []) or "无"
        t2 = "、".join(hc.get("tier2_strong") or []) or "无"
        t3 = "、".join(hc.get("tier3_first_zt") or []) or "无"
        concept_cards.append(
            f"""<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 12px;margin-bottom:8px;">
              <div style="font-size:13px;font-weight:700;color:#0F172A;">
                {esc(str(hc.get('matched_name')))}
                <span style="color:{hc_c};margin-left:6px;">{esc(fmt_signed(hc_pct, 2, '%'))}</span>
                <span style="font-size:11px;font-weight:400;color:#64748B;margin-left:6px;">涨{hc.get('up_count', 0)}/跌{hc.get('down_count', 0)} · 领涨 {esc(str(hc.get('leader', 'N/A')))}</span>
              </div>
              <div style="font-size:12px;color:#334155;margin-top:6px;line-height:1.5;">
                <div><span style="background:#FEE2E2;color:#991B1B;padding:1px 5px;border-radius:4px;font-weight:600;font-size:11px;">一梯队</span> {esc(t1)}</div>
                <div style="margin-top:3px;"><span style="background:#FEF3C7;color:#92400E;padding:1px 5px;border-radius:4px;font-weight:600;font-size:11px;">二梯队</span> {esc(t2)}</div>
                <div style="margin-top:3px;"><span style="background:#E0E7FF;color:#3730A3;padding:1px 5px;border-radius:4px;font-weight:600;font-size:11px;">三梯队</span> {esc(t3)}</div>
              </div>
            </div>"""
        )

    # 5. 龙虎榜
    watch_hits = lhb.get("watch_hits") or []
    if watch_hits:
        watch_lhb_html = "".join(
            f"""<div style="background:#FEF2F2;border:1px solid #FECACA;border-radius:8px;padding:8px 10px;margin-bottom:6px;font-size:12px;">
              <strong>{esc(str(wh.get('name')))} ({esc(str(wh.get('code')))})</strong> 龙虎榜净买 <strong>{esc(fmt_signed(wh.get('net_buy_wan'), 1, '万'))}</strong> · {esc(str(wh.get('reason', '')))}
            </div>"""
            for wh in watch_hits
        )
    else:
        empty_lhb_text = "持仓股今日未上龙虎榜（或数据尚未披露）。" if holdings else "当前无持仓股（空仓状态）。"
        watch_lhb_html = f'<div style="font-size:12px;color:#64748B;margin-bottom:8px;">{empty_lhb_text}</div>'

    lhb_rows = "".join(
        f"""<tr>
          <td style="padding:6px 8px;border-bottom:1px solid #E2E8F0;font-weight:600;color:#0F172A;">{esc(str(x.get('name')))} <span style="color:#64748B;font-weight:400;font-size:11px;">{esc(str(x.get('code')))}</span></td>
          <td style="padding:6px 8px;border-bottom:1px solid #E2E8F0;text-align:right;font-weight:700;color:{chg_color(x.get('pct_chg'))};">{esc(fmt_signed(x.get('pct_chg'), 2, '%'))}</td>
          <td style="padding:6px 8px;border-bottom:1px solid #E2E8F0;text-align:right;font-weight:700;color:#DC2626;">{esc(fmt_signed(x.get('net_buy_wan'), 0, '万'))}</td>
        </tr>"""
        for x in (lhb.get("top_net_buy") or [])[:6]
    )

    slot_label = esc(str(payload.get("slot_label") or "盘后复盘"))
    sync_note = str((payload.get("holdings_sync") or {}).get("summary_note") or "").strip()
    sync_badge_html = (
        f'<div style="font-size:12px;color:#475569;margin-top:8px;line-height:1.4;">持仓同步：{esc(sync_note)}</div>'
        if sync_note
        else ""
    )
    concept_section_html = (
        f'<div style="font-size:12px;font-weight:700;color:#334155;margin-bottom:6px;">持仓细分概念梯队</div>{"".join(concept_cards)}'
        if concept_cards
        else ""
    )
    cycle_hint = str(mkt.get("cycle_hint") or "数据待补充")
    if any(k in cycle_hint for k in ("进攻", "主升", "发酵", "普涨", "强势")):
        cycle_bg, cycle_bd, cycle_fg = "#FEF2F2", "#FECACA", "#991B1B"
    elif any(k in cycle_hint for k in ("防守", "冰点", "退潮", "偏弱", "普跌")):
        cycle_bg, cycle_bd, cycle_fg = "#ECFDF5", "#A7F3D0", "#065F46"
    else:
        cycle_bg, cycle_bd, cycle_fg = "#EFF6FF", "#BFDBFE", "#1E40AF"

    strat = payload.get("strategy") or {}
    if strat:
        eg = str(strat.get("env_grade") or "结构震荡")
        if eg == "进攻窗口":
            eg_bg, eg_bd, eg_fg = "#FEF2F2", "#FECACA", "#991B1B"
        elif eg == "防守观望":
            eg_bg, eg_bd, eg_fg = "#ECFDF5", "#A7F3D0", "#065F46"
        else:
            eg_bg, eg_bd, eg_fg = "#EFF6FF", "#BFDBFE", "#1E40AF"
        strat_reasons = " · ".join(strat.get("reasons") or [])
        chk_items = []
        for chk in (strat.get("holding_checks") or []):
            dyn_ex = chk.get("dynamic_exit") or {}
            dyn_grid = ""
            if dyn_ex.get("effective_stop") is not None:
                if dyn_ex.get("is_deep_underwater"):
                    sup_p = str(dyn_ex.get("near_support") or "--").split(" ")[0]
                    res_p = str(dyn_ex.get("near_resistance") or "--").split(" ")[0]
                    dyn_grid = f"""<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:8px;">
                      <tr>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">硬止损</div><div style="font-size:13px;font-weight:700;color:#DC2626;margin-top:2px;">{esc(fmt_num(dyn_ex.get('effective_stop')))}</div></div></td>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">近支撑</div><div style="font-size:13px;font-weight:700;color:#059669;margin-top:2px;">{esc(sup_p)}</div></div></td>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">近压力</div><div style="font-size:13px;font-weight:700;color:#2563EB;margin-top:2px;">{esc(res_p)}</div></div></td>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">回本价</div><div style="font-size:13px;font-weight:700;color:#0F172A;margin-top:2px;">{esc(fmt_num(dyn_ex.get('cost')))}</div></div></td>
                      </tr>
                    </table>"""
                else:
                    ma_lbl = esc(str(dyn_ex.get("trail_ma_name") or "MA5"))
                    ma_v = fmt_num(dyn_ex.get("trail_ma_val"))
                    dyn_grid = f"""<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:8px;">
                      <tr>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">有效止损</div><div style="font-size:13px;font-weight:700;color:#DC2626;margin-top:2px;">{esc(fmt_num(dyn_ex.get('effective_stop')))}</div></div></td>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">1R保本</div><div style="font-size:13px;font-weight:700;color:#2563EB;margin-top:2px;">{esc(fmt_num(dyn_ex.get('be_trigger_price')))}</div></div></td>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">第一止盈</div><div style="font-size:13px;font-weight:700;color:#059669;margin-top:2px;">{esc(fmt_num(dyn_ex.get('tp1_price')))}</div></div></td>
                        <td style="width:25%;padding:2px;"><div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:6px;padding:6px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">追踪{ma_lbl}</div><div style="font-size:13px;font-weight:700;color:#0F172A;margin-top:2px;">{esc(ma_v)}</div></div></td>
                      </tr>
                    </table>"""
            short_alerts = [
                f'<div style="font-size:11px;color:#B45309;margin-top:4px;line-height:1.5;">• {esc(str(a))}</div>'
                for a in (chk.get("alerts") or [])[:2]
            ]
            chk_items.append(
                f'<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 12px;margin-top:10px;">'
                f'<div style="font-size:13px;font-weight:700;color:#0F172A;">{esc(str(chk.get("name")))} <span style="font-size:11px;color:#64748B;font-weight:400;">{esc(str(chk.get("code")))}</span></div>'
                f'<div style="font-size:12px;color:#334155;margin-top:4px;line-height:1.5;">{esc(str(chk.get("action_hint", "")))}</div>'
                f'{dyn_grid}{"".join(short_alerts)}</div>'
            )
        reg_lbl = str(strat.get("market_regime") or "结构震荡")
        reg_info = strat.get("market_regime_info") or {}
        ma10_ok = strat.get("index_ma10_ok")
        ma10_badge = "站稳可开" if ma10_ok is True else ("破线停开" if ma10_ok is False else "待确认")
        b60_str = f"宽基 {reg_info['breadth_ma60_pct']}%" if reg_info.get("breadth_ma60_pct") is not None else "宽基待更新"
        strategy_card_html = f"""
    <!-- 策略纪律与仓位闸门 -->
    <div style="background:#FFFFFF;border-radius:14px;padding:16px;margin-bottom:14px;border:1px solid #E2E8F0;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:10px;">策略纪律与仓位闸门</div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:8px;">
        <tr>
          <td style="width:33.3%;padding:3px;">
            <div style="background:{eg_bg};border:1px solid {eg_bd};border-radius:10px;padding:10px 6px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">牛熊体制</div>
              <div style="font-size:15px;font-weight:800;color:{eg_fg};margin-top:3px;">{esc(reg_lbl)}</div>
              <div style="font-size:10px;color:#64748B;margin-top:2px;">{esc(b60_str)}</div>
            </div>
          </td>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 6px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">短线定级</div>
              <div style="font-size:15px;font-weight:800;color:#0F172A;margin-top:3px;">{esc(eg)}</div>
              <div style="font-size:10px;color:#64748B;margin-top:2px;">MA10 {esc(ma10_badge)}</div>
            </div>
          </td>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 6px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">建议仓位</div>
              <div style="font-size:13px;font-weight:800;color:#0F172A;margin-top:4px;">{esc(str(strat.get('suggested_total_position', '')).split('（')[0])}</div>
              <div style="font-size:10px;color:#64748B;margin-top:2px;">{esc(str(reg_info.get('trailing_ma', 'MA5')))}追踪/{esc(str(reg_info.get('max_hold_days', 10)))}日</div>
            </div>
          </td>
        </tr>
      </table>
      {"".join(chk_items)}
    </div>"""
    else:
        strategy_card_html = ""

    # 6. 候选池 & 次日验真
    cands = payload.get("candidates") or {}
    prev_rev = cands.get("prev_review")
    prev_rev_t3 = cands.get("prev_review_t3")
    cand_items = cands.get("items") or []
    cand_card_html = ""
    if prev_rev or prev_rev_t3 or cand_items or cands.get("source_boards") or cands.get("scanned_count") is not None:
        rev_block = ""
        if prev_rev:
            rev_title = f"上期候选池盘中实时验真（{slot_label}）" if payload.get("is_intraday") else "上期候选池 T+1 收盘终验"
            rev_rows = "".join(
                f"""<tr>
                  <td style="padding:5px 6px;border-bottom:1px solid #E2E8F0;font-weight:600;color:#0F172A;">{esc(str(rv.get('name')))} <span style="color:#64748B;font-weight:400;font-size:10px;">{esc(str(rv.get('code')))}</span></td>
                  <td style="padding:5px 6px;border-bottom:1px solid #E2E8F0;text-align:right;font-weight:700;color:{chg_color(rv.get('t1_pct'))};">{esc(fmt_signed(rv.get('t1_pct'), 2, '%'))}</td>
                  <td style="padding:5px 6px;border-bottom:1px solid #E2E8F0;text-align:right;font-size:11px;color:#334155;">{esc(str(rv.get('trigger_status', '')))}</td>
                </tr>"""
                for rv in (prev_rev.get("items") or [])
            )
            t3_line = (
                f"""<div style="font-size:11px;color:#475569;margin-top:6px;padding-top:6px;border-top:1px dashed #CBD5E1;">
                  <strong>T+3 波段回溯（{esc(str(prev_rev_t3.get('prev_date', '')))} → {td}）：</strong>
                  胜率 <strong>{esc(fmt_num(prev_rev_t3.get('win_rate_pct'), 1, '%'))}</strong> ｜
                  3日均涨跌 <strong style="color:{chg_color(prev_rev_t3.get('avg_pct'))};">{esc(fmt_signed(prev_rev_t3.get('avg_pct'), 2, '%'))}</strong> ｜
                  最强 {esc(str(prev_rev_t3.get('best_stock') or '无'))}
                </div>"""
                if prev_rev_t3
                else ""
            )
            rev_block = f"""
      <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;margin-bottom:10px;">
        <div style="font-size:12px;font-weight:700;color:#0F172A;margin-bottom:4px;">{rev_title}（{esc(str(prev_rev.get('prev_date', '')))} → {td}）</div>
        <div style="font-size:11px;color:#475569;margin-bottom:6px;">
          胜率 <strong>{esc(fmt_num(prev_rev.get('win_rate_pct'), 1, '%'))}</strong>（{prev_rev.get('up_count', 0)}/{prev_rev.get('valid_count', 0)}）｜
          均涨跌 <strong style="color:{chg_color(prev_rev.get('avg_pct'))};">{esc(fmt_signed(prev_rev.get('avg_pct'), 2, '%'))}</strong> ｜
          低吸 <strong>{prev_rev.get('triggered_count', 0)}</strong> ｜ 止盈 <strong>{prev_rev.get('tp_hit_count', 0)}</strong> ｜ 止损 <strong>{prev_rev.get('stop_hit_count', 0)}</strong>
        </div>
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:11px;">
          {rev_rows}
        </table>
        {t3_line}
      </div>"""

        cand_block = ""
        if cand_items:
            warn_banner = (
                f'<div style="background:#FEF3C7;border:1px solid #FDE68A;color:#92400E;border-radius:6px;padding:6px 8px;font-size:11px;font-weight:600;margin-bottom:8px;">⚠️ {esc(str(cands["env_warning"]))}</div>'
                if cands.get("env_warning")
                else ""
            )
            seas = cands.get("seasonal") or {}
            seas_banner = ""
            if seas.get("phase"):
                kw_p = " / ".join((seas.get("keywords") or [])[:5])
                caut = " · ⚠️谨慎月半仓" if seas.get("is_caution_month") else ""
                seas_banner = (
                    f'<div style="background:#F8FAFC;border:1px solid #E2E8F0;color:#334155;border-radius:6px;padding:6px 8px;font-size:11px;margin-bottom:8px;line-height:1.45;">'
                    f'<strong>{esc(str(seas.get("month")))}月日历：{esc(str(seas.get("phase")))}{esc(caut)}</strong><br/>'
                    f'关注主题：{esc(kw_p)} ｜ {esc(str(seas.get("tip", "")))}</div>'
                )
            cand_rows = "".join(
                f"""<tr>
                  <td style="padding:6px 6px;border-bottom:1px solid #E2E8F0;">
                    <div style="font-weight:700;color:#0F172A;font-size:12px;">{esc(str(c.get('name')))} <span style="color:#64748B;font-weight:400;font-size:10px;">{esc(str(c.get('code')))}</span></div>
                    <div style="font-size:10px;color:#64748B;">{esc(str(c.get('board', '')))} · {esc(str(c.get('reason', '')))}</div>
                  </td>
                  <td style="padding:6px 6px;border-bottom:1px solid #E2E8F0;text-align:right;white-space:nowrap;">
                    <div style="font-weight:700;color:{chg_color(c.get('pct_chg'))};font-size:12px;">{esc(fmt_num(c.get('close')))}</div>
                    <div style="font-size:10px;color:{chg_color(c.get('pct_chg'))};">{esc(fmt_signed(c.get('pct_chg'), 2, '%'))}</div>
                  </td>
                  <td style="padding:6px 6px;border-bottom:1px solid #E2E8F0;text-align:right;white-space:nowrap;font-size:11px;">
                    <div style="color:#065F46;font-weight:600;">吸 {esc(str(c.get('entry_zone', '')))}</div>
                    <div style="color:#2563EB;font-weight:600;font-size:10px;">盈 {esc(fmt_num(c.get('take_profit_1')))} ({esc(fmt_num(c.get('rr_ratio'), 1))}:1){f" · 保 {esc(fmt_num(c.get('breakeven_trigger')))}" if c.get('breakeven_trigger') else ""}</div>
                    <div style="color:#991B1B;font-size:10px;">损 {esc(fmt_num(c.get('stop_loss_ref')))} · {esc(str(c.get('order_hint') or c.get('max_pos_hint', '')))}</div>
                  </td>
                </tr>"""
                for c in cand_items
            )
            cand_block = f"""
      {warn_banner}
      {seas_banner}
      <div style="font-size:12px;font-weight:700;color:#334155;margin-bottom:6px;">今日主线趋势低吸观察池（Top {len(cand_items)} · 明日自动验真）</div>
      <div style="font-size:10px;color:#64748B;margin-bottom:6px;line-height:1.45;">v3.3动态规则：吸=MA5/MA10回踩区；损=主板1.5×/创业板2.0×ATR14自适应止损；保=收盘达1R自动上移止损至成本+0.5%；盈=实成交重锚2R(熊市1.5R全出)，满期浮盈≥3%豁免时间止损(上限22日)。</div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:12px;">
        <tr style="background:#F8FAFC;color:#64748B;font-size:11px;">
          <th style="padding:5px 6px;text-align:left;font-weight:600;">标的 / 逻辑</th>
          <th style="padding:5px 6px;text-align:right;font-weight:600;">现价</th>
          <th style="padding:5px 6px;text-align:right;font-weight:600;">吸 / 盈 / 损</th>
        </tr>
        {cand_rows}
      </table>"""
        elif cands.get("source_boards") or cands.get("scanned_count") is not None:
            scanned = cands.get("scanned_count", 0)
            boards_str = " / ".join(cands.get("source_boards") or ["全市场活跃池"])
            cand_block = f"""
      <div style="font-size:12px;font-weight:700;color:#334155;margin-bottom:6px;">今日主线趋势低吸观察池（0 只达标 · 已扫描 {scanned} 只回踩标的）</div>
      <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:10px;font-size:12px;color:#475569;line-height:1.5;">
        来源：{esc(boards_str)}。今日无标的满足 v3.3.0 全部严格条件（MA5≥MA10≥MA20 + 站稳向上MA60 + 缩量阴线回踩 + RSI6&lt;58 + 无公告雷），宁缺毋滥、空仓观望。
      </div>"""

        evo = cands.get("evolution") or {}
        evo_block = ""
        if evo and evo.get("suggestions"):
            ov = evo.get("overall_t1") or {}
            stat_line = (
                f"累计 <strong>{evo.get('sample_count', 0)}</strong> 条收盘样本 ｜ T+1 胜率 <strong>{esc(fmt_num(ov.get('win_rate_pct'), 1, '%'))}</strong> ｜ 均涨跌 <strong style=\"color:{chg_color(ov.get('avg_pct'))};\">{esc(fmt_signed(ov.get('avg_pct'), 2, '%'))}</strong>"
                if ov.get("count", 0) > 0
                else f"策略台账 v{esc(str(evo.get('params_version', '1.0.0')))} · 累计 0 条样本"
            )
            sg_html = "".join(
                f'<div style="font-size:11px;color:#334155;line-height:1.45;margin-top:3px;">• {esc(str(sg))}</div>'
                for sg in evo["suggestions"][:3]
            )
            evo_block = f"""
      <div style="background:#EFF6FF;border:1px solid #BFDBFE;border-radius:8px;padding:8px 10px;margin-top:10px;">
        <div style="font-size:12px;font-weight:700;color:#1E3A8A;margin-bottom:3px;">策略进化台账与调参建议</div>
        <div style="font-size:11px;color:#475569;">{stat_line}</div>
        {sg_html}
      </div>"""

        cand_card_html = f"""
    <!-- 模块 5：候选池与次日验真 -->
    <div style="background:#FFFFFF;border-radius:12px;padding:14px;margin-bottom:12px;border:1px solid #E2E8F0;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:8px;">五、主线趋势低吸候选池 & 自动验真</div>
      {rev_block}
      {cand_block}
      {evo_block}
    </div>"""

    paper = payload.get("paper_account") or {}
    paper_card_html = ""
    if paper and paper.get("equity") is not None:
        p_ret = paper.get("total_return_pct")
        p_c = chg_color(p_ret)
        init_k = float(paper.get("initial_capital") or 65000.0) / 10000.0
        p_meta = _summarize_paper_status(
            paper,
            (payload.get("strategy") or {}).get("market_regime_info"),
            payload.get("etf_overlay"),
        )
        p_pos = paper.get("positions") or []
        if p_pos:
            p_pos_rows = "".join(
                f"""<tr>
                  <td style="padding:5px 6px;border-bottom:1px solid #E2E8F0;font-weight:600;color:#0F172A;">{esc(str(p['name']))} <span style="color:#64748B;font-weight:400;font-size:10px;">{esc(str(p['code']))} · {p['shares']}股</span></td>
                  <td style="padding:5px 6px;border-bottom:1px solid #E2E8F0;text-align:right;font-size:11px;color:{chg_color(p.get('pnl_pct'))};font-weight:700;">{esc(fmt_signed(p.get('pnl_pct'), 2, '%'))}<div style="font-size:10px;font-weight:400;">{esc(fmt_signed(p.get('pnl_yuan'), 0, '元'))}</div></td>
                  <td style="padding:5px 6px;border-bottom:1px solid #E2E8F0;text-align:right;font-size:10px;color:#475569;">损 {p['stop_loss']:.2f} · 盈 {p['tp1']:.2f}<div style="color:#2563EB;">1R {esc(fmt_num(p.get('be_trigger')))} · 持{p['hold_days']}/{p_meta['max_hold_days']}日</div></td>
                </tr>"""
                for p in p_pos
            )
            p_pos_html = f"""<table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:12px;margin-top:8px;">
              <tr style="background:#F8FAFC;color:#64748B;font-size:10px;">
                <th style="padding:4px 6px;text-align:left;">模拟持仓</th>
                <th style="padding:4px 6px;text-align:right;">浮盈亏</th>
                <th style="padding:4px 6px;text-align:right;">动态水位</th>
              </tr>
              {p_pos_rows}
            </table>"""
        else:
            p_pos_html = '<div style="font-size:11px;color:#64748B;margin-top:6px;">当前模拟持仓：空仓</div>'

        p_ev = paper.get("today_events") or []
        p_ev_html = ""
        if p_ev:
            ev_lines = "".join(
                f'<div style="font-size:11px;color:#334155;margin-top:2px;">• [{esc(str(e.get("action")))}] {esc(str(e.get("name")))}({esc(str(e.get("code")))}) {e.get("shares")}股 @ {e.get("price"):.2f} · {esc(str(e.get("reason", "")))}</div>'
                for e in p_ev
            )
            p_ev_html = f'<div style="background:#FEFCE8;border:1px solid #FEF08A;border-radius:6px;padding:6px 8px;margin-top:8px;"><div style="font-size:11px;font-weight:700;color:#854D0E;">今日模拟成交 ({len(p_ev)}笔)</div>{ev_lines}</div>'
        elif p_meta["quiet_reason"]:
            p_ev_html = f'<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:6px;padding:6px 8px;margin-top:8px;font-size:11px;color:#64748B;">{esc(p_meta["quiet_reason"])}</div>'

        p_ord = paper.get("pending_orders") or []
        p_ord_html = ""
        if p_ord:
            ord_txt = " ；".join(
                f"{o['name']}({o['code']}) 吸≤{o['entry_high']:.2f}/损{o['stop_loss_ref']:.2f}/盈{o['take_profit_1']:.2f}"
                for o in p_ord[:5]
            )
            ord_lbl = (
                f"明日备选挂单({len(p_ord)}只，需先卖出腾仓)："
                if p_meta["rem_slots"] == 0
                else f"明日挂单({len(p_ord)}只，最多新开{min(len(p_ord), p_meta['rem_slots'])}仓)："
            )
            p_ord_html = f'<div style="font-size:11px;color:#475569;margin-top:6px;line-height:1.45;"><strong>{ord_lbl}</strong>{esc(ord_txt)}</div>'

        paper_card_html = f"""
    <!-- 模块 6：本地模拟账户实时看板 -->
    <div style="background:#FFFFFF;border-radius:12px;padding:14px;margin-bottom:12px;border:1px solid #E2E8F0;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:8px;">六、{init_k:.1f} 万本地模拟账户看板（v3.3.0 前瞻验真）</div>
      <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;font-size:12px;line-height:1.5;">
        总资产 <strong style="font-size:14px;color:#0F172A;">{paper['equity']:.2f} 元</strong> ｜ 累计 <strong style="color:{p_c};">{esc(fmt_signed(p_ret, 2, '%'))}</strong> ({esc(fmt_signed(paper.get('net_pnl_yuan'), 0, '元'))}) ｜ 最大回撤 <strong>{esc(fmt_dd(paper.get('max_dd_pct')))}</strong><br/>
        <span style="font-size:11px;color:#64748B;">{esc(p_meta['slot_summary'])} · 现金 {paper['cash']:.0f}元 · 市值 {paper['market_value']:.0f}元 ({paper['position_ratio_pct']:.1f}%)</span>
      </div>
      {p_pos_html}
      {p_ev_html}
      {p_ord_html}
    </div>"""

    reg_trans = (payload.get("strategy") or {}).get("regime_transition") or {}
    transition_banner_html = ""
    if reg_trans.get("changed") or reg_trans.get("ma10_changed"):
        lv = reg_trans.get("level", "warn")
        if lv == "danger":
            tb_bg, tb_bd, tb_fg = "#FEF2F2", "#DC2626", "#991B1B"
        elif lv == "bull":
            tb_bg, tb_bd, tb_fg = "#ECFDF5", "#059669", "#065F46"
        elif lv == "improve":
            tb_bg, tb_bd, tb_fg = "#EFF6FF", "#2563EB", "#1E40AF"
        else:
            tb_bg, tb_bd, tb_fg = "#FFFBEB", "#D97706", "#92400E"
        transition_banner_html = f"""
    <!-- 牛熊体制切换强预警横幅 -->
    <div style="background-color:{tb_bg};border:2px solid {tb_bd};border-radius:12px;padding:12px 14px;margin-bottom:12px;">
      <div style="font-size:14px;font-weight:800;color:{tb_fg};line-height:1.4;">{esc(str(reg_trans.get('subject_tag', '')))} {esc(str(reg_trans.get('headline', '')))}</div>
      <div style="font-size:12px;color:#1E293B;margin-top:5px;line-height:1.5;"><strong>立刻执行：</strong>{esc(str(reg_trans.get('action', '')))}</div>
    </div>"""

    archive_split_tip_html = ""
    if compact_archive:
        # 盘后终版已单独拆发 [🎯交易计划]，[A股复盘] 隐藏重复的策略/候选/模拟盘卡片，专注纯净四维复盘档案
        strategy_card_html = ""
        cand_card_html = ""
        paper_card_html = ""
        archive_split_tip_html = (
            '<div style="background:#EFF6FF;border:1px solid #BFDBFE;color:#1E40AF;border-radius:10px;padding:8px 12px;margin-bottom:12px;font-size:11px;line-height:1.5;">'
            '💡 牛熊信号、持仓操作、明日候选表与 6.5 万模拟盘已单独发至同日 <strong>[🎯交易计划]</strong> 邮件；本邮件专注完整四维行情档案与 .md/.json 附件（零重复）。'
            '</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark"></head>
<body style="margin:0;padding:0;background-color:#F1F5F9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;color:#0F172A;">
  <div style="max-width:640px;margin:0 auto;padding:12px;">
    <!-- 顶部战报头：白卡 + 4px 蓝色装饰条 + 深色字，彻底避免 iOS Gmail 深色模式反色糊字，并与红色预警战报视觉区分 -->
    <div style="background-color:#FFFFFF;border:1px solid #E2E8F0;border-top:4px solid #2563EB;border-radius:12px;padding:16px;margin-bottom:12px;">
      <div style="font-size:11px;font-weight:600;letter-spacing:0.8px;color:#64748B;">MUSE·回澜 V4.0 · 四维共振量化战报</div>
      <div style="font-size:20px;font-weight:800;color:#0F172A;margin:6px 0 10px;line-height:1.3;">A 股量化数据包 · {td}（{slot_label}）</div>
      <div style="display:inline-block;background-color:{cycle_bg};border:1px solid {cycle_bd};color:{cycle_fg};font-size:12px;font-weight:600;padding:5px 10px;border-radius:8px;line-height:1.45;">
        情绪周期：{esc(cycle_hint)}
      </div>
      {sync_badge_html}
    </div>
    {archive_split_tip_html}
    {transition_banner_html}

    <!-- 模块 1：大盘量能与情绪 -->
    <div style="background:#FFFFFF;border-radius:12px;padding:14px;margin-bottom:12px;border:1px solid #E2E8F0;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:10px;">一、大盘量能与情绪周期</div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>{"".join(idx_cells)}</tr>
      </table>

      <div style="background:#F8FAFC;border-radius:10px;padding:10px 12px;margin-top:10px;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:13px;">
          <tr>
            <td><strong>两市总成交额：</strong><span style="font-size:15px;font-weight:800;color:#0F172A;">{esc(fmt_num(mkt.get('total_turnover_yi'), 1, '亿'))}</span></td>
            <td style="text-align:right;font-weight:700;color:{'#64748B' if (payload.get('is_intraday') and diff_yi is None) else diff_color};">{'盘中累计（收盘后比昨日）' if (payload.get('is_intraday') and diff_yi is None) else ('较昨日 ' + esc(fmt_signed(diff_yi, 1, '亿')))}</td>
          </tr>
        </table>
        {breadth_html}
      </div>

      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:8px;border-collapse:separate;border-spacing:4px 0;">
        <tr>
          <td style="width:25%;background:#FEF2F2;border-radius:8px;padding:7px 4px;text-align:center;">
            <div style="font-size:11px;color:#64748B;">涨停家数</div>
            <div style="font-size:15px;font-weight:800;color:#DC2626;">{s.get('zt_count', 'N/A')}</div>
          </td>
          <td style="width:25%;background:#ECFDF5;border-radius:8px;padding:7px 4px;text-align:center;">
            <div style="font-size:11px;color:#64748B;">跌停家数</div>
            <div style="font-size:15px;font-weight:800;color:#059669;">{s.get('dt_count', 'N/A')}</div>
          </td>
          <td style="width:25%;background:#F8FAFC;border-radius:8px;padding:7px 4px;text-align:center;">
            <div style="font-size:11px;color:#64748B;">炸板率</div>
            <div style="font-size:15px;font-weight:800;color:#334155;">{esc(fmt_num(s.get('zb_rate_pct'), 1, '%'))}</div>
          </td>
          <td style="width:25%;background:#FEF2F2;border-radius:8px;padding:7px 4px;text-align:center;">
            <div style="font-size:11px;color:#64748B;">昨涨停均溢价</div>
            <div style="font-size:15px;font-weight:800;color:{chg_color(s.get('prev_zt_avg_pct'))};">{esc(fmt_signed(s.get('prev_zt_avg_pct'), 2, '%'))}</div>
          </td>
        </tr>
      </table>
    </div>

    <!-- 模块 2：持仓股四维技术诊断（置顶方便手机一眼看） -->
    {strategy_card_html}
    <div style="margin-bottom:12px;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin:0 0 8px 4px;">二、持仓股前复权技术诊断</div>
      {"".join(holding_cards)}
    </div>

    <!-- 模块 3：涨停连板梯队 & 细分主线 -->
    <div style="background:#FFFFFF;border-radius:12px;padding:14px;margin-bottom:12px;border:1px solid #E2E8F0;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:8px;">三、涨停连板梯队 & 板块一/二/三梯队</div>
      <div style="background:#FEF2F2;border-radius:8px;padding:8px 10px;font-size:12px;color:#991B1B;margin-bottom:8px;">
        <strong>最高空间板（{lad.get('max_boards', 0)}连板）：</strong>{esc('、'.join(lad.get('top_leaders') or ['暂无']))}
      </div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:12px;margin-bottom:10px;">
        {"".join(ladder_rows)}
      </table>
      <div style="font-size:12px;font-weight:700;color:#334155;margin-bottom:4px;">涨停最集中主线方向</div>
      <div style="margin-bottom:10px;">{hot_ind_pills}</div>
      {concept_section_html}
    </div>

    <!-- 模块 4：龙虎榜 -->
    <div style="background:#FFFFFF;border-radius:12px;padding:14px;margin-bottom:12px;border:1px solid #E2E8F0;">
      <div style="font-size:15px;font-weight:700;color:#0F172A;margin-bottom:8px;">四、龙虎榜资金动向（共 {lhb.get('total_listed', 0)} 只上榜）</div>
      {watch_lhb_html}
      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:12px;">
        <tr style="background:#F8FAFC;color:#64748B;">
          <th style="padding:6px 8px;text-align:left;font-weight:600;">标的</th>
          <th style="padding:6px 8px;text-align:right;font-weight:600;">涨跌幅</th>
          <th style="padding:6px 8px;text-align:right;font-weight:600;">龙虎榜净买</th>
        </tr>
        {lhb_rows}
      </table>
    </div>
    {cand_card_html}
    {paper_card_html}

    <div style="text-align:center;font-size:11px;color:#94A3B8;padding:4px 0 12px;">
      生成时间：{gen_at} · 已同步附带完整 Markdown 与 JSON 数据供 Muse Space 精确解析
    </div>
  </div>
</body>
</html>"""


def push_webhook(webhook_url: str, payload: dict[str, Any], markdown_text: str, *, language: str = "zh") -> None:
    if not webhook_url:
        return
    try:
        resp = requests.post(
            webhook_url,
            json={"trade_date": payload["trade_date"], "markdown": markdown_text, "data": payload},
            timeout=20,
        )
        print(f"[Webhook] HTTP {resp.status_code}")
    except Exception as exc:
        print("[Webhook]", "Failed" if language == "en" else "推送失败", type(exc).__name__, file=sys.stderr)


def push_email(
    email_cfg: dict[str, Any],
    trade_date: str,
    markdown_text: str,
    html_text: str | None = None,
    md_path: Path | None = None,
    json_path: Path | None = None,
    slot_label: str = "盘后复盘",
    subject_tag: str = "",
) -> bool:
    """将复盘报告通过 SMTP（默认 Gmail）发送到指定邮箱，同时含纯文本（供 Muse 读取）与精排 HTML（供手机/电脑阅读）。"""
    if not email_cfg or email_cfg.get("enabled") is not True:
        return False

    smtp_host = str(email_cfg.get("smtp_host") or "smtp.gmail.com").strip()
    smtp_port = int(email_cfg.get("smtp_port") or 465)
    sender = str(email_cfg.get("sender_email") or os.environ.get("MUSE_EMAIL_SENDER", "")).strip()
    raw_pwd = str(os.environ.get("MUSE_EMAIL_PASSWORD") or email_cfg.get("app_password") or "")
    # Gmail 应用专用密码常带空格（如 "abcd efgh ijkl mnop"），自动去空格
    password = raw_pwd.replace(" ", "").strip()
    recipient = str(email_cfg.get("to_email") or sender).strip()
    prefix = str(email_cfg.get("subject_prefix") or "[A股复盘]").strip()
    attach_files = bool(email_cfg.get("attach_files", True))

    if not sender or not password:
        print(
            "[Email] Missing sender or SMTP password." if email_cfg.get("language") == "en" else
            "[Email] 已启用邮件推送，但未配置 sender_email 或 app_password（也可通过环境变量 MUSE_EMAIL_PASSWORD 提供）。",
            file=sys.stderr,
        )
        return False

    msg = EmailMessage()
    tag_part = f" {subject_tag.strip()}" if subject_tag and subject_tag.strip() else ""
    if email_cfg.get("language") == "en":
        if prefix == "[A股复盘]":
            prefix = "[A-share radar]"
        tag = locale_output.TRANSITIONS.get(subject_tag, subject_tag)
        slot = locale_output.SLOTS.get(slot_label, slot_label)
        msg["Subject"] = " ".join(filter(None, [prefix, tag, trade_date, slot]))
    else:
        msg["Subject"] = f"{prefix}{tag_part} {trade_date} {slot_label} · 四维共振量化数据包"
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(markdown_text, subtype="plain", charset="utf-8")
    if html_text:
        msg.add_alternative(html_text, subtype="html", charset="utf-8")

    if attach_files:
        for file_path, maintype, subtype in (
            (md_path, "text", "markdown"),
            (json_path, "application", "json"),
        ):
            if file_path and file_path.exists():
                msg.add_attachment(
                    markdown_text.encode("utf-8") if file_path == md_path else file_path.read_bytes(),
                    maintype=maintype,
                    subtype=subtype,
                    filename=file_path.name,
                )

    try:
        context = ssl.create_default_context()
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30, context=context) as server:
                server.login(sender, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(sender, password)
                server.send_message(msg)
        print("[Email] Sent" if email_cfg.get("language") == "en" else "[Email] 推送成功")
        return True
    except Exception as exc:
        print("[Email]", "Failed" if email_cfg.get("language") == "en" else "推送失败", type(exc).__name__, file=sys.stderr)
        return False


def render_action_plan_email(payload: dict[str, Any], *, language: str = "zh") -> tuple[str, str, str]:
    """
    渲染盘后精简行动决策邮件 `[🎯交易计划]`：
    只聚焦「牛熊信号与切换预警 + 仓位闸门 + 持仓动态出场 + 明日候选表(含6.5万手数) + 6.5万模拟盘看板」，
    手机 30 秒扫完即可照着挂明日条件单，与全量 `[A股复盘]` 数据包职责分离。
    """
    esc = html_lib.escape
    if language == "en":
        return locale_output.english_report(payload, plan=True)
    td = str(payload.get("trade_date") or "")
    gen_at = str(payload.get("generated_at") or "")
    strat = payload.get("strategy") or {}
    cands = payload.get("candidates") or {}
    paper = payload.get("paper_account") or {}
    reg_info = strat.get("market_regime_info") or {}
    reg_trans = strat.get("regime_transition") or {}
    cand_items = cands.get("items") or []

    reg_label = str(strat.get("market_regime") or "结构震荡")
    reg_key = str(strat.get("market_regime_key") or reg_info.get("regime_key") or "osc")
    ma10_ok = strat.get("index_ma10_ok")
    ma10_str = "站稳MA10(允许低吸)" if ma10_ok is True else ("破MA10(停开新仓)" if ma10_ok is False else "MA10待确认")
    sug_pos = str(strat.get("suggested_total_position") or "30% ~ 50%")
    tag = str(reg_trans.get("subject_tag") or "").strip()

    eq_part = ""
    if paper and paper.get("equity") is not None:
        eq_part = f" · 模拟{float(paper['equity'])/10000.0:.2f}万"
    subject = f"{tag}[🎯交易计划] {td} · {reg_label} · 候选{len(cand_items)}只{eq_part}"

    def chg_color(val: float | None) -> str:
        if val is None:
            return "#64748B"
        if val > 0:
            return "#DC2626"
        if val < 0:
            return "#059669"
        return "#64748B"

    # 纯文本版本
    txt: list[str] = [f"【Muse·回澜 v4.0 交易计划 · {td}】"]
    if reg_trans.get("changed") or reg_trans.get("ma10_changed"):
        txt.append(f"⚠️ 信号切换：{reg_trans.get('headline', '')}")
        txt.append(f"   立刻执行：{reg_trans.get('action', '')}")
    txt.append(f"- 牛熊体制：{reg_label}（{ma10_str} ｜ 宽基MA60多头占比 {fmt_num(reg_info.get('breadth_ma60_pct'), 1, '%')}）")
    txt.append(f"- 仓位上限：{sug_pos} ｜ 短线情绪：{strat.get('env_grade', '结构震荡')}")
    if reg_info.get("rule_note"):
        txt.append(f"- 执行纪律：{reg_info['rule_note']}")
    txt.append("")

    holding_checks = strat.get("holding_checks") or []
    if holding_checks:
        txt.append("一、实盘持仓 v3.3 买卖操作分析")
        for chk in holding_checks:
            v33 = chk.get("v33_analysis") or {}
            badge = v33.get("verdict_badge") or chk.get("action_hint")
            sh_s = f" ({v33['shares']}股)" if v33.get("shares") else ""
            txt.append(f"- {chk.get('name')} ({chk.get('code')}){sh_s} [{badge}]")
            dyn_ex = chk.get("dynamic_exit") or {}
            if dyn_ex.get("summary_line"):
                txt.append(f"  水位：{dyn_ex['summary_line']}")
            if v33.get("add_verdict"):
                txt.append(f"  v3.3加仓评估：{v33['add_verdict']}")
            for sc in (v33.get("scenarios") or []):
                txt.append(f"  {sc['dot']} {sc['label']}：{sc['text']}")
            cs = v33.get("clean_slate") or {}
            if cs.get("headline"):
                txt.append(f"  空仓视角(假设未买)：{cs['headline']}")
                if cs.get("plan_line"):
                    txt.append(f"  新波段参考：{cs['plan_line']}")
            em = chk.get("eastmoney_signals") or {}
            if em.get("summary_tag"):
                txt.append(f"  东财同款信号：{em['summary_tag']}")
        txt.append("")

    txt.append(f"二、明日 v4.0 个股候选挂单表（{len(cand_items)} 只）")
    if cand_items:
        for i, c in enumerate(cand_items, 1):
            em_c = c.get("eastmoney_signals") or {}
            em_c_s = f" ｜ 东财:{em_c['trend_state']}({em_c['hist_state']})" if em_c.get("trend_state") else ""
            txt.append(
                f"{i}. {c['name']} ({c['code']}) 现价 {fmt_num(c.get('close'))} ｜ 低吸 {c.get('entry_zone')} ｜ "
                f"ATR损 {fmt_num(c.get('stop_loss_ref'))} ｜ 1R保本 {fmt_num(c.get('breakeven_trigger'))}→{fmt_num(c.get('breakeven_stop'))} ｜ "
                f"第一止盈 {fmt_num(c.get('take_profit_1'))} ｜ {c.get('order_hint') or c.get('max_pos_hint', '')}{em_c_s}"
            )
    else:
        txt.append(f"- 今日已扫描 {cands.get('scanned_count', 0)} 只回踩标的，0 只满足全部严格条件，空仓观望。")
    txt.append("")

    wl_mon = payload.get("watchlist_monitor") or {}
    em_raw = (cands.get("eastmoney_picks") or []) + (wl_mon.get("eastmoney_picks") or [])
    em_seen: set[str] = set()
    em_picks: list[dict[str, Any]] = []
    for ep in em_raw:
        ep_code = str(ep.get("code") or "")
        if ep_code and ep_code not in em_seen:
            em_seen.add(ep_code)
            em_picks.append(ep)
    em_picks.sort(key=lambda x: (x.get("screener_type") == "20日突破", float(x.get("amount_yi") or 0.0)), reverse=True)
    em_picks = em_picks[:12]

    txt.append(f"二B、东方财富同款·精选启动池（{len(em_picks)} 只）")
    if em_picks:
        for i, ep in enumerate(em_picks, 1):
            sub_s = "·".join(ep.get("sub_signals") or [])
            sub_part = f" · {sub_s}" if sub_s else ""
            txt.append(
                f"{i}. {ep['name']} ({ep['code']}) [{ep['screener_type']}{sub_part}] 收{ep['close']:.2f}({ep['pct_chg']:+.2f}%) ｜ "
                f"生命线{ep['ema10']:.2f} · 压力轨{ep['upper_band']:.2f}(距{ep['dist_upper_pct']:+.1f}%)"
            )
    else:
        txt.append(f"- 今日扫描活跃池({cands.get('scanned_count', 0)}只)+自选池({wl_mon.get('active_scanned_count', 0)}只)，0 只触发精选启动。")
    txt.append("")

    etf_ov = payload.get("etf_overlay") or {}
    if etf_ov.get("enabled") and etf_ov.get("items"):
        tgt = etf_ov.get("target")
        txt.append(f"三、v4.0 T+0 闲置现金 ETF 轮动（{etf_ov.get('qualified_count', 0)}/{len(etf_ov.get('items') or [])} 达标 · 闲置{int(etf_ov.get('idle_alloc_pct', 0.5)*100)}%）")
        if tgt:
            txt.append(
                f"- 首选停泊：{tgt['name']}({tgt['code']}) 现价 {tgt['close']:.3f} ｜ 20日动量 {tgt['mom20_pct']:+.2f}% ｜ "
                f"守MA20({tgt['ma20']:.3f})/MA60({tgt['ma60']:.3f}) ｜ {tgt['order_hint']}"
            )
            if tgt.get("is_qdii"):
                alts_s = (" ｜ 同类替代：" + "/".join(tgt["alternatives"])) if tgt.get("alternatives") else ""
                txt.append(f"  ⚠️ 跨境QDII提醒：买入前确认IOPV溢价率≤{etf_ov.get('max_premium_pct', 3.0):.0f}%{alts_s}")
        else:
            txt.append("- 轮动池均破MA20/MA60或动量≤0，闲置资金全部退守货币ETF/现金")
        txt.append(f"- 打底现金：{etf_ov.get('cash_park_hint', '')}")
        txt.append("")

    wl_mon = payload.get("watchlist_monitor") or {}
    if wl_mon.get("enabled"):
        wl_buys = wl_mon.get("buy_signals") or []
        wl_s2 = wl_mon.get("stage2_watch") or []
        txt.append(
            f"三B、我的自选股 v{wl_mon.get('version', '4.0.1')} 监控"
            f"（扫描{wl_mon.get('active_scanned_count', 0)}只 · 买点{len(wl_buys)}只 · 蓄势{wl_mon.get('stage2_total_count', len(wl_s2))}只）"
        )
        if wl_buys:
            for w in wl_buys[:6]:
                r_tag = " ⭐双向共振" if w.get("is_resonance") else ""
                ez_s = f" ｜ 低吸 {w['entry_zone']}" if w.get("entry_zone") else ""
                oh_s = f" ｜ {w['order_hint']}" if w.get("order_hint") else ""
                txt.append(
                    f"- [买点] {w['name']}({w['code']}){r_tag} 收{w['close']:.2f}({fmt_signed(w.get('pct_chg'), 2, '%')}){ez_s} ｜ "
                    f"ATR止损 {w['stop_loss_ref']:.2f} / 1R保本 {w['breakeven_trigger']:.2f} / 第一止盈 {w['take_profit_1']:.2f}{oh_s}"
                )
        else:
            txt.append("- 今日自选池 0 只触发买点。")
        if wl_s2:
            txt.append(
                "- 最强蓄势Top5：" + " ；".join(
                    f"{w['name']}({w['code']} 20日{w.get('mom20_pct', 0):+.1f}%/RSI{w['rsi6']})" for w in wl_s2[:5]
                )
            )
        txt.append("")

    if paper and paper.get("equity") is not None:
        init_k = float(paper.get("initial_capital") or 65000.0) / 10000.0
        p_meta = _summarize_paper_status(paper, reg_info, etf_ov)
        txt.append(f"四、{init_k:.1f} 万本地模拟账户看板")
        txt.append(
            f"- 总资产 {paper['equity']:.2f} 元（净盈亏 {fmt_signed(paper.get('net_pnl_yuan'), 2, '元')} / "
            f"{fmt_signed(paper.get('total_return_pct'), 2, '%')} ｜ 最大回撤 {fmt_dd(paper.get('max_dd_pct'))}）"
        )
        txt.append(f"- {p_meta['slot_summary']} ｜ 现金 {paper['cash']:.2f} 元 ｜ 市值 {paper['market_value']:.2f} 元（仓位 {paper['position_ratio_pct']:.1f}%）")
        for p in (paper.get("positions") or []):
            txt.append(
                f"  持仓 {p['name']}({p['code']}) {p['shares']}股 | {fmt_signed(p.get('pnl_pct'), 2, '%')} | "
                f"损 {p['stop_loss']:.2f} / 盈 {p['tp1']:.2f} | 持{p['hold_days']}/{p_meta['max_hold_days']}日"
            )
        if paper.get("today_events"):
            for e in paper["today_events"]:
                txt.append(f"  今日成交 [{e.get('action')}] {e.get('name')}({e.get('code')}) {e.get('shares')}股 @ {e.get('price'):.2f} | {e.get('reason','')}")
        elif p_meta["quiet_reason"]:
            txt.append(f"- {p_meta['quiet_reason']}")
        if paper.get("pending_orders"):
            txt.append(
                "- 明日模拟挂单：" + " ；".join(
                    f"{o['name']}({o['code']})≤{o['entry_high']:.2f}" for o in paper["pending_orders"][:5]
                )
            )
    plain_text = "\n".join(txt)

    # HTML 版本（极简呼吸感移动端卡片：大数字 + 短标签 + 充足留白，消灭文字墙）
    if reg_key == "bull":
        top_bar, reg_bg, reg_bd, reg_fg = "#DC2626", "#FEF2F2", "#FECACA", "#991B1B"
    elif reg_key == "bear":
        top_bar, reg_bg, reg_bd, reg_fg = "#D97706", "#FFFBEB", "#FDE68A", "#B45309"
    else:
        top_bar, reg_bg, reg_bd, reg_fg = "#2563EB", "#EFF6FF", "#BFDBFE", "#1E40AF"

    trans_html = ""
    if reg_trans.get("changed") or reg_trans.get("ma10_changed"):
        lv = reg_trans.get("level", "warn")
        tb_bg, tb_bd, tb_fg = (
            ("#FEF2F2", "#DC2626", "#991B1B") if lv == "danger"
            else ("#ECFDF5", "#059669", "#065F46") if lv == "bull"
            else ("#EFF6FF", "#2563EB", "#1E40AF") if lv == "improve"
            else ("#FFFBEB", "#D97706", "#92400E")
        )
        trans_html = f"""
    <div style="background:{tb_bg};border:2px solid {tb_bd};border-radius:14px;padding:14px 16px;margin-bottom:14px;">
      <div style="font-size:15px;font-weight:800;color:{tb_fg};">{esc(str(reg_trans.get('subject_tag', '')))} {esc(str(reg_trans.get('headline', '')))}</div>
      <div style="font-size:13px;color:#1E293B;margin-top:6px;line-height:1.6;">{esc(str(reg_trans.get('action', '')))}</div>
    </div>"""

    seas = cands.get("seasonal") or {}
    caution_pill = (
        f'<span style="display:inline-block;background:#FEF3C7;color:#92400E;font-size:11px;font-weight:700;padding:3px 8px;border-radius:999px;margin-left:6px;">{esc(str(seas.get("month")))}月谨慎半仓</span>'
        if seas.get("is_caution_month")
        else ""
    )
    ma10_short = "站稳可开" if ma10_ok is True else ("破线停开" if ma10_ok is False else "待确认")
    ma10_color = "#059669" if ma10_ok is True else ("#DC2626" if ma10_ok is False else "#64748B")
    pos_short = sug_pos.split("（")[0].strip()

    # 1. 持仓指令卡（含股数/市值/浮盈额 + v3.3 5档彩色动作标签 + 4格水位 + v3.3加仓评估 + 3行红黄绿情景指令）
    _verdict_styles = {
        "danger": ("#FEE2E2", "#991B1B"),
        "trim": ("#FFEDD5", "#9A3412"),
        "defend": ("#FEF3C7", "#92400E"),
        "buy_ok": ("#DCFCE7", "#166534"),
        "hold": ("#EFF6FF", "#1E40AF"),
    }
    hold_items_html = ""
    if holding_checks:
        cards = []
        for chk in holding_checks:
            dyn_ex = chk.get("dynamic_exit") or {}
            v33 = chk.get("v33_analysis") or {}
            badge_txt = str(v33.get("verdict_badge") or str(chk.get("action_hint") or "").split("→")[0].strip())
            v_bg, v_fg = _verdict_styles.get(str(v33.get("verdict_level") or "hold"), ("#EFF6FF", "#1E40AF"))

            sh_n = dyn_ex.get("shares") or v33.get("shares")
            mv_y = dyn_ex.get("market_value")
            pnl_y = dyn_ex.get("pnl_yuan")
            sh_badge = f'<span style="font-size:11px;color:#475569;margin-left:5px;">{sh_n}股</span>' if sh_n else ""

            cost_sub = ""
            if dyn_ex.get("close") is not None and dyn_ex.get("cost") is not None:
                p_sub = dyn_ex.get("pnl_pct")
                mv_part = f" · 市值 {mv_y/10000.0:.2f}万" if mv_y else ""
                pnl_y_part = f" / {fmt_signed(pnl_y, 0, '元')}" if pnl_y is not None else ""
                cost_sub = (
                    f'<div style="font-size:11px;color:#64748B;margin-top:3px;">现价 <strong style="color:#0F172A;">{dyn_ex["close"]:.2f}</strong> '
                    f'· 成本 {dyn_ex["cost"]:.2f}{mv_part}</div>'
                    f'<div style="font-size:11px;color:#64748B;margin-top:2px;">浮盈亏 <strong style="color:{chg_color(p_sub)};">{esc(fmt_signed(p_sub, 1, "%"))}{esc(pnl_y_part)}</strong></div>'
                )
            if dyn_ex.get("effective_stop") is not None:
                if dyn_ex.get("is_deep_underwater"):
                    sup_parts = str(dyn_ex.get("near_support") or "--").split(" ", 1)
                    res_parts = str(dyn_ex.get("near_resistance") or "--").split(" ", 1)
                    sup_px, sup_lbl = sup_parts[0], (sup_parts[1].strip("()") if len(sup_parts) > 1 else "支撑")
                    res_px, res_lbl = res_parts[0], (res_parts[1].strip("()") if len(res_parts) > 1 else "压力")
                    dist_sl = round((dyn_ex["close"] - dyn_ex["effective_stop"]) / dyn_ex["close"] * 100.0, 1) if dyn_ex.get("close") else 0.0
                    sl_sub = f"安全垫{dist_sl:.1f}%" if dist_sl > 0 else (f"已破{abs(dist_sl):.1f}%" if dist_sl < 0 else "触及止损")
                    need_up = round((dyn_ex["cost"] / dyn_ex["close"] - 1.0) * 100.0, 1) if dyn_ex.get("close") else 0.0
                    grid_html = f"""<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:10px;">
                      <tr>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#FEF2F2;border:1px solid #FECACA;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#991B1B;">硬止损</div><div style="font-size:14px;font-weight:800;color:#DC2626;margin-top:3px;">{esc(fmt_num(dyn_ex.get('effective_stop')))}</div><div style="font-size:9px;color:#991B1B;margin-top:2px;">{esc(sl_sub)}</div></div></td>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">近支撑</div><div style="font-size:14px;font-weight:800;color:#059669;margin-top:3px;">{esc(sup_px)}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">{esc(sup_lbl)}</div></div></td>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">近压力</div><div style="font-size:14px;font-weight:800;color:#2563EB;margin-top:3px;">{esc(res_px)}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">{esc(res_lbl)}</div></div></td>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">回本价</div><div style="font-size:14px;font-weight:800;color:#0F172A;margin-top:3px;">{esc(fmt_num(dyn_ex.get('cost')))}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">差+{need_up:.1f}%</div></div></td>
                      </tr>
                    </table>"""
                else:
                    ma_lbl = esc(str(dyn_ex.get("trail_ma_name") or "MA5"))
                    ma_v = fmt_num(dyn_ex.get("trail_ma_val"))
                    grid_html = f"""<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:10px;">
                      <tr>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#FEF2F2;border:1px solid #FECACA;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#991B1B;">有效止损</div><div style="font-size:14px;font-weight:800;color:#DC2626;margin-top:3px;">{esc(fmt_num(dyn_ex.get('effective_stop')))}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">纪律红线</div></div></td>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">1R保本</div><div style="font-size:14px;font-weight:800;color:#2563EB;margin-top:3px;">{esc(fmt_num(dyn_ex.get('be_trigger_price')))}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">移至{esc(fmt_num(dyn_ex.get('be_stop_price')))}</div></div></td>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#ECFDF5;border:1px solid #A7F3D0;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#065F46;">第一止盈</div><div style="font-size:14px;font-weight:800;color:#059669;margin-top:3px;">{esc(fmt_num(dyn_ex.get('tp1_price')))}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">目标锁利</div></div></td>
                        <td style="width:25%;padding:3px;vertical-align:top;"><div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 4px;text-align:center;"><div style="font-size:10px;color:#64748B;">追踪{ma_lbl}</div><div style="font-size:14px;font-weight:800;color:#0F172A;margin-top:3px;">{esc(ma_v)}</div><div style="font-size:9px;color:#64748B;margin-top:2px;">余仓离场</div></div></td>
                      </tr>
                    </table>"""
            elif dyn_ex.get("summary_line"):
                grid_html = f'<div style="font-size:12px;color:#1D4ED8;margin-top:8px;">{esc(str(dyn_ex["summary_line"]))}</div>'
            else:
                grid_html = ""

            # 极简金融排版：无套娃边框、无扎眼 Emoji，用 3px 彩色竖条 + 对齐双列 + 底部并排 2 栏状态卡
            v33_box = ""
            if v33.get("scenarios"):
                sc_trs = "".join(
                    f"""<tr>
                      <td style="width:94px;padding:5px 6px 5px 8px;border-left:3px solid {sc['color']};font-size:11px;font-weight:700;color:{sc['color']};white-space:nowrap;vertical-align:top;">{esc(str(sc['label']))}</td>
                      <td style="padding:5px 4px;font-size:12px;color:#1E293B;line-height:1.45;vertical-align:top;">{esc(str(sc['text']))}</td>
                    </tr><tr><td colspan="2" style="height:4px;"></td></tr>"""
                    for sc in v33["scenarios"]
                )
                cs = v33.get("clean_slate") or {}
                cs_st = cs.get("status", "skip")
                cs_t = str(cs.get("short_title") or cs.get("headline") or "--")
                cs_missing_list = cs.get("missing") or []
                csp = cs.get("plan") or {}
                miss_brief = "、".join(str(m) for m in cs_missing_list[:3]) if cs_missing_list else "6/6全过"
                plan_brief = f" · 参考低吸 {csp['entry_zone']}" if csp.get("entry_zone") else ""
                v33_box = f"""
                <div style="border-top:1px solid #E2E8F0;margin-top:10px;padding-top:8px;">
                  <table width="100%" cellpadding="0" cellspacing="0" border="0">
                    {sc_trs}
                  </table>
                </div>
                <div style="background:#F8FAFC;border:1px dashed #CBD5E1;border-radius:8px;padding:6px 9px;margin-top:6px;font-size:11px;color:#475569;line-height:1.45;">
                  <strong>空仓视角</strong>：{esc(cs_t)}（{esc(miss_brief)}）{esc(plan_brief)}
                </div>"""
            else:
                v33_box = "".join(
                    f'<div style="font-size:11px;color:#B45309;margin-top:6px;line-height:1.5;">• {esc(str(a))}</div>'
                    for a in (chk.get("alerts") or [])[:2]
                )

            em = chk.get("eastmoney_signals") or {}
            em_bar_html = ""
            if em.get("summary_tag"):
                em_is_bull = em.get("is_bull_line", True)
                em_bg = "#FEF2F2" if em_is_bull else "#F0FDF4"
                em_bd = "#FECACA" if em_is_bull else "#BBF7D0"
                em_fg = "#991B1B" if em_is_bull else "#065F46"
                em_sigs = em.get("main_signals", []) + em.get("sub_signals", [])
                em_sig_txt = " · ".join(em_sigs) if em_sigs else em.get("hist_state", "")
                em_bar_html = (
                    f'<div style="background:{em_bg};border:1px solid {em_bd};border-radius:8px;padding:6px 9px;margin-top:8px;font-size:11px;color:{em_fg};">'
                    f'<strong>东财主副图</strong>：{esc(str(em["trend_state"]))} · 生命线 {em["ema10"]:.2f} · 压力轨 {em["upper_band"]:.2f} ({em["dist_upper_pct"]:+.1f}%) · <strong>{esc(str(em_sig_txt))}</strong>'
                    f'</div>'
                )

            cards.append(
                f'<div style="border:1px solid #E2E8F0;border-radius:12px;padding:12px 14px;margin-top:10px;">'
                f'<table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                f'<td><span style="font-size:15px;font-weight:800;color:#0F172A;">{esc(str(chk.get("name")))}</span> <span style="font-size:12px;color:#64748B;">{esc(str(chk.get("code")))}</span>{sh_badge}{cost_sub}</td>'
                f'<td style="text-align:right;vertical-align:top;"><span style="background:{v_bg};color:{v_fg};font-size:11px;font-weight:800;padding:4px 9px;border-radius:6px;">{esc(badge_txt)}</span></td>'
                f'</tr></table>'
                f'{grid_html}{em_bar_html}{v33_box}</div>'
            )
        hold_items_html = f"""
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:16px;margin-bottom:14px;">
      <div style="font-size:15px;font-weight:800;color:#0F172A;">持仓操作</div>
      {"".join(cards)}
    </div>"""

    # 2. 明日候选（每只票 1 张独立大字微卡，彻底替代拥挤窄表）
    if cand_items:
        cand_cards = []
        for c in cand_items:
            ord_badge = str(c.get("order_hint") or c.get("max_pos_hint") or "")
            em_c = c.get("eastmoney_signals") or {}
            em_c_pill = ""
            if em_c.get("trend_state"):
                em_c_sigs = em_c.get("main_signals", []) + em_c.get("sub_signals", [])
                em_c_tail = "·".join(em_c_sigs) if em_c_sigs else em_c.get("hist_state", "")
                em_c_pill = f' · 东财 {esc(str(em_c["trend_state"]))}({esc(str(em_c_tail))})'
            cand_cards.append(
                f"""<div style="border:1px solid #E2E8F0;border-radius:12px;padding:12px 14px;margin-top:10px;">
                  <table width="100%" cellpadding="0" cellspacing="0" border="0">
                    <tr>
                      <td>
                        <span style="font-size:15px;font-weight:800;color:#0F172A;">{esc(str(c['name']))}</span>
                        <span style="font-size:12px;color:#64748B;margin-left:4px;">{esc(str(c['code']))}</span>
                        <div style="font-size:11px;color:#64748B;margin-top:2px;">现价 {esc(fmt_num(c.get('close')))} · 成交 {esc(fmt_num(c.get('amount_yi'), 1, '亿'))}{em_c_pill}</div>
                      </td>
                      <td style="text-align:right;vertical-align:top;">
                        <span style="display:inline-block;background:#EFF6FF;border:1px solid #BFDBFE;color:#1E40AF;font-size:11px;font-weight:700;padding:4px 9px;border-radius:8px;">{esc(ord_badge)}</span>
                      </td>
                    </tr>
                  </table>
                  <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:10px;">
                    <tr>
                      <td style="width:34%;padding:3px;vertical-align:top;">
                        <div style="background:#ECFDF5;border:1px solid #A7F3D0;border-radius:8px;padding:8px 4px;text-align:center;">
                          <div style="font-size:10px;color:#065F46;">低吸区间</div>
                          <div style="font-size:13px;font-weight:800;color:#065F46;margin-top:3px;white-space:nowrap;">{esc(str(c.get('entry_zone', '')).replace(' ~ ', '~'))}</div>
                          <div style="font-size:10px;color:#64748B;margin-top:2px;">回踩限价买</div>
                        </div>
                      </td>
                      <td style="width:33%;padding:3px;vertical-align:top;">
                        <div style="background:#FEF2F2;border:1px solid #FECACA;border-radius:8px;padding:8px 4px;text-align:center;">
                          <div style="font-size:10px;color:#991B1B;">ATR止损</div>
                          <div style="font-size:14px;font-weight:800;color:#DC2626;margin-top:3px;">{esc(fmt_num(c.get('stop_loss_ref')))}</div>
                          <div style="font-size:10px;color:#64748B;margin-top:2px;">1R保本 {esc(fmt_num(c.get('breakeven_trigger')))}</div>
                        </div>
                      </td>
                      <td style="width:33%;padding:3px;vertical-align:top;">
                        <div style="background:#EFF6FF;border:1px solid #BFDBFE;border-radius:8px;padding:8px 4px;text-align:center;">
                          <div style="font-size:10px;color:#1E40AF;">第一止盈</div>
                          <div style="font-size:14px;font-weight:800;color:#2563EB;margin-top:3px;">{esc(fmt_num(c.get('take_profit_1')))}</div>
                          <div style="font-size:10px;color:#64748B;margin-top:2px;">盈亏比 {esc(fmt_num(c.get('rr_ratio'), 1))}:1</div>
                        </div>
                      </td>
                    </tr>
                  </table>
                </div>"""
            )
        cand_section = "".join(cand_cards)
    else:
        cand_section = f"""
      <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:14px;margin-top:10px;text-align:center;font-size:13px;color:#475569;">
        今日扫描 {cands.get('scanned_count', 0)} 只回踩标的 · <strong>0 只达标，明日空仓观望</strong>
      </div>"""

    # 3. 本地模拟账户看板（3栏大字 KPI，动态读取初始资金）
    paper_section = ""
    max_pos_cap = max(1, int(reg_info.get("max_positions") or 3))
    if paper and paper.get("equity") is not None:
        init_k = float(paper.get("initial_capital") or 65000.0) / 10000.0
        p_ret = paper.get("total_return_pct")
        p_c = chg_color(p_ret)
        p_meta = _summarize_paper_status(paper, reg_info, etf_ov)
        p_pos = paper.get("positions") or []

        def _fmt_pos_card(p: dict[str, Any]) -> str:
            px = float(p.get("last_price") or p.get("buy_price") or 0.0)
            sl_dist = f" ({(float(p['stop_loss']) / px - 1.0) * 100.0:+.1f}%)" if px > 0 else ""
            tp_dist = f" ({(float(p['tp1']) / px - 1.0) * 100.0:+.1f}%)" if px > 0 else ""
            return (
                f'<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:8px;padding:8px 10px;margin-top:8px;font-size:12px;color:#334155;">'
                f'<strong>{esc(str(p["name"]))}</strong> <span style="color:#64748B;">{p["shares"]}股 · 持{p["hold_days"]}/{p_meta["max_hold_days"]}日</span> ｜ '
                f'<strong style="color:{chg_color(p.get("pnl_pct"))};">{esc(fmt_signed(p.get("pnl_pct"), 2, "%"))}</strong>'
                f'<div style="font-size:11px;color:#64748B;margin-top:3px;">损 {p["stop_loss"]:.2f}{sl_dist} · 盈 {p["tp1"]:.2f}{tp_dist}</div></div>'
            )

        p_pos_html = "".join(_fmt_pos_card(p) for p in p_pos) if p_pos else ""
        ep = paper.get("etf_position")
        if ep:
            p_pos_html += (
                f'<div style="background:#F0FDF4;border:1px solid #BBF7D0;border-radius:8px;padding:8px 10px;margin-top:8px;font-size:12px;color:#065F46;">'
                f'<strong>[T+0 ETF] {esc(str(ep["name"]))}</strong> <span style="color:#047857;">{ep["shares"]}股 · 持{ep.get("hold_days", 0)}日</span> ｜ '
                f'<strong style="color:{chg_color(ep.get("pnl_pct"))};">{esc(fmt_signed(ep.get("pnl_pct"), 2, "%"))}</strong></div>'
            )
        p_ev = paper.get("today_events") or []
        if p_ev:
            p_ev_html = (
                '<div style="background:#FEFCE8;border:1px solid #FEF08A;border-radius:8px;padding:8px 10px;margin-top:8px;">'
                + "".join(
                    f'<div style="font-size:12px;color:#854D0E;line-height:1.5;">[{esc(str(e.get("action")))}] {esc(str(e.get("name")))} {e.get("shares")}股 @ {e.get("price"):.2f} · {esc(str(e.get("reason", "")))}</div>'
                    for e in p_ev
                )
                + "</div>"
            )
        elif p_meta["quiet_reason"]:
            p_ev_html = f'<div style="background:#F8FAFC;border:1px dashed #CBD5E1;border-radius:8px;padding:7px 10px;margin-top:8px;font-size:11px;color:#64748B;line-height:1.5;">{esc(p_meta["quiet_reason"])}</div>'
        else:
            p_ev_html = ""
        p_pend = paper.get("pending_orders") or []
        p_pend_html = (
            '<div style="background:#EFF6FF;border:1px solid #BFDBFE;border-radius:8px;padding:7px 10px;margin-top:8px;font-size:11px;color:#1E40AF;line-height:1.5;">'
            + "<strong>明日模拟挂单</strong>："
            + " · ".join(f'{esc(str(o["name"]))}≤{float(o["entry_high"]):.2f}' for o in p_pend[:5])
            + "</div>"
            if p_pend
            else ""
        )
        paper_section = f"""
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:16px;margin-bottom:14px;">
      <div style="font-size:15px;font-weight:800;color:#0F172A;margin-bottom:10px;">{init_k:.1f} 万本地模拟账户看板</div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 4px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">总资产</div>
              <div style="font-size:16px;font-weight:800;color:#0F172A;margin-top:3px;">{paper['equity']/10000.0:.2f}万</div>
            </div>
          </td>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 4px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">累计收益</div>
              <div style="font-size:16px;font-weight:800;color:{p_c};margin-top:3px;">{esc(fmt_signed(p_ret, 2, '%'))}</div>
            </div>
          </td>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 4px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">最大回撤</div>
              <div style="font-size:16px;font-weight:800;color:#475569;margin-top:3px;">{esc(fmt_dd(paper.get('max_dd_pct')))}</div>
            </div>
          </td>
        </tr>
      </table>
      <div style="font-size:11px;color:#64748B;text-align:center;margin-top:8px;">现金 {paper['cash']/10000.0:.2f}万 · 仓位 {paper['position_ratio_pct']:.0f}% · {esc(p_meta['slot_summary'])}</div>
      {p_pos_html}
      {p_ev_html}
      {p_pend_html}
    </div>"""

    td_disp = fmt_trade_date(td)
    gen_disp = fmt_gen_time(gen_at)
    cand_cap_hint = (
        f'<td style="text-align:right;font-size:11px;color:#64748B;white-space:nowrap;">按序挂单 · 最多{max_pos_cap}仓</td>'
        if cand_items
        else ""
    )

    etf_section = ""
    if etf_ov.get("enabled") and etf_ov.get("items"):
        tgt = etf_ov.get("target")
        if tgt:
            alts_html = (" · 同类替代：" + "/".join(tgt["alternatives"])) if tgt.get("alternatives") else ""
            qdii_note = (
                f'<div style="font-size:11px;color:#B45309;margin-top:6px;">⚠️ 跨境QDII：核对IOPV溢价率 ≤ {etf_ov.get("max_premium_pct", 3.0):.0f}%{esc(alts_html)}</div>'
                if tgt.get("is_qdii")
                else ""
            )
            etf_body = (
                f'<div style="background:#F0FDF4;border:1px solid #BBF7D0;border-radius:10px;padding:11px 12px;margin-top:8px;">'
                f'<div style="font-size:14px;font-weight:800;color:#065F46;">首选停泊：{esc(tgt["name"])} ({esc(tgt["code"])}) · 20日动量 {tgt["mom20_pct"]:+.2f}%</div>'
                f'<div style="font-size:12px;color:#334155;margin-top:4px;">现价 {tgt["close"]:.3f} ｜ 守 MA20({tgt["ma20"]:.3f}) / MA60({tgt["ma60"]:.3f}) ｜ {esc(tgt["order_hint"])}</div>'
                f'{qdii_note}'
                f'</div>'
            )
        else:
            etf_body = (
                '<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 12px;margin-top:8px;font-size:12px;color:#64748B;">'
                '轮动池全部未达标（破 MA20/MA60 或动量≤0），明日闲置资金全部退守货币ETF/现金'
                '</div>'
            )
        etf_section = f"""
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:16px;margin-bottom:14px;">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="font-size:15px;font-weight:800;color:#0F172A;">闲置现金 T+0 ETF 轮动（{etf_ov.get('qualified_count', 0)}/{len(etf_ov.get('items') or [])} 达标）</td>
          <td style="text-align:right;font-size:11px;color:#64748B;white-space:nowrap;">闲置{int(etf_ov.get('idle_alloc_pct', 0.5)*100)}% · T+0免印花税</td>
        </tr>
      </table>
      {etf_body}
      <div style="font-size:11px;color:#64748B;margin-top:8px;">💡 {esc(str(etf_ov.get('cash_park_hint', '')))}；个股触发低吸时盘中秒卖 ETF 腾现金。</div>
    </div>"""

    wl_section = ""
    if wl_mon.get("enabled"):
        wl_buys = wl_mon.get("buy_signals") or []
        wl_s2 = wl_mon.get("stage2_watch") or []
        wl_rows = []
        for w in wl_buys[:6]:
            grp_pill = (
                f'<span style="display:inline-block;background:#F1F5F9;color:#475569;font-size:10px;padding:1px 6px;border-radius:4px;margin-left:5px;">{esc(w["groups"][0])}</span>'
                if w.get("groups") else ""
            )
            res_pill = (
                '<span style="display:inline-block;background:#FEF3C7;border:1px solid #FDE68A;color:#B45309;font-size:10px;font-weight:800;padding:1px 6px;border-radius:4px;margin-left:5px;">⭐双向共振</span>'
                if w.get("is_resonance") else ""
            )
            ord_badge_w = str(w.get("order_hint") or "")
            ord_html_w = (
                f'<span style="display:inline-block;background:#EFF6FF;border:1px solid #BFDBFE;color:#1E40AF;font-size:11px;font-weight:700;padding:3px 8px;border-radius:7px;">{esc(ord_badge_w)}</span>'
                if ord_badge_w else f'<span style="font-size:12px;font-weight:700;color:#065F46;">收 {w["close"]:.2f} ({w["pct_chg"]:+.2f}%)</span>'
            )
            ez_txt = str(w.get("entry_zone") or f"{w['close']:.2f}").replace(" ~ ", "~")
            wl_rows.append(
                f'<div style="border:1px solid #A7F3D0;background:#FFFFFF;border-radius:12px;padding:11px 12px;margin-top:9px;">'
                f'<table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                f'<td><span style="font-size:14px;font-weight:800;color:#0F172A;">🎯 {esc(w["name"])}</span> '
                f'<span style="font-size:11px;color:#64748B;">{esc(w["code"])}</span>{grp_pill}{res_pill}'
                f'<div style="font-size:11px;color:#64748B;margin-top:2px;">收 {w["close"]:.2f} ({w["pct_chg"]:+.2f}%) · 额 {w["amount_yi"]:.1f}亿 · RSI6 {w["rsi6"]}</div></td>'
                f'<td style="text-align:right;vertical-align:top;">{ord_html_w}</td>'
                f'</tr></table>'
                f'<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:8px;"><tr>'
                f'<td style="width:34%;padding:2px;"><div style="background:#ECFDF5;border:1px solid #A7F3D0;border-radius:8px;padding:6px 4px;text-align:center;">'
                f'<div style="font-size:10px;color:#065F46;">低吸区间</div>'
                f'<div style="font-size:12px;font-weight:800;color:#065F46;margin-top:2px;white-space:nowrap;">{esc(ez_txt)}</div>'
                f'</div></td>'
                f'<td style="width:33%;padding:2px;"><div style="background:#FEF2F2;border:1px solid #FECACA;border-radius:8px;padding:6px 4px;text-align:center;">'
                f'<div style="font-size:10px;color:#991B1B;">ATR止损 (-{w["sl_pct"]}%)</div>'
                f'<div style="font-size:13px;font-weight:800;color:#DC2626;margin-top:2px;">{w["stop_loss_ref"]:.2f}</div>'
                f'<div style="font-size:9px;color:#64748B;margin-top:1px;">1R保本 {w["breakeven_trigger"]:.2f}</div>'
                f'</div></td>'
                f'<td style="width:33%;padding:2px;"><div style="background:#EFF6FF;border:1px solid #BFDBFE;border-radius:8px;padding:6px 4px;text-align:center;">'
                f'<div style="font-size:10px;color:#1E40AF;">第一止盈</div>'
                f'<div style="font-size:13px;font-weight:800;color:#2563EB;margin-top:2px;">{w["take_profit_1"]:.2f}</div>'
                f'<div style="font-size:9px;color:#64748B;margin-top:1px;">{w.get("rr_ratio", 2.0):.1f}:1</div>'
                f'</div></td>'
                f'</tr></table></div>'
            )
        if not wl_buys:
            wl_rows.append(
                '<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 12px;margin-top:8px;font-size:12px;color:#64748B;">'
                '今日自选池 0 只触发严格回踩买点</div>'
            )
        if wl_s2:
            s2_pills = []
            for w in wl_s2[:5]:
                miss_short = (w.get("missing") or [""])[0]
                mom_s = f" · 20日{w['mom20_pct']:+.1f}%" if w.get("mom20_pct") is not None else ""
                grp_s = (
                    f'<span style="display:inline-block;background:#F1F5F9;color:#475569;font-size:10px;padding:0px 5px;border-radius:4px;margin-left:4px;">{esc(w["groups"][0])}</span>'
                    if w.get("groups") else ""
                )
                s2_pills.append(
                    f'<div style="font-size:12px;color:#334155;padding:5px 0;border-bottom:1px dashed #E2E8F0;">'
                    f'<strong>{esc(w["name"])}</strong> <span style="color:#64748B;">{esc(w["code"])}</span>{grp_s} · '
                    f'{w["close"]:.2f} ({w["pct_chg"]:+.1f}%){mom_s} · RSI6 {w["rsi6"]} · '
                    f'<span style="color:#B45309;">待{esc(miss_short)}</span></div>'
                )
            wl_rows.append(
                f'<div style="margin-top:10px;padding-top:8px;border-top:1px solid #E2E8F0;">'
                f'<div style="font-size:12px;font-weight:700;color:#475569;margin-bottom:4px;">Stage-2 最强蓄势 Top 5（共 {wl_mon.get("stage2_total_count", len(wl_s2))} 只）</div>'
                f'{"".join(s2_pills)}</div>'
            )
        wl_section = f"""
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:16px;margin-bottom:14px;">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="font-size:15px;font-weight:800;color:#0F172A;">我的自选股 v{esc(str(wl_mon.get('version', '4.0.1')))} 监控</td>
          <td style="text-align:right;font-size:11px;color:#64748B;white-space:nowrap;">买点 {len(wl_buys)} · 蓄势 {wl_mon.get('stage2_total_count', len(wl_s2))}</td>
        </tr>
      </table>
      {"".join(wl_rows)}
    </div>"""

    em_total_hits = int(cands.get("eastmoney_total_hits") or len(em_picks))
    em_mkt_cnt = int(cands.get("eastmoney_market_scanned") or 0)
    if em_picks:
        ep_rows = []
        for ep in em_picks[:10]:
            sub_s = "·".join(ep.get("sub_signals") or [])
            badge_ep = f"{ep['screener_type']}" + (f" · {sub_s}" if sub_s else "")
            pass_tag = "" if ep.get("passed_indicator_filter", True) else f' <span style="color:#B45309;font-size:10px;">({esc(str(ep.get("filter_reason", "观察")))})</span>'
            ep_rows.append(
                f'<div style="font-size:12px;color:#334155;padding:7px 0;border-bottom:1px dashed #E2E8F0;">'
                f'<div><strong>{esc(str(ep["name"]))}</strong> <span style="color:#64748B;">{esc(str(ep["code"]))}</span> '
                f'<span style="display:inline-block;background:#FEF2F2;border:1px solid #FECACA;color:#991B1B;font-size:10px;font-weight:700;padding:1px 6px;border-radius:4px;margin-left:4px;">{esc(badge_ep)}</span>{pass_tag}</div>'
                f'<div style="font-size:11px;color:#64748B;margin-top:2px;">收 {ep["close"]:.2f} ({ep["pct_chg"]:+.2f}%) · 额 {ep.get("amount_yi", 0):.1f}亿 · 生命线 {ep["ema10"]:.2f} / 压力轨 {ep["upper_band"]:.2f} ({ep["dist_upper_pct"]:+.1f}%)</div>'
                f'</div>'
            )
        em_body_html = f'<div style="margin-top:6px;">{"".join(ep_rows)}</div>'
    else:
        em_body_html = (
            f'<div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 12px;margin-top:8px;font-size:12px;color:#64748B;">'
            f'今日扫描全市场Top{em_mkt_cnt}+自选池({wl_mon.get("active_scanned_count", 0)}只) · 0 只触发精选启动'
            f'</div>'
        )
    em_picks_section = f"""
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:16px;margin-bottom:14px;">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="font-size:15px;font-weight:800;color:#0F172A;">东方财富同款·精选启动池（{em_total_hits} 只）</td>
          <td style="text-align:right;font-size:11px;color:#64748B;white-space:nowrap;">Top{em_mkt_cnt}+自选 · 展示前10</td>
        </tr>
      </table>
      {em_body_html}
    </div>"""

    one_line_action = (
        "大盘破MA10 · 实盘仅盯持仓止盈止损；模拟盘按东财4公式信号照常演练"
        if ma10_ok is False
        else f"大盘站稳MA10 · 严控总仓{pos_short}，按东财精选+低吸区间分批挂单"
    )

    html_text = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><meta name="color-scheme" content="light dark"></head>
<body style="margin:0;padding:0;background-color:#F1F5F9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;color:#0F172A;">
  <div style="max-width:600px;margin:0 auto;padding:14px 12px;">
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-top:4px solid {top_bar};border-radius:14px;padding:16px;margin-bottom:14px;">
      <div style="font-size:10px;font-weight:700;letter-spacing:0.8px;color:#94A3B8;margin-bottom:4px;">MUSE·回澜 V4.0 · 30秒行动流</div>
      <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:12px;">
        <tr>
          <td style="font-size:17px;font-weight:800;color:#0F172A;vertical-align:middle;">明日交易计划 · {esc(td_disp)}</td>
          <td style="text-align:right;vertical-align:middle;white-space:nowrap;">{caution_pill}</td>
        </tr>
      </table>
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="width:33.3%;padding:3px;">
            <div style="background:{reg_bg};border:1px solid {reg_bd};border-radius:10px;padding:10px 4px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">牛熊体制</div>
              <div style="font-size:16px;font-weight:800;color:{reg_fg};margin-top:3px;">{esc(reg_label)}</div>
              <div style="font-size:10px;color:#64748B;margin-top:2px;">宽基 {esc(fmt_num(reg_info.get('breadth_ma60_pct'), 0, '%'))}</div>
            </div>
          </td>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 4px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">仓位上限</div>
              <div style="font-size:15px;font-weight:800;color:#0F172A;margin-top:3px;">{esc(pos_short)}</div>
              <div style="font-size:10px;color:#64748B;margin-top:2px;">持≤{esc(str(reg_info.get('max_hold_days', 10)))}日 · 破{esc(str(reg_info.get('trailing_ma', 'MA5')))}走</div>
            </div>
          </td>
          <td style="width:33.3%;padding:3px;">
            <div style="background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:10px 4px;text-align:center;">
              <div style="font-size:10px;color:#64748B;">MA10 闸门</div>
              <div style="font-size:15px;font-weight:800;color:{ma10_color};margin-top:3px;">{esc(ma10_short)}</div>
              <div style="font-size:10px;color:#64748B;margin-top:2px;">情绪 {esc(str(strat.get('env_grade', '震荡')))}</div>
            </div>
          </td>
        </tr>
      </table>
      <div style="background:#F8FAFC;border-left:3px solid {top_bar};border-radius:6px;padding:8px 10px;margin-top:10px;font-size:12px;color:#1E293B;font-weight:600;">
        明日结论：{esc(one_line_action)}
      </div>
    </div>
    {trans_html}
    {hold_items_html}
    {em_picks_section}
    <div style="background:#FFFFFF;border:1px solid #E2E8F0;border-radius:14px;padding:16px;margin-bottom:14px;">
      <table width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="font-size:15px;font-weight:800;color:#0F172A;">明日候选（{len(cand_items)} 只）</td>
          {cand_cap_hint}
        </tr>
      </table>
      {cand_section}
    </div>
    {paper_section}
    {etf_section}
    <div style="text-align:center;font-size:11px;color:#94A3B8;padding:2px 0 12px;">
      Muse·回澜 v4.0 · {esc(gen_disp)} · 全量四维数据见同日 [A股复盘]
    </div>
  </div>
</body>
</html>"""
    return subject, plain_text, html_text


def push_action_plan_email(email_cfg: dict[str, Any], payload: dict[str, Any]) -> bool:
    """发送盘后精简行动决策邮件 `[🎯交易计划]`（轻量化无大附件，专供手机 30 秒决策）。"""
    if not email_cfg or email_cfg.get("enabled") is not True:
        return False

    smtp_host = str(email_cfg.get("smtp_host") or "smtp.gmail.com").strip()
    smtp_port = int(email_cfg.get("smtp_port") or 465)
    sender = str(email_cfg.get("sender_email") or os.environ.get("MUSE_EMAIL_SENDER", "")).strip()
    password = str(os.environ.get("MUSE_EMAIL_PASSWORD") or email_cfg.get("app_password") or "").replace(" ", "").strip()
    recipient = str(email_cfg.get("to_email") or sender).strip()
    if not sender or not password or not recipient:
        return False

    subject, plain_text, html_text = render_action_plan_email(payload, language=email_cfg.get("language", "zh"))
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(plain_text, subtype="plain", charset="utf-8")
    msg.add_alternative(html_text, subtype="html", charset="utf-8")

    try:
        context = ssl.create_default_context()
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30, context=context) as server:
                server.login(sender, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(sender, password)
                server.send_message(msg)
    except Exception as exc:
        print("[Email]", "Plan failed" if email_cfg.get("language") == "en" else "交易计划推送失败", type(exc).__name__, file=sys.stderr)
        return False
    print("[Email] Plan sent" if email_cfg.get("language") == "en" else "[Email] 交易计划推送成功")
    return True


def send_latest_report_email(config: dict[str, Any]) -> int:
    """直接将 output 目录下最新一份已生成的报告发送到邮箱（盘后终版自动同步发 [🎯交易计划] + [A股复盘] 两封）。"""
    language = config.get("language", "zh")
    email_cfg = dict(config.get("email") or {}, language=language)
    if email_cfg.get("enabled") is not True:
        print("[Email] Disabled." if language == "en" else "[Email] 邮件推送未启用。", file=sys.stderr)
        return 1
    output_dir = BASE_DIR / (config.get("output_dir") or "output")
    md_files = sorted(output_dir.glob("muse_report_*.md"))
    if not md_files:
        print("[Email] No saved report." if language == "en" else "[Email] 未找到已生成的报告。", file=sys.stderr)
        return 1

    latest_md = md_files[-1]
    trade_date = latest_md.stem.replace("muse_report_", "")
    latest_json = latest_md.with_suffix(".json")

    md_text = latest_md.read_text(encoding="utf-8")
    html_text = None
    subject_tag = ""
    slot_label = "盘后复盘"
    payload_obj: dict[str, Any] | None = None
    if latest_json.exists():
        try:
            payload_obj = json.loads(latest_json.read_text(encoding="utf-8"))
            is_post = not bool(payload_obj.get("is_intraday", False))
            html_text = render_html_report(payload_obj, compact_archive=is_post, language=language)
            if language == "en":
                md_text = render_markdown_report(payload_obj, language=language)
            elif md_text.startswith("# Muse · A-share radar"):
                md_text = render_markdown_report(payload_obj)
            slot_label = str(payload_obj.get("slot_label") or slot_label)
            subject_tag = str(((payload_obj.get("strategy") or {}).get("regime_transition") or {}).get("subject_tag") or "")
        except Exception as exc:
            print("[Email]", "Plain text only" if language == "en" else "仅发送纯文本", type(exc).__name__, file=sys.stderr)
            payload_obj = None
            html_text = None

    if payload_obj is None and (md_text.startswith("# Muse · A-share radar") != (language == "en")):
        print("跨语言重发需要有效的 JSON 报告 / A valid JSON report is required to switch languages.", file=sys.stderr)
        return 1

    ok_full = push_email(
        email_cfg,
        trade_date,
        md_text,
        html_text=html_text,
        md_path=latest_md,
        json_path=latest_json if latest_json.exists() else None,
        slot_label=slot_label,
        subject_tag=subject_tag,
    )
    ok_plan = True
    if payload_obj is not None and not payload_obj.get("is_intraday", False):
        ok_plan = push_action_plan_email(email_cfg, payload_obj)
    return 0 if (ok_full and ok_plan) else 1


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Muse A股量化看盘四维共振数据采集器 / Muse A-share collector")
    parser.add_argument("--config", default=str(BASE_DIR / "config.json"), help="配置文件路径 / Configuration file")
    parser.add_argument("--date", default="", help="指定交易日 YYYYMMDD（留空自动取最近交易日） / Trading date YYYYMMDD (default latest)")
    parser.add_argument("--slot", default="", help="自定义时段标签（例如 10:00早盘 / 14:30尾盘） / Custom session label")
    parser.add_argument("--only-trading-day", action="store_true", help="仅在 A 股交易日执行，非交易日（周末/节假日）直接跳过 / Skip non-trading days")
    parser.add_argument("--no-webhook", action="store_true", help="跳过 Webhook 推送 / Disable webhook")
    parser.add_argument("--no-email", action="store_true", help="跳过 Gmail/SMTP 邮件推送 / Disable SMTP")
    parser.add_argument("--no-holdings-sync", action="store_true", help="跳过从邮箱读取 [持仓同步] 邮件，直接沿用上次/本地名单 / Skip IMAP and use saved holdings")
    parser.add_argument("--send-latest", action="store_true", help="不重跑行情，直接把最新一份报告发到配置邮箱（测试用） / Resend latest report without fetching quotes")
    parser.add_argument("--lang", choices=("zh", "en"), help="覆盖配置的语言 / Override the report language")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print("Configuration file not found." if args.lang == "en" else "找不到配置文件。", file=sys.stderr)
        return 1

    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    language = args.lang or config.get("language", "zh")
    if language not in ("zh", "en"):
        parser.error("language 仅支持 zh 或 en / Choose zh or en")
    config["language"] = language
    en = language == "en"
    if config.get("email"):
        config["email"]["language"] = language

    if args.send_latest:
        if args.no_email:
            parser.error("--send-latest conflicts with --no-email" if en else "--send-latest 与 --no-email 不能同时使用")
        return send_latest_report_email(config)

    if args.only_trading_day and not is_trading_day(dt.date.today()):
        print("Skipped non-trading day." if en else f"[跳过] 今日 ({dt.date.today().isoformat()}) 非 A 股交易日，不执行推送。")
        return 0

    print("[0/6] Checking holdings sync…" if en else "[0/6] 检查并同步最新 [持仓同步] 邮件...")
    holdings_cfg, holdings_sync_info = sync_holdings_before_report(
        config,
        base_dir=BASE_DIR,
        skip_sync=args.no_holdings_sync,
    )
    print(locale_output.SYNC.get(holdings_sync_info.get("status"), "Sync status unknown") if en
          else f"      -> {holdings_sync_info['summary_note']}")

    trade_date = resolve_trade_date(args.date or config.get("trade_date") or None)
    auto_slot, is_intraday = detect_slot_label(dt.datetime.now(), trade_date)
    slot_label = args.slot.strip() or auto_slot

    output_dir = BASE_DIR / (config.get("output_dir") or "output")
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/6] Trading date {trade_date} ({locale_output.SLOTS.get(slot_label, slot_label)})" if en
          else f"[1/6] 目标交易日: {trade_date} ({slot_label})")
    print("[2/6] Market turnover and sentiment…" if en else "[2/6] 拉取大盘量能与情绪周期...")
    market = fetch_market_overview(trade_date, output_dir=output_dir, is_intraday=is_intraday)

    print("[3/6] Limit-up streaks and themes…" if en else "[3/6] 拉取涨停连板梯队与细分概念板块...")
    ladder = fetch_limit_up_ladder(trade_date)
    all_concepts: list[str] = []
    watch_codes: set[str] = set()
    for h in holdings_cfg:
        watch_codes.add(str(h["code"]).zfill(6))
        all_concepts.extend(h.get("concepts", []))
    concepts = fetch_concept_boards(all_concepts, ladder.get("raw_zt_records", []))

    if is_intraday:
        print("[4/6] Dragon–Tiger list available after close." if en else "[4/6] 当前为盘中时段，跳过龙虎榜（龙虎榜盘后披露）...")
        lhb = {"total_listed": 0, "watch_hits": [], "top_net_buy": [], "errors": []}
    else:
        print("[4/6] Dragon–Tiger seats…" if en else "[4/6] 拉取龙虎榜席位数据...")
        lhb = fetch_lhb_summary(trade_date, watch_codes)

    print("[5/6] Adjusted indicators and position limits…" if en else "[5/6] 计算持仓股前复权技术指标与策略纪律...")
    sh_pct = market.get("indices", {}).get("上证指数", {}).get("pct_chg")
    holdings_analysis = [analyze_holding(h, trade_date, sh_pct, is_intraday=is_intraday) for h in holdings_cfg]
    strategy_params = load_strategy_params(BASE_DIR)
    strategy_summary = evaluate_strategy_signals(market, concepts, holdings_analysis, params=strategy_params)
    strategy_summary["regime_transition"] = detect_regime_transition(
        output_dir, trade_date, strategy_summary, index_trend=market.get("index_trend")
    )

    print("[6/6] Checking T+1/T+3 outcomes and screening candidates…" if en else "[6/6] 验证上期候选池（T+1/T+3）、更新策略进化台账并筛选今日候选池...")
    prev_review = verify_prev_candidates(output_dir, trade_date, offset=1)
    prev_review_t3 = verify_prev_candidates(output_dir, trade_date, offset=3)
    if not is_intraday:
        record_verification_to_ledger(
            output_dir,
            trade_date,
            prev_review,
            prev_review_t3,
            params_version=str(strategy_params.get("version") or "1.0.0"),
        )
    evolution_report = build_evolution_report(output_dir, params=strategy_params)
    candidates_data = screen_mainline_candidates(
        concepts,
        strategy_summary,
        holdings_cfg,
        trade_date,
        params=strategy_params,
        lhb=lhb,
        ladder=ladder,
    )
    candidates_data["prev_review"] = prev_review
    candidates_data["prev_review_t3"] = prev_review_t3
    candidates_data["evolution"] = evolution_report

    paper_path = output_dir / "paper_account.json"
    etf_overlay = compute_etf_overlay_plan(trade_date, params=strategy_params)
    mainline_codes = {
        str(c.get("code") or "").zfill(6)
        for c in (candidates_data.get("items") or [])
        if c.get("code")
    }
    watchlist_monitor = scan_eastmoney_watchlist_v4(
        config=config,
        trade_date=trade_date,
        params=strategy_params,
        strategy=strategy_summary,
        holdings_cfg=holdings_cfg,
        fetch_quotes_fn=fetch_tencent_quotes,
        fetch_kline_fn=fetch_tencent_qfq_kline,
        to_tx_symbol_fn=to_tx_symbol,
        seasonal_profile=candidates_data.get("seasonal"),
        trade_plan_fn=compute_dynamic_trade_plan,
        mainline_candidate_codes=mainline_codes,
    )
    em_scan = scan_market_active_eastmoney_picks(
        trade_date=trade_date,
        strategy=strategy_summary,
        params=strategy_params,
        extra_picks=(candidates_data.get("eastmoney_picks") or []) + (watchlist_monitor.get("eastmoney_picks") or []),
        max_pool=300,
        max_picks=12,
    )
    candidates_data["eastmoney_picks"] = em_scan["picks"]
    candidates_data["eastmoney_total_hits"] = em_scan["total_hits"]
    candidates_data["eastmoney_market_scanned"] = em_scan["scanned_market_count"]
    candidates_data["eastmoney_trade_orders"] = em_scan["trade_orders"]
    if is_intraday:
        paper_snapshot = paper_preview_intraday(trade_date, params=strategy_params, paper_path=paper_path)
    else:
        paper_snapshot = paper_settle_post_close(
            trade_date,
            candidates_data,
            strategy_summary,
            params=strategy_params,
            paper_path=paper_path,
            etf_overlay=etf_overlay,
        )
    if paper_snapshot and paper_snapshot.get("cash") is not None:
        # 用模拟盘真实可用现金刷新参考手数显示
        etf_overlay = compute_etf_overlay_plan(
            trade_date,
            params=strategy_params,
            available_cash=float(paper_snapshot["cash"]),
        ) if etf_overlay.get("enabled") else etf_overlay

    payload = {
        "trade_date": trade_date,
        "slot_label": slot_label,
        "is_intraday": is_intraday,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "holdings_sync": holdings_sync_info,
        "market": market,
        "strategy": strategy_summary,
        "ladder": {k: v for k, v in ladder.items() if k != "raw_zt_records"},
        "concepts": concepts,
        "lhb": lhb,
        "holdings": holdings_analysis,
        "etf_overlay": etf_overlay,
        "watchlist_monitor": watchlist_monitor,
        "candidates": candidates_data,
        "paper_account": paper_snapshot,
    }

    md_text = render_markdown_report(payload, language=language)
    md_path = output_dir / f"muse_report_{trade_date}.md"
    json_path = output_dir / f"muse_report_{trade_date}.json"

    md_path.write_text(md_text, encoding="utf-8")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n[Done] Markdown · {md_path}" if en else f"\n[完成] Markdown 报告: {md_path}")
    print(f"[Done] JSON · {json_path}" if en else f"[完成] JSON 数据包:   {json_path}")

    if not args.no_webhook and config.get("webhook_url"):
        push_webhook(config["webhook_url"], payload, md_text, language=language)

    if not args.no_email and config.get("email", {}).get("enabled") is True:
        html_text = render_html_report(payload, compact_archive=(not is_intraday), language=language)
        push_email(
            config["email"],
            trade_date,
            md_text,
            html_text=html_text,
            md_path=md_path,
            json_path=json_path,
            slot_label=slot_label,
            subject_tag=str((strategy_summary.get("regime_transition") or {}).get("subject_tag") or ""),
        )
        # 盘后终版自动另发一封精简行动决策信 `[🎯交易计划]`（牛熊切换 + 持仓动态水位 + 明日候选表 + 6.5万模拟盘）
        if not is_intraday:
            push_action_plan_email(config["email"], payload)

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"生成报告失败 / Report failed ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)
