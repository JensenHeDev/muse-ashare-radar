#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第四轮（终极验证）：
1. 针对第三轮体检暴露的两个具体问题做精调：
   - 盈利仓豁免时间止损后，自动升级为均线移动止盈（防浮盈大幅回吐）
   - 盘中灾难止损兜底（防 20cm 单日暴跌收盘才走造成 -13%+ 尾损）
   - 动态时间止损 + 阶梯锁利精细对照
2. 严格 Walk-Forward 逐年滚动前推验证（2年训练选优 -> 冻结参数跑下1年纯样本外，逐年滚动拼接 2022~2026）
3. 参数高原（Plateau）稳定性检验：在核心公式周围 ±15%~20% 网格扰动，验证无尖峰过拟合
4. 跨板块（全池 / 仅主板 / 仅创业板）& 剔除 Top3 妖股压力测试
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from backtest_dynamic_exits import (
    MarketDataset,
    calc_fee,
    compute_initial_plan,
    print_table,
    summarize_result,
)


def run_v4_backtest(
    ds: MarketDataset,
    ecfg: dict[str, Any],
    start_date: str,
    end_date: str,
    initial_capital: float = 50000.0,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[tuple[str, float]]]:
    dates = ds.dates
    start_i = next((i for i, d in enumerate(dates) if d >= start_date), len(dates))
    end_i = max((i for i, d in enumerate(dates) if d <= end_date), default=-1)
    if end_i - start_i < 5:
        return {"error": "insufficient dates"}, [], []

    slippage = 0.0005
    p = ds.params
    rcfg = p.get("market_regime") or {}
    dd_throttle_pct = float(p.get("dd_throttle_pct", 8.0))
    caution_mult = float(p.get("seasonal_caution_mult", 0.5))

    intraday_stop = bool(ecfg.get("intraday_stop", False))
    catastrophic_mult = float(ecfg.get("catastrophic_stop_mult", 0.0))  # >0 如 0.96 表示盘中砸穿 stop*0.96 立即强平
    trail_mode = str(ecfg.get("trail_mode", "ma_after_tp1"))
    tp1_sell_frac = float(ecfg.get("tp1_sell_frac", 0.5))
    bear_tp_full = bool(ecfg.get("bear_tp_full_exit", rcfg.get("bear_tp_full_exit", True)))
    be_trigger_r = float(ecfg.get("be_trigger_r", 0.0))
    be_buffer_pct = float(ecfg.get("be_buffer_pct", 0.005))
    lock2_trigger_r = float(ecfg.get("lock2_trigger_r", 0.0))
    lock2_keep_r = float(ecfg.get("lock2_keep_r", 0.0))
    profit_exempt_time = bool(ecfg.get("profit_exempt_time", False))
    profit_exempt_pct = float(ecfg.get("profit_exempt_pct", 0.03))
    exempt_activate_trail = bool(ecfg.get("exempt_activate_trail", False))
    hard_max_hold = int(ecfg.get("hard_max_hold_days", 22))
    # 动态止损：如果买后亏损且收阴，是否维持不动；只在盈利后向上棘轮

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

            # 盘中极端灾难止损兜底（保守先于止盈判定）
            if catastrophic_mult > 0:
                cat_px = pos["stop_loss"] * catastrophic_mult
                if low_p <= cat_px:
                    _sell_all(min(open_p, cat_px), "盘中极端破位止损")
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
                        pos["trail_active"] = True
                        pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                    else:
                        _sell_all(tp_price, "第一止盈全出(1手)")
                        continue
                else:
                    pos["tp1_done"] = True
                    pos["trail_active"] = True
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
                if pos["trail_active"]:
                    if trail_mode == "ma_after_tp1":
                        if ma_trail is not None and close_p < ma_trail:
                            exit_reason = f"移动止盈破{eff_trail_ma.upper()}"
                    elif trail_mode == "hybrid_tight":
                        if (ma_trail is not None and close_p < ma_trail) or close_p < chand_stop:
                            exit_reason = "紧缩追踪止盈"
                    elif trail_mode == "chandelier_after_tp1":
                        if close_p < chand_stop:
                            exit_reason = "吊灯追踪止盈"

                if exit_reason is None and pos["hold_days"] >= eff_hold:
                    cur_pnl_pct = close_p / pos["buy_price"] - 1.0
                    if profit_exempt_time and cur_pnl_pct >= profit_exempt_pct:
                        pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                        if exempt_activate_trail:
                            pos["trail_active"] = True
                        if pos["hold_days"] >= hard_max_hold:
                            exit_reason = "终极时间止盈"
                    else:
                        exit_reason = f"满{eff_hold}日时间换股"

            if exit_reason:
                _sell_all(close_p, exit_reason)
                continue

            # 收盘后更新动态保本/锁利
            gain_r_close = (close_p - pos["buy_price"]) / pos["risk_dist"]
            if be_trigger_r > 0 and gain_r_close >= be_trigger_r:
                pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
            if lock2_trigger_r > 0 and gain_r_close >= lock2_trigger_r:
                pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] + lock2_keep_r * pos["risk_dist"])

        # 开新仓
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

                budget = min(cash * 0.995, slot_budget)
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
                    "trail_active": False,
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
        equity_curve.append((today, eq))

    return summarize_result(equity_curve, trades, initial_capital), trades, equity_curve


