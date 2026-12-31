#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地 65,000 元前瞻模拟账户引擎 (paper_trader.py)

核心特性：
1. 与真实持仓 config.json 彻底隔离，独立持久化账本于 output/paper_account.json（原子写盘防损坏）；
2. 100% 对齐 v3.3.0 (V4_01) 规则：分板 ATR 止损、按实成交价重锚 TP1、1R 自动保本(+0.5%)、满期浮盈>=3%豁免(上限22日)、
   100 股整手、T+1、涨跌停约束、双边佣金(最低5元)+印花税(0.05%)+单边滑点(0.05%)、8%回撤熔断与谨慎月半仓；
3. 真·零后视镜双模式：
   - 14:50 尾盘锁价模式 (`python paper_trader.py tail`)：用 14:50 当下实时价直接判定并锁死尾盘止损/破均线/换股决策，17:15 盘后严格尊重 14:50 结果绝不反悔；
   - 17:15 盘后终版模式（接入 fetch_ashare_radar.py 自动执行）：若当日未跑 14:50 锁价，则自动以收盘价兜底结算持仓，并核销昨日挂单、生成明日挂单；
   - 盘中只读预览模式：盘中运行仅展示模拟持仓实时浮盈亏与预警，绝不修改账本；
4. 幂等防重 + 缺日补账 (`python paper_trader.py catchup`) + 随时重置 (`python paper_trader.py reset --capital 65000`)。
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
from pathlib import Path
from typing import Any, Callable

# Windows 任务计划程序使用 pythonw.exe 无控制台运行时，sys.stdout/stderr 可能为 None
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

import numpy as np
import pandas as pd
import requests

import report_locale as locale_output
from strategy_evolution import load_strategy_params

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "output"
DEFAULT_PAPER_PATH = OUTPUT_DIR / "paper_account.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _norm_date(d: str) -> str:
    s = str(d or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _is_20cm(code: str) -> bool:
    c = str(code).zfill(6)
    return c.startswith(("300", "301", "688", "689"))


def _to_tx_symbol(code: str) -> str:
    c = str(code).strip().lower()
    if c.startswith(("sh", "sz", "bj")):
        return c
    c = c.zfill(6)
    if c.startswith(("5", "6", "9")):
        return f"sh{c}"
    if c.startswith(("4", "8")):
        return f"bj{c}"
    return f"sz{c}"


def calc_fee(amount: float, is_sell: bool) -> float:
    comm = max(5.0, amount * 0.00025)
    tax = amount * 0.0005 if is_sell else 0.0
    return round(comm + tax, 2)


# ---------------------------------------------------------------------------
# 行情抓取（直连腾讯免限流；可注入 mock 便于单元测试）
# ---------------------------------------------------------------------------

def fetch_tx_kline_df(code: str, count: int = 35) -> pd.DataFrame | None:
    sym = _to_tx_symbol(code)
    tx_urls = (
        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param={sym},day,,,{count},qfq",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{count},qfq",
    )
    parsed: list[dict[str, Any]] = []
    for url in tx_urls:
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=10)
            if r.status_code != 200:
                continue
            data = r.json().get("data", {}).get(sym, {})
            rows = data.get("qfqday") or data.get("day") or []
            if not rows:
                continue
            parsed = [
                {
                    "date": str(item[0]),
                    "open": float(item[1]),
                    "close": float(item[2]),
                    "high": float(item[3]),
                    "low": float(item[4]),
                    "volume": float(item[5]),
                }
                for item in rows
                if len(item) >= 6
            ]
            if parsed:
                break
        except Exception:
            continue

    if not parsed:
        try:
            sina_url = (
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_k=/"
                f"CN_MarketDataService.getKLineData?symbol={sym}&scale=240&ma=no&datalen={count}"
            )
            r = requests.get(sina_url, headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}, timeout=10)
            if r.status_code == 200 and "_k=(" in r.text:
                body = r.text.split("_k=(", 1)[1].rsplit(");", 1)[0]
                rows = json.loads(body)
                parsed = [
                    {
                        "date": str(x["day"]),
                        "open": float(x["open"]),
                        "close": float(x["close"]),
                        "high": float(x["high"]),
                        "low": float(x["low"]),
                        "volume": float(x["volume"]),
                    }
                    for x in rows
                    if isinstance(x, dict) and x.get("day")
                ]
        except Exception:
            pass

    if not parsed:
        return None
    df = pd.DataFrame(parsed).drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    df["prev_close"] = df["close"].shift(1)
    df["ma5"] = df["close"].rolling(5).mean()
    df["ma10"] = df["close"].rolling(10).mean()
    return df


def fetch_tx_live_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    if not codes:
        return {}
    syms = [_to_tx_symbol(c) for c in codes]
    url = "https://qt.gtimg.cn/q=" + ",".join(syms)
    out: dict[str, dict[str, Any]] = {}
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=10)
        r.encoding = "gbk"
        for line in r.text.strip().splitlines():
            if "=" not in line or "~" not in line:
                continue
            body = line.split("=", 1)[1].strip().strip('";')
            parts = body.split("~")
            if len(parts) < 35:
                continue
            code = str(parts[2]).zfill(6)
            close = float(parts[3]) if parts[3] else None
            prev_c = float(parts[4]) if parts[4] else None
            open_p = float(parts[5]) if parts[5] else close
            high_p = float(parts[33]) if parts[33] else close
            low_p = float(parts[34]) if parts[34] else close
            ts_raw = str(parts[30]) if len(parts) > 30 else ""
            q_date = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}" if len(ts_raw) >= 8 and ts_raw[:8].isdigit() else ""
            if close is not None and close > 0:
                out[code] = {
                    "date": q_date,
                    "open": open_p or close,
                    "close": close,
                    "high": high_p or close,
                    "low": low_p or close,
                    "prev_close": prev_c or close,
                }
    except Exception:
        pass
    return out


def fetch_bar_for_date(code: str, target_date: str) -> dict[str, Any] | None:
    """获取 target_date (YYYY-MM-DD) 的真实 OHLC + MA5/MA10；若盘后 K 线尚未落库，自动用当日腾讯快照补齐。"""
    td = _norm_date(target_date)
    df = fetch_tx_kline_df(code, count=35)
    live = fetch_tx_live_quotes([code]).get(str(code).zfill(6))

    if df is not None and not df.empty:
        # 若腾讯历史 K 线尚未更新到今日，用当日实时快照拼接一行再算 MA5/MA10
        last_d = str(df.iloc[-1]["date"])
        if last_d < td and live and live.get("date") == td:
            extra = pd.DataFrame([{
                "date": td,
                "open": live["open"],
                "close": live["close"],
                "high": live["high"],
                "low": live["low"],
                "volume": 0.0,
            }])
            df = pd.concat([df[["date", "open", "close", "high", "low", "volume"]], extra], ignore_index=True)
            df["prev_close"] = df["close"].shift(1)
            df["ma5"] = df["close"].rolling(5).mean()
            df["ma10"] = df["close"].rolling(10).mean()

        sub = df[df["date"] == td]
        if not sub.empty:
            row = sub.iloc[-1]
            return {
                "date": td,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "prev_close": float(row["prev_close"]) if not pd.isna(row["prev_close"]) else float(row["close"]),
                "ma5": float(row["ma5"]) if not pd.isna(row["ma5"]) else None,
                "ma10": float(row["ma10"]) if not pd.isna(row["ma10"]) else None,
            }

    if live and (not live.get("date") or live["date"] == td):
        return {
            "date": td,
            "open": float(live["open"]),
            "high": float(live["high"]),
            "low": float(live["low"]),
            "close": float(live["close"]),
            "prev_close": float(live["prev_close"]),
            "ma5": None,
            "ma10": None,
        }
    return None


