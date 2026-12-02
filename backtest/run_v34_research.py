#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Muse·回澜 v3.4 候选优化方向四维对照实验 (run_v34_research.py)

基于 2020-2026 七年真实数据集 (backtest_cache_2020_2026.json)，严格以 v3.3.0 (V4_01) 为基线，
对照验证三个策略级方向（均严守零未来函数、100股整手、T+1、佣金印花税滑点）：
  - 方向 1（入场排序升级）：RS20 相对强弱 / 回踩承接形态 / 行业5日动量共振
  - 方向 3（熊市右侧提前复苏）：宽基 MA20 宽度 + 上证连续站稳 MA20 提前 bear -> osc
  - 方向 4（小资金双重半仓优化）：熊市×谨慎月不叠乘 (0.5 vs 0.25) / 单票地板预算保护
"""

from __future__ import annotations

import copy
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backtest_dynamic_exits as bde

V4_01_BASE: dict[str, Any] = {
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


def build_extra_features(ds: bde.MarketDataset) -> dict[str, Any]:
    """预计算方向 1 & 方向 3 所需的额外日频特征（全部仅用当日及历史数据，零未来函数）。"""
    n_days = len(ds.dates)
    idx_close = ds.idx_df["close"].to_numpy(dtype=np.float64)
    idx_ma20 = ds.idx_df["ma20"].to_numpy(dtype=np.float64)
    sh_ret20 = np.full(n_days, np.nan)
    for i in range(20, n_days):
        if idx_close[i - 20] > 0:
            sh_ret20[i] = (idx_close[i] / idx_close[i - 20] - 1.0) * 100.0

    # 上证连续 3 日站稳 MA20
    sh_above_ma20 = (~np.isnan(idx_ma20)) & (idx_close >= idx_ma20)
    sh_above_ma20_3d = np.zeros(n_days, dtype=bool)
    for i in range(2, n_days):
        if sh_above_ma20[i] and sh_above_ma20[i - 1] and sh_above_ma20[i - 2]:
            sh_above_ma20_3d[i] = True

    # 全市场 MA20 多头宽度 & 个股 RS20 / 5日涨幅 / 下影线承接占比
    ma20_valid = np.zeros(n_days, dtype=np.int32)
    ma20_bull = np.zeros(n_days, dtype=np.int32)
    stock_ret20: dict[str, np.ndarray] = {}
    stock_ret5: dict[str, np.ndarray] = {}
    stock_shadow: dict[str, np.ndarray] = {}

    for code, arr in ds.stock_data.items():
        cl = arr["close"]
        op = arr["open"]
        hi = arr["high"]
        lo = arr["low"]
        m20 = arr["ma20"]
        n = len(cl)

        r20 = np.full(n, np.nan)
        r5 = np.full(n, np.nan)
        shd = np.zeros(n, dtype=np.float64)
        for j in range(n):
            if j >= 20 and cl[j - 20] > 0:
                r20[j] = (cl[j] / cl[j - 20] - 1.0) * 100.0
            if j >= 5 and cl[j - 5] > 0:
                r5[j] = (cl[j] / cl[j - 5] - 1.0) * 100.0
            rng = hi[j] - lo[j]
            if rng > 1e-6:
                shd[j] = (min(op[j], cl[j]) - lo[j]) / rng
        stock_ret20[code] = r20
        stock_ret5[code] = r5
        stock_shadow[code] = shd

        for d, j in ds.stock_date_map[code].items():
            di = ds.date_to_idx.get(d)
            if di is not None and not math.isnan(m20[j]):
                ma20_valid[di] += 1
                if cl[j] >= m20[j]:
                    ma20_bull[di] += 1

    breadth_ma20_pct = np.where(ma20_valid > 0, ma20_bull / ma20_valid * 100.0, 50.0)

    # 每日行业 5 日平均动量 Top 3
    daily_top_inds: list[set[str]] = []
    for di, d in enumerate(ds.dates):
        ind_rets: dict[str, list[float]] = {}
        for code, arr in ds.stock_data.items():
            ind = ds.industries.get(code, "")
            if not ind:
                continue
            j = ds.stock_date_map[code].get(d)
            if j is None:
                continue
            v = stock_ret5[code][j]
            if not math.isnan(v):
                ind_rets.setdefault(ind, []).append(float(v))
        scored_inds = [
            (sum(vals) / len(vals), ind)
            for ind, vals in ind_rets.items()
            if len(vals) >= 2
        ]
        scored_inds.sort(reverse=True)
        daily_top_inds.append({ind for _, ind in scored_inds[:3]})

    return {
        "sh_ret20": sh_ret20,
        "sh_above_ma20_3d": sh_above_ma20_3d,
        "breadth_ma20_pct": breadth_ma20_pct,
        "stock_ret20": stock_ret20,
        "stock_ret5": stock_ret5,
        "stock_shadow": stock_shadow,
        "daily_top_inds": daily_top_inds,
    }


def make_variant_ds(
    base_ds: bde.MarketDataset,
    feats: dict[str, Any],
    *,
    use_rs20: bool = False,
    use_shadow: bool = False,
    use_ind_mom: bool = False,
    fast_rec_ma20_th: float | None = None,
) -> bde.MarketDataset:
    """浅拷贝数据集并仅覆盖 daily_candidates / daily_regime（不破坏原基准）。"""
    ds = copy.copy(base_ds)
    # 1) 方向 3：熊市右侧提前复苏
    if fast_rec_ma20_th is not None:
        new_reg = list(base_ds.daily_regime)
        b20 = feats["breadth_ma20_pct"]
        sh3 = feats["sh_above_ma20_3d"]
        for i, r in enumerate(new_reg):
            if r == "bear" and b20[i] >= fast_rec_ma20_th and sh3[i]:
                new_reg[i] = "osc"
        ds.daily_regime = new_reg
    else:
        ds.daily_regime = base_ds.daily_regime

    # 2) 方向 1：入场排序打分升级
    if use_rs20 or use_shadow or use_ind_mom:
        new_cands: list[list[dict[str, Any]]] = []
        sh_ret20 = feats["sh_ret20"]
        s_ret20 = feats["stock_ret20"]
        s_shd = feats["stock_shadow"]
        top_inds = feats["daily_top_inds"]
        for di, cands in enumerate(base_ds.daily_candidates):
            if len(cands) <= 1:
                new_cands.append(cands)
                continue
            d = base_ds.dates[di]
            rescored: list[dict[str, Any]] = []
            for c in cands:
                code = c["code"]
                j = base_ds.stock_date_map[code].get(d)
                sc = float(c["score"])
                if j is not None:
                    if use_rs20:
                        r20 = s_ret20[code][j]
                        sr20 = sh_ret20[di]
                        if not math.isnan(r20) and not math.isnan(sr20):
                            rs = r20 - sr20
                            if rs >= 12.0:
                                sc += 14.0
                            elif rs >= 5.0:
                                sc += 8.0
                            elif rs < -3.0:
                                sc -= 6.0
                    if use_shadow:
                        shd = s_shd[code][j]
                        vr = base_ds.stock_data[code]["vol_ratio_5d"][j]
                        if shd >= 0.35:
                            sc += 10.0
                        if not math.isnan(vr) and vr <= 0.85:
                            sc += 8.0
                    if use_ind_mom:
                        ind = base_ds.industries.get(code, "")
                        if ind and ind in top_inds[di]:
                            sc += 10.0
                c2 = dict(c)
                c2["score"] = sc
                rescored.append(c2)
            rescored.sort(key=lambda x: (x["score"], x["amount_yi"]), reverse=True)
            new_cands.append(rescored)
        ds.daily_candidates = new_cands
    else:
        ds.daily_candidates = base_ds.daily_candidates

    return ds


def run_sim_with_slot_rule(
    ds: bde.MarketDataset,
    ecfg: dict[str, Any],
    start_date: str,
    end_date: str,
    initial_capital: float = 50000.0,
    *,
    no_double_half: bool = False,
    slot_floor_yuan: float = 0.0,
) -> dict[str, Any]:
    """与 backtest_dynamic_exits 统一口径，支持基线及方向 4 仓位预算规则。"""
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

    bear_tp_full = bool(ecfg.get("bear_tp_full_exit", rcfg.get("bear_tp_full_exit", True)))
    be_trigger_r = float(ecfg.get("be_trigger_r", 1.0))
    be_buffer_pct = float(ecfg.get("be_buffer_pct", 0.005))
    profit_exempt_time = bool(ecfg.get("profit_exempt_time", True))
    profit_exempt_pct = float(ecfg.get("profit_exempt_pct", 0.03))
    hard_max_hold = int(ecfg.get("hard_max_hold_days", 22))

    cash = float(initial_capital)
    peak_equity = float(initial_capital)
    positions: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    equity_curve: list[tuple[str, float]] = []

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

        # 1) 管理已有持仓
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
                nonlocal cash
                sell_p = price * (1.0 - slippage)
                proceeds = sell_p * pos["shares"]
                fee = bde.calc_fee(proceeds, is_sell=True)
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

        # 2) 新开仓（应用方向 4 仓位预算规则）
        mkt_val_pre = sum(
            (float(ds.stock_data[c]["close"][ds.stock_date_map[c][today]]) if today in ds.stock_date_map[c] else pos["buy_price"]) * pos["shares"]
            for c, pos in positions.items()
        )
        eq_pre = cash + mkt_val_pre
        if eq_pre > peak_equity:
            peak_equity = eq_pre
        curr_dd_pct = (peak_equity - eq_pre) / peak_equity * 100.0 if peak_equity > 0 else 0.0

        pending = ds.daily_candidates[prev_di] if di > 0 else []
        if idx_ma10_ok and pending and len(positions) < eff_max_pos:
            base_slot = eq_pre / max(eff_max_pos, 1)
            if no_double_half and prev_regime == "bear" and month in ds.caution_months:
                eff_mult = min(eff_slot_mult, caution_mult)
                slot_budget = base_slot * eff_mult
            else:
                slot_budget = base_slot * eff_slot_mult
                if month in ds.caution_months:
                    slot_budget *= caution_mult
            if curr_dd_pct >= dd_throttle_pct:
                slot_budget *= 0.5
            if slot_floor_yuan > 0:
                # 单票地板保护，但不超过总资产的 25%（熊市两仓仍控在 ≤50%，单票有底）
                slot_budget = max(slot_budget, min(slot_floor_yuan, eq_pre * 0.25))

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
                stop_ref, tp1_ref, risk_dist = bde.compute_initial_plan(sig, prev_regime, ecfg)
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

        mkt_val = sum(
            (float(ds.stock_data[c]["close"][ds.stock_date_map[c][today]]) if today in ds.stock_date_map[c] else pos["buy_price"]) * pos["shares"]
            for c, pos in positions.items()
        )
        eq = cash + mkt_val
        if eq > peak_equity:
            peak_equity = eq
        equity_curve.append((today, round(eq, 2)))

    # 统计指标
    eqs = np.array([e for _, e in equity_curve], dtype=np.float64)
    final_eq = float(eqs[-1])
    ret_pct = (final_eq / initial_capital - 1.0) * 100.0
    peaks = np.maximum.accumulate(eqs)
    dds = (peaks - eqs) / np.where(peaks > 0, peaks, 1.0) * 100.0
    max_dd = float(np.max(dds)) if len(dds) else 0.0
    daily_rets = np.diff(eqs) / np.where(eqs[:-1] > 0, eqs[:-1], 1.0)
    sharpe = float(np.mean(daily_rets) / np.std(daily_rets) * math.sqrt(252)) if len(daily_rets) > 1 and np.std(daily_rets) > 0 else 0.0
    years = max(len(eqs) / 242.0, 0.1)
    cagr = ((final_eq / initial_capital) ** (1.0 / years) - 1.0) * 100.0 if final_eq > 0 else -100.0
    calmar = cagr / max_dd if max_dd > 0 else 0.0
    wins = [t for t in trades if t["pnl_yuan"] > 0]
    losses = [t for t in trades if t["pnl_yuan"] <= 0]
    wr = len(wins) / len(trades) * 100.0 if trades else 0.0
    gp = sum(t["pnl_yuan"] for t in wins)
    gl = abs(sum(t["pnl_yuan"] for t in losses))
    pf = gp / gl if gl > 0 else 99.0
    return {
        "total_return_pct": round(ret_pct, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "profit_factor": round(pf, 2),
        "win_rate_pct": round(wr, 1),
        "total_trades": len(trades),
    }


def main() -> int:
    print("加载 2020-2026 七年数据集...")
    base_ds = bde.MarketDataset()
    feats = build_extra_features(base_ds)

    experiments: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        ("BASE_v3.3(V4_01)", {}, {}),
        # 方向 1：入场排序
        ("D1_RS20", {"use_rs20": True}, {}),
        ("D1_Shadow", {"use_shadow": True}, {}),
        ("D1_IndMom", {"use_ind_mom": True}, {}),
        ("D1_Combo_All", {"use_rs20": True, "use_shadow": True, "use_ind_mom": True}, {}),
        ("D1_RS20+Shadow", {"use_rs20": True, "use_shadow": True}, {}),
        # 方向 3：右侧提前复苏
        ("D3_FastRec55", {"fast_rec_ma20_th": 55.0}, {}),
        ("D3_FastRec65", {"fast_rec_ma20_th": 65.0}, {}),
        # 方向 4：小资金仓位优化
        ("D4_NoStack", {}, {"no_double_half": True}),
        ("D4_Floor10k", {}, {"slot_floor_yuan": 10000.0}),
        ("D4_Floor12k", {}, {"slot_floor_yuan": 12000.0}),
    ]

    periods = [
        ("7Y(20-26)", "2020-01-01", "2026-12-01"),
        ("20-22熊", "2020-01-01", "2022-12-31"),
        ("23-24震", "2023-01-01", "2024-12-31"),
        ("23-26近4Y", "2023-01-01", "2026-12-01"),
        ("2026", "2026-01-01", "2026-12-01"),
    ]

    for cap in (50000.0, 65000.0):
        print(f"\n================ 本金 {cap:,.0f} 元对照表 ================")
        header = f"{'方案':<18} | {'7Y收益(DD/夏普/PF)':<26} | {'20-22熊(DD)':<15} | {'23-24震(DD)':<15} | {'23-26(DD)':<15} | {'2026(DD)':<14}"
        print(header)
        print("-" * len(header))
        for name, ds_kw, sim_kw in experiments:
            ds_v = make_variant_ds(base_ds, feats, **ds_kw)
            res = {}
            for plabel, s, e in periods:
                res[plabel] = run_sim_with_slot_rule(ds_v, V4_01_BASE, s, e, cap, **sim_kw)
            r7 = res["7Y(20-26)"]
            r20 = res["20-22熊"]
            r234 = res["23-24震"]
            r4 = res["23-26近4Y"]
            r26 = res["2026"]
            print(
                f"{name:<18} | "
                f"{r7['total_return_pct']:+6.1f}%(-{r7['max_dd_pct']:4.1f}/{r7['sharpe']:4.2f}/{r7['profit_factor']:4.2f}) | "
                f"{r20['total_return_pct']:+6.1f}%(-{r20['max_dd_pct']:4.1f}) | "
                f"{r234['total_return_pct']:+6.1f}%(-{r234['max_dd_pct']:4.1f}) | "
                f"{r4['total_return_pct']:+6.1f}%(-{r4['max_dd_pct']:4.1f}) | "
                f"{r26['total_return_pct']:+5.1f}%(-{r26['max_dd_pct']:4.1f})"
            )

    print("\n================ D4_NoStack 跨资金档位终验 (7Y 2020-2026) ================")
    for cap in (30000.0, 50000.0, 65000.0, 80000.0, 100000.0, 200000.0, 500000.0):
        rb = run_sim_with_slot_rule(base_ds, V4_01_BASE, "2020-01-01", "2026-12-01", cap)
        rn = run_sim_with_slot_rule(base_ds, V4_01_BASE, "2020-01-01", "2026-12-01", cap, no_double_half=True)
        diff = rn["total_return_pct"] - rb["total_return_pct"]
        print(
            f"本金 {cap:>7,.0f} | BASE={rb['total_return_pct']:+6.1f}%(DD-{rb['max_dd_pct']:4.1f}/夏普{rb['sharpe']:4.2f}) "
            f"| NoStack={rn['total_return_pct']:+6.1f}%(DD-{rn['max_dd_pct']:4.1f}/夏普{rn['sharpe']:4.2f}) | Δ={diff:+5.1f}pct"
        )

    print("\n================ D4_NoStack 逐年对照 (65,000 元) ================")
    for y in range(2020, 2027):
        s, e = f"{y}-01-01", f"{y}-12-31"
        rb = run_sim_with_slot_rule(base_ds, V4_01_BASE, s, e, 65000.0)
        rn = run_sim_with_slot_rule(base_ds, V4_01_BASE, s, e, 65000.0, no_double_half=True)
        print(
            f"{y} | BASE={rb['total_return_pct']:+6.1f}%(DD-{rb['max_dd_pct']:4.1f}) "
            f"| NoStack={rn['total_return_pct']:+6.1f}%(DD-{rn['max_dd_pct']:4.1f})"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
