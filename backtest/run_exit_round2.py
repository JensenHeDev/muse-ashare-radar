#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第二轮实验：
1. 深度机理拆解：为什么 A5/A6 在 2020-2022 从 -26.2% 飙升至 0%~-8%，但 2023-2026 回撤变大(-21%)？
   (拆离：止损变宽 vs tp1 联动拉高 vs dd_throttle 永久锁仓 vs 均亏/胜率变化)
2. 边测边优化：组合「稳定低回撤 + 高复利收益」的动态止盈止损公式，重点打通：
   - 止损与止盈解耦（不让宽止损无脑把 tp1 顶到天上，也不让窄止损把好票洗出去）
   - 分牛熊体制 + 分板块(10cm/20cm) ATR 动态系数
   - 吊灯追踪 / MA 追踪 / 阶梯保护 / 实成交重锚的协同组合
   - 滚动回撤熔断 vs 永久高点熔断对比（消除7年连跑失真）
"""

from __future__ import annotations

from typing import Any

import numpy as np

from backtest_dynamic_exits import (
    MarketDataset,
    compute_initial_plan,
    evaluate_suite,
    print_table,
    run_exit_backtest,
)


def inspect_mechanism(ds: MarketDataset) -> None:
    print("\n================ [机理拆解] Static vs ATR Stop 到底改变了什么？ ================")
    cfgs = {
        "static": {"stop_mode": "static"},
        "atr_1.5": {"stop_mode": "atr_entry", "sl_atr_k": 1.5},
        "atr_hybrid": {"stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5},
        "atr_board": {"stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0},
    }
    for name, c in cfgs.items():
        sl_pcts, tp_pcts = [], []
        for di in range(100, len(ds.dates)):
            reg = ds.daily_regime[di]
            for sig in ds.daily_candidates[di][:3]:
                em = (sig["entry_low"] + sig["entry_high"]) / 2.0
                s, tp, rd = compute_initial_plan(sig, reg, c)
                sl_pcts.append((em - s) / em * 100.0)
                tp_pcts.append((tp - em) / em * 100.0)
        r20 = run_exit_backtest(ds, c, "2020-01-01", "2022-12-31")
        r23 = run_exit_backtest(ds, c, "2023-01-01", "2026-12-01")
        print(
            f"{name:<12}: 均止损距={np.mean(sl_pcts):.2f}% (中位{np.median(sl_pcts):.2f}%), "
            f"均TP1距={np.mean(tp_pcts):.2f}% (中位{np.median(tp_pcts):.2f}%) | "
            f"20-22: {r20['total_return_pct']:+6.1f}% DD-{r20['max_dd_pct']:4.1f}% WR={r20['win_rate']}% "
            f"盈{r20['avg_win']:+.1f}%/亏{r20['avg_loss']:+.1f}% 笔={r20['trades']} | "
            f"23-26: {r23['total_return_pct']:+6.1f}% DD-{r23['max_dd_pct']:4.1f}% WR={r23['win_rate']}% "
            f"盈{r23['avg_win']:+.1f}%/亏{r23['avg_loss']:+.1f}% 笔={r23['trades']}"
        )


def main() -> None:
    ds = MarketDataset()
    inspect_mechanism(ds)

    # =========================================================================
    # Round 2: 解耦止损与止盈 + 体制动态系数 + 追踪组合迭代
    # =========================================================================
    exps: list[tuple[str, dict[str, Any]]] = [
        ("00_v3.2.0_基线", {"stop_mode": "static", "tp_mode": "rr", "trail_mode": "ma_after_tp1"}),

        # 1. 解耦测试：ATR 止损 + 独立 ATR/RR 止盈（防止宽止损把 TP1 推得过高导致回吐）
        ("R2_01_分板ATR损+2.5ATR盈", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "tp_mode": "atr_tp", "tp_atr_k": 2.8, "bull_tp_atr_k": 3.2, "bear_tp_atr_k": 2.0,
        }),
        ("R2_02_混合ATR损+3.0ATR盈", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "tp_mode": "atr_tp", "tp_atr_k": 3.0, "bull_tp_atr_k": 3.5, "bear_tp_atr_k": 2.0,
        }),
        ("R2_03_混合ATR损+紧缩RR(1.6/1.2)", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "tp_mode": "rr", "bull_tp_rr": 1.8, "osc_tp_rr": 1.6, "bear_tp_rr": 1.2,
        }),
        ("R2_04_分板ATR损+体制止损倍率", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "bull_sl_mult": 1.1, "osc_sl_mult": 1.0, "bear_sl_mult": 0.8,
            "reanchor_to_fill": True,
        }),
        ("R2_05_混合ATR损+体制止损倍率", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "bull_sl_mult": 1.1, "osc_sl_mult": 1.0, "bear_sl_mult": 0.8,
            "reanchor_to_fill": True,
        }),

        # 2. ATR 止损 + 动态上限收紧（把 23-26 回撤压回 12~15% 以内！）
        ("R2_06_分板ATR(max8/10%)+重锚", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "max_sl_pct": 0.09, "reanchor_to_fill": True,
        }),
        ("R2_07_混合ATR(max8%)+重锚", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "max_sl_pct": 0.08, "reanchor_to_fill": True,
        }),
        ("R2_08_ATR1.5(max8%)+2.2R+重锚", {
            "stop_mode": "atr_entry", "sl_atr_k": 1.5, "max_sl_pct": 0.08,
            "bull_tp_rr": 2.4, "osc_tp_rr": 2.0, "bear_tp_rr": 1.4,
            "reanchor_to_fill": True,
        }),
        ("R2_09_分板ATR(1.6/2.1)+2.2R+重锚", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.6, "sl_atr_20cm": 2.1,
            "bull_tp_rr": 2.4, "osc_tp_rr": 2.0, "bear_tp_rr": 1.4,
            "reanchor_to_fill": True,
        }),

        # 3. ATR 止损 + 吊灯追踪 / 阶梯锁利 / 紧缩追踪
        ("R2_10_分板ATR+全时吊灯(1R/2.0)", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "tp_mode": "none", "trail_mode": "chandelier_always",
            "trail_activate_r": 1.0, "bull_chand_k": 2.5, "osc_chand_k": 2.0, "bear_chand_k": 1.5,
        }),
        ("R2_11_混合ATR+全时吊灯(1R/2.0)", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "tp_mode": "none", "trail_mode": "chandelier_always",
            "trail_activate_r": 1.0, "bull_chand_k": 2.5, "osc_chand_k": 2.0, "bear_chand_k": 1.5,
        }),
        ("R2_12_分板ATR+达TP1吊灯+重锚", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "trail_mode": "chandelier_after_tp1", "bull_chand_k": 2.5, "osc_chand_k": 1.8, "bear_chand_k": 1.4,
            "reanchor_to_fill": True,
        }),
        ("R2_13_分板ATR+MA/吊灯紧缩+重锚", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "trail_mode": "hybrid_tight", "bull_chand_k": 2.5, "osc_chand_k": 2.0,
            "reanchor_to_fill": True,
        }),
        ("R2_14_混合ATR+MA/吊灯紧缩+重锚", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "trail_mode": "hybrid_tight", "bull_chand_k": 2.5, "osc_chand_k": 2.0,
            "reanchor_to_fill": True,
        }),
        ("R2_15_分板ATR+1R保本+MA追踪", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
        }),
        ("R2_16_混合ATR+1.2R保本+重锚", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "be_trigger_r": 1.2, "reanchor_to_fill": True,
        }),

        # 4. 加入盘中硬止损(保守优先)验证真实抗大阴线能力
        ("R2_17_分板ATR+盘中硬止损", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.8, "sl_atr_20cm": 2.3,
            "intraday_stop": True, "reanchor_to_fill": True,
        }),
        ("R2_18_混合ATR+盘中硬止损", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.8, "sl_ma20_atr_k": 0.6,
            "intraday_stop": True, "reanchor_to_fill": True,
        }),

        # 5. 加入盈利仓豁免时间止损 + 弱势早切
        ("R2_19_分板ATR+重锚+盈利豁免", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "reanchor_to_fill": True, "profit_exempt_time": True, "profit_exempt_pct": 0.03,
            "hard_max_hold_days": 22,
        }),
        ("R2_20_分板ATR+重锚+4日早切", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "reanchor_to_fill": True, "early_cut_days": 4, "early_cut_pct": -0.02,
        }),
        ("R2_21_混合ATR+重锚+盈利豁免", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "reanchor_to_fill": True, "profit_exempt_time": True, "profit_exempt_pct": 0.03,
            "hard_max_hold_days": 22,
        }),
        ("R2_22_分板ATR+1手改追踪+重锚", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "one_lot_trail": True, "reanchor_to_fill": True,
        }),
        ("R2_23_分板ATR+不减仓纯吊灯(1R)", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "tp_mode": "none", "trail_mode": "chandelier_always",
            "trail_activate_r": 1.0, "bull_chand_k": 2.6, "osc_chand_k": 2.0, "bear_chand_k": 1.4,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 25,
        }),
        ("R2_24_混合ATR+大盘转弱保本", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "index_break_tighten": True, "regime_switch_tighten": True, "reanchor_to_fill": True,
        }),
    ]

    results = [evaluate_suite(ds, name, cfg) for name, cfg in exps]
    print_table(results, "第二轮：机理拆解 + 组合动态止盈止损精调对比")


if __name__ == "__main__":
    main()
