#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Muse·回澜 v3.3.0 — GPT 三项优化假设 (H1 / H2 / H3) 独立复现与验证引擎
严格遵守《三项策略优化假设_独立验证说明.md》全部预注册规则、防前视与整手现实约束。
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backtest_dynamic_exits as bde

BASE_DIR = Path(__file__).resolve().parent.parent
V4_01: dict[str, Any] = {
    "stop_mode": "atr_board",
    "sl_atr_10cm": 1.5,
    "sl_atr_20cm": 2.0,
    "min_sl_pct": 0.03,
    "max_sl_pct_10cm": 0.09,
    "max_sl_pct_20cm": 0.12,
    "reanchor_to_fill": True,
    "be_trigger_r": 1.0,
    "be_buffer_pct": 0.005,
    "profit_exempt_time": True,
    "profit_exempt_pct": 0.03,
    "hard_max_hold_days": 22,
}


def sha256_short(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def compute_sh_vol_percentile(
    ds: bde.MarketDataset,
    ma_win: int = 20,
    pct_win: int = 120,
) -> tuple[np.ndarray, np.ndarray]:
    """
    计算上证指数日成交量相对过去 ma_win 日均值的比值，及其在过去 pct_win 个交易日中的历史分位数。
    严格零前视：第 i 日决策时只使用到第 i-1 日为止的已知序列（由调用方读取 prev_di）。
    """
    vol = ds.idx_df["volume"].to_numpy(dtype=np.float64)
    n = len(vol)
    ratio = np.full(n, np.nan)
    pct_rank = np.full(n, np.nan)
    for i in range(ma_win - 1, n):
        m = float(np.mean(vol[i - ma_win + 1 : i + 1]))
        if m > 0:
            ratio[i] = vol[i] / m
    for i in range(ma_win - 1 + pct_win - 1, n):
        win = ratio[i - pct_win + 1 : i + 1]
        valid = win[~np.isnan(win)]
        if len(valid) >= 20 and not math.isnan(ratio[i]):
            pct_rank[i] = float(np.sum(valid <= ratio[i]) / len(valid) * 100.0)
    return ratio, pct_rank


def calc_recovery_days(eqs: np.ndarray) -> int:
    """计算最大回撤（及任意回撤）的最长恢复交易日数；若至期末仍未创新高，记为持续天数。"""
    if len(eqs) == 0:
        return 0
    peak = eqs[0]
    cur_under = 0
    max_under = 0
    for e in eqs:
        if e >= peak - 1e-9:
            peak = e
            cur_under = 0
        else:
            cur_under += 1
            if cur_under > max_under:
                max_under = cur_under
    return int(max_under)


def summarize_run(
    eq_curve: list[tuple[str, float, float]],  # (date, equity, cash)
    trades: list[dict[str, Any]],
    initial_capital: float,
    total_fees: float,
) -> dict[str, Any]:
    if not eq_curve:
        return {"error": "empty"}
    eqs = np.array([x[1] for x in eq_curve], dtype=np.float64)
    cashes = np.array([x[2] for x in eq_curve], dtype=np.float64)
    final_eq = float(eqs[-1])
    ret_pct = (final_eq / initial_capital - 1.0) * 100.0
    peaks = np.maximum.accumulate(eqs)
    dds = (peaks - eqs) / np.where(peaks > 0, peaks, 1.0) * 100.0
    max_dd = float(np.max(dds))
    rec_days = calc_recovery_days(eqs)

    daily_rets = np.diff(eqs) / np.where(eqs[:-1] > 0, eqs[:-1], 1.0)
    sharpe = (
        float(np.mean(daily_rets) / np.std(daily_rets) * math.sqrt(252))
        if len(daily_rets) > 1 and np.std(daily_rets) > 0
        else 0.0
    )
    years = max(len(eqs) / 242.0, 0.1)
    cagr = ((final_eq / initial_capital) ** (1.0 / years) - 1.0) * 100.0 if final_eq > 0 else -100.0
    calmar = cagr / max_dd if max_dd > 0 else 0.0
    avg_cash_pct = float(np.mean(cashes / np.where(eqs > 0, eqs, 1.0)) * 100.0)

    wins = [t for t in trades if t["pnl_yuan"] > 0]
    losses = [t for t in trades if t["pnl_yuan"] <= 0]
    wr = len(wins) / len(trades) * 100.0 if trades else 0.0
    avg_win = float(np.mean([t["pnl_pct"] for t in wins])) if wins else 0.0
    avg_loss = float(np.mean([t["pnl_pct"] for t in losses])) if losses else 0.0
    avg_hold = float(np.mean([t["hold_days"] for t in trades])) if trades else 0.0
    gp = sum(t["pnl_yuan"] for t in wins)
    gl = abs(sum(t["pnl_yuan"] for t in losses))
    pf = gp / gl if gl > 0 else 99.0

    # 去最大盈利个股敏感性
    by_code: dict[str, float] = {}
    for t in trades:
        by_code[t["code"]] = by_code.get(t["code"], 0.0) + float(t["pnl_yuan"])
    top_codes = sorted(by_code.items(), key=lambda x: x[1], reverse=True)
    net_pnl = final_eq - initial_capital
    ex_top1_pnl = net_pnl - (top_codes[0][1] if top_codes else 0.0)
    ex_top3_pnl = net_pnl - sum(v for _, v in top_codes[:3])

    return {
        "final_equity": round(final_eq, 2),
        "net_pnl_yuan": round(net_pnl, 2),
        "total_return_pct": round(ret_pct, 2),
        "cagr_pct": round(cagr, 2),
        "max_dd_pct": round(max_dd, 2),
        "recovery_days": rec_days,
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "profit_factor": round(pf, 2),
        "total_trades": len(trades),
        "win_rate_pct": round(wr, 1),
        "avg_win_pct": round(avg_win, 2),
        "avg_loss_pct": round(avg_loss, 2),
        "avg_hold_days": round(avg_hold, 1),
        "total_fees_yuan": round(total_fees, 2),
        "avg_cash_pct": round(avg_cash_pct, 1),
        "ex_top1_ret_pct": round(ex_top1_pnl / initial_capital * 100.0, 2),
        "ex_top3_ret_pct": round(ex_top3_pnl / initial_capital * 100.0, 2),
        "top3_stocks": [(c, round(v, 1)) for c, v in top_codes[:3]],
        "eq_curve": eq_curve,
        "trades": trades,
    }


def run_single_ledger(
    ds: bde.MarketDataset,
    start_date: str,
    end_date: str,
    initial_capital: float = 65000.0,
    *,
    # H1 参数
    h1_mode: str = "none",  # "none" | "add" | "replace"
    h1_window: int = 60,
    h1_tiers: tuple[tuple[float, float], ...] = ((14.0, 0.25), (10.0, 0.50), (6.0, 0.75)),
    # H2 参数
    h2_pct_rank: np.ndarray | None = None,
    h2_low_th: float = 20.0,
    h2_mult: float = 0.5,
    # H3 短周期袖套覆写
    fixed_hold_days: int | None = None,
    disable_time_exempt: bool = False,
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
    be_trigger_r = float(V4_01["be_trigger_r"])
    be_buffer_pct = float(V4_01["be_buffer_pct"])
    profit_exempt_time = (not disable_time_exempt) and bool(V4_01["profit_exempt_time"])
    profit_exempt_pct = float(V4_01["profit_exempt_pct"])
    hard_max_hold = int(V4_01["hard_max_hold_days"])

    cash = float(initial_capital)
    peak_equity = float(initial_capital)
    positions: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    eq_curve: list[tuple[str, float, float]] = []
    total_fees = 0.0

    for di in range(start_i, end_i + 1):
        today = dates[di]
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

        if fixed_hold_days is not None:
            eff_hold = fixed_hold_days

        # 1) 已有持仓管理（T+1）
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

            def _sell_all(price: float, reason: str) -> None:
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
                    "vol_bucket": pos.get("vol_bucket", "na"),
                })
                del positions[code]

            if open_p <= pos["stop_loss"]:
                _sell_all(open_p, "开盘破止损")
                continue

            if not pos["tp1_done"] and high_p >= pos["tp1"]:
                tp_p = max(open_p, pos["tp1"])
                if prev_regime == "bear" and bear_tp_full:
                    _sell_all(tp_p, "熊市TP1全出")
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
                        "vol_bucket": pos.get("vol_bucket", "na"),
                    })
                    pos["shares"] -= sell_sh
                    pos["cost_basis"] -= part_cost
                    pos["tp1_done"] = True
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                else:
                    _sell_all(tp_p, "TP1全出(1手)")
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
                _sell_all(close_p, exit_reason)
                continue

            if be_trigger_r > 0 and pos["risk_dist"] > 0:
                if (close_p - pos["buy_price"]) / pos["risk_dist"] >= be_trigger_r:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))

        # 2) 新开仓（严格仅用前一日收盘前已知的净值与成交量分位，零前视！）
        eq_prev = eq_curve[-1][1] if eq_curve else float(initial_capital)
        if eq_prev > peak_equity:
            peak_equity = eq_prev
        curr_dd_pct = (peak_equity - eq_prev) / peak_equity * 100.0 if peak_equity > 0 else 0.0

        # H1: 过去 h1_window 个交易日净值高点回撤（不含当日）
        h1_mult = 1.0
        if h1_mode != "none" and eq_curve:
            hist_eqs = [x[1] for x in eq_curve[-h1_window:]]
            peak_win = max(hist_eqs)
            dd_win = (peak_win - eq_prev) / peak_win * 100.0 if peak_win > 0 else 0.0
            for th, mult in sorted(h1_tiers, key=lambda x: x[0], reverse=True):
                if dd_win >= th:
                    h1_mult = mult
                    break

        # H2: 前一日成交量分位桶（零前视）
        vol_bucket = "na"
        h2_eff_mult = 1.0
        if h2_pct_rank is not None and di > 0:
            pr = h2_pct_rank[prev_di]
            if not math.isnan(pr):
                if pr < h2_low_th:
                    vol_bucket = "low(<20%)"
                    h2_eff_mult = h2_mult
                elif pr <= 80.0:
                    vol_bucket = "mid(20-80%)"
                else:
                    vol_bucket = "high(>80%)"

        pending = ds.daily_candidates[prev_di] if di > 0 else []
        if idx_ma10_ok and pending and len(positions) < eff_max_pos:
            # 基准单票预算（不含当日收盘前瞻）
            base_slot = (eq_prev / max(eff_max_pos, 1)) * eff_slot_mult
            if month in ds.caution_months:
                base_slot *= caution_mult
            base_cap = base_slot  # 最终仓位不得超过基准策略原有上限

            slot_budget = base_slot
            if h1_mode == "replace":
                slot_budget *= h1_mult
            else:
                if curr_dd_pct >= dd_throttle_pct:
                    slot_budget *= 0.5
                if h1_mode == "add":
                    slot_budget *= h1_mult

            slot_budget *= h2_eff_mult
            slot_budget = min(slot_budget, base_cap)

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
                close_p = float(arr["close"][j])
                prev_c = float(arr["prev_close"][j]) if not math.isnan(arr["prev_close"][j]) else sig["close"]
                limit_up = prev_c * (1.195 if sig["is20"] else 1.095)
                if open_p >= limit_up:
                    continue
                stop_ref, tp1_ref, risk_dist = bde.compute_initial_plan(sig, prev_regime, V4_01)
                if open_p <= stop_ref or low_p > sig["entry_high"]:
                    continue
                fill_p = min(open_p, sig["entry_high"]) * (1.0 + slippage)
                if fill_p <= stop_ref:
                    continue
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
                    "vol_bucket": vol_bucket,
                }

        # 3) 当日收盘盯市
        mkt_val = sum(
            (float(ds.stock_data[c]["close"][ds.stock_date_map[c][today]]) if today in ds.stock_date_map[c] else pos["buy_price"]) * pos["shares"]
            for c, pos in positions.items()
        )
        eq_today = round(cash + mkt_val, 2)
        eq_curve.append((today, eq_today, round(cash, 2)))

    return summarize_run(eq_curve, trades, initial_capital, total_fees)


