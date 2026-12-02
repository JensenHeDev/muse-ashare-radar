#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第三轮实验：
1. 对第二轮胜出方案(R2_15 / R2_16 / R2_19)做回撤归因与单票集中度体检（排查是否靠单只妖股拉升）；
2. 组合协同优化（把「ATR自适应止损 + 1R/1.2R动态保本 + 盈利豁免时间止损 + 成交重锚 + 紧缩/阶梯追踪」做系统组合）；
3. 附加测试：等风险波动率控仓（单笔最大风险<=2%/2.5%总资金）能否把 4Y/7Y 回撤压到极致！
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from backtest_dynamic_exits import (
    MarketDataset,
    calc_fee,
    compute_initial_plan,
    evaluate_suite,
    print_table,
    run_exit_backtest,
    summarize_result,
)


def run_detailed(
    ds: MarketDataset,
    ecfg: dict[str, Any],
    start_date: str,
    end_date: str,
    initial_capital: float = 50000.0,
    risk_cap_pct: float = 0.0,
    rolling_dd_window: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[str, float]]]:
    """扩展版仿真器：返回明细 trades 与净值曲线，并支持等风险仓位上限(risk_cap_pct)与滚动回撤窗口(rolling_dd_window)。"""
    dates = ds.dates
    start_i = next((i for i, d in enumerate(dates) if d >= start_date), len(dates))
    end_i = max((i for i, d in enumerate(dates) if d <= end_date), default=-1)

    slippage = 0.0005
    p = ds.params
    rcfg = p.get("market_regime") or {}
    dd_throttle_pct = float(p.get("dd_throttle_pct", 8.0))
    caution_mult = float(p.get("seasonal_caution_mult", 0.5))

    intraday_stop = bool(ecfg.get("intraday_stop", False))
    trail_mode = str(ecfg.get("trail_mode", "ma_after_tp1"))
    tp1_sell_frac = float(ecfg.get("tp1_sell_frac", 0.5))
    bear_tp_full = bool(ecfg.get("bear_tp_full_exit", rcfg.get("bear_tp_full_exit", True)))
    be_trigger_r = float(ecfg.get("be_trigger_r", 0.0))
    be_buffer_pct = float(ecfg.get("be_buffer_pct", 0.005))
    lock2_trigger_r = float(ecfg.get("lock2_trigger_r", 0.0))
    lock2_keep_r = float(ecfg.get("lock2_keep_r", 0.0))
    profit_exempt_time = bool(ecfg.get("profit_exempt_time", False))
    profit_exempt_pct = float(ecfg.get("profit_exempt_pct", 0.03))
    hard_max_hold = int(ecfg.get("hard_max_hold_days", 22))
    regime_switch_tighten = bool(ecfg.get("regime_switch_tighten", False))
    index_break_tighten = bool(ecfg.get("index_break_tighten", False))
    # 新增：收盘大跌保护（若单日回撤离最高点超过一定比例）或阶梯移动止盈
    max_giveback_after_tp1 = float(ecfg.get("max_giveback_after_tp1", 0.0))  # e.g. 0.45 表示达tp1后最多回吐浮盈的45%

    cash = float(initial_capital)
    peak_equity = float(initial_capital)
    eq_hist: list[float] = [float(initial_capital)]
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
            eff_trail_ma = str(ecfg.get("bull_trailing_ma", rcfg.get("bull_trailing_ma", "MA10"))).lower()
            eff_hold = int(ecfg.get("bull_max_hold_days", rcfg.get("bull_max_hold_days", 15)))
            eff_chand_k = float(ecfg.get("bull_chand_k", ecfg.get("chand_k", 2.5)))
        elif prev_regime == "bear":
            eff_max_pos = int(rcfg.get("bear_max_positions", 2))
            eff_slot_mult = float(rcfg.get("bear_slot_mult", 0.5))
            eff_trail_ma = str(ecfg.get("bear_trailing_ma", "MA5")).lower()
            eff_hold = int(ecfg.get("bear_max_hold_days", rcfg.get("bear_max_hold_days", 8)))
            eff_chand_k = float(ecfg.get("bear_chand_k", ecfg.get("chand_k", 1.5)))
        else:
            eff_max_pos = int(rcfg.get("osc_max_positions", 3))
            eff_slot_mult = 1.0
            eff_trail_ma = str(ecfg.get("osc_trailing_ma", rcfg.get("osc_trailing_ma", "MA5"))).lower()
            eff_hold = int(ecfg.get("osc_max_hold_days", rcfg.get("osc_max_hold_days", 10)))
            eff_chand_k = float(ecfg.get("osc_chand_k", ecfg.get("chand_k", 2.0)))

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
            atr_today = float(arr["atr14"][j]) if not math.isnan(arr["atr14"][j]) else pos["atr_entry"]

            limit_down = prev_c * (0.805 if pos["is20"] else 0.905)
            if high_p <= limit_down and low_p <= limit_down:
                continue

            if regime_switch_tighten and prev_regime == "bear":
                if pos["peak_close"] >= pos["buy_price"] * 1.03:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * 1.005)
            if index_break_tighten and not idx_ma10_ok:
                if pos["peak_close"] >= pos["buy_price"] * 1.04:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * 1.005)

            def _sell_all(price: float, reason: str) -> None:
                nonlocal cash
                sell_p = price * (1.0 - slippage)
                proceeds = sell_p * pos["shares"]
                fee = calc_fee(proceeds, is_sell=True)
                cash += proceeds - fee
                trades.append({
                    "code": code,
                    "name": ds.stock_names.get(code, code),
                    "buy_date": pos["buy_date"],
                    "sell_date": today,
                    "buy_price": pos["buy_price"],
                    "sell_price": round(sell_p, 3),
                    "shares": pos["shares"],
                    "pnl_yuan": round((proceeds - fee) - pos["cost_basis"], 2),
                    "pnl_pct": round(((proceeds - fee) / pos["cost_basis"] - 1.0) * 100.0, 2),
                    "exit_reason": reason,
                    "hold_days": pos["hold_days"],
                    "regime": prev_regime,
                })
                del positions[code]

            if open_p <= pos["stop_loss"]:
                _sell_all(open_p, "开盘破止损")
                continue

            if intraday_stop and low_p <= pos["stop_loss"]:
                _sell_all(pos["stop_loss"], "盘中破止损")
                continue

            if not pos["tp1_done"] and high_p >= pos["tp1"]:
                tp_price = max(open_p, pos["tp1"])
                if (prev_regime == "bear" and bear_tp_full) or tp1_sell_frac >= 0.99:
                    _sell_all(tp_price, "第一止盈全出")
                    continue
                elif tp1_sell_frac > 0.0:
                    total_lots = pos["shares"] // 100
                    sell_lots = int(total_lots * tp1_sell_frac)
                    if sell_lots >= 1 and total_lots > sell_lots:
                        sell_sh = sell_lots * 100
                        sell_p = tp_price * (1.0 - slippage)
                        proceeds = sell_p * sell_sh
                        fee = calc_fee(proceeds, is_sell=True)
                        cash += proceeds - fee
                        part_cost = pos["cost_basis"] * (sell_sh / pos["shares"])
                        trades.append({
                            "code": code,
                            "name": ds.stock_names.get(code, code),
                            "buy_date": pos["buy_date"],
                            "sell_date": today,
                            "buy_price": pos["buy_price"],
                            "sell_price": round(sell_p, 3),
                            "shares": sell_sh,
                            "pnl_yuan": round((proceeds - fee) - part_cost, 2),
                            "pnl_pct": round(((proceeds - fee) / part_cost - 1.0) * 100.0, 2),
                            "exit_reason": "第一止盈减仓",
                            "hold_days": pos["hold_days"],
                            "regime": prev_regime,
                        })
                        pos["shares"] -= sell_sh
                        pos["cost_basis"] -= part_cost
                        pos["tp1_done"] = True
                        pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                    else:
                        if ecfg.get("one_lot_trail", False):
                            pos["tp1_done"] = True
                            pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                        else:
                            _sell_all(tp_price, "第一止盈全出(1手)")
                            continue
                else:
                    pos["tp1_done"] = True
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))

            if high_p > pos["peak_high"]:
                pos["peak_high"] = high_p
            if close_p > pos["peak_close"]:
                pos["peak_close"] = close_p

            exit_reason = None
            ma_val = arr.get(eff_trail_ma)
            ma_trail = float(ma_val[j]) if (ma_val is not None and not math.isnan(ma_val[j])) else None
            chand_stop = pos["peak_high"] - eff_chand_k * atr_today

            if close_p <= pos["stop_loss"]:
                exit_reason = "保本/锁利止损" if pos["stop_loss"] >= pos["buy_price"] else "收盘破止损"
            else:
                if trail_mode == "ma_after_tp1":
                    if pos["tp1_done"] and ma_trail is not None and close_p < ma_trail:
                        exit_reason = f"移动止盈破{eff_trail_ma.upper()}"
                elif trail_mode == "hybrid_tight":
                    if pos["tp1_done"] and ((ma_trail is not None and close_p < ma_trail) or close_p < chand_stop):
                        exit_reason = "紧缩追踪止盈"
                elif trail_mode == "chandelier_after_tp1":
                    if pos["tp1_done"] and close_p < chand_stop:
                        exit_reason = "吊灯追踪止盈"

                if exit_reason is None and max_giveback_after_tp1 > 0 and pos["tp1_done"]:
                    peak_gain = pos["peak_high"] - pos["buy_price"]
                    if peak_gain > 0:
                        giveback_stop = pos["buy_price"] + peak_gain * (1.0 - max_giveback_after_tp1)
                        if close_p < giveback_stop:
                            exit_reason = "盈利回吐保护"

                if exit_reason is None and pos["hold_days"] >= eff_hold:
                    cur_pnl_pct = close_p / pos["buy_price"] - 1.0
                    if profit_exempt_time and cur_pnl_pct >= profit_exempt_pct:
                        pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                        if pos["hold_days"] >= hard_max_hold:
                            exit_reason = "终极时间止盈"
                    else:
                        exit_reason = f"满{eff_hold}日时间换股"

            if exit_reason:
                _sell_all(close_p, exit_reason)
                continue

            # 收盘后更新次日动态止损位
            gain_r_close = (close_p - pos["buy_price"]) / pos["risk_dist"]
            gain_r_high = (pos["peak_high"] - pos["buy_price"]) / pos["risk_dist"]
            ref_r = gain_r_close if ecfg.get("step_use_close", True) else gain_r_high
            if be_trigger_r > 0 and ref_r >= be_trigger_r:
                pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
            if lock2_trigger_r > 0 and ref_r >= lock2_trigger_r:
                pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] + lock2_keep_r * pos["risk_dist"])

        # 开新仓
        mkt_val_pre = sum(
            (float(ds.stock_data[c]["close"][ds.stock_date_map[c][today]]) if today in ds.stock_date_map[c] else pos["buy_price"]) * pos["shares"]
            for c, pos in positions.items()
        )
        eq_pre = cash + mkt_val_pre
        if rolling_dd_window > 0:
            ref_peak = max(eq_hist[-rolling_dd_window:])
        else:
            ref_peak = peak_equity
        curr_dd_pct = (ref_peak - eq_pre) / ref_peak * 100.0 if ref_peak > 0 else 0.0

        pending = ds.daily_candidates[prev_di] if di > 0 else []
        if idx_ma10_ok and pending and len(positions) < eff_max_pos:
            slot_budget = (eq_pre / max(eff_max_pos, 1)) * eff_slot_mult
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
                high_p = float(arr["high"][j])
                close_p = float(arr["close"][j])
                prev_c = float(arr["prev_close"][j]) if not math.isnan(arr["prev_close"][j]) else sig["close"]

                if open_p >= prev_c * (1.195 if sig["is20"] else 1.095):
                    continue
                stop_ref, tp1_ref, risk_dist = compute_initial_plan(sig, prev_regime, ecfg)
                if open_p <= stop_ref or low_p > sig["entry_high"]:
                    continue
                fill_p = min(open_p, sig["entry_high"]) * (1.0 + slippage)
                if fill_p <= stop_ref:
                    continue

                eff_budget = slot_budget
                if risk_cap_pct > 0:
                    sl_frac = max((fill_p - stop_ref) / fill_p, 0.03)
                    risk_budget = eq_pre * risk_cap_pct / sl_frac
                    eff_budget = min(eff_budget, risk_budget)

                budget = min(cash * 0.995, eff_budget)
                lots = int(budget // (fill_p * 100.0))
                if lots < 1:
                    continue
                shares = lots * 100
                cost_amt = fill_p * shares
                fee = calc_fee(cost_amt, is_sell=False)
                if cost_amt + fee > cash:
                    continue
                cash -= (cost_amt + fee)
                if ecfg.get("reanchor_to_fill", False):
                    actual_risk = max(fill_p - stop_ref, fill_p * 0.03)
                    if ecfg.get("tp_mode", "rr") == "rr":
                        default_rr = 1.5 if prev_regime == "bear" else 2.0
                        eff_rr = float(ecfg.get(f"{prev_regime}_tp_rr", ecfg.get("tp_rr", default_rr)))
                        tp1_ref = round(max(fill_p + eff_rr * actual_risk, fill_p * float(ecfg.get("min_tp_mult", 1.05))), 2)
                    risk_dist = actual_risk

                positions[code] = {
                    "buy_date": today,
                    "buy_price": round(fill_p, 3),
                    "shares": shares,
                    "cost_basis": cost_amt + fee,
                    "stop_loss": stop_ref,
                    "init_stop": stop_ref,
                    "tp1": tp1_ref,
                    "risk_dist": risk_dist,
                    "atr_entry": sig["atr14"],
                    "is20": sig["is20"],
                    "tp1_done": False,
                    "hold_days": 0,
                    "peak_high": max(fill_p, high_p),
                    "peak_close": max(fill_p, close_p),
                }

        mkt_val = sum(
            (float(ds.stock_data[c]["close"][ds.stock_date_map[c][today]]) if today in ds.stock_date_map[c] else pos["buy_price"]) * pos["shares"]
            for c, pos in positions.items()
        )
        eq = cash + mkt_val
        if eq > peak_equity:
            peak_equity = eq
        eq_hist.append(eq)
        equity_curve.append((today, eq))

    return summarize_result(equity_curve, trades, initial_capital), trades, equity_curve


def inspect_dd_and_concentration(ds: MarketDataset, name: str, ecfg: dict[str, Any]) -> None:
    print(f"\n--- [体检] {name} (2023-2026) ---")
    res, trades, eq = run_detailed(ds, ecfg, "2023-01-01", "2026-12-01")
    # 找最大回撤区间
    peak_v, peak_d, max_dd, dd_peak_d, dd_trough_d = 0.0, "", 0.0, "", ""
    for d, v in eq:
        if v > peak_v:
            peak_v, peak_d = v, d
        dd = (peak_v - v) / peak_v * 100.0
        if dd > max_dd:
            max_dd, dd_peak_d, dd_trough_d = dd, peak_d, d
    print(f"  最大回撤: -{max_dd:.2f}% ({dd_peak_d} -> {dd_trough_d})")
    dd_losses = [t for t in trades if dd_peak_d <= t["sell_date"] <= dd_trough_d and t["pnl_yuan"] < 0]
    dd_losses.sort(key=lambda x: x["pnl_yuan"])
    print("  回撤期间前5大亏损:", [(t["code"], t["name"], t["buy_date"], t["sell_date"], f"{t['pnl_pct']:+.1f}%", t["exit_reason"]) for t in dd_losses[:5]])

    # 盈利集中度检查（是否靠单只妖股）
    by_code: dict[str, float] = {}
    for t in trades:
        by_code[f"{t['code']}({t['name']})"] = by_code.get(f"{t['code']}({t['name']})", 0.0) + t["pnl_yuan"]
    top_stocks = sorted(by_code.items(), key=lambda x: x[1], reverse=True)[:5]
    tot_net = sum(t["pnl_yuan"] for t in trades)
    top3_share = sum(v for _, v in top_stocks[:3]) / tot_net * 100.0 if tot_net > 0 else 0.0
    print(f"  总净利: {tot_net:+.0f}元 | Top3股票贡献占比: {top3_share:.1f}% | Top5: {[(k, round(v,0)) for k,v in top_stocks]}")


def main() -> None:
    ds = MarketDataset()
    inspect_dd_and_concentration(ds, "v3.2.0_基线", {"stop_mode": "static"})
    inspect_dd_and_concentration(ds, "R2_19_分板ATR+重锚+盈利豁免", {
        "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
        "reanchor_to_fill": True, "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
    })
    inspect_dd_and_concentration(ds, "R2_16_混合ATR+1.2R保本+重锚", {
        "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
        "be_trigger_r": 1.2, "reanchor_to_fill": True,
    })

    # =========================================================================
    # Round 3: 组合协同精调 + 等风险控仓 + 滚动回撤对比
    # =========================================================================
    combos: list[tuple[str, dict[str, Any], float, int]] = [
        ("00_v3.2.0_基线(原)", {"stop_mode": "static"}, 0.0, 0),
        ("00b_v3.2.0_基线(120日滚动熔断)", {"stop_mode": "static"}, 0.0, 120),

        # 纯出场公式协同组合（完全不改仓位管理）
        ("R3_01_分板ATR+1R保本+重锚+豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),
        ("R3_02_分板ATR+1.2R保本+重锚+豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.2, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),
        ("R3_03_分板ATR+1.2R保本+回吐45%+豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.2, "reanchor_to_fill": True, "max_giveback_after_tp1": 0.45,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),
        ("R3_04_分板ATR+1R保本+紧缩追踪+豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True, "trail_mode": "hybrid_tight",
            "bull_chand_k": 2.5, "osc_chand_k": 2.0,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),
        ("R3_05_混合ATR+1.2R保本+紧缩追踪+重锚", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "be_trigger_r": 1.2, "reanchor_to_fill": True, "trail_mode": "hybrid_tight",
            "bull_chand_k": 2.5, "osc_chand_k": 2.0,
        }, 0.0, 0),
        ("R3_06_分板ATR(1.4/1.9)+1R保本+豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.4, "sl_atr_20cm": 1.9,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),
        ("R3_07_分板ATR(1.5/2.0)+2.5ATR盈+1R保本", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "tp_mode": "atr_tp", "tp_atr_k": 2.8, "bull_tp_atr_k": 3.4, "bear_tp_atr_k": 2.0,
            "be_trigger_r": 1.0, "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),
        ("R3_08_分板ATR+体制损率+1R保本+豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "bull_sl_mult": 1.05, "osc_sl_mult": 1.0, "bear_sl_mult": 0.85,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.0, 0),

        # 加上等风险波动率控仓（单笔最大亏损上限 = 总资金的 2.0% / 2.2%）
        ("R3_09_R3_01 + 2.0%等风险控仓", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.020, 0),
        ("R3_10_R3_01 + 2.2%等风险控仓", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.022, 0),
        ("R3_11_R3_01 + 2.2%风控+120日滚动", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.022, 120),
        ("R3_12_R3_05 + 2.2%风控+120日滚动", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "be_trigger_r": 1.2, "reanchor_to_fill": True, "trail_mode": "hybrid_tight",
            "bull_chand_k": 2.5, "osc_chand_k": 2.0,
        }, 0.022, 120),
        ("R3_13_R2_19 + 2.2%风控+120日滚动", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "reanchor_to_fill": True, "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.022, 120),
        ("R3_14_R3_07 + 2.2%风控+120日滚动", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "tp_mode": "atr_tp", "tp_atr_k": 2.8, "bull_tp_atr_k": 3.4, "bear_tp_atr_k": 2.0,
            "be_trigger_r": 1.0, "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }, 0.022, 120),
    ]

    rows = []
    for name, cfg, rcap, rwin in combos:
        y7, _, _ = run_detailed(ds, cfg, "2020-01-01", "2026-12-01", risk_cap_pct=rcap, rolling_dd_window=rwin)
        y4, _, _ = run_detailed(ds, cfg, "2023-01-01", "2026-12-01", risk_cap_pct=rcap, rolling_dd_window=rwin)
        yo, _, _ = run_detailed(ds, cfg, "2020-01-01", "2022-12-31", risk_cap_pct=rcap, rolling_dd_window=rwin)
        rows.append({"name": name, "y7": y7, "y4": y4, "oos20_22": yo})
    print_table(rows, "第三轮：协同组合 + 等风险波动率控仓 + 滚动回撤熔断对比")


if __name__ == "__main__":
    main()