# ---------------------------------------------------------------------------
# 账本持久化（原子写入）
# ---------------------------------------------------------------------------

def create_empty_account(initial_capital: float = 65000.0, start_date: str = "") -> dict[str, Any]:
    td = _norm_date(start_date) or dt.date.today().isoformat()
    cap = round(float(initial_capital), 2)
    return {
        "version": 1,
        "created_at": td,
        "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "initial_capital": cap,
        "cash": cap,
        "peak_equity": cap,
        "last_settled_date": "",
        "tail_locked_date": "",
        "positions": {},
        "etf_position": None,
        "pending_orders": [],
        "pending_etf_order": None,
        "trades": [],
        "equity_curve": [
            {"date": td, "equity": cap, "cash": cap, "market_value": 0.0, "positions_count": 0}
        ],
    }


def load_paper_account(path: Path = DEFAULT_PAPER_PATH, initial_capital: float = 65000.0) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "cash" in data and "positions" in data:
                return data
        except Exception:
            pass
    return create_empty_account(initial_capital=initial_capital)


def save_paper_account(account: dict[str, Any], path: Path = DEFAULT_PAPER_PATH) -> None:
    account["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(account, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# 挂单构建 & 核心撮合逻辑（严格对齐 v3.3.0 / V4_01）
# ---------------------------------------------------------------------------

def build_pending_orders_from_candidates(
    candidates: dict[str, Any] | None,
    strategy: dict[str, Any] | None,
    trade_date: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """将今日盘后终版候选池打包为明日待撮合挂单（支持东财条件选股+指标打分优先）。"""
    if not candidates:
        return []
    pe_cfg = (params or {}).get("paper_eastmoney") or {}
    use_em = pe_cfg.get("enabled") is True
    em_orders = candidates.get("eastmoney_trade_orders") or []
    items = em_orders if (use_em and em_orders) else (candidates.get("items") or [])
    if not items:
        return []
    td = _norm_date(trade_date)
    strat = strategy or {}
    reg = strat.get("market_regime_info") or {}
    seas = candidates.get("seasonal") or {}
    # Never inherit a more permissive policy from an imported report.
    bypass_gate = bool(use_em and em_orders and pe_cfg.get("respect_regime_gate") is False)

    orders: list[dict[str, Any]] = []
    for c in items:
        code = str(c.get("code") or "").zfill(6)
        if not code:
            continue
        orders.append({
            "signal_date": td,
            "code": code,
            "name": str(c.get("name") or code),
            "board": str(c.get("board") or ""),
            "is20": _is_20cm(code),
            "close": float(c.get("close") or 0.0),
            "entry_low": float(c.get("entry_low") or 0.0),
            "entry_high": float(c.get("entry_high") or 0.0),
            "stop_loss_ref": float(c.get("stop_loss_ref") or 0.0),
            "take_profit_1": float(c.get("take_profit_1") or 0.0),
            "breakeven_trigger": float(c.get("breakeven_trigger") or 0.0),
            "breakeven_stop": float(c.get("breakeven_stop") or 0.0),
            "regime_key": str(reg.get("regime_key") or strat.get("market_regime_key") or "osc"),
            "regime_label": str(reg.get("regime_label") or strat.get("market_regime") or "结构震荡"),
            "max_positions": int(reg.get("max_positions", 3)),
            "slot_mult": float(reg.get("slot_mult", 1.0)),
            "tp_rr": float(reg.get("tp_rr", 2.0)),
            "tp_full_exit": bool(reg.get("tp_full_exit", False)),
            "trailing_ma": str(reg.get("trailing_ma", "MA5")).lower(),
            "max_hold_days": int(reg.get("max_hold_days", 10)),
            "is_caution_month": bool(seas.get("is_caution_month", False)),
            "index_ma10_ok": strat.get("index_ma10_ok", True),
            "env_grade": str(strat.get("env_grade") or candidates.get("env_grade") or "结构震荡"),
            "bypass_regime_gate": bypass_gate and c.get("bypass_regime_gate", True) is True,
            "signal_source": str(c.get("signal_source") or ("eastmoney" if (use_em and em_orders) else "v4.0")),
        })
    return orders


def calc_etf_fee(amount: float) -> float:
    """ETF 免印花税，仅双边佣金（0.025%，最低 5 元）。"""
    return round(max(5.0, amount * 0.00025), 2)


def build_pending_etf_order(etf_overlay: dict[str, Any] | None, trade_date: str) -> dict[str, Any] | None:
    """将今日盘后 v4.0 T+0 ETF 轮动计划打包为明日待执行指令（零未来函数）。"""
    if not etf_overlay or not etf_overlay.get("enabled"):
        return None
    td = _norm_date(trade_date)
    tgt = etf_overlay.get("target")
    qual_codes = [str(it["code"]).zfill(6) for it in (etf_overlay.get("items") or []) if it.get("qualified")]
    return {
        "signal_date": td,
        "qualified_codes": qual_codes,
        "target": {
            "code": str(tgt["code"]).zfill(6),
            "name": str(tgt.get("name") or tgt["code"]),
            "close": float(tgt.get("close") or 0.0),
            "ma20": float(tgt.get("ma20") or 0.0),
            "ma60": float(tgt.get("ma60") or 0.0),
            "mom20_pct": float(tgt.get("mom20_pct") or 0.0),
        } if tgt else None,
    }


def _sell_etf_position(
    account: dict[str, Any],
    sell_shares: int,
    raw_price: float,
    today: str,
    reason: str,
    slippage: float = 0.0005,
) -> dict[str, Any] | None:
    ep = account.get("etf_position")
    if not ep or sell_shares <= 0:
        return None
    sh = (min(int(sell_shares), int(ep["shares"])) // 100) * 100
    if sh < 100:
        return None
    sell_p = round(raw_price * (1.0 - slippage), 3)
    proceeds = sell_p * sh
    fee = calc_etf_fee(proceeds)
    part_cost = float(ep["cost_basis"]) * (sh / int(ep["shares"]))
    pnl_yuan = round((proceeds - fee) - part_cost, 2)
    pnl_pct = round(((proceeds - fee) / part_cost - 1.0) * 100.0, 2) if part_cost > 0 else 0.0
    account["cash"] = round(float(account["cash"]) + (proceeds - fee), 2)
    ev = {
        "date": today,
        "action": "ETF_SELL",
        "code": ep["code"],
        "name": ep.get("name", ep["code"]),
        "price": sell_p,
        "shares": sh,
        "amount_yuan": round(proceeds, 2),
        "fee_yuan": fee,
        "pnl_yuan": pnl_yuan,
        "pnl_pct": pnl_pct,
        "reason": reason,
        "hold_days": int(ep.get("hold_days", 0)),
        "mode": "v4.0 T+0 ETF轮动",
    }
    account.setdefault("trades", []).append(ev)
    ep["shares"] = int(ep["shares"]) - sh
    ep["cost_basis"] = round(float(ep["cost_basis"]) - part_cost, 2)
    if ep["shares"] <= 0:
        account["etf_position"] = None
    return ev


def _execute_pending_etf(
    account: dict[str, Any],
    today: str,
    cfg: dict[str, Any],
    bar_provider: Callable[[str, str], dict[str, Any] | None],
    slippage: float = 0.0005,
) -> list[dict[str, Any]]:
    ecfg = cfg.get("etf_overlay") or {}
    if not ecfg.get("enabled", False):
        return []
    pending = account.get("pending_etf_order")
    if not pending or _norm_date(pending.get("signal_date", "")) >= today:
        return []

    events: list[dict[str, Any]] = []
    qual_codes = set(pending.get("qualified_codes") or [])
    tgt = pending.get("target")
    rebalance_days = int(ecfg.get("rebalance_days", 5))
    idle_alloc_pct = float(ecfg.get("idle_alloc_pct", 0.50))
    min_order_yuan = float(ecfg.get("min_order_yuan", 3000.0))

    ep = account.get("etf_position")
    if ep is not None:
        if ep.get("last_counted_date") != today:
            ep["hold_days"] = int(ep.get("hold_days", 0)) + 1
            ep["last_counted_date"] = today
        held_code = str(ep["code"]).zfill(6)
        need_exit = (tgt is None) or (held_code not in qual_codes)
        need_rotate = (tgt is not None) and (tgt["code"] != held_code) and (int(ep.get("hold_days", 0)) >= rebalance_days)
        if need_exit or need_rotate:
            bar = bar_provider(held_code, today)
            if bar:
                rsn = "ETF破MA20/MA60退出" if need_exit else f"ETF动量换强->{tgt['name']}"
                ev = _sell_etf_position(account, int(ep["shares"]), float(bar["open"]), today, rsn, slippage=slippage)
                if ev:
                    events.append(ev)

    if account.get("etf_position") is None and tgt is not None:
        tcode = str(tgt["code"]).zfill(6)
        bar = bar_provider(tcode, today)
        if bar:
            buy_p = round(float(bar["open"]) * (1.0 + slippage), 3)
            budget = float(account["cash"]) * idle_alloc_pct
            lots = int(budget // (buy_p * 100.0)) if (buy_p > 0 and budget >= min_order_yuan) else 0
            if lots >= 1:
                sh = lots * 100
                amt = buy_p * sh
                fee = calc_etf_fee(amt)
                if amt + fee <= float(account["cash"]):
                    account["cash"] = round(float(account["cash"]) - (amt + fee), 2)
                    account["etf_position"] = {
                        "code": tcode,
                        "name": tgt.get("name", tcode),
                        "buy_date": today,
                        "buy_price": buy_p,
                        "shares": sh,
                        "cost_basis": round(amt + fee, 2),
                        "hold_days": 0,
                        "last_counted_date": today,
                        "last_price": round(float(bar["close"]), 3),
                        "last_date": today,
                    }
                    ev = {
                        "date": today,
                        "action": "ETF_BUY",
                        "code": tcode,
                        "name": tgt.get("name", tcode),
                        "price": buy_p,
                        "shares": sh,
                        "amount_yuan": round(amt, 2),
                        "fee_yuan": fee,
                        "reason": f"闲置现金停泊(20日动量{tgt.get('mom20_pct', 0):+.1f}%)",
                        "mode": "v4.0 T+0 ETF轮动",
                    }
                    account.setdefault("trades", []).append(ev)
                    events.append(ev)
    return events


def _sell_position(
    account: dict[str, Any],
    code: str,
    sell_shares: int,
    raw_price: float,
    today: str,
    reason: str,
    slippage: float = 0.0005,
    mode_tag: str = "盘后结算",
) -> dict[str, Any]:
    pos = account["positions"][code]
    sell_p = round(raw_price * (1.0 - slippage), 3)
    proceeds = sell_p * sell_shares
    fee = calc_fee(proceeds, is_sell=True)
    part_cost = pos["cost_basis"] * (sell_shares / pos["shares"])
    net_in = proceeds - fee
    pnl_yuan = round(net_in - part_cost, 2)
    pnl_pct = round((net_in / part_cost - 1.0) * 100.0, 2) if part_cost > 0 else 0.0

    account["cash"] = round(float(account["cash"]) + net_in, 2)
    trade = {
        "date": today,
        "action": "SELL",
        "code": code,
        "name": pos.get("name", code),
        "buy_date": pos["buy_date"],
        "buy_price": pos["buy_price"],
        "price": sell_p,
        "shares": sell_shares,
        "amount_yuan": round(proceeds, 2),
        "fee_yuan": fee,
        "pnl_yuan": pnl_yuan,
        "pnl_pct": pnl_pct,
        "reason": reason,
        "hold_days": pos["hold_days"],
        "mode": mode_tag,
    }
    account["trades"].append(trade)

    if sell_shares >= pos["shares"]:
        del account["positions"][code]
    else:
        pos["shares"] -= sell_shares
        pos["cost_basis"] = round(pos["cost_basis"] - part_cost, 2)
    return trade


def _manage_existing_positions(
    account: dict[str, Any],
    today: str,
    regime_info: dict[str, Any],
    params: dict[str, Any],
    bar_provider: Callable[[str, str], dict[str, Any] | None],
    is_tail_lock: bool = False,
) -> list[dict[str, Any]]:
    """
    管理已有模拟持仓（严格 T+1）：
    - is_tail_lock=True  : 14:50 尾盘实价锁单模式（用当下实时价当场执行尾盘决策并锁入账本）；
    - is_tail_lock=False : 17:15 盘后终版兜底模式（仅在当日未执行 14:50 锁价时执行）。
    """
    dcfg = params.get("dynamic_exit") or {}
    be_trigger_r = float(dcfg.get("be_trigger_r", 1.0))
    be_buffer_pct = float(dcfg.get("be_buffer_pct", 0.005))
    profit_exempt_time = bool(dcfg.get("profit_exempt_time", True))
    profit_exempt_pct = float(dcfg.get("profit_exempt_pct", 0.03))
    hard_max_hold = int(dcfg.get("hard_max_hold_days", 22))
    slippage = 0.0005

    eff_trail_ma = str(regime_info.get("trailing_ma", "MA5")).lower()
    eff_hold = int(regime_info.get("max_hold_days", 10))
    bear_tp_full = bool(regime_info.get("tp_full_exit", False))
    mode_tag = "14:50尾盘锁价" if is_tail_lock else "盘后结算"
    prefix = "14:50尾盘" if is_tail_lock else ""

    today_events: list[dict[str, Any]] = []

    for code in list(account["positions"].keys()):
        pos = account["positions"][code]
        if pos.get("buy_date") == today:
            continue
        bar = bar_provider(code, today)
        if not bar:
            continue

        # 防止同一天 hold_days 重复累加
        if pos.get("last_counted_date") != today:
            pos["hold_days"] = int(pos.get("hold_days", 0)) + 1
            pos["last_counted_date"] = today

        open_p = float(bar["open"])
        high_p = float(bar["high"])
        low_p = float(bar["low"])
        close_p = float(bar["close"])
        prev_c = float(bar.get("prev_close") or close_p)
        pos["last_price"] = round(close_p, 2)
        pos["last_date"] = today

        # 一字跌停无法卖出
        limit_down = prev_c * (0.805 if pos.get("is20") else 0.905)
        if high_p <= limit_down and low_p <= limit_down:
            continue

        # (a) 开盘直接破止损
        if open_p <= float(pos["stop_loss"]):
            ev = _sell_position(account, code, pos["shares"], open_p, today, "开盘破止损", slippage, mode_tag)
            today_events.append(ev)
            continue

        # (b) 盘中触及第一止盈（若尚未执行）
        if not pos.get("tp1_done") and high_p >= float(pos["tp1"]):
            tp_price = max(open_p, float(pos["tp1"]))
            if bear_tp_full:
                ev = _sell_position(account, code, pos["shares"], tp_price, today, "熊市第一止盈全出", slippage, mode_tag)
                today_events.append(ev)
                continue
            total_lots = int(pos["shares"]) // 100
            half_lots = total_lots // 2
            if half_lots >= 1 and total_lots > half_lots:
                ev = _sell_position(account, code, half_lots * 100, tp_price, today, "第一止盈减半", slippage, mode_tag)
                today_events.append(ev)
                pos["tp1_done"] = True
                pos["stop_loss"] = round(max(float(pos["stop_loss"]), float(pos["buy_price"]) * (1.0 + be_buffer_pct)), 2)
            else:
                ev = _sell_position(account, code, pos["shares"], tp_price, today, "第一止盈全出(1手)", slippage, mode_tag)
                today_events.append(ev)
                continue

        # (c) 尾盘/收盘判定：止损 / 移动止盈 / 条件式时间止损
        ma_trail = bar.get(eff_trail_ma)
        exit_reason = None
        if close_p <= float(pos["stop_loss"]):
            is_be = float(pos["stop_loss"]) >= float(pos["buy_price"])
            exit_reason = f"{prefix}保本止损" if is_be else f"{prefix}破止损"
        elif pos.get("tp1_done") and ma_trail is not None and close_p < float(ma_trail):
            exit_reason = f"{prefix}移动止盈破{eff_trail_ma.upper()}"
        elif int(pos["hold_days"]) >= eff_hold:
            cur_pnl_pct = close_p / float(pos["buy_price"]) - 1.0
            if profit_exempt_time and cur_pnl_pct >= profit_exempt_pct:
                pos["stop_loss"] = round(max(float(pos["stop_loss"]), float(pos["buy_price"]) * (1.0 + be_buffer_pct)), 2)
                if int(pos["hold_days"]) >= hard_max_hold:
                    exit_reason = f"{prefix}满{hard_max_hold}日终极时间止盈"
            else:
                exit_reason = f"{prefix}满{eff_hold}日时间换股"

        if exit_reason:
            ev = _sell_position(account, code, pos["shares"], close_p, today, exit_reason, slippage, mode_tag)
            today_events.append(ev)
            continue

        # (d) 1R 自动保本棘轮（只升不降）
        risk_dist = float(pos.get("risk_dist") or 0.0)
        if be_trigger_r > 0 and risk_dist > 0:
            if (close_p - float(pos["buy_price"])) / risk_dist >= be_trigger_r:
                new_sl = round(max(float(pos["stop_loss"]), float(pos["buy_price"]) * (1.0 + be_buffer_pct)), 2)
                if new_sl > float(pos["stop_loss"]):
                    pos["stop_loss"] = new_sl
                    pos["be_locked_date"] = today

    return today_events


def _execute_pending_buys(
    account: dict[str, Any],
    today: str,
    params: dict[str, Any],
    bar_provider: Callable[[str, str], dict[str, Any] | None],
) -> list[dict[str, Any]]:
    """用昨日盘后挂单在今日按真实开/低价撮合低吸买入（严格 100 股整手 + 成交重锚 TP1）。"""
    pending = account.get("pending_orders") or []
    if not pending:
        return []

    # 跳过同日挂单（只能执行 signal_date < today 的挂单）
    executable = [o for o in pending if _norm_date(o.get("signal_date", "")) < today]
    if not executable:
        return []

    # Recheck current policy for previously queued orders, including mixed sources.
    pe_cfg = params.get("paper_eastmoney") or {}
    allow_override = pe_cfg.get("enabled") is True and pe_cfg.get("respect_regime_gate") is False

    def permitted(order: dict[str, Any]) -> bool:
        if order.get("signal_source") == "eastmoney":
            if pe_cfg.get("enabled") is not True:
                return False
            if allow_override and order.get("bypass_regime_gate") is True:
                return True
        return order.get("env_grade") != "防守观望" and order.get("index_ma10_ok") is not False

    executable = [order for order in executable if permitted(order)]
    if not executable:
        return []
    first = executable[0]

    eff_max_pos = max(1, int(first.get("max_positions", 3)))
    if len(account["positions"]) >= eff_max_pos:
        return []

    slippage = 0.0005
    dcfg = params.get("dynamic_exit") or {}
    min_sl_pct = float(dcfg.get("min_sl_pct", 0.03))
    reanchor_to_fill = bool(dcfg.get("reanchor_to_fill", True))
    dd_throttle_pct = float(params.get("dd_throttle_pct", 8.0))
    caution_mult = float(params.get("seasonal_caution_mult", 0.5))

    # 计算当前总资产 & 回撤熔断
    mkt_val = sum(
        float(p.get("last_price") or p["buy_price"]) * int(p["shares"])
        for p in account["positions"].values()
    )
    eq_pre = float(account["cash"]) + mkt_val
    peak = max(float(account.get("peak_equity") or eq_pre), eq_pre)
    curr_dd_pct = (peak - eq_pre) / peak * 100.0 if peak > 0 else 0.0

    eff_slot_mult = float(first.get("slot_mult", 1.0))
    slot_budget = (eq_pre / eff_max_pos) * eff_slot_mult
    if first.get("is_caution_month"):
        slot_budget *= caution_mult
    if curr_dd_pct >= dd_throttle_pct:
        slot_budget *= 0.5

    events: list[dict[str, Any]] = []
    for sig in executable:
        if len(account["positions"]) >= eff_max_pos:
            break
        code = str(sig["code"]).zfill(6)
        if code in account["positions"]:
            continue
        bar = bar_provider(code, today)
        if not bar:
            continue

        open_p = float(bar["open"])
        low_p = float(bar["low"])
        close_p = float(bar["close"])
        prev_c = float(bar.get("prev_close") or sig.get("close") or close_p)
        is20 = bool(sig.get("is20", _is_20cm(code)))
        stop_ref = float(sig["stop_loss_ref"])
        entry_high = float(sig["entry_high"])

        # 跳过一字涨停或低开直接破止损
        limit_up = prev_c * (1.195 if is20 else 1.095)
        if open_p >= limit_up or open_p <= stop_ref:
            continue

        # 今日盘中最低价必须回踩到低吸上沿以下
        if low_p > entry_high:
            continue

        fill_p = round(min(open_p, entry_high) * (1.0 + slippage), 3)
        if fill_p <= stop_ref:
            continue

        # 若持有 T+0 ETF 且可用现金不足 slot_budget，先盘中秒卖所需 ETF 释放现金给主策略
        need_lots_pre = int(slot_budget // (fill_p * 100.0))
        if need_lots_pre >= 1 and account.get("etf_position") is not None:
            need_amt_pre = fill_p * need_lots_pre * 100.0 + calc_fee(fill_p * need_lots_pre * 100.0, is_sell=False)
            if float(account["cash"]) < need_amt_pre:
                ep = account["etf_position"]
                ebar = bar_provider(str(ep["code"]).zfill(6), today)
                if ebar:
                    epx = float(ebar["open"]) * (1.0 - slippage)
                    if epx > 0:
                        shortfall = (need_amt_pre - float(account["cash"])) * 1.02
                        sell_sh = (int(shortfall // (epx * 100.0)) + 1) * 100
                        ev_etf = _sell_etf_position(account, sell_sh, float(ebar["open"]), today, "释放现金买个股", slippage=slippage)
                        if ev_etf:
                            events.append(ev_etf)

        budget = min(float(account["cash"]) * 0.995, slot_budget)
        lots = int(budget // (fill_p * 100.0))
        if lots < 1:
            continue
        shares = lots * 100
        cost_amt = fill_p * shares
        fee = calc_fee(cost_amt, is_sell=False)
        if cost_amt + fee > float(account["cash"]):
            continue

        account["cash"] = round(float(account["cash"]) - (cost_amt + fee), 2)
        actual_risk = max(fill_p - stop_ref, fill_p * min_sl_pct)
        eff_tp_rr = float(sig.get("tp_rr", 2.0))
        tp1_ref = float(sig["take_profit_1"])
        if reanchor_to_fill:
            tp1_ref = round(max(fill_p + eff_tp_rr * actual_risk, fill_p * 1.05), 2)

        account["positions"][code] = {
            "code": code,
            "name": sig.get("name", code),
            "board": sig.get("board", ""),
            "is20": is20,
            "buy_date": today,
            "buy_price": fill_p,
            "shares": shares,
            "cost_basis": round(cost_amt + fee, 2),
            "stop_loss": round(stop_ref, 2),
            "init_stop": round(stop_ref, 2),
            "tp1": tp1_ref,
            "risk_dist": round(actual_risk, 3),
            "tp1_done": False,
            "hold_days": 0,
            "last_counted_date": today,
            "last_price": round(close_p, 2),
            "last_date": today,
        }
        ev = {
            "date": today,
            "action": "BUY",
            "code": code,
            "name": sig.get("name", code),
            "price": fill_p,
            "shares": shares,
            "amount_yuan": round(cost_amt, 2),
            "fee_yuan": fee,
            "stop_loss": round(stop_ref, 2),
            "tp1": tp1_ref,
            "reason": f"低吸成交(挂单≤{entry_high:.2f})",
            "mode": "盘中条件单核销",
        }
        account["trades"].append(ev)
        events.append(ev)

    return events


def _mark_to_market(
    account: dict[str, Any],
    today: str,
    bar_provider: Callable[[str, str], dict[str, Any] | None] | None = None,
    record_curve: bool = True,
) -> dict[str, Any]:
    mkt_val = 0.0
    for code, pos in account["positions"].items():
        if bar_provider is not None and pos.get("last_date") != today:
            bar = bar_provider(code, today)
            if bar:
                pos["last_price"] = round(float(bar["close"]), 2)
                pos["last_date"] = today
        px = float(pos.get("last_price") or pos["buy_price"])
        mkt_val += px * int(pos["shares"])

    ep = account.get("etf_position")
    if ep is not None:
        if bar_provider is not None and ep.get("last_date") != today:
            ebar = bar_provider(str(ep["code"]).zfill(6), today)
            if ebar:
                ep["last_price"] = round(float(ebar["close"]), 3)
                ep["last_date"] = today
        mkt_val += float(ep.get("last_price") or ep["buy_price"]) * int(ep["shares"])

    cash = round(float(account["cash"]), 2)
    mkt_val = round(mkt_val, 2)
    eq = round(cash + mkt_val, 2)
    if eq > float(account.get("peak_equity") or 0.0):
        account["peak_equity"] = eq

    if record_curve:
        curve = account.setdefault("equity_curve", [])
        pt = {
            "date": today,
            "equity": eq,
            "cash": cash,
            "market_value": mkt_val,
            "positions_count": len(account["positions"]),
        }
        if curve and curve[-1].get("date") == today:
            curve[-1] = pt
        else:
            curve.append(pt)
    return {"equity": eq, "cash": cash, "market_value": mkt_val}


# ---------------------------------------------------------------------------
# 对外核心入口：14:50 尾盘锁价 / 17:15 盘后结算 / 盘中只读预览 / 看板摘要
# ---------------------------------------------------------------------------

def build_paper_snapshot(
    account: dict[str, Any],
    today_events: list[dict[str, Any]] | None = None,
    mode_note: str = "",
) -> dict[str, Any]:
    init_cap = float(account.get("initial_capital") or 65000.0)
    cash = round(float(account.get("cash") or 0.0), 2)
    pos_list: list[dict[str, Any]] = []
    mkt_val = 0.0
    for code, p in sorted(account.get("positions", {}).items()):
        px = float(p.get("last_price") or p["buy_price"])
        sh = int(p["shares"])
        mv = round(px * sh, 2)
        mkt_val += mv
        cost_b = float(p.get("cost_basis") or (p["buy_price"] * sh))
        pnl_y = round(mv - cost_b, 2)
        pnl_p = round((mv / cost_b - 1.0) * 100.0, 2) if cost_b > 0 else 0.0
        risk_d = float(p.get("risk_dist") or 0.0)
        be_trig = round(float(p["buy_price"]) + risk_d, 2) if risk_d > 0 else None
        pos_list.append({
            "code": code,
            "name": p.get("name", code),
            "buy_date": p.get("buy_date", ""),
            "buy_price": p["buy_price"],
            "last_price": px,
            "shares": sh,
            "market_value": mv,
            "pnl_yuan": pnl_y,
            "pnl_pct": pnl_p,
            "stop_loss": p["stop_loss"],
            "tp1": p["tp1"],
            "be_trigger": be_trig,
            "tp1_done": bool(p.get("tp1_done")),
            "hold_days": int(p.get("hold_days", 0)),
        })

    etf_pos_snap = None
    ep = account.get("etf_position")
    if ep is not None:
        epx = float(ep.get("last_price") or ep["buy_price"])
        esh = int(ep["shares"])
        emv = round(epx * esh, 2)
        mkt_val += emv
        ec = float(ep.get("cost_basis") or (ep["buy_price"] * esh))
        etf_pos_snap = {
            "code": ep["code"],
            "name": ep.get("name", ep["code"]),
            "buy_date": ep.get("buy_date", ""),
            "buy_price": ep["buy_price"],
            "last_price": epx,
            "shares": esh,
            "market_value": emv,
            "pnl_yuan": round(emv - ec, 2),
            "pnl_pct": round((emv / ec - 1.0) * 100.0, 2) if ec > 0 else 0.0,
            "hold_days": int(ep.get("hold_days", 0)),
        }

    eq = round(cash + mkt_val, 2)
    tot_ret = round((eq / init_cap - 1.0) * 100.0, 2) if init_cap > 0 else 0.0
    net_pnl = round(eq - init_cap, 2)

    curve = account.get("equity_curve") or []
    peak = init_cap
    max_dd = 0.0
    for pt in curve:
        v = float(pt.get("equity") or init_cap)
        if v > peak:
            peak = v
        dd = (peak - v) / peak * 100.0 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    if eq > peak:
        peak = eq
    curr_dd = round((peak - eq) / peak * 100.0, 2) if peak > 0 else 0.0

    sell_trades = [t for t in (account.get("trades") or []) if t.get("action") == "SELL"]
    wins = sum(1 for t in sell_trades if float(t.get("pnl_yuan") or 0.0) > 0)
    win_rate = round(wins / len(sell_trades) * 100.0, 1) if sell_trades else None

    return {
        "initial_capital": init_cap,
        "equity": eq,
        "cash": cash,
        "market_value": round(mkt_val, 2),
        "position_ratio_pct": round(mkt_val / eq * 100.0, 1) if eq > 0 else 0.0,
        "net_pnl_yuan": net_pnl,
        "total_return_pct": tot_ret,
        "max_dd_pct": round(max_dd, 2),
        "curr_dd_pct": curr_dd,
        "last_settled_date": account.get("last_settled_date", ""),
        "tail_locked_date": account.get("tail_locked_date", ""),
        "closed_trades_count": len(sell_trades),
        "win_rate_pct": win_rate,
        "positions": pos_list,
        "etf_position": etf_pos_snap,
        "pending_orders": account.get("pending_orders") or [],
        "pending_etf_order": account.get("pending_etf_order"),
        "today_events": today_events or [],
        "recent_trades": (account.get("trades") or [])[-6:],
        "mode_note": mode_note,
    }


def settle_tail_lock(
    trade_date: str,
    regime_info: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    paper_path: Path = DEFAULT_PAPER_PATH,
    bar_provider: Callable[[str, str], dict[str, Any] | None] = fetch_bar_for_date,
) -> dict[str, Any]:
    """
    14:50 尾盘真·零后视镜锁价：
    立即按当下实时价对已有持仓执行尾盘止损 / 破均线 / 时间换股 / 1R保本，写盘锁死；
    17:15 盘后运行时看到 tail_locked_date == today，将严格沿用 14:50 结果，绝不偷看 15:00 收盘答案！
    """
    td = _norm_date(trade_date)
    cfg = params or load_strategy_params(BASE_DIR)
    init_cap = float(cfg.get("reference_capital_yuan", 65000.0))
    account = load_paper_account(paper_path, initial_capital=init_cap)

    if account.get("tail_locked_date") == td or account.get("last_settled_date") == td:
        return build_paper_snapshot(account, [], mode_note=f"{td} 尾盘已锁价/已结算（幂等跳过）")

    reg = regime_info or {"regime_key": "osc", "trailing_ma": "MA5", "max_hold_days": 10, "tp_full_exit": False}
    events = _manage_existing_positions(account, td, reg, cfg, bar_provider, is_tail_lock=True)
    account["tail_locked_date"] = td
    _mark_to_market(account, td, bar_provider=bar_provider, record_curve=False)
    save_paper_account(account, paper_path)
    return build_paper_snapshot(account, events, mode_note=f"14:50 尾盘实价已锁死（{len(events)} 笔出场）")


def settle_post_close(
    trade_date: str,
    candidates: dict[str, Any] | None,
    strategy: dict[str, Any] | None,
    params: dict[str, Any] | None = None,
    paper_path: Path = DEFAULT_PAPER_PATH,
    bar_provider: Callable[[str, str], dict[str, Any] | None] = fetch_bar_for_date,
    etf_overlay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    17:15 盘后终版自动结算：
    - 若当日已做过 14:50 尾盘锁价，则不重跑持仓卖出判定，仅核销昨日低吸挂单 + 闲置现金 T+0 ETF 轮动 + 更新收盘净值 + 写入明日新挂单；
    - 若当日未做 14:50 锁价，则自动以收盘价兜底完成持仓管理 + 昨日挂单核销 + T+0 ETF 轮动 + 写入明日新挂单；
    - 同日多次运行严格幂等，绝不重复交易。
    """
    td = _norm_date(trade_date)
    cfg = params or load_strategy_params(BASE_DIR)
    init_cap = float(cfg.get("reference_capital_yuan", 65000.0))
    account = load_paper_account(paper_path, initial_capital=init_cap)
    new_orders = build_pending_orders_from_candidates(candidates, strategy, td, params=cfg)
    new_etf_order = build_pending_etf_order(etf_overlay, td)

    if account.get("last_settled_date") == td:
        # 幂等：同日重跑不重复交易，仅在新挂单非空时刷新明日待挂单（防止接口限流重跑把已有有效挂单冲空）
        if new_orders or not account.get("pending_orders"):
            account["pending_orders"] = new_orders
        if new_etf_order is not None:
            account["pending_etf_order"] = new_etf_order
        save_paper_account(account, paper_path)
        todays = [t for t in account.get("trades", []) if t.get("date") == td]
        eff_cnt = len(account.get("pending_orders") or [])
        return build_paper_snapshot(account, todays, mode_note=f"{td} 盘后已结算（幂等保留/刷新明日挂单 {eff_cnt} 笔）")

    reg = (strategy or {}).get("market_regime_info") or {
        "regime_key": "osc", "trailing_ma": "MA5", "max_hold_days": 10, "tp_full_exit": False
    }
    events: list[dict[str, Any]] = []
    used_tail_lock = (account.get("tail_locked_date") == td)

    if not used_tail_lock:
        events.extend(_manage_existing_positions(account, td, reg, cfg, bar_provider, is_tail_lock=False))
    else:
        events.extend([t for t in account.get("trades", []) if t.get("date") == td and t.get("action") == "SELL"])

    # 核销昨日盘后个股挂单（盘中条件单；现金不足时自动秒卖 T+0 ETF 释放现金）
    buy_events = _execute_pending_buys(account, td, cfg, bar_provider)
    events.extend(buy_events)

    # 执行昨日盘后 v4.0 T+0 ETF 闲置现金轮动指令
    etf_events = _execute_pending_etf(account, td, cfg, bar_provider)
    events.extend(etf_events)

    # 盘后市值重估与净值记录
    _mark_to_market(account, td, bar_provider=bar_provider, record_curve=True)
    account["last_settled_date"] = td
    account["pending_orders"] = new_orders
    if new_etf_order is not None:
        account["pending_etf_order"] = new_etf_order
    save_paper_account(account, paper_path)

    mode_str = (
        f"14:50尾盘锁价 + 17:15盘后核销（成交{len(events)}笔，明日挂单{len(new_orders)}只）"
        if used_tail_lock
        else f"17:15盘后自动结算（成交{len(events)}笔，明日挂单{len(new_orders)}只）"
    )
    return build_paper_snapshot(account, events, mode_note=mode_str)


def preview_intraday(
    trade_date: str,
    params: dict[str, Any] | None = None,
    paper_path: Path = DEFAULT_PAPER_PATH,
    quote_provider: Callable[[list[str]], dict[str, dict[str, Any]]] = fetch_tx_live_quotes,
) -> dict[str, Any]:
    """盘中只读预览：读取实时报价估算模拟持仓浮盈亏，绝不修改本地账本。"""
    cfg = params or load_strategy_params(BASE_DIR)
    init_cap = float(cfg.get("reference_capital_yuan", 65000.0))
    account = load_paper_account(paper_path, initial_capital=init_cap)
    # 深拷贝一份做内存预览，不动磁盘
    view = json.loads(json.dumps(account, ensure_ascii=False))
    codes = list(view.get("positions", {}).keys())
    if codes:
        quotes = quote_provider(codes)
        for c, pos in view["positions"].items():
            q = quotes.get(c)
            if q and q.get("close"):
                pos["last_price"] = round(float(q["close"]), 2)
    return build_paper_snapshot(view, [], mode_note="盘中只读预览（不改账本，14:50可锁价 / 17:15盘后结算）")


def seed_from_report_json(
    report_json_path: Path,
    paper_path: Path = DEFAULT_PAPER_PATH,
    initial_capital: float = 65000.0,
    force_reset: bool = False,
) -> dict[str, Any]:
    """从已有盘后报告 JSON（如 output/muse_report_20261201.json）初始化 65,000 元模拟账户并写入首批明日挂单。"""
    rep = json.loads(report_json_path.read_text(encoding="utf-8"))
    td = _norm_date(rep.get("trade_date") or dt.date.today().isoformat())
    account = (
        create_empty_account(initial_capital=initial_capital, start_date=td)
        if (force_reset or not paper_path.exists())
        else load_paper_account(paper_path, initial_capital=initial_capital)
    )
    cfg = load_strategy_params(BASE_DIR)
    orders = build_pending_orders_from_candidates(rep.get("candidates"), rep.get("strategy"), td, params=cfg)
    account["last_settled_date"] = td
    account["pending_orders"] = orders
    save_paper_account(account, paper_path)
    return build_paper_snapshot(account, [], mode_note=f"已用 {td} 战报初始化起跑（明日首批挂单 {len(orders)} 只）")


def catchup_missed_days(
    paper_path: Path = DEFAULT_PAPER_PATH,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """若漏跑了若干交易日，拉取上证交易日历与腾讯日 K 逐日补算已有持仓与已存挂单。"""
    cfg = params or load_strategy_params(BASE_DIR)
    init_cap = float(cfg.get("reference_capital_yuan", 65000.0))
    account = load_paper_account(paper_path, initial_capital=init_cap)
    last_d = _norm_date(account.get("last_settled_date") or "")
    idx_df = fetch_tx_kline_df("sh000001", count=40)
    if idx_df is None or idx_df.empty:
        return build_paper_snapshot(account, [], mode_note="补账失败：未获取到上证交易日历")
    missed = [d for d in idx_df["date"].tolist() if d > last_d]
    if not missed:
        return build_paper_snapshot(account, [], mode_note=f"账本已是最新（{last_d}），无需补账")

    reg = {"regime_key": "osc", "trailing_ma": "MA5", "max_hold_days": 10, "tp_full_exit": False}
    all_ev: list[dict[str, Any]] = []
    for d in missed:
        ev = _manage_existing_positions(account, d, reg, cfg, fetch_bar_for_date, is_tail_lock=False)
        buy_ev = _execute_pending_buys(account, d, cfg, fetch_bar_for_date)
        all_ev.extend(ev + buy_ev)
        # 补账期间消费掉旧挂单（历史缺日无法补选当日盘中热点概念，仅维护已有仓位与原挂单）
        account["pending_orders"] = []
        _mark_to_market(account, d, bar_provider=fetch_bar_for_date, record_curve=True)
        account["last_settled_date"] = d
    save_paper_account(account, paper_path)
    return build_paper_snapshot(account, all_ev, mode_note=f"已补齐 {len(missed)} 个缺口交易日（{missed[0]}~{missed[-1]}）")


# ---------------------------------------------------------------------------
# 命令行工具：status / tail / reset / catchup
# ---------------------------------------------------------------------------

def _print_dashboard(snap: dict[str, Any], language: str = "zh") -> None:
    if language == "en":
        print("=== Muse · Paper account ===", *locale_output.paper_lines(snap), sep="\n")
        return
    init_k = float(snap.get("initial_capital") or 65000.0) / 10000.0
    max_dd_s = "0.00%" if round(abs(float(snap["max_dd_pct"])), 2) == 0.0 else f"-{abs(float(snap['max_dd_pct'])):.2f}%"
    curr_dd_s = "0.00%" if round(abs(float(snap["curr_dd_pct"])), 2) == 0.0 else f"-{abs(float(snap['curr_dd_pct'])):.2f}%"
    print(f"\n=== {init_k:.1f}万本地模拟账户看板 ({snap.get('mode_note') or '当前状态'}) ===")
    print(
        f"总资产: {snap['equity']:.2f} 元 (本金 {snap['initial_capital']:.0f} 元 | "
        f"净盈亏 {snap['net_pnl_yuan']:+.2f} 元 / {snap['total_return_pct']:+.2f}%)"
    )
    print(
        f"可用现金: {snap['cash']:.2f} 元 | 持仓市值: {snap['market_value']:.2f} 元 (仓位 {snap['position_ratio_pct']:.1f}%) | "
        f"最大回撤: {max_dd_s} (当前 {curr_dd_s})"
    )
    print(
        f"上次结算: {snap['last_settled_date'] or '未结算'} | 尾盘锁价: {snap['tail_locked_date'] or '无'} | "
        f"已平仓笔数: {snap['closed_trades_count']} | 胜率: {snap['win_rate_pct'] if snap['win_rate_pct'] is not None else '暂无'}%"
    )
    if snap["positions"]:
        print("\n[当前模拟持仓]")
        for p in snap["positions"]:
            tag = " [已减半追踪]" if p["tp1_done"] else ""
            print(
                f"  {p['name']} ({p['code']}){tag}: {p['shares']}股 | 成本 {p['buy_price']:.2f} -> 现价 {p['last_price']:.2f} "
                f"({p['pnl_pct']:+.2f}% / {p['pnl_yuan']:+.0f}元) | 止损 {p['stop_loss']:.2f} | 1R保本 {p['be_trigger']} | TP1 {p['tp1']:.2f} | 持有{p['hold_days']}日"
            )
    else:
        print("\n[当前模拟持仓] 空仓")

    if snap["pending_orders"]:
        print(f"\n[明日待撮合挂单 ({len(snap['pending_orders'])}只)]")
        for o in snap["pending_orders"]:
            print(
                f"  {o['name']} ({o['code']}): 低吸≤{o['entry_high']:.2f} | ATR止损 {o['stop_loss_ref']:.2f} | "
                f"TP1 {o['take_profit_1']:.2f} | 体制:{o.get('regime_label','震荡')}"
            )
    if snap["today_events"]:
        print(f"\n[今日模拟成交 ({len(snap['today_events'])}笔)]")
        for e in snap["today_events"]:
            pnl_s = f" 盈亏 {e['pnl_yuan']:+.0f}元({e['pnl_pct']:+.2f}%)" if e["action"] == "SELL" else ""
            print(f"  [{e['action']}] {e['name']}({e['code']}) {e['shares']}股 @ {e['price']:.2f}{pnl_s} | {e['reason']}")


def _load_today_regime_from_report(trade_date: str, output_dir: Path = OUTPUT_DIR) -> dict[str, Any] | None:
    """优先从当日 14:30 盘中报告读取当日牛熊体制，确保 14:50 锁价使用当日精确体制（牛/震荡/熊）。"""
    td_compact = _norm_date(trade_date).replace("-", "")
    fp = output_dir / f"muse_report_{td_compact}.json"
    if fp.exists():
        try:
            rep = json.loads(fp.read_text(encoding="utf-8"))
            reg = (rep.get("strategy") or {}).get("market_regime_info")
            if isinstance(reg, dict) and reg.get("regime_key"):
                return reg
        except Exception:
            pass
    return None


def _append_tail_log(msg: str, output_dir: Path = OUTPUT_DIR) -> None:
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with (output_dir / "paper_tail.log").open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def send_tail_alert_email(
    snap: dict[str, Any],
    trade_date: str,
    config_path: Path = BASE_DIR / "config.json",
    *, language: str | None = None,
) -> bool:
    """
    仅当 14:50 尾盘锁价真实触发了卖出事件时，发送一条简短高优先级邮件提醒（平时零打扰），
    留出 14:51~14:57 尾盘窗口方便实盘同步跟单。
    """
    sell_events = [e for e in (snap.get("today_events") or []) if e.get("action") == "SELL"]
    if not sell_events:
        return False
    if not config_path.exists():
        return False
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    email_cfg = cfg.get("email") or {}
    if email_cfg.get("enabled") is not True:
        return False

    smtp_host = str(email_cfg.get("smtp_host") or "smtp.gmail.com").strip()
    smtp_port = int(email_cfg.get("smtp_port") or 465)
    sender = str(email_cfg.get("sender_email") or os.environ.get("MUSE_EMAIL_SENDER", "")).strip()
    password = str(os.environ.get("MUSE_EMAIL_PASSWORD") or email_cfg.get("app_password") or "").replace(" ", "").strip()
    recipient = str(email_cfg.get("to_email") or sender).strip()
    if not sender or not password or not recipient:
        return False

    td = _norm_date(trade_date)
    subject = f"[⏰14:50尾盘卖出提醒] {td} 模拟盘触发 {len(sell_events)} 笔出场"
    text_lines = [
        f"【Muse A股 6.5万模拟盘 · 14:50 尾盘锁价提醒 ({td})】",
        f"本次共触发 {len(sell_events)} 笔出场（如同步实盘请在 14:57 前处理）：",
        "",
    ]
    html_rows = []
    for e in sell_events:
        pnl_y = float(e.get("pnl_yuan") or 0.0)
        pnl_p = float(e.get("pnl_pct") or 0.0)
        text_lines.append(
            f"- 卖出 {e['name']} ({e['code']}) {e['shares']}股 @ {e['price']:.2f} ｜ "
            f"盈亏 {pnl_y:+.0f}元 ({pnl_p:+.2f}%) ｜ 触发原因：{e.get('reason', '')}"
        )
        c = "#DC2626" if pnl_y > 0 else ("#059669" if pnl_y < 0 else "#475569")
        html_rows.append(
            f"""<tr>
              <td style="padding:7px 8px;border-bottom:1px solid #E2E8F0;font-weight:700;color:#0F172A;">{html_lib.escape(str(e['name']))} <span style="color:#64748B;font-weight:400;font-size:11px;">{html_lib.escape(str(e['code']))} · {e['shares']}股</span></td>
              <td style="padding:7px 8px;border-bottom:1px solid #E2E8F0;text-align:right;font-weight:700;">{e['price']:.2f}</td>
              <td style="padding:7px 8px;border-bottom:1px solid #E2E8F0;text-align:right;font-weight:700;color:{c};">{pnl_p:+.2f}%<div style="font-size:10px;font-weight:400;">{pnl_y:+.0f}元</div></td>
              <td style="padding:7px 8px;border-bottom:1px solid #E2E8F0;font-size:11px;color:#991B1B;font-weight:600;">{html_lib.escape(str(e.get('reason', '')))}</td>
            </tr>"""
        )

    text_lines.extend([
        "",
        f"锁价后模拟账户：总资产 {snap['equity']:.2f} 元（累计 {snap['total_return_pct']:+.2f}%）｜ 可用现金 {snap['cash']:.2f} 元",
    ])
    html_body = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:12px;background:#F1F5F9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:600px;margin:0 auto;background:#FFFFFF;border:2px solid #DC2626;border-radius:12px;padding:16px;">
    <div style="font-size:16px;font-weight:800;color:#991B1B;margin-bottom:6px;">⏰ 14:50 尾盘卖出锁价提醒（{html_lib.escape(td)}）</div>
    <div style="font-size:12px;color:#475569;margin-bottom:10px;">模拟盘已按 14:50 实时价锁定以下 <strong>{len(sell_events)}</strong> 笔出场；若实盘跟单请在 14:57 收盘前处理：</div>
    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size:12px;">
      <tr style="background:#FEF2F2;color:#991B1B;font-size:11px;">
        <th style="padding:6px 8px;text-align:left;">标的</th>
        <th style="padding:6px 8px;text-align:right;">锁价</th>
        <th style="padding:6px 8px;text-align:right;">盈亏</th>
        <th style="padding:6px 8px;text-align:left;">触发原因</th>
      </tr>
      {"".join(html_rows)}
    </table>
    <div style="background:#F8FAFC;border-radius:8px;padding:8px 10px;margin-top:12px;font-size:12px;color:#334155;">
      当前模拟总资产 <strong>{snap['equity']:.2f} 元</strong>（累计 <strong>{snap['total_return_pct']:+.2f}%</strong>）｜ 可用现金 <strong>{snap['cash']:.2f} 元</strong>
    </div>
  </div>
</body></html>"""

    if (language or cfg.get("language")) == "en":
        subject = f"[14:50 paper exit] {td} · {len(sell_events)} sell(s)"
        plain, html_body = locale_output.render(subject, [
            ("Paper exits", [locale_output.event(e) for e in sell_events]),
            ("After the lock", [locale_output.fields(snap, {
                "equity": "Equity CNY", "cash": "Cash CNY", "total_return_pct": "Return %",
            })]),
        ])
        text_lines = [plain]

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content("\n".join(text_lines), subtype="plain", charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")

    try:
        ctx = ssl.create_default_context()
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, context=ctx, timeout=20) as srv:
                srv.login(sender, password)
                srv.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as srv:
                srv.starttls(context=ctx)
                srv.login(sender, password)
                srv.send_message(msg)
        _append_tail_log("EMAIL SENT")
        return True
    except Exception as exc:
        _append_tail_log(f"EMAIL FAILED: {type(exc).__name__}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="本地 65,000 元前瞻模拟账户工具 (v3.3.0) / Local paper account")
    parser.add_argument("--lang", choices=("zh", "en"), help="输出语言 / Output language")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("status", help="查看模拟账户当前总资产、持仓与明日挂单 / Show positions and pending orders")

    p_tail = sub.add_parser("tail", help="14:50 尾盘实价锁单（零后视镜模式） / Lock prices at 14:50")
    p_tail.add_argument("--date", default="", help="交易日 YYYYMMDD，默认今天 / Trading date YYYYMMDD (default today)")
    p_tail.add_argument("--only-trading-day", action="store_true", help="非 A 股交易日自动跳过（供定时任务使用） / Skip non-trading days")
    p_tail.add_argument("--no-email", action="store_true", help="禁止发送 14:50 卖出提醒邮件 / Disable sell alerts")

    p_reset = sub.add_parser("reset", help="重置模拟账户并可从最新战报加载首批挂单 / Reset the paper account")
    p_reset.add_argument("--capital", type=float, default=65000.0, help="初始本金（默认65000） / Initial CNY balance")
    p_reset.add_argument("--seed-report", default="", help="可选：从指定 muse_report_*.json 导入明日挂单 / Import pending orders from a report JSON")

    sub.add_parser("catchup", help="补算漏跑交易日的模拟持仓与挂单 / Settle missed sessions")

    args = parser.parse_args()
    cmd = args.cmd or "status"
    language = args.lang or "zh"

    if cmd == "status":
        acc = load_paper_account()
        _print_dashboard(build_paper_snapshot(acc, mode_note="本地账本查询"), language)
        return 0
    if cmd == "tail":
        if getattr(args, "only_trading_day", False):
            try:
                from fetch_ashare_radar import is_trading_day
                if not is_trading_day(dt.date.today()):
                    _append_tail_log(f"SKIP non-trading day {dt.date.today().isoformat()}")
                    return 0
            except Exception:
                if dt.date.today().weekday() >= 5:
                    return 0
        td = _norm_date(args.date) or dt.date.today().isoformat()
        reg = _load_today_regime_from_report(td)
        snap = settle_tail_lock(td, regime_info=reg)
        _append_tail_log(
            f"TAIL {td} | equity={snap['equity']:.2f} | pos={len(snap['positions'])} | events={len(snap['today_events'])} | {snap.get('mode_note', '')}"
        )
        if not getattr(args, "no_email", False) and snap.get("today_events"):
            send_tail_alert_email(snap, td, language=args.lang)
        _print_dashboard(snap, language)
        return 0
    if cmd == "reset":
        if args.seed_report:
            snap = seed_from_report_json(Path(args.seed_report), initial_capital=args.capital, force_reset=True)
        else:
            acc = create_empty_account(initial_capital=args.capital)
            save_paper_account(acc)
            snap = build_paper_snapshot(acc, mode_note=f"已重置本金为 {args.capital:.0f} 元")
        _print_dashboard(snap, language)
        return 0
    if cmd == "catchup":
        snap = catchup_missed_days()
        _print_dashboard(snap, language)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