def run_h3_dual_sleeve(
    ds: bde.MarketDataset,
    start_date: str,
    end_date: str,
    initial_capital: float = 65000.0,
    short_days: int = 8,
    short_disable_exempt: bool = False,
) -> dict[str, Any]:
    half_cap = initial_capital / 2.0
    s_short = run_single_ledger(
        ds, start_date, end_date, half_cap,
        fixed_hold_days=short_days,
        disable_time_exempt=short_disable_exempt,
    )
    s_med = run_single_ledger(ds, start_date, end_date, half_cap)
    eq_s = np.array([x[1] for x in s_short["eq_curve"]], dtype=np.float64)
    eq_m = np.array([x[1] for x in s_med["eq_curve"]], dtype=np.float64)
    dr_s = np.diff(eq_s) / np.where(eq_s[:-1] > 0, eq_s[:-1], 1.0)
    dr_m = np.diff(eq_m) / np.where(eq_m[:-1] > 0, eq_m[:-1], 1.0)
    corr = float(np.corrcoef(dr_s, dr_m)[0, 1]) if len(dr_s) > 2 else 0.0

    comb_curve = [
        (s_short["eq_curve"][i][0], round(s_short["eq_curve"][i][1] + s_med["eq_curve"][i][1], 2),
         round(s_short["eq_curve"][i][2] + s_med["eq_curve"][i][2], 2))
        for i in range(len(s_short["eq_curve"]))
    ]
    comb_trades = s_short["trades"] + s_med["trades"]
    comb_fees = s_short["total_fees_yuan"] + s_med["total_fees_yuan"]
    comb = summarize_run(comb_curve, comb_trades, initial_capital, comb_fees)
    comb["sleeve_short"] = {k: v for k, v in s_short.items() if k not in ("eq_curve", "trades")}
    comb["sleeve_med"] = {k: v for k, v in s_med.items() if k not in ("eq_curve", "trades")}
    comb["daily_corr"] = round(corr, 3)
    return comb