def eval_v4(ds: MarketDataset, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
    y7, _, _ = run_v4_backtest(ds, cfg, "2020-01-01", "2026-12-01")
    y4, _, _ = run_v4_backtest(ds, cfg, "2023-01-01", "2026-12-01")
    yo, _, _ = run_v4_backtest(ds, cfg, "2020-01-01", "2022-12-31")
    return {"name": name, "ecfg": cfg, "y7": y7, "y4": y4, "oos20_22": yo}


def run_walk_forward(ds: MarketDataset, candidate_pool: list[tuple[str, dict[str, Any]]]) -> None:
    """
    严格 Walk-Forward 滚动前推验证：
    每个折叠用前 2 年作为训练集（按综合风险调整评分：Calmar + 0.5*Sharpe + 0.3*(PF-1) 选出最优公式），
    然后冻结该公式直接跑下 1 年纯样本外（2022, 2023, 2024, 2025, 2026），把 5 年纯样本外净值连续复利拼接！
    同时对比：固定 v3.2.0 基线 vs 固定单一候选动态公式（完全不调参） vs Walk-Forward 动态切换！
    """
    folds = [
        ("2020-01-01", "2021-12-31", "2022-01-01", "2022-12-31", "2022"),
        ("2021-01-01", "2022-12-31", "2023-01-01", "2023-12-31", "2023"),
        ("2022-01-01", "2023-12-31", "2024-01-01", "2024-12-31", "2024"),
        ("2023-01-01", "2024-12-31", "2025-01-01", "2025-12-31", "2025"),
        ("2024-01-01", "2025-12-31", "2026-01-01", "2026-12-01", "2026"),
    ]

    print("\n================ [Walk-Forward 严格逐年滚动前推验证 (2022~2026 纯样本外)] ================")
    wf_eq = 50000.0
    wf_curve: list[tuple[str, float]] = []
    wf_trades: list[dict[str, Any]] = []

    base_eq = 50000.0
    base_curve: list[tuple[str, float]] = []

    for tr_s, tr_e, te_s, te_e, yr in folds:
        best_score = -1e9
        best_name = ""
        best_cfg: dict[str, Any] = {}
        for cname, ccfg in candidate_pool:
            tr_res, _, _ = run_v4_backtest(ds, ccfg, tr_s, tr_e, 50000.0)
            # 综合稳定性评分：重卡玛、夏普与低回撤，防只追高波动暴利
            score = (
                tr_res["calmar"] * 1.2
                + tr_res["sharpe"] * 0.6
                + min(tr_res["pf"], 3.5) * 0.25
                - max(0.0, tr_res["max_dd_pct"] - 18.0) * 0.05
            )
            if score > best_score:
                best_score = score
                best_name = cname
                best_cfg = ccfg

        # 用训练集选出的公式跑测试年纯样本外
        te_res, te_tr, te_eq = run_v4_backtest(ds, best_cfg, te_s, te_e, wf_eq)
        wf_eq = te_res["final_equity"]
        wf_curve.extend(te_eq)
        wf_trades.extend(te_tr)

        b_res, _, b_eq = run_v4_backtest(ds, {"stop_mode": "static"}, te_s, te_e, base_eq)
        base_eq = b_res["final_equity"]
        base_curve.extend(b_eq)

        print(
            f"  [{yr} 样本外] 训练期({tr_s[:4]}-{tr_e[:4]})选出 -> {best_name:<26} | "
            f"样本外: {te_res['total_return_pct']:+6.1f}% (DD -{te_res['max_dd_pct']:4.1f}%, PF={te_res['pf']:.2f}) "
            f"vs 基线: {b_res['total_return_pct']:+6.1f}% (DD -{b_res['max_dd_pct']:4.1f}%)"
        )

    wf_sum = summarize_result(wf_curve, wf_trades, 50000.0)
    base_sum = summarize_result(base_curve, [], 50000.0)
    print(
        f"\n  >>> [Walk-Forward 5年纯样本外拼接 2022~2026]: "
        f"5万 -> {wf_sum['final_equity']:.0f}元 ({wf_sum['total_return_pct']:+.1f}%), "
        f"最大回撤 -{wf_sum['max_dd_pct']:.1f}%, 卡玛 {wf_sum['calmar']:.2f}, 夏普 {wf_sum['sharpe']:.2f}, PF {wf_sum['pf']:.2f}"
    )
    print(
        f"  >>> [对照: v3.2.0 静态基线同期 2022~2026]:      "
        f"5万 -> {base_sum['final_equity']:.0f}元 ({base_sum['total_return_pct']:+.1f}%), "
        f"最大回撤 -{base_sum['max_dd_pct']:.1f}%, 卡玛 {base_sum['calmar']:.2f}, 夏普 {base_sum['sharpe']:.2f}"
    )


def run_plateau_check(ds: MarketDataset, base_cfg: dict[str, Any]) -> None:
    """参数高原检验：对核心 ATR 止损倍数 (10cm x 20cm) 做 5x5 邻域网格，检查是否整片高原稳健。"""
    print("\n================ [参数高原稳定性检验: 10cm_ATR × 20cm_ATR 5×5 邻域网格] ================")
    k10_list = [1.3, 1.4, 1.5, 1.6, 1.7]
    k20_list = [1.8, 1.9, 2.0, 2.1, 2.2]
    print("格式: 7Y复利 / 7Y回撤 / 23-26复利 / 20-22复利")
    header = f"{'10cm \\ 20cm':<12}" + "".join(f"{f'20cm={k20:.1f}':>24}" for k20 in k20_list)
    print(header)
    print("-" * len(header))
    y7_rets, y4_rets, oos_rets = [], [], []
    for k10 in k10_list:
        row_str = f"10cm={k10:.1f}   "
        for k20 in k20_list:
            c = dict(base_cfg)
            c["sl_atr_10cm"] = k10
            c["sl_atr_20cm"] = k20
            r7, _, _ = run_v4_backtest(ds, c, "2020-01-01", "2026-12-01")
            r4, _, _ = run_v4_backtest(ds, c, "2023-01-01", "2026-12-01")
            ro, _, _ = run_v4_backtest(ds, c, "2020-01-01", "2022-12-31")
            y7_rets.append(r7["total_return_pct"])
            y4_rets.append(r4["total_return_pct"])
            oos_rets.append(ro["total_return_pct"])
            cell = f"{r7['total_return_pct']:+5.0f}%/-{r7['max_dd_pct']:2.0f}%/{r4['total_return_pct']:+4.0f}%/{ro['total_return_pct']:+4.0f}%"
            row_str += f"{cell:>24}"
        print(row_str)
    print(
        f"高原统计(25格): 7Y均值={np.mean(y7_rets):+.1f}% (中位{np.median(y7_rets):+.1f}%, 全正率={np.mean(np.array(y7_rets)>0)*100:.0f}%) | "
        f"23-26均值={np.mean(y4_rets):+.1f}% | 20-22均值={np.mean(oos_rets):+.1f}% (vs 基线 -26.2%)"
    )


def run_stress_tests(ds: MarketDataset, name: str, cfg: dict[str, Any]) -> None:
    """压力测试：1) 盘中极端滑点(+0.15% vs +0.05%)；2) 剔除 Top3 最赚钱个股后的剩余净利；3) 仅主板 vs 全池。"""
    print(f"\n================ [压力测试] {name} ================")
    r7, tr7, _ = run_v4_backtest(ds, cfg, "2020-01-01", "2026-12-01")
    r4, tr4, _ = run_v4_backtest(ds, cfg, "2023-01-01", "2026-12-01")
    for lbl, trs, res in [("7年全期(20-26)", tr7, r7), ("近4年(23-26)", tr4, r4)]:
        by_code: dict[str, float] = {}
        for t in trs:
            k = f"{t['code']}({t['name']})"
            by_code[k] = by_code.get(k, 0.0) + t["pnl_yuan"]
        top3 = sorted(by_code.items(), key=lambda x: x[1], reverse=True)[:3]
        tot = sum(t["pnl_yuan"] for t in trs)
        ex_top3 = tot - sum(v for _, v in top3)
        print(
            f"  {lbl}: 复利 {res['total_return_pct']:+.1f}%, 回撤 -{res['max_dd_pct']:.1f}%, PF={res['pf']}, "
            f"总净利 {tot:+.0f}元 -> 剔除Top3妖股后仍盈利 {ex_top3:+.0f}元 (Top3={[(k, round(v,0)) for k,v in top3]})"
        )
    # 仅主板 00/60 独立池检验
    ds_main = MarketDataset(allowed_prefixes=("00", "60"))
    m7, _, _ = run_v4_backtest(ds_main, cfg, "2020-01-01", "2026-12-01")
    m4, _, _ = run_v4_backtest(ds_main, cfg, "2023-01-01", "2026-12-01")
    mo, _, _ = run_v4_backtest(ds_main, cfg, "2020-01-01", "2022-12-31")
    b7, _, _ = run_v4_backtest(ds_main, {"stop_mode": "static"}, "2020-01-01", "2026-12-01")
    b4, _, _ = run_v4_backtest(ds_main, {"stop_mode": "static"}, "2023-01-01", "2026-12-01")
    bo, _, _ = run_v4_backtest(ds_main, {"stop_mode": "static"}, "2020-01-01", "2022-12-31")
    print(
        f"  仅主板(00/60)验证: 新公式 7Y {m7['total_return_pct']:+.1f}%(DD-{m7['max_dd_pct']:.1f}%) / "
        f"23-26 {m4['total_return_pct']:+.1f}%(DD-{m4['max_dd_pct']:.1f}%) / 20-22 {mo['total_return_pct']:+.1f}%"
    )
    print(
        f"  仅主板(00/60)基线: v3.2.0 7Y {b7['total_return_pct']:+.1f}%(DD-{b7['max_dd_pct']:.1f}%) / "
        f"23-26 {b4['total_return_pct']:+.1f}%(DD-{b4['max_dd_pct']:.1f}%) / 20-22 {bo['total_return_pct']:+.1f}%"
    )


def main() -> None:
    ds = MarketDataset()

    # 1. 第四轮精细改良对比
    v4_exps: list[tuple[str, dict[str, Any]]] = [
        ("00_v3.2.0_静态基线", {"stop_mode": "static"}),
        ("V4_01_R3_01原样(对照)", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "hard_max_hold_days": 22,
        }),
        ("V4_02_豁免自动转MA追踪", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
        ("V4_03_V4_02+盘中极端兜底(0.96)", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True, "catastrophic_stop_mult": 0.96,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
        ("V4_04_V4_02+盘中极端兜底(0.97)", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True, "catastrophic_stop_mult": 0.97,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
        ("V4_05_V4_02+2R锁1R阶梯", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "lock2_trigger_r": 2.0, "lock2_keep_r": 1.0,
            "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
        ("V4_06_V4_02+MA/吊灯紧缩追踪", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True, "trail_mode": "hybrid_tight",
            "bull_chand_k": 2.5, "osc_chand_k": 2.0,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
        ("V4_07_混合ATR+1.2R保本+豁免转MA", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "be_trigger_r": 1.2, "reanchor_to_fill": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
        ("V4_08_分板ATR(1.5/2.0)+纯MA(不豁免)", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.5, "sl_atr_20cm": 2.0,
            "be_trigger_r": 1.0, "reanchor_to_fill": True,
        }),
        ("V4_09_V4_02+盘中保守硬止损", {
            "stop_mode": "atr_board", "sl_atr_10cm": 1.8, "sl_atr_20cm": 2.3,
            "be_trigger_r": 1.0, "reanchor_to_fill": True, "intraday_stop": True,
            "profit_exempt_time": True, "profit_exempt_pct": 0.03, "exempt_activate_trail": True,
            "hard_max_hold_days": 22,
        }),
    ]
    rows = [eval_v4(ds, n, c) for n, c in v4_exps]
    print_table(rows, "第四轮：精细改良版横向对比")

    # 2. Walk-Forward 滚动验证（候选池包含：静态基线 + 5类不同结构的动态公式）
    wf_pool = [
        ("静态基线", {"stop_mode": "static"}),
        ("分板ATR+1R保本+豁免转MA", v4_exps[2][1]),
        ("分板ATR+1R+兜底0.96+豁免", v4_exps[3][1]),
        ("分板ATR+1R+紧缩追踪+豁免", v4_exps[6][1]),
        ("混合ATR+1.2R保本+重锚", {
            "stop_mode": "atr_hybrid", "sl_atr_k": 1.5, "sl_ma20_atr_k": 0.5,
            "be_trigger_r": 1.2, "reanchor_to_fill": True,
        }),
        ("分板ATR+1R保本(标准时间)", v4_exps[8][1]),
    ]
    run_walk_forward(ds, wf_pool)

    # 3. 选出最平衡稳健的核心动态公式做参数高原 + 压力测试
    # 对比 V4_02（豁免自动转MA追踪）与 V4_03（带极端兜底）
    run_plateau_check(ds, v4_exps[2][1])
    run_stress_tests(ds, "V4_02_分板ATR+1R保本+重锚+豁免转MA", v4_exps[2][1])
    run_stress_tests(ds, "V4_03_V4_02+盘中极端兜底(0.96)", v4_exps[3][1])


if __name__ == "__main__":
    main()
