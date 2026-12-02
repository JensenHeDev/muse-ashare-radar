#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第一轮实验：1) v3.2.0 交易漏斗与 MFE/MAE 诊断；2) 五大类动态止盈止损公式横向消融对比。"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from backtest_dynamic_exits import (
    MarketDataset,
    evaluate_suite,
    print_table,
    run_exit_backtest,
)


def diagnose_baseline(ds: MarketDataset) -> None:
    print("\n================ [诊断] v3.2.0 交易漏斗 & MFE/MAE 拆解 ================")
    for label, s_dt, e_dt in [("2020-2022 熊震期", "2020-01-01", "2022-12-31"), ("2023-2026 跨牛熊", "2023-01-01", "2026-12-01")]:
        res = run_exit_backtest(ds, {"stop_mode": "static", "tp_mode": "rr", "trail_mode": "ma_after_tp1"}, s_dt, e_dt)
        # Re-run to collect detailed trade metrics
        # Wait: run_exit_backtest doesn't return raw trades list; let's inspect via helper below
        print(f"\n--- {label}: 收益 {res['total_return_pct']:+.2f}%, 回撤 -{res['max_dd_pct']:.2f}%, PF={res['pf']}, 胜率={res['win_rate']}%, 均盈={res['avg_win']:+.2f}%, 均亏={res['avg_loss']:+.2f}% ---")
        print("退出分布:", res["by_exit"])


def run_mfe_mae_xray(ds: MarketDataset, start_date: str, end_date: str, label: str) -> None:
    """对所有 v3.2.0 实际成交信号计算持仓后 1~15 日内的真实 MFE(最高浮盈%) 与 MAE(最大浮亏%) 分布。"""
    dates = ds.dates
    start_i = next(i for i, d in enumerate(dates) if d >= start_date)
    end_i = max(i for i, d in enumerate(dates) if d <= end_date)
    rows = []
    for di in range(start_i + 1, end_i + 1):
        today = dates[di]
        prev_di = di - 1
        if not ds.daily_idx_ma10_ok[prev_di]:
            continue
        reg = ds.daily_regime[prev_di]
        for sig in ds.daily_candidates[prev_di][:3]:
            code = sig["code"]
            j = ds.stock_date_map[code].get(today)
            if j is None:
                continue
            arr = ds.stock_data[code]
            open_p = float(arr["open"][j])
            low_p = float(arr["low"][j])
            prev_c = float(arr["prev_close"][j]) if not math.isnan(arr["prev_close"][j]) else sig["close"]
            if open_p >= prev_c * (1.195 if sig["is20"] else 1.095):
                continue
            stop_static = round(min(sig["ma20"] * 0.98, sig["entry_low"] * 0.97), 2)
            if open_p <= stop_static or low_p > sig["entry_high"]:
                continue
            fill_p = min(open_p, sig["entry_high"]) * 1.0005
            if fill_p <= stop_static:
                continue
            # 看未来 1..15 个交易日的 MFE/MAE（仅统计分析用）
            n_tot = len(arr["close"])
            if j + 2 >= n_tot:
                continue
            end_k = min(j + 15, n_tot - 1)
            fut_highs = arr["high"][j + 1 : end_k + 1]
            fut_lows = arr["low"][j + 1 : end_k + 1]
            fut_closes = arr["close"][j + 1 : end_k + 1]
            mfe_pct = float((np.max(fut_highs) / fill_p - 1.0) * 100.0)
            mae_pct = float((np.min(fut_lows) / fill_p - 1.0) * 100.0)
            c5_pct = float((fut_closes[min(4, len(fut_closes) - 1)] / fill_p - 1.0) * 100.0)
            c10_pct = float((fut_closes[min(9, len(fut_closes) - 1)] / fill_p - 1.0) * 100.0)
            sl_dist_pct = (fill_p - stop_static) / fill_p * 100.0
            rows.append((sig["is20"], reg, sig["atr_pct"], sl_dist_pct, mfe_pct, mae_pct, c5_pct, c10_pct))

    if not rows:
        return
    a = np.array([[r[2], r[3], r[4], r[5], r[6], r[7]] for r in rows])
    is20_mask = np.array([r[0] for r in rows])
    print(f"\n--- X光 MFE/MAE ({label}, n={len(rows)}) ---")
    for sub_name, m in [("全部", np.ones(len(rows), dtype=bool)), ("主板10cm", ~is20_mask), ("创业板20cm", is20_mask)]:
        sub = a[m]
        if len(sub) == 0:
            continue
        p_mfe5 = np.mean(sub[:, 2] >= 5.0) * 100
        p_mfe8 = np.mean(sub[:, 2] >= 8.0) * 100
        p_mfe12 = np.mean(sub[:, 2] >= 12.0) * 100
        p_mae5 = np.mean(sub[:, 3] <= -5.0) * 100
        p_mae8 = np.mean(sub[:, 3] <= -8.0) * 100
        print(
            f"  {sub_name:<8}(n={len(sub):3d}): 均ATR%={np.mean(sub[:,0]):.2f}%, 静态止损距={np.mean(sub[:,1]):.2f}% | "
            f"MFE中位={np.median(sub[:,2]):+.1f}% (>=5%:{p_mfe5:.0f}%, >=8%:{p_mfe8:.0f}%, >=12%:{p_mfe12:.0f}%) | "
            f"MAE中位={np.median(sub[:,3]):+.1f}% (<=-5%:{p_mae5:.0f}%, <=-8%:{p_mae8:.0f}%) | "
            f"T+5均={np.mean(sub[:,4]):+.2f}%, T+10均={np.mean(sub[:,5]):+.2f}%"
        )