def fmt_row(label: str, r: dict[str, Any]) -> str:
    return (
        f"{label:<22} | {r['total_return_pct']:+6.1f}% | {r['cagr_pct']:+5.1f}% | "
        f"-{r['max_dd_pct']:4.1f}% | {r['recovery_days']:>4d}d | {r['sharpe']:4.2f} | "
        f"{r['calmar']:4.2f} | {r['profit_factor']:4.2f} | {r['total_trades']:>3d} | "
        f"{r['win_rate_pct']:4.1f}% | {r['avg_cash_pct']:4.1f}% | {r['total_fees_yuan']:>6.0f} | "
        f"ex1:{r['ex_top1_ret_pct']:+5.1f}% ex3:{r['ex_top3_ret_pct']:+5.1f}%"
    )


def main() -> int:
    ds = bde.MarketDataset()
    _, sh_vol_pct = compute_sh_vol_percentile(ds, 20, 120)

    print("=== 基准锁定信息 ===")
    print(f"params_sha256: {sha256_short(bde.PARAMS_PATH)} | cache_sha256: {sha256_short(bde.CACHE_PATH)}")
    print(f"dates: {ds.dates[0]} ~ {ds.dates[-1]} ({len(ds.dates)} 交易日) | 可交易标的: {len(ds.stock_data)} 只 (主板+创业板)")
    print("资金口径: 65,000 元 | 100股整手 | T+1 | 涨跌停 | 佣金0.025%(最低5元)+印花税0.05%+滑点0.05%")

    # 1. 全样本 7Y (2020-2026) 主对照
    cap = 65000.0
    s_all, e_all = "2020-01-01", "2026-12-01"
    r_base = run_single_ledger(ds, s_all, e_all, cap, h2_pct_rank=sh_vol_pct, h2_mult=1.0)
    r_h1_add = run_single_ledger(ds, s_all, e_all, cap, h1_mode="add")
    r_h1_rep = run_single_ledger(ds, s_all, e_all, cap, h1_mode="replace")
    r_h2_sh = run_single_ledger(ds, s_all, e_all, cap, h2_pct_rank=sh_vol_pct, h2_low_th=20.0, h2_mult=0.5)
    r_h3 = run_h3_dual_sleeve(ds, s_all, e_all, cap, short_days=8, short_disable_exempt=False)
    r_h3_hard8 = run_h3_dual_sleeve(ds, s_all, e_all, cap, short_days=8, short_disable_exempt=True)

    print("\n=== 全样本 7Y (2020-2026, 65,000元) 主对照 ===")
    hdr = f"{'方案':<22} | {'累计':>7} | {'CAGR':>6} | {'MaxDD':>6} | {'恢复':>5} | {'夏普':>4} | {'卡玛':>4} | {'PF':>4} | {'笔':>3} | {'胜率':>5} | {'现金':>5} | {'费用':>6} | {'去极值'}"
    print(hdr)
    print("-" * len(hdr))
    for lbl, r in [
        ("BASE_v3.3(V4_01)", r_base),
        ("H1_叠加(6/10/14)", r_h1_add),
        ("H1_替代8%熔断", r_h1_rep),
        ("H2_上证量能代理", r_h2_sh),
        ("H3_双袖套(8d含豁免)", r_h3),
        ("H3_双袖套(硬8d探索)", r_h3_hard8),
    ]:
        print(fmt_row(lbl, r))

    print(f"\nH3 两袖套拆解 (含豁免): 短袖套={r_h3['sleeve_short']['total_return_pct']:+.1f}%(DD-{r_h3['sleeve_short']['max_dd_pct']:.1f}%) | "
          f"中袖套={r_h3['sleeve_med']['total_return_pct']:+.1f}%(DD-{r_h3['sleeve_med']['max_dd_pct']:.1f}%) | 日收益相关性={r_h3['daily_corr']:.3f}")
    print(f"H3 两袖套拆解 (硬8日):  短袖套={r_h3_hard8['sleeve_short']['total_return_pct']:+.1f}%(DD-{r_h3_hard8['sleeve_short']['max_dd_pct']:.1f}%) | "
          f"中袖套={r_h3_hard8['sleeve_med']['total_return_pct']:+.1f}%(DD-{r_h3_hard8['sleeve_med']['max_dd_pct']:.1f}%) | 日收益相关性={r_h3_hard8['daily_corr']:.3f}")

    # 2. 分段对照 (2020-2022 熊震 vs 2023-2026 近4年)
    print("\n=== 分段对照 (2020-2022 vs 2023-2026, 65,000元) ===")
    for plbl, ps, pe in [("2020-2022 熊震", "2020-01-01", "2022-12-31"), ("2023-2026 近4年", "2023-01-01", "2026-12-01")]:
        print(f"\n-- {plbl} --")
        for lbl, r in [
            ("BASE_v3.3", run_single_ledger(ds, ps, pe, cap)),
            ("H1_叠加", run_single_ledger(ds, ps, pe, cap, h1_mode="add")),
            ("H1_替代", run_single_ledger(ds, ps, pe, cap, h1_mode="replace")),
            ("H2_上证量能代理", run_single_ledger(ds, ps, pe, cap, h2_pct_rank=sh_vol_pct, h2_low_th=20.0, h2_mult=0.5)),
            ("H3_双袖套(8d)", run_h3_dual_sleeve(ds, ps, pe, cap, short_days=8)),
        ]:
            print(fmt_row(lbl, r))

    # 3. 逐年对照 (2020..2026)
    print("\n=== 逐年收益 / 最大回撤对照 (65,000元) ===")
    print(f"{'年份':<6} | {'BASE_v3.3':<16} | {'H1_叠加':<16} | {'H1_替代':<16} | {'H2_量能代理':<16} | {'H3_双袖套':<16}")
    print("-" * 102)
    for y in range(2020, 2027):
        ys, ye = f"{y}-01-01", f"{y}-12-31"
        rb = run_single_ledger(ds, ys, ye, cap)
        r1a = run_single_ledger(ds, ys, ye, cap, h1_mode="add")
        r1r = run_single_ledger(ds, ys, ye, cap, h1_mode="replace")
        r2 = run_single_ledger(ds, ys, ye, cap, h2_pct_rank=sh_vol_pct, h2_low_th=20.0, h2_mult=0.5)
        r3 = run_h3_dual_sleeve(ds, ys, ye, cap, short_days=8)
        print(
            f"{y:<6} | {rb['total_return_pct']:+6.1f}%(-{rb['max_dd_pct']:4.1f}%) | "
            f"{r1a['total_return_pct']:+6.1f}%(-{r1a['max_dd_pct']:4.1f}%) | "
            f"{r1r['total_return_pct']:+6.1f}%(-{r1r['max_dd_pct']:4.1f}%) | "
            f"{r2['total_return_pct']:+6.1f}%(-{r2['max_dd_pct']:4.1f}%) | "
            f"{r3['total_return_pct']:+6.1f}%(-{r3['max_dd_pct']:4.1f}%)"
        )

    # 4. H2 成交量分位分组统计 & 与三态重合率
    print("\n=== H2 上证量能分位诊断 ===")
    valid_mask = ~np.isnan(sh_vol_pct)
    low_mask = valid_mask & (sh_vol_pct < 20.0)
    bear_mask = np.array([r == "bear" for r in ds.daily_regime])
    overlap_low_in_bear = np.sum(low_mask & bear_mask) / max(1, np.sum(low_mask)) * 100.0
    print(f"低量能(<20分位)天数: {int(np.sum(low_mask))}/{int(np.sum(valid_mask))} | 其中同时处于熊市防御态占比: {overlap_low_in_bear:.1f}%")
    for bkt in ("low(<20%)", "mid(20-80%)", "high(>80%)"):
        ts_b = [t for t in r_base["trades"] if t.get("vol_bucket") == bkt]
        ts_2 = [t for t in r_h2_sh["trades"] if t.get("vol_bucket") == bkt]
        wr_b = sum(1 for t in ts_b if t["pnl_yuan"] > 0) / max(1, len(ts_b)) * 100.0
        avg_b = float(np.mean([t["pnl_pct"] for t in ts_b])) if ts_b else 0.0
        pnl_b = sum(t["pnl_yuan"] for t in ts_b)
        pnl_2 = sum(t["pnl_yuan"] for t in ts_2)
        print(f"  桶 {bkt:<11}: BASE {len(ts_b):>3d}笔 胜率{wr_b:5.1f}% 均盈亏{avg_b:+5.2f}% 净利{pnl_b:+8.0f}元 | H2 {len(ts_2):>3d}笔 净利{pnl_2:+8.0f}元")

    # 5. 参数邻近敏感性 (探索性)
    print("\n=== 参数邻近敏感性 (探索性, 7Y 65,000元) ===")
    for lbl, r in [
        ("H1_叠加_5/9/13_60d", run_single_ledger(ds, s_all, e_all, cap, h1_mode="add", h1_window=60, h1_tiers=((13.0, 0.25), (9.0, 0.50), (5.0, 0.75)))),
        ("H1_叠加_7/11/15_60d", run_single_ledger(ds, s_all, e_all, cap, h1_mode="add", h1_window=60, h1_tiers=((15.0, 0.25), (11.0, 0.50), (7.0, 0.75)))),
        ("H1_叠加_6/10/14_40d", run_single_ledger(ds, s_all, e_all, cap, h1_mode="add", h1_window=40)),
        ("H1_叠加_6/10/14_90d", run_single_ledger(ds, s_all, e_all, cap, h1_mode="add", h1_window=90)),
        ("H1_替代_5/9/13_60d", run_single_ledger(ds, s_all, e_all, cap, h1_mode="replace", h1_window=60, h1_tiers=((13.0, 0.25), (9.0, 0.50), (5.0, 0.75)))),
        ("H1_替代_7/11/15_60d", run_single_ledger(ds, s_all, e_all, cap, h1_mode="replace", h1_window=60, h1_tiers=((15.0, 0.25), (11.0, 0.50), (7.0, 0.75)))),
        ("H2_上证量能_15分位", run_single_ledger(ds, s_all, e_all, cap, h2_pct_rank=sh_vol_pct, h2_low_th=15.0, h2_mult=0.5)),
        ("H2_上证量能_25分位", run_single_ledger(ds, s_all, e_all, cap, h2_pct_rank=sh_vol_pct, h2_low_th=25.0, h2_mult=0.5)),
    ]:
        print(fmt_row(lbl, r))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
