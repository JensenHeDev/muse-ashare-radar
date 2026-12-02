#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Muse·回澜 v3.3.0 — 闲置现金 ETF 跨资产轮动叠加回测 (run_etf_overlay_research.py)

设计原则：
1. 完全不改 v3.3.0 (V4_01) 主策略任何个股选股、仓位、止盈止损参数；
2. 不含国债与红利系列 ETF，仅用高流动性商品/跨境 T+0 ETF 及 A 股核心行业/宽基 ETF；
3. 严格零前视：T-1 收盘计算 ETF 20 日动量与 MA20，T 日开盘按 open*(1±slippage) 调仓；
4. A 股真实约束：65,000 元、100 股整手、ETF 免印花税（双边佣金 0.025% 最低 5 元 + 单边滑点 0.05%）、
   T+0 ETF 当日随时卖出释放现金供主策略买个股，T+1 ETF 遵守 T+1。
"""

from __future__ import annotations

import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backtest_dynamic_exits as bde
import run_gpt_hypotheses as rgh

BASE_DIR = Path(__file__).resolve().parent.parent
ETF_CACHE_PATH = BASE_DIR / "output" / "cache" / "etf_cache_2020_2026.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 候选 ETF 清单（不含国债与红利，均为 2020 前上市的高流动性主力 ETF）
ETF_UNIVERSE: dict[str, tuple[str, bool]] = {
    # code: (name, is_t0)
    "518880": ("黄金ETF", True),
    "513100": ("纳指ETF", True),
    "513500": ("标普500ETF", True),
    "159920": ("恒生ETF", True),
    "513050": ("中概互联ETF", True),
    "510300": ("沪深300ETF", False),
    "159915": ("创业板ETF", False),
    "512480": ("半导体ETF", False),
    "512660": ("军工ETF", False),
    "512400": ("有色金属ETF", False),
    "159928": ("消费ETF", False),
    "512010": ("医药ETF", False),
    "512880": ("证券ETF", False),
}


def to_tx_sym(code: str) -> str:
    return f"sh{code}" if code.startswith(("5", "6")) else f"sz{code}"


def fetch_tx_etf_qfq(code: str, start: str = "2019-09-01", end: str = "2026-12-02") -> list[list[Any]] | None:
    """分段拉取腾讯前复权日K（单次最多 ~640 条，按年份分段拼接覆盖 2019-2026）。"""
    sym = to_tx_sym(code)
    all_rows: dict[str, list[Any]] = {}
    ranges = [
        ("2019-09-01", "2021-12-31"),
        ("2022-01-01", "2024-06-30"),
        ("2024-07-01", end),
    ]
    for s, e in ranges:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,{s},{e},640,qfq"
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=12)
            r.raise_for_status()
            data = r.json().get("data", {}).get(sym, {})
            rows = data.get("qfqday") or data.get("day") or []
            for row in rows:
                if len(row) >= 6:
                    d = str(row[0])
                    all_rows[d] = [d, float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])]
        except Exception:
            continue
    if len(all_rows) < 500:
        return None
    return [all_rows[d] for d in sorted(all_rows.keys())]


def load_or_fetch_etf_cache(force: bool = False) -> dict[str, Any]:
    if ETF_CACHE_PATH.exists() and not force:
        return json.loads(ETF_CACHE_PATH.read_text(encoding="utf-8"))
    print(f"[ETF缓存] 拉取 {len(ETF_UNIVERSE)} 只 ETF 2019-2026 前复权日K...")
    out: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_tx_etf_qfq, code): code for code in ETF_UNIVERSE}
        for fut in as_completed(futs):
            code = futs[fut]
            rows = fut.result()
            if rows:
                name, is_t0 = ETF_UNIVERSE[code]
                out[code] = {"name": name, "is_t0": is_t0, "rows": rows}
                print(f"  + {code} {name} ({'T+0' if is_t0 else 'T+1'}): {len(rows)} 日 ({rows[0][0]} ~ {rows[-1][0]})")
            else:
                print(f"  - {code} {ETF_UNIVERSE[code][0]}: 拉取失败")
    ETF_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ETF_CACHE_PATH.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def prepare_etf_frames(etf_cache: dict[str, Any]) -> dict[str, dict[str, Any]]:
    prepared: dict[str, dict[str, Any]] = {}
    for code, info in etf_cache.items():
        df = pd.DataFrame(info["rows"], columns=["date", "open", "close", "high", "low", "volume"])
        df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
        df["ma20"] = df["close"].rolling(20).mean()
        df["ma60"] = df["close"].rolling(60).mean()
        df["ma60_prev10"] = df["ma60"].shift(10)
        df["mom20"] = (df["close"] / df["close"].shift(20) - 1.0) * 100.0
        df["mom60"] = (df["close"] / df["close"].shift(60) - 1.0) * 100.0
        dmap = {d: j for j, d in enumerate(df["date"].tolist())}
        prepared[code] = {
            "name": info["name"],
            "is_t0": bool(info["is_t0"]),
            "dmap": dmap,
            "open": df["open"].to_numpy(dtype=np.float64),
            "close": df["close"].to_numpy(dtype=np.float64),
            "ma20": df["ma20"].to_numpy(dtype=np.float64),
            "ma60": df["ma60"].to_numpy(dtype=np.float64),
            "ma60_prev10": df["ma60_prev10"].to_numpy(dtype=np.float64),
            "mom20": df["mom20"].to_numpy(dtype=np.float64),
            "mom60": df["mom60"].to_numpy(dtype=np.float64),
        }
    return prepared


def calc_etf_fee(amount: float) -> float:
    # ETF 免印花税；按保守 0.025% 最低 5 元佣金（多数券商免五或低至万0.8，此处按保守口径）
    return max(5.0, amount * 0.00025)


def run_stock_plus_etf(
    ds: bde.MarketDataset,
    etf_data: dict[str, dict[str, Any]],
    start_date: str,
    end_date: str,
    initial_capital: float = 65000.0,
    *,
    etf_pool: list[str] | None = None,
    idle_alloc_pct: float = 0.70,   # 闲置现金投入 ETF 的上限比例（留 30% 缓冲或按需随时 T+0 释放）
    rebalance_days: int = 5,        # 每 N 个交易日检查换仓（防频繁交易摩擦）；破 MA20 当日即撤
    bear_only: bool = False,        # True = 仅熊市或破 MA10 空仓期买 ETF；False = 全天候闲置现金均可买 ETF
    mom_col: str = "mom20",
    require_ma60: bool = False,
) -> dict[str, Any]:
    dates = ds.dates
    start_i = next((i for i, d in enumerate(dates) if d >= start_date), len(dates))
    end_i = max((i for i, d in enumerate(dates) if d <= end_date), default=-1)
    if start_i > end_i:
        return {"error": "empty"}

    p = ds.params
    rcfg = p.get("market_regime") or {}
    caution_mult = float(p.get("seasonal_caution_mult", 0.5))
    dd_throttle_pct = float(p.get("dd_throttle_pct", 8.0))
    slippage = 0.0005

    bear_tp_full = bool(rcfg.get("bear_tp_full_exit", True))
    be_trigger_r = float(rgh.V4_01["be_trigger_r"])
    be_buffer_pct = float(rgh.V4_01["be_buffer_pct"])
    profit_exempt_time = bool(rgh.V4_01["profit_exempt_time"])
    profit_exempt_pct = float(rgh.V4_01["profit_exempt_pct"])
    hard_max_hold = int(rgh.V4_01["hard_max_hold_days"])

    cash = float(initial_capital)
    peak_equity = float(initial_capital)
    positions: dict[str, dict[str, Any]] = {}
    etf_pos: dict[str, Any] | None = None  # 最多持有 1 只主力轮动 ETF
    trades: list[dict[str, Any]] = []
    etf_trades: list[dict[str, Any]] = []
    eq_curve: list[tuple[str, float, float]] = []
    total_fees = 0.0
    etf_fees = 0.0
    etf_pnl_total = 0.0

    pool_codes = [c for c in (etf_pool or []) if c in etf_data]

    def _etf_val(today: str) -> float:
        if not etf_pos:
            return 0.0
        ed = etf_data[etf_pos["code"]]
        j = ed["dmap"].get(today)
        px = float(ed["close"][j]) if j is not None else etf_pos["last_price"]
        etf_pos["last_price"] = px
        return px * etf_pos["shares"]

    def _sell_etf(today: str, sell_shares: int, reason: str, use_open: bool = True) -> float:
        nonlocal cash, total_fees, etf_fees, etf_pos, etf_pnl_total
        if not etf_pos or sell_shares <= 0:
            return 0.0
        ed = etf_data[etf_pos["code"]]
        if (not ed["is_t0"]) and etf_pos["buy_date"] == today:
            return 0.0
        j = ed["dmap"].get(today)
        if j is None:
            return 0.0
        raw_p = float(ed["open"][j] if use_open else ed["close"][j])
        sell_p = raw_p * (1.0 - slippage)
        sh = min(sell_shares, etf_pos["shares"])
        sh = (sh // 100) * 100
        if sh < 100:
            return 0.0
        proceeds = sell_p * sh
        fee = calc_etf_fee(proceeds)
        part_cost = etf_pos["cost_basis"] * (sh / etf_pos["shares"])
        pnl = (proceeds - fee) - part_cost
        cash += proceeds - fee
        total_fees += fee
        etf_fees += fee
        etf_pnl_total += pnl
        etf_trades.append({
            "code": etf_pos["code"],
            "name": ed["name"],
            "buy_date": etf_pos["buy_date"],
            "sell_date": today,
            "pnl_yuan": pnl,
            "pnl_pct": (pnl / part_cost * 100.0) if part_cost > 0 else 0.0,
            "reason": reason,
        })
        etf_pos["shares"] -= sh
        etf_pos["cost_basis"] -= part_cost
        if etf_pos["shares"] <= 0:
            etf_pos = None
        return proceeds - fee

    for step_idx, di in enumerate(range(start_i, end_i + 1)):
        today = dates[di]
        prev_day = dates[di - 1] if di > 0 else today
        month = int(today[5:7])
        prev_di = max(0, di - 1)
        prev_regime = ds.daily_regime[prev_di]
        idx_ma10_ok = ds.daily_idx_ma10_ok[prev_di]

        if prev_regime == "bull":
            eff_max_pos = int(rcfg.get("bull_max_positions", 3))
            eff_slot_mult = float(rcfg.get("bull_slot_mult", 1.0))
            eff_trail_ma = str(rcfg.get("bull_trailing_ma", "MA10")).lower()
            eff_hold = int(rcfg.get("bull_max_hold_days", 15))
        elif prev_regime == "bear":
            eff_max_pos = int(rcfg.get("bear_max_positions", 2))
            eff_slot_mult = float(rcfg.get("bear_slot_mult", 0.5))
            eff_trail_ma = "ma5"
            eff_hold = int(rcfg.get("bear_max_hold_days", 8))
        else:
            eff_max_pos = int(rcfg.get("osc_max_positions", 3))
            eff_slot_mult = 1.0
            eff_trail_ma = str(rcfg.get("osc_trailing_ma", "MA5")).lower()
            eff_hold = int(rcfg.get("osc_max_hold_days", 10))

        # 1) 管理已有个股持仓（100% 原版 v3.3.0）
        for code in list(positions.keys()):
            pos = positions[code]
            j = ds.stock_date_map[code].get(today)
            if j is None:
                continue
            arr = ds.stock_data[code]
            pos["hold_days"] += 1
            if pos["buy_date"] == today:
                continue

            open_p = float(arr["open"][j])
            high_p = float(arr["high"][j])
            low_p = float(arr["low"][j])
            close_p = float(arr["close"][j])
            prev_c = float(arr["prev_close"][j]) if not math.isnan(arr["prev_close"][j]) else close_p
            limit_down = prev_c * (0.805 if pos["is20"] else 0.905)
            if high_p <= limit_down and low_p <= limit_down:
                continue

            def _sell_stock(price: float, reason: str) -> None:
                nonlocal cash, total_fees
                sell_p = price * (1.0 - slippage)
                proceeds = sell_p * pos["shares"]
                fee = bde.calc_fee(proceeds, is_sell=True)
                total_fees += fee
                cash += proceeds - fee
                trades.append({
                    "code": code,
                    "buy_date": pos["buy_date"],
                    "sell_date": today,
                    "pnl_yuan": (proceeds - fee) - pos["cost_basis"],
                    "pnl_pct": ((proceeds - fee) / pos["cost_basis"] - 1.0) * 100.0,
                    "exit_reason": reason,
                    "hold_days": pos["hold_days"],
                })
                del positions[code]

            if open_p <= pos["stop_loss"]:
                _sell_stock(open_p, "开盘破止损")
                continue

            if not pos["tp1_done"] and high_p >= pos["tp1"]:
                tp_p = max(open_p, pos["tp1"])
                if prev_regime == "bear" and bear_tp_full:
                    _sell_stock(tp_p, "熊市TP1全出")
                    continue
                half_lots = (pos["shares"] // 100) // 2
                if half_lots >= 1:
                    sell_sh = half_lots * 100
                    sell_p = tp_p * (1.0 - slippage)
                    proceeds = sell_p * sell_sh
                    fee = bde.calc_fee(proceeds, is_sell=True)
                    total_fees += fee
                    cash += proceeds - fee
                    part_cost = pos["cost_basis"] * (sell_sh / pos["shares"])
                    trades.append({
                        "code": code,
                        "buy_date": pos["buy_date"],
                        "sell_date": today,
                        "pnl_yuan": (proceeds - fee) - part_cost,
                        "pnl_pct": ((proceeds - fee) / part_cost - 1.0) * 100.0,
                        "exit_reason": "TP1减半",
                        "hold_days": pos["hold_days"],
                    })
                    pos["shares"] -= sell_sh
                    pos["cost_basis"] -= part_cost
                    pos["tp1_done"] = True
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                else:
                    _sell_stock(tp_p, "TP1全出(1手)")
                    continue

            ma_val = float(arr[eff_trail_ma][j]) if not math.isnan(arr[eff_trail_ma][j]) else None
            exit_reason = None
            if close_p <= pos["stop_loss"]:
                exit_reason = "保本止损" if (pos["tp1_done"] or pos["stop_loss"] >= pos["buy_price"]) else "收盘破止损"
            elif pos["tp1_done"] and ma_val is not None and close_p < ma_val:
                exit_reason = f"破{eff_trail_ma.upper()}"
            elif pos["hold_days"] >= eff_hold:
                cur_pnl = close_p / pos["buy_price"] - 1.0
                if profit_exempt_time and cur_pnl >= profit_exempt_pct:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                    if pos["hold_days"] >= hard_max_hold:
                        exit_reason = "硬上限时间止盈"
                else:
                    exit_reason = "时间止损"

            if exit_reason:
                _sell_stock(close_p, exit_reason)
                continue

            if be_trigger_r > 0 and pos["risk_dist"] > 0:
                if (close_p - pos["buy_price"]) / pos["risk_dist"] >= be_trigger_r:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))

        # 2) 主策略新开个股（若现金不足且持有可卖 ETF，优先卖 ETF 释放现金给主策略！）
        eq_prev = eq_curve[-1][1] if eq_curve else float(initial_capital)
        if eq_prev > peak_equity:
            peak_equity = eq_prev
        curr_dd_pct = (peak_equity - eq_prev) / peak_equity * 100.0 if peak_equity > 0 else 0.0

        pending = ds.daily_candidates[prev_di] if di > 0 else []
        if idx_ma10_ok and pending and len(positions) < eff_max_pos:
            slot_budget = (eq_prev / max(eff_max_pos, 1)) * eff_slot_mult
            if month in ds.caution_months:
                slot_budget *= caution_mult
            if curr_dd_pct >= dd_throttle_pct:
                slot_budget *= 0.5

            for sig in pending:
                if len(positions) >= eff_max_pos:
                    break
                code = sig["code"]
                if code in positions:
                    continue
                j = ds.stock_date_map[code].get(today)
                if j is None:
                    continue
                arr = ds.stock_data[code]
                open_p = float(arr["open"][j])
                low_p = float(arr["low"][j])
                prev_c = float(arr["prev_close"][j]) if not math.isnan(arr["prev_close"][j]) else sig["close"]
                limit_up = prev_c * (1.195 if sig["is20"] else 1.095)
                if open_p >= limit_up:
                    continue
                stop_ref, tp1_ref, risk_dist = bde.compute_initial_plan(sig, prev_regime, rgh.V4_01)
                if open_p <= stop_ref or low_p > sig["entry_high"]:
                    continue
                fill_p = min(open_p, sig["entry_high"]) * (1.0 + slippage)
                if fill_p <= stop_ref:
                    continue
                need_lots = int(slot_budget // (fill_p * 100.0))
                if need_lots < 1:
                    continue
                need_amt = fill_p * need_lots * 100.0 + bde.calc_fee(fill_p * need_lots * 100.0, is_sell=False)
                # 若现金不足，按需卖出部分/全部 ETF 释放现金（T+0 随时可卖；T+1 非当日买入可卖）
                if cash < need_amt and etf_pos is not None:
                    ed = etf_data[etf_pos["code"]]
                    if ed["is_t0"] or etf_pos["buy_date"] != today:
                        je = ed["dmap"].get(today)
                        if je is not None:
                            epx = float(ed["open"][je]) * (1.0 - slippage)
                            shortfall = (need_amt - cash) * 1.02
                            sell_sh = int(math.ceil(shortfall / (epx * 100.0))) * 100
                            _sell_etf(today, sell_sh, "释放现金买个股", use_open=True)

                budget = min(cash * 0.995, slot_budget)
                lots = int(budget // (fill_p * 100.0))
                if lots < 1:
                    continue
                shares = lots * 100
                cost_amt = fill_p * shares
                fee = bde.calc_fee(cost_amt, is_sell=False)
                if cost_amt + fee > cash:
                    continue
                total_fees += fee
                cash -= (cost_amt + fee)
                actual_risk = max(fill_p - stop_ref, fill_p * 0.03)
                eff_rr = 1.5 if prev_regime == "bear" else 2.0
                tp1_ref = round(max(fill_p + eff_rr * actual_risk, fill_p * 1.05), 2)
                positions[code] = {
                    "buy_date": today,
                    "buy_price": round(fill_p, 3),
                    "shares": shares,
                    "cost_basis": cost_amt + fee,
                    "stop_loss": stop_ref,
                    "tp1": tp1_ref,
                    "risk_dist": actual_risk,
                    "is20": sig["is20"],
                    "hold_days": 0,
                    "tp1_done": False,
                }

        # 3) 闲置现金 ETF 跨资产动量轮动（严格仅用前一日 prev_day 收盘指标，零前视！）
        if pool_codes and di > 0:
            allow_etf = (not bear_only) or (prev_regime == "bear") or (not idx_ma10_ok)
            # 先评估前一日各 ETF 动量与 MA20 状态
            best_code = None
            best_mom = -1e9
            held_above_ma20 = False
            for ec in pool_codes:
                ed = etf_data[ec]
                jp = ed["dmap"].get(prev_day)
                if jp is None:
                    continue
                c_prev = ed["close"][jp]
                m20_prev = ed["ma20"][jp]
                m60_prev = ed["ma60"][jp]
                m60p_prev = ed["ma60_prev10"][jp]
                mom_prev = ed[mom_col][jp]
                if math.isnan(m20_prev) or math.isnan(mom_prev):
                    continue
                above = c_prev >= m20_prev and mom_prev > 0
                if require_ma60:
                    above = above and (not math.isnan(m60_prev)) and (not math.isnan(m60p_prev)) and (c_prev >= m60_prev) and (m60_prev > m60p_prev)
                if etf_pos and etf_pos["code"] == ec:
                    held_above_ma20 = above
                if above and mom_prev > best_mom:
                    best_mom = float(mom_prev)
                    best_code = ec

            # 退出条件：不再允许持有 ETF，或当前持仓 ETF 跌破 MA20
            if etf_pos is not None and ((not allow_etf) or (not held_above_ma20)):
                _sell_etf(today, etf_pos["shares"], "ETF破MA20/退出", use_open=True)

            # 轮动切换或新开 ETF（每 rebalance_days 天检查换强，空仓时随时可进）
            if allow_etf and best_code is not None:
                if etf_pos is not None and etf_pos["code"] != best_code and (step_idx % rebalance_days == 0):
                    _sell_etf(today, etf_pos["shares"], "ETF动量换强", use_open=True)

                if etf_pos is None:
                    ed = etf_data[best_code]
                    jt = ed["dmap"].get(today)
                    if jt is not None:
                        buy_p = float(ed["open"][jt]) * (1.0 + slippage)
                        # 仅动用当前闲置现金的 idle_alloc_pct
                        etf_budget = cash * idle_alloc_pct
                        lots = int(etf_budget // (buy_p * 100.0))
                        if lots >= 1 and etf_budget >= 3000.0:
                            sh = lots * 100
                            amt = buy_p * sh
                            fee = calc_etf_fee(amt)
                            if amt + fee <= cash:
                                cash -= (amt + fee)
                                total_fees += fee
                                etf_fees += fee
                                etf_pos = {
                                    "code": best_code,
                                    "buy_date": today,
                                    "buy_price": buy_p,
                                    "last_price": buy_p,
                                    "shares": sh,
                                    "cost_basis": amt + fee,
                                }

        # 4) 当日收盘总净值
        stock_val = sum(
            (float(ds.stock_data[c]["close"][ds.stock_date_map[c][today]]) if today in ds.stock_date_map[c] else pos["buy_price"]) * pos["shares"]
            for c, pos in positions.items()
        )
        e_val = _etf_val(today)
        eq_today = round(cash + stock_val + e_val, 2)
        eq_curve.append((today, eq_today, round(cash, 2)))

    res = rgh.summarize_run(eq_curve, trades, initial_capital, total_fees)
    res["etf_trades_count"] = len(etf_trades)
    res["etf_fees_yuan"] = round(etf_fees, 1)
    res["etf_pnl_yuan"] = round(etf_pnl_total, 1)
    return res


def main() -> int:
    etf_cache = load_or_fetch_etf_cache(force=False)
    etf_data = prepare_etf_frames(etf_cache)
    ds = bde.MarketDataset()

    pool_t0_3 = ["518880", "513100", "513500"]  # 黄金 + 纳指 + 标普500 (全T+0)
    pool_t0_5 = ["518880", "513100", "513500", "159920", "513050"]  # + 恒生 + 中概 (全T+0)
    pool_all = list(etf_data.keys())  # 跨境/黄金 + A股核心行业/宽基 (不含国债与红利)

    configs: list[tuple[str, dict[str, Any]]] = [
        ("E0_BASE_纯个股", {"etf_pool": []}),
        ("E1_T0三宝(50%MA20)", {"etf_pool": pool_t0_3, "idle_alloc_pct": 0.50, "rebalance_days": 5}),
        ("E2_T0三宝_MA60(35%)", {"etf_pool": pool_t0_3, "idle_alloc_pct": 0.35, "rebalance_days": 5, "require_ma60": True}),
        ("E3_T0三宝_MA60(50%)", {"etf_pool": pool_t0_3, "idle_alloc_pct": 0.50, "rebalance_days": 5, "require_ma60": True}),
        ("E4_T0五宝_MA60(50%)", {"etf_pool": pool_t0_5, "idle_alloc_pct": 0.50, "rebalance_days": 5, "require_ma60": True}),
        ("E5_全能池_MA60(35%)", {"etf_pool": pool_all, "idle_alloc_pct": 0.35, "rebalance_days": 5, "require_ma60": True}),
        ("E6_全能池_MA60(50%)", {"etf_pool": pool_all, "idle_alloc_pct": 0.50, "rebalance_days": 5, "require_ma60": True}),
    ]

    cap = 65000.0
    print("\n================ 7 年全周期 (2020-2026, 65,000元) 个股 + 闲置现金 ETF 叠加对照 ================")
    hdr = f"{'方案':<20} | {'7Y累计':>7} | {'CAGR':>6} | {'MaxDD':>6} | {'恢复':>5} | {'夏普':>4} | {'卡玛':>4} | {'现金':>5} | {'ETF笔/净利(元)'}"
    print(hdr)
    print("-" * len(hdr))
    for name, kw in configs:
        r = run_stock_plus_etf(ds, etf_data, "2020-01-01", "2026-12-01", cap, **kw)
        print(
            f"{name:<20} | {r['total_return_pct']:+6.1f}% | {r['cagr_pct']:+5.1f}% | "
            f"-{r['max_dd_pct']:4.1f}% | {r['recovery_days']:>4d}d | {r['sharpe']:4.2f} | "
            f"{r['calmar']:4.2f} | {r['avg_cash_pct']:4.1f}% | {r['etf_trades_count']:>3d}笔 / {r['etf_pnl_yuan']:+8.0f}"
        )

    print("\n================ 分段对照 (2020-2022 熊震 vs 2023-2026 近4年, 65,000元) ================")
    for name, kw in configs:
        r1 = run_stock_plus_etf(ds, etf_data, "2020-01-01", "2022-12-31", cap, **kw)
        r2 = run_stock_plus_etf(ds, etf_data, "2023-01-01", "2026-12-01", cap, **kw)
        print(
            f"{name:<20} | 20-22熊: {r1['total_return_pct']:+6.1f}%(DD-{r1['max_dd_pct']:4.1f}/夏普{r1['sharpe']:4.2f}) "
            f"| 23-26近4Y: {r2['total_return_pct']:+6.1f}%(DD-{r2['max_dd_pct']:4.1f}/夏普{r2['sharpe']:4.2f})"
        )

    print("\n================ 逐年收益 / 回撤对照 (65,000元) ================")
    pick = [configs[0], configs[1], configs[2], configs[4], configs[5]]
    print(f"{'年份':<6} | " + " | ".join(f"{n:<16}" for n, _ in pick))
    print("-" * 102)
    for y in range(2020, 2027):
        ys, ye = f"{y}-01-01", f"{y}-12-31"
        cells = []
        for _, kw in pick:
            ry = run_stock_plus_etf(ds, etf_data, ys, ye, cap, **kw)
            cells.append(f"{ry['total_return_pct']:+6.1f}%(-{ry['max_dd_pct']:4.1f}%)")
        print(f"{y:<6} | " + " | ".join(f"{c:<16}" for c in cells))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