def main() -> None:
    ds = MarketDataset()
    diagnose_baseline(ds)
    run_mfe_mae_xray(ds, "2020-01-01", "2022-12-31", "2020-2022")
    run_mfe_mae_xray(ds, "2023-01-01", "2026-12-01", "2023-2026")

    # =========================================================================
    # Round 1: 五大类动态止盈止损公式横向消融（控制变量，固定 v3.2.0 选股）
    # =========================================================================
    experiments: list[tuple[str, dict[str, Any]]] = [
        ("00_v3.2.0_基线", {"stop_mode": "static", "tp_mode": "rr", "trail_mode": "ma_after_tp1"}),

        # A. 止损机制消融（保持原止盈不变）
        ("A1_盘中硬止损(保守优先)", {"stop_mode": "static", "intraday_stop": True}),
        ("A2_ATR止损_1.5x", {"stop_mode": "atr_entry", "sl_atr_k": 1.5}),
        ("A3_ATR止损_1.8x", {"stop_mode": "atr_entry", "sl_atr_k": 1.8}),
        ("A4_ATR止损_2.2x", {"stop_mode": "atr_entry", "sl_atr_k": 2.2}),
        ("A5_ATR混合MA20(1.5/0.5)", {"stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5}),
        ("A6_分板ATR(10cm1.5/20cm2.0)", {"stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0}),
        ("A7_结构止损+封顶(6%/8%)", {"stop_mode": "pct_cap", "sl_cap_10cm": 0.06, "sl_cap_20cm": 0.08}),
        ("A8_结构止损+封顶(5%/7%)", {"stop_mode": "pct_cap", "sl_cap_10cm": 0.05, "sl_cap_20cm": 0.07}),
        ("A9_近5日波段低点-0.5ATR", {"stop_mode": "swing_atr", "sl_swing_atr_k": 0.5}),

        # B. 止盈目标 & 分批比例消融（保持原止损不变）
        ("B1_盈亏比收紧(1.5R)", {"tp_rr": 1.5, "bear_tp_rr": 1.2}),
        ("B2_盈亏比放宽(2.5R)", {"tp_rr": 2.5, "bear_tp_rr": 1.5}),
        ("B3_ATR止盈(3.0ATR)", {"tp_mode": "atr_tp", "tp_atr_k": 3.0, "bear_tp_atr_k": 2.0}),
        ("B4_ATR止盈(2.5ATR)", {"tp_mode": "atr_tp", "tp_atr_k": 2.5, "bear_tp_atr_k": 1.8}),
        ("B5_达TP1全出落袋", {"tp1_sell_frac": 1.0}),
        ("B6_达TP1不减仓纯追踪", {"tp1_sell_frac": 0.0}),
        ("B7_1手不强卖改追踪", {"one_lot_trail": True}),
        ("B8_按实际成交价重锚TP", {"reanchor_to_fill": True}),

        # C. 动态移动止盈 & 阶梯锁利消融
        ("C1_达TP1后吊灯追踪(2.0ATR)", {"trail_mode": "chandelier_after_tp1", "chand_k": 2.0, "bull_chand_k": 2.5, "bear_chand_k": 1.5}),
        ("C2_全时吊灯(1R激活_2.0ATR)", {"tp_mode": "none", "trail_mode": "chandelier_always", "trail_activate_r": 1.0, "chand_k": 2.0, "bull_chand_k": 2.5, "bear_chand_k": 1.5}),
        ("C3_全时吊灯(1.2R激活_1.8ATR)", {"tp_mode": "none", "trail_mode": "chandelier_always", "trail_activate_r": 1.2, "chand_k": 1.8, "bull_chand_k": 2.2, "bear_chand_k": 1.4}),
        ("C4_阶梯锁利(1R保本+2R锁1R)", {"be_trigger_r": 1.0, "lock2_trigger_r": 2.0, "lock2_keep_r": 1.0}),
        ("C5_阶梯保本(0.8R保本)", {"be_trigger_r": 0.8}),
        ("C6_双确认追踪(MA且吊灯)", {"trail_mode": "hybrid_loose", "chand_k": 2.0, "bull_chand_k": 2.5}),
        ("C7_紧缩追踪(MA或吊灯)", {"trail_mode": "hybrid_tight", "chand_k": 2.0, "bull_chand_k": 2.5}),
        ("C8_棘轮吊灯底线(1.2R激活)", {"ratchet_chand": True, "ratchet_activate_r": 1.2, "chand_k": 2.0, "bull_chand_k": 2.5}),

        # D. 动态时间止损 & 体制联动收紧消融
        ("D1_盈利仓豁免时间止损(>3%)", {"profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 25}),
        ("D2_盈利仓豁免(>1%)+破MA10", {"profit_exempt_time": True, "profit_exempt_pct": 0.01, "osc_trailing_ma": "MA10", "hard_max_hold_days": 25}),
        ("D3_满5日弱势早切(<-2%)", {"early_cut_days": 5, "early_cut_pct": -0.02}),
        ("D4_满4日弱势早切(<-1.5%)", {"early_cut_days": 4, "early_cut_pct": -0.015}),
        ("D5_大盘破MA10盈利仓保本", {"index_break_tighten": True, "regime_switch_tighten": True}),
        ("D6_牛/震全用EMA8追踪", {"bull_trailing_ma": "ema13", "osc_trailing_ma": "ema8"}),
    ]

    results = [evaluate_suite(ds, name, cfg) for name, cfg in experiments]
    print_table(results, "第一轮：五大类动态止盈止损公式单因子消融对比 (50,000元实盘约束)")


if __name__ == "__main__":
    main()
