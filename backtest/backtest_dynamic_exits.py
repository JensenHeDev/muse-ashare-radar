#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
动态止盈止损公式实验与 Walk-Forward 滚动验证引擎 (backtest_dynamic_exits.py)

设计原则：
1. 控制变量：严格锁死 v3.2.0 的选股、打分、牛熊三态、日历谨慎月与回撤熔断规则，仅对比与优化出场（止损/止盈/移动追踪/时间止损）公式；
2. 零未来函数：T 日收盘特征决定 T+1 日挂单计划，T 日盘前/盘中仅用已知数据；
3. A股真实约束：50,000 元初始资金、100 股整手、T+1、涨跌停封板、双边佣金(最低5元)+印花税(0.05%)+单边滑点(0.05%)；
4. 保守撮合顺序：若启用盘中硬止损且同日既触止损又触止盈，严格按“先止损”保守结算；
5. 双重验真：支持多周期分段对比（2020-2022 样本外熊震 / 2023-2026 跨牛熊 / 2020-2026 七年全周期 / 逐年收益）+ Walk-Forward 滚动前推 + 参数高原稳定性检验。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
CACHE_PATH = OUTPUT_DIR / "cache" / "backtest_cache_2020_2026.json"
IND_PATH = OUTPUT_DIR / "cache" / "stock_industry_cache.json"
PARAMS_PATH = BASE_DIR / "strategy_params.json"


def is_20cm(code: str) -> bool:
    c = str(code).zfill(6)
    return c.startswith(("300", "301", "688", "689"))


class MarketDataset:
    """预计算 2020-2026 全部日 K 指标、每日市场三态与每日 v3.2.0 候选信号池，极大加速多方案消融与滚动验证。"""

    def __init__(self, allowed_prefixes: tuple[str, ...] = ("00", "30", "60")) -> None:
        self.params = json.loads(PARAMS_PATH.read_text(encoding="utf-8"))
        cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        self.industries: dict[str, str] = (
            json.loads(IND_PATH.read_text(encoding="utf-8")) if IND_PATH.exists() else {}
        )

        # 上证指数
        idx_rows = cache["index_sh000001"]
        idx_df = pd.DataFrame(idx_rows, columns=["date", "open", "close", "high", "low", "volume"])
        idx_df = idx_df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
        idx_df["ma5"] = idx_df["close"].rolling(5).mean()
        idx_df["ma10"] = idx_df["close"].rolling(10).mean()
        idx_df["ma20"] = idx_df["close"].rolling(20).mean()
        idx_df["ma60"] = idx_df["close"].rolling(60).mean()
        idx_df["ma60_prev10"] = idx_df["ma60"].shift(10)
        idx_df["ma60_slope"] = (idx_df["ma60"] / idx_df["ma60_prev10"] - 1.0) * 100.0
        self.dates: list[str] = idx_df["date"].tolist()
        self.date_to_idx: dict[str, int] = {d: i for i, d in enumerate(self.dates)}
        self.idx_df = idx_df.set_index("date")

        # 个股指标预计算（含 ATR14 / ATR5 / 20日高低点 / 波动率等动态止盈止损特征）
        self.stock_data: dict[str, dict[str, np.ndarray]] = {}
        self.stock_names: dict[str, str] = {}
        self.stock_date_map: dict[str, dict[str, int]] = {}

        # 用于计算每日市场宽度（全池 MA60 多头占比）
        n_dates = len(self.dates)
        bull_counts = np.zeros(n_dates, dtype=np.int32)
        valid_counts = np.zeros(n_dates, dtype=np.int32)

        all_stocks = cache["stocks"]
        for code, info in all_stocks.items():
            c = str(code).zfill(6)
            rows = info["rows"]
            if len(rows) < 75:
                continue
            cols = ["date", "open", "close", "high", "low", "volume", "amount"] if len(rows[0]) >= 7 else [
                "date", "open", "close", "high", "low", "volume"
            ]
            df = pd.DataFrame(rows, columns=cols)
            df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
            df["prev_close"] = df["close"].shift(1)
            df["pct_chg"] = (df["close"] / df["prev_close"] - 1.0) * 100.0
            df["ma5"] = df["close"].rolling(5).mean()
            df["ma10"] = df["close"].rolling(10).mean()
            df["ma20"] = df["close"].rolling(20).mean()
            df["ma60"] = df["close"].rolling(60).mean()
            df["ma60_prev10"] = df["ma60"].shift(10)

            # 市场宽度用全部 195 只核心活跃股计算（与历史回测一致）
            d_list = df["date"].tolist()
            cl = df["close"].to_numpy(dtype=np.float64)
            m60 = df["ma60"].to_numpy(dtype=np.float64)
            m60p = df["ma60_prev10"].to_numpy(dtype=np.float64)
            for j, d in enumerate(d_list):
                di = self.date_to_idx.get(d)
                if di is not None and not np.isnan(m60[j]) and not np.isnan(m60p[j]):
                    valid_counts[di] += 1
                    if cl[j] >= m60[j] and m60[j] > m60p[j]:
                        bull_counts[di] += 1

            # 交易池过滤：仅保留主板(00/60) + 创业板(30)
            if not c.startswith(allowed_prefixes):
                continue

            # RSI6
            delta = df["close"].diff()
            gain = delta.clip(lower=0.0).rolling(6).mean()
            loss = (-delta.clip(upper=0.0)).rolling(6).mean()
            rs6 = gain / loss.replace(0, np.nan)
            df["rsi6"] = (100.0 - 100.0 / (1.0 + rs6)).fillna(100.0)

            # 5日量比
            prev5_vol = df["volume"].shift(1).rolling(5).mean()
            df["vol_ratio_5d"] = df["volume"] / prev5_vol.replace(0, np.nan)

            # 成交额（亿元）
            if "amount" in df.columns:
                df["amount_yi"] = df["amount"] / 1e8
            else:
                mult = 1.0 if c.startswith(("688", "689")) else 100.0
                df["amount_yi"] = df["volume"] * mult * df["close"] / 1e8

            # ATR14 / ATR10 / 近期波段低点 / 实体振幅
            tr = pd.concat(
                [
                    df["high"] - df["low"],
                    (df["high"] - df["prev_close"]).abs(),
                    (df["low"] - df["prev_close"]).abs(),
                ],
                axis=1,
            ).max(axis=1)
            df["atr14"] = tr.rolling(14).mean()
            df["atr10"] = tr.rolling(10).mean()
            df["low5"] = df["low"].rolling(5).min()
            df["low10"] = df["low"].rolling(10).min()
            df["high20"] = df["high"].rolling(20).max()
            df["ema8"] = df["close"].ewm(span=8, adjust=False).mean()
            df["ema13"] = df["close"].ewm(span=13, adjust=False).mean()
            # 14日平均真实波幅占比(%)
            df["atr_pct"] = (df["atr14"] / df["close"]) * 100.0

            self.stock_names[c] = info["name"]
            self.stock_date_map[c] = {d: j for j, d in enumerate(d_list)}
            self.stock_data[c] = {
                col: df[col].to_numpy(dtype=np.float64)
                for col in [
                    "open", "close", "high", "low", "prev_close", "pct_chg",
                    "ma5", "ma10", "ma20", "ma60", "ma60_prev10",
                    "rsi6", "vol_ratio_5d", "amount_yi",
                    "atr14", "atr10", "atr_pct", "low5", "low10", "high20",
                    "ema8", "ema13",
                ]
            }

        # 预计算每日三态牛熊 + 大盘 MA10 闸门
        self.breadth_pct = np.where(valid_counts > 0, bull_counts / valid_counts * 100.0, 50.0)
        rcfg = self.params.get("market_regime") or {}
        bull_th = float(rcfg.get("bull_breadth_pct", 55.0))
        bear_th = float(rcfg.get("bear_breadth_pct", 30.0))

        self.daily_regime: list[str] = []
        self.daily_idx_ma10_ok: list[bool] = []
        for i, d in enumerate(self.dates):
            row = self.idx_df.loc[d]
            sh_c = float(row["close"])
            sh_m10 = row["ma10"]
            sh_m20 = row["ma20"]
            sh_m60 = row["ma60"]
            sh_slope = row["ma60_slope"]
            b60 = float(self.breadth_pct[i])

            ma10_ok = True if pd.isna(sh_m10) else (sh_c >= float(sh_m10))
            self.daily_idx_ma10_ok.append(ma10_ok)

            reg = "osc"
            if not any(pd.isna(x) for x in (sh_m20, sh_m60, sh_slope)):
                if b60 >= bull_th and sh_c >= float(sh_m20) and float(sh_slope) > 0:
                    reg = "bull"
                elif b60 < bear_th and sh_c < float(sh_m60) and float(sh_slope) < 0:
                    reg = "bear"
            self.daily_regime.append(reg)

        # 预计算月度主题关键词
        self.month_keywords: dict[int, list[str]] = {}
        for item in self.params.get("seasonal_calendar") or []:
            kws = [str(k).upper() for k in item.get("keywords") or []]
            for m in item.get("months") or []:
                self.month_keywords[int(m)] = kws
        self.caution_months = set(int(m) for m in self.params.get("seasonal_caution_months") or [])

        # 预计算每日 v3.2.0 排序后的候选信号池（锁死入场端）
        self.daily_candidates: list[list[dict[str, Any]]] = self._precompute_signals()

    def _match_seasonal(self, code: str, month: int) -> bool:
        kws = self.month_keywords.get(month) or []
        if not kws:
            return False
        hay = f"{self.industries.get(code, '')} {self.stock_names.get(code, '')}".upper()
        return any(k in hay for k in kws)

    def _precompute_signals(self) -> list[list[dict[str, Any]]]:
        p = self.params
        min_amt = float(p.get("min_amount_yi", 3.0))
        max_rsi6 = float(p.get("max_rsi6", 58.0))
        max_vol = float(p.get("max_vol_ratio_5d", 1.8))
        max_pullback = float(p.get("max_pullback_pct", 0.0))
        max_p10 = float(p.get("max_pct_10cm", 8.5))
        max_p20 = float(p.get("max_pct_20cm", 12.0))
        min_p10 = float(p.get("min_pct_10cm", -3.5))
        min_p20 = float(p.get("min_pct_20cm", -4.5))
        min_ma20_ratio = float(p.get("min_ma20_ratio", 0.99))
        max_dist_ma5 = float(p.get("max_dist_ma5_pct", 2.5))
        seas_bonus = int(p.get("seasonal_theme_bonus", 6)) if p.get("seasonal_enabled", True) else 0
        cand_limit = int(p.get("candidate_limit", 8))

        out: list[list[dict[str, Any]]] = []
        for i, d in enumerate(self.dates):
            month = int(d[5:7])
            scored: list[dict[str, Any]] = []
            for code, arr in self.stock_data.items():
                j = self.stock_date_map[code].get(d)
                if j is None:
                    continue
                close = arr["close"][j]
                ma5 = arr["ma5"][j]
                ma10 = arr["ma10"][j]
                ma20 = arr["ma20"][j]
                ma60 = arr["ma60"][j]
                ma60p = arr["ma60_prev10"][j]
                rsi6 = arr["rsi6"][j]
                pct = arr["pct_chg"][j]
                amt_yi = arr["amount_yi"][j]
                vol_r = arr["vol_ratio_5d"][j]
                atr14 = arr["atr14"][j]

                if (
                    math.isnan(ma60) or math.isnan(ma60p) or math.isnan(rsi6)
                    or math.isnan(pct) or math.isnan(amt_yi) or math.isnan(vol_r)
                    or math.isnan(atr14)
                ):
                    continue

                if amt_yi < min_amt:
                    continue
                is20 = is_20cm(code)
                if not ((min_p20 if is20 else min_p10) <= pct <= (max_p20 if is20 else max_p10)):
                    continue
                if pct > max_pullback:
                    continue
                if vol_r > max_vol:
                    continue
                if close < ma20 * min_ma20_ratio:
                    continue
                if not (ma5 >= ma10 >= ma20):
                    continue
                if close < ma60 or ma60 <= ma60p:
                    continue
                if rsi6 >= max_rsi6:
                    continue

                dist_ma5 = (close - ma5) / ma5 * 100.0
                dist_ma10 = (close - ma10) / ma10 * 100.0
                if dist_ma5 > max_dist_ma5:
                    continue

                score = 0
                if -2.0 <= dist_ma5 <= 3.5 or -2.0 <= dist_ma10 <= 3.0:
                    score += 35
                elif close >= ma5:
                    score += 15
                score += 20  # ma5 >= ma10 >= ma20 已必满足
                if 0.7 <= vol_r <= 2.2:
                    score += 15
                if amt_yi >= 10.0:
                    score += 15
                elif amt_yi >= 5.0:
                    score += 8
                if seas_bonus > 0 and self._match_seasonal(code, month):
                    score += seas_bonus

                ref_ma_high = max(ma5, ma10)
                ref_ma_low = min(ma5, ma10)
                entry_high = round(min(close, ref_ma_high * 1.01), 2)
                entry_low = round(min(entry_high * 0.985, ref_ma_low * 0.995), 2)

                scored.append({
                    "signal_date": d,
                    "code": code,
                    "is20": is20,
                    "score": score,
                    "close": float(close),
                    "ma5": float(ma5),
                    "ma10": float(ma10),
                    "ma20": float(ma20),
                    "ma60": float(ma60),
                    "atr14": float(atr14),
                    "atr10": float(arr["atr10"][j]) if not math.isnan(arr["atr10"][j]) else float(atr14),
                    "atr_pct": float(arr["atr_pct"][j]),
                    "low5": float(arr["low5"][j]),
                    "low10": float(arr["low10"][j]),
                    "amount_yi": float(amt_yi),
                    "rsi6": float(rsi6),
                    "entry_low": entry_low,
                    "entry_high": entry_high,
                })

            scored.sort(key=lambda x: (x["score"], x["amount_yi"]), reverse=True)
            out.append(scored[:cand_limit])
        return out


# =============================================================================
# 动态止盈止损策略配置与统一仿真器
# =============================================================================

def calc_fee(amount: float, is_sell: bool) -> float:
    comm = max(5.0, amount * 0.00025)
    tax = amount * 0.0005 if is_sell else 0.0
    return comm + tax


def compute_initial_plan(sig: dict[str, Any], regime: str, ecfg: dict[str, Any]) -> tuple[float, float, float]:
    """
    根据动态出场配置 ecfg 计算：(initial_stop, tp1_price, risk_dist)
    支持多类止损模型与止盈模型：
    - stop_mode:
        'static'      : v3.2.0 原版 min(MA20*0.98, entry_low*0.97)
        'atr_entry'   : entry_mid - k_atr * ATR14 (带最大/最小止损幅约束)
        'atr_hybrid'  : min(MA20 - k_ma20_atr * ATR14, entry_low - k_ent_atr * ATR14) 约束在 [min_sl_pct, max_sl_pct]
        'atr_board'   : 按主板(10cm)/创业板(20cm)区分 ATR 倍数
        'swing_atr'   : max(low5 - k_swing * ATR14, entry_mid * (1 - max_sl_pct)) 结合 MA20
    - tp_mode:
        'rr'          : entry_mid + eff_rr * risk_dist (带最低 min_tp_pct 保底)
        'atr_tp'      : entry_mid + k_tp_atr * ATR14
        'none'        : 不设固定第一止盈，纯靠阶梯保本 + 动态追踪止盈
    """
    entry_low = sig["entry_low"]
    entry_high = sig["entry_high"]
    entry_mid = (entry_low + entry_high) / 2.0
    close = sig["close"]
    ma20 = sig["ma20"]
    atr = sig["atr14"]
    is20 = sig["is20"]

    stop_mode = ecfg.get("stop_mode", "static")
    min_sl_pct = float(ecfg.get("min_sl_pct", 0.03))
    max_sl_pct = float(ecfg.get("max_sl_pct", 0.12 if is20 else 0.09))

    # 熊市/震荡/牛市允许独立调节止损系数
    reg_sl_mult = float(ecfg.get(f"{regime}_sl_mult", 1.0))

    if stop_mode == "static":
        m20_m = float(ecfg.get("stop_ma20_mult", 0.98))
        ent_m = float(ecfg.get("stop_entry_mult", 0.97))
        stop = min(ma20 * m20_m, entry_low * ent_m)
    elif stop_mode == "atr_entry":
        k = float(ecfg.get("sl_atr_k", 1.8)) * reg_sl_mult
        raw = entry_mid - k * atr
        stop = min(entry_mid * (1.0 - min_sl_pct), max(raw, entry_mid * (1.0 - max_sl_pct)))
    elif stop_mode == "atr_hybrid":
        k_ent = float(ecfg.get("sl_atr_k", 1.5)) * reg_sl_mult
        k_m20 = float(ecfg.get("sl_ma20_atr_k", 0.5)) * reg_sl_mult
        raw = min(ma20 - k_m20 * atr, entry_low - k_ent * atr)
        stop = min(entry_mid * (1.0 - min_sl_pct), max(raw, entry_mid * (1.0 - max_sl_pct)))
    elif stop_mode == "atr_board":
        k = float(ecfg.get("sl_atr_20cm" if is20 else "sl_atr_10cm", 2.0 if is20 else 1.5)) * reg_sl_mult
        raw = entry_mid - k * atr
        stop = min(entry_mid * (1.0 - min_sl_pct), max(raw, entry_mid * (1.0 - max_sl_pct)))
    elif stop_mode == "swing_atr":
        k_sw = float(ecfg.get("sl_swing_atr_k", 0.5)) * reg_sl_mult
        raw = min(sig["low5"] - k_sw * atr, ma20 * 0.985)
        stop = min(entry_mid * (1.0 - min_sl_pct), max(raw, entry_mid * (1.0 - max_sl_pct)))
    elif stop_mode == "pct_cap":
        # v3.2.0 结构止损 + 最大亏损封顶（防大阴/宽MA20导致单笔大亏）
        raw = min(ma20 * 0.98, entry_low * 0.97)
        cap = float(ecfg.get("sl_cap_20cm" if is20 else "sl_cap_10cm", 0.08 if is20 else 0.06)) * reg_sl_mult
        stop = max(raw, entry_mid * (1.0 - cap))
    else:
        stop = min(ma20 * 0.98, entry_low * 0.97)

    stop = round(stop, 2)
    risk_dist = max(entry_mid - stop, entry_mid * 0.03)

    tp_mode = ecfg.get("tp_mode", "rr")
    if tp_mode == "none":
        tp1 = 1e9
    elif tp_mode == "atr_tp":
        k_tp = float(ecfg.get(f"{regime}_tp_atr_k", ecfg.get("tp_atr_k", 3.0)))
        tp1 = round(max(entry_mid + k_tp * atr, close * float(ecfg.get("min_tp_mult", 1.05))), 2)
    else:
        default_rr = 1.5 if regime == "bear" else 2.0
        eff_rr = float(ecfg.get(f"{regime}_tp_rr", ecfg.get("tp_rr", default_rr)))
        min_tp_mult = float(ecfg.get("min_tp_mult", 1.05))
        tp1 = round(max(entry_mid + eff_rr * risk_dist, close * min_tp_mult), 2)

    return stop, tp1, risk_dist


def run_exit_backtest(
    ds: MarketDataset,
    ecfg: dict[str, Any],
    start_date: str = "2023-01-01",
    end_date: str = "2026-12-01",
    initial_capital: float = 50000.0,
) -> dict[str, Any]:
    dates = ds.dates
    start_i = next((i for i, d in enumerate(dates) if d >= start_date), len(dates))
    end_i = max((i for i, d in enumerate(dates) if d <= end_date), default=-1)
    if end_i - start_i < 5:
        return {"error": "insufficient dates"}

    slippage = 0.0005
    p = ds.params
    rcfg = p.get("market_regime") or {}
    dd_throttle_pct = float(p.get("dd_throttle_pct", 8.0))
    caution_mult = float(p.get("seasonal_caution_mult", 0.5))

    # 出场机制开关
    intraday_stop = bool(ecfg.get("intraday_stop", False))  # False=收盘确认止损(同v3.2.0), True=盘中low触及即止损(保守优先)
    trail_mode = str(ecfg.get("trail_mode", "ma_after_tp1"))
    # trail_mode 可选:
    # - 'ma_after_tp1': 原版 v3.2.0，达 tp1 后破 MA5/MA10
    # - 'chandelier_always': 持仓全程吊灯追踪 (peak_high - k*ATR)，但至少浮盈达到 trail_activate_r*R 后生效
    # - 'chandelier_after_tp1': 达 tp1 后启动吊灯追踪 (peak_high - k*ATR)
    # - 'step_lock_ma': 阶梯锁利(赚1R移保本, 赚2R锁1R) + 破MA追踪
    # - 'step_lock_chandelier': 阶梯锁利 + 吊灯追踪
    # - 'ema_after_tp1': 达 tp1 后用 EMA8/EMA13 追踪
    # - 'hybrid_ma_chand': 达 tp1 后取 max(MA_trail, peak - k*ATR) 或 min(MA_trail, peak - k*ATR)

    tp1_sell_frac = float(ecfg.get("tp1_sell_frac", 0.5))  # 0.5=卖一半, 0.0=不减仓仅移动止损, 1.0=全卖
    bear_tp_full = bool(ecfg.get("bear_tp_full_exit", rcfg.get("bear_tp_full_exit", True)))
    be_trigger_r = float(ecfg.get("be_trigger_r", 0.0))     # >0 表示盘中/收盘浮盈达此R倍数即自动抬升止损到保本
    be_buffer_pct = float(ecfg.get("be_buffer_pct", 0.005)) # 保本缓冲 +0.5%
    lock2_trigger_r = float(ecfg.get("lock2_trigger_r", 0.0))  # 第二阶梯锁利触发 R 倍数
    lock2_keep_r = float(ecfg.get("lock2_keep_r", 0.0))        # 锁住利润 R 倍数
    profit_exempt_time = bool(ecfg.get("profit_exempt_time", False))  # True=满持有期若浮盈>=阈值则豁免时间止损继续飞
    profit_exempt_pct = float(ecfg.get("profit_exempt_pct", 0.03))
    early_cut_days = int(ecfg.get("early_cut_days", 0))         # >0: 持满N日若仍亏损超过 early_cut_pct 提前换股
    early_cut_pct = float(ecfg.get("early_cut_pct", -0.02))
    regime_switch_tighten = bool(ecfg.get("regime_switch_tighten", False))  # 大盘转熊时主动收紧现有持仓止盈/止损
    index_break_tighten = bool(ecfg.get("index_break_tighten", False))      # 上证破MA10时对未达tp1的盈利仓提早保本

    cash = float(initial_capital)
    peak_equity = float(initial_capital)
    positions: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    equity_curve: list[tuple[str, float]] = []

    for di in range(start_i, end_i + 1):
        today = dates[di]
        month = int(today[5:7])
        # 今日开盘前已知的昨日体制（零未来函数）
        prev_di = max(0, di - 1)
        prev_regime = ds.daily_regime[prev_di]
        idx_ma10_ok = ds.daily_idx_ma10_ok[prev_di]

        # Regime-specific exit parameters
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

        # 1) 管理已有持仓（遵守 A 股 T+1）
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

            # 一字跌停无法卖出
            limit_down = prev_c * (0.805 if pos["is20"] else 0.905)
            if high_p <= limit_down and low_p <= limit_down:
                continue

            # 更新开盘前已知的最高价（注意：盘中止损不能用当日后续才创出的新高！）
            prev_peak_high = pos["peak_high"]
            prev_peak_close = pos["peak_close"]

            # 如果启用体制切换收紧：大盘转熊时把已有盈利仓止损抬升
            if regime_switch_tighten and prev_regime == "bear":
                if prev_peak_close >= pos["buy_price"] * 1.03:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * 1.005)

            if index_break_tighten and not idx_ma10_ok:
                if prev_peak_close >= pos["buy_price"] * 1.04:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * 1.005)

            def _sell_all(price: float, reason: str) -> None:
                nonlocal cash
                sell_p = price * (1.0 - slippage)
                proceeds = sell_p * pos["shares"]
                fee = calc_fee(proceeds, is_sell=True)
                cash += proceeds - fee
                trades.append({
                    "code": code,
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

            # (a) 开盘直接破止损 -> 开盘卖出
            if open_p <= pos["stop_loss"]:
                _sell_all(open_p, "开盘破止损")
                continue

            # (a2) 可选：盘中硬止损（保守顺序：先于同日止盈判断！）
            if intraday_stop and low_p <= pos["stop_loss"]:
                _sell_all(pos["stop_loss"], "盘中破止损")
                continue

            # (b) 第一止盈目标触发（盘中 high >= tp1）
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
                        # 仅1手无法拆仓
                        if ecfg.get("one_lot_trail", False):
                            # 1手不强行全卖，改为上移止损继续追踪
                            pos["tp1_done"] = True
                            pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                        else:
                            _sell_all(tp_price, "第一止盈全出(1手)")
                            continue
                else:
                    # tp1_sell_frac == 0: 不减仓，仅激活保本+追踪
                    pos["tp1_done"] = True
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))

            # 更新持仓期峰值（用于收盘后/次日追踪判定）
            if high_p > pos["peak_high"]:
                pos["peak_high"] = high_p
            if close_p > pos["peak_close"]:
                pos["peak_close"] = close_p

            # (c) 收盘检查硬止损 / 各类动态移动止盈 / 动态时间止损
            exit_reason = None
            ma_val = arr.get(eff_trail_ma)
            ma_trail = float(ma_val[j]) if (ma_val is not None and not math.isnan(ma_val[j])) else None
            # 吊灯止盈线用昨日以前或今日峰值计算（收盘时今日 high 已知，可用今日 peak_high 判收盘是否大幅回落）
            use_peak = pos["peak_high"] if ecfg.get("chand_use_high", True) else pos["peak_close"]
            chand_stop = use_peak - eff_chand_k * atr_today

            if close_p <= pos["stop_loss"]:
                exit_reason = "保本/锁利止损" if pos["stop_loss"] >= pos["buy_price"] else "收盘破止损"
            else:
                # 追踪止盈判定
                if trail_mode == "ma_after_tp1":
                    if pos["tp1_done"] and ma_trail is not None and close_p < ma_trail:
                        exit_reason = f"移动止盈破{eff_trail_ma.upper()}"
                elif trail_mode == "chandelier_after_tp1":
                    if pos["tp1_done"] and close_p < chand_stop:
                        exit_reason = "吊灯追踪止盈"
                elif trail_mode == "chandelier_always":
                    act_r = float(ecfg.get("trail_activate_r", 1.0))
                    if (pos["peak_high"] - pos["buy_price"]) >= act_r * pos["risk_dist"] and close_p < chand_stop:
                        exit_reason = "全时吊灯止盈"
                elif trail_mode == "hybrid_loose":
                    # 需同时跌破 MA 和 吊灯线 才走（更抗洗盘，吃大波段）
                    if pos["tp1_done"] and ma_trail is not None and close_p < ma_trail and close_p < chand_stop:
                        exit_reason = "双确认追踪止盈"
                elif trail_mode == "hybrid_tight":
                    # 跌破 MA 或 吊灯线 任一即走（更快锁利）
                    if pos["tp1_done"] and ((ma_trail is not None and close_p < ma_trail) or close_p < chand_stop):
                        exit_reason = "紧缩追踪止盈"
                elif trail_mode == "step_lock_ma":
                    if pos["tp1_done"] and ma_trail is not None and close_p < ma_trail:
                        exit_reason = f"阶梯+破{eff_trail_ma.upper()}"
                elif trail_mode == "step_lock_chandelier":
                    act_r = float(ecfg.get("trail_activate_r", 1.2))
                    if (pos["tp1_done"] or (pos["peak_high"] - pos["buy_price"]) >= act_r * pos["risk_dist"]) and close_p < chand_stop:
                        exit_reason = "阶梯+吊灯止盈"

                # 时间止损判定
                if exit_reason is None:
                    cur_pnl_pct = close_p / pos["buy_price"] - 1.0
                    if early_cut_days > 0 and pos["hold_days"] == early_cut_days and cur_pnl_pct <= early_cut_pct:
                        exit_reason = f"满{early_cut_days}日弱势早切"
                    elif pos["hold_days"] >= eff_hold:
                        if profit_exempt_time and cur_pnl_pct >= profit_exempt_pct:
                            # 盈利仓豁免时间止损，但抬高保护底线防止利润大幅回吐
                            pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                            if pos["hold_days"] >= int(ecfg.get("hard_max_hold_days", 25)):
                                exit_reason = "终极时间止盈"
                        else:
                            exit_reason = f"满{eff_hold}日时间换股"

            if exit_reason:
                _sell_all(close_p, exit_reason)
                continue

            # (d) 收盘后为次日更新动态止损位（只升不降，零未来函数）
            gain_r_close = (close_p - pos["buy_price"]) / pos["risk_dist"]
            gain_r_high = (pos["peak_high"] - pos["buy_price"]) / pos["risk_dist"]
            ref_r = gain_r_close if ecfg.get("step_use_close", True) else gain_r_high

            if be_trigger_r > 0 and ref_r >= be_trigger_r:
                pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
            if lock2_trigger_r > 0 and ref_r >= lock2_trigger_r:
                lock_p = pos["buy_price"] + lock2_keep_r * pos["risk_dist"]
                pos["stop_loss"] = max(pos["stop_loss"], lock_p)

            # 可选：随着盈利推进，用吊灯线持续抬升止损底线（棘轮效应）
            if ecfg.get("ratchet_chand", False):
                act_r = float(ecfg.get("ratchet_activate_r", 1.5))
                if gain_r_high >= act_r:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["peak_high"] - eff_chand_k * atr_today)

        # 2) 使用昨日(T-1)收盘生成的候选信号在今日(T)尝试低吸买入
        # 计算当前总资产与回撤熔断
        mkt_val_pre = 0.0
        for c, pos in positions.items():
            jj = ds.stock_date_map[c].get(today)
            px = float(ds.stock_data[c]["close"][jj]) if jj is not None else pos["buy_price"]
            mkt_val_pre += px * pos["shares"]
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

                limit_up = prev_c * (1.195 if sig["is20"] else 1.095)
                if open_p >= limit_up:
                    continue

                stop_ref, tp1_ref, risk_dist = compute_initial_plan(sig, prev_regime, ecfg)
                if open_p <= stop_ref:
                    continue
                if low_p <= sig["entry_high"]:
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
                    # 按实际成交价重算 risk_dist（若配置启用）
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

        # 3) 记录每日净值
        mkt_val = 0.0
        for c, pos in positions.items():
            jj = ds.stock_date_map[c].get(today)
            px = float(ds.stock_data[c]["close"][jj]) if jj is not None else pos["buy_price"]
            mkt_val += px * pos["shares"]
        eq = cash + mkt_val
        if eq > peak_equity:
            peak_equity = eq
        equity_curve.append((today, eq))

    return summarize_result(equity_curve, trades, initial_capital)


def summarize_result(
    equity_curve: list[tuple[str, float]],
    trades: list[dict[str, Any]],
    initial_capital: float,
) -> dict[str, Any]:
    eq_vals = np.array([x[1] for x in equity_curve], dtype=np.float64)
    final_eq = float(eq_vals[-1])
    total_ret = (final_eq / initial_capital - 1.0) * 100.0
    n_days = len(eq_vals)
    years = max(n_days / 242.0, 0.25)
    cagr = ((final_eq / initial_capital) ** (1.0 / years) - 1.0) * 100.0 if final_eq > 0 else -100.0

    peaks = np.maximum.accumulate(eq_vals)
    dds = (peaks - eq_vals) / peaks * 100.0
    max_dd = float(np.max(dds)) if len(dds) else 0.0
    calmar = round(cagr / max(max_dd, 1.0), 2)

    daily_rets = np.diff(eq_vals) / eq_vals[:-1]
    std = float(np.std(daily_rets))
    sharpe = round((float(np.mean(daily_rets)) / std) * math.sqrt(242.0), 2) if std > 1e-9 else 0.0

    n_trades = len(trades)
    wins = [t for t in trades if t["pnl_yuan"] > 0]
    losses = [t for t in trades if t["pnl_yuan"] <= 0]
    wr = round(len(wins) / n_trades * 100.0, 1) if n_trades else 0.0
    avg_win = round(sum(t["pnl_pct"] for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(t["pnl_pct"] for t in losses) / len(losses), 2) if losses else 0.0
    gp = sum(t["pnl_yuan"] for t in wins)
    gl = abs(sum(t["pnl_yuan"] for t in losses))
    pf = round(gp / gl, 2) if gl > 0 else 99.0

    # 分年收益率
    by_year: dict[str, float] = {}
    years_seen = sorted(set(d[:4] for d, _ in equity_curve))
    prev_end_eq = initial_capital
    for y in years_seen:
        y_pts = [e for d, e in equity_curve if d.startswith(y)]
        if y_pts:
            by_year[y] = round((y_pts[-1] / prev_end_eq - 1.0) * 100.0, 1)
            prev_end_eq = y_pts[-1]

    by_exit: dict[str, int] = {}
    for t in trades:
        r = t["exit_reason"]
        by_exit[r] = by_exit.get(r, 0) + 1

    return {
        "final_equity": round(final_eq, 2),
        "total_return_pct": round(total_ret, 2),
        "cagr_pct": round(cagr, 2),
        "max_dd_pct": round(max_dd, 2),
        "calmar": calmar,
        "sharpe": sharpe,
        "trades": n_trades,
        "win_rate": wr,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "pf": pf,
        "by_year": by_year,
        "by_exit": by_exit,
    }


def evaluate_suite(ds: MarketDataset, name: str, ecfg: dict[str, Any]) -> dict[str, Any]:
    r7 = run_exit_backtest(ds, ecfg, "2020-01-01", "2026-12-01")
    r4 = run_exit_backtest(ds, ecfg, "2023-01-01", "2026-12-01")
    r_oos = run_exit_backtest(ds, ecfg, "2020-01-01", "2022-12-31")
    return {
        "name": name,
        "ecfg": ecfg,
        "y7": r7,
        "y4": r4,
        "oos20_22": r_oos,
    }


def print_table(results: list[dict[str, Any]], title: str) -> None:
    print(f"\n=== {title} ===")
    hdr = (
        f"{'方案':<30} | {'7Y复利':>8} {'7Y回撤':>7} {'7Y卡玛':>6} {'7Y夏普':>6} | "
        f"{'23-26':>8} {'4Y回撤':>7} {'PF':>5} {'胜率':>5} | {'20-22':>8} | 逐年(20~26)"
    )
    print(hdr)
    print("-" * len(hdr))
    for item in results:
        r7, r4, ro = item["y7"], item["y4"], item["oos20_22"]
        yrs = " ".join(f"{r7['by_year'].get(str(y), 0):+5.1f}" for y in range(2020, 2027))
        print(
            f"{item['name']:<30} | {r7['total_return_pct']:+7.1f}% -{r7['max_dd_pct']:5.1f}% "
            f"{r7['calmar']:6.2f} {r7['sharpe']:6.2f} | "
            f"{r4['total_return_pct']:+7.1f}% -{r4['max_dd_pct']:5.1f}% {r4['pf']:5.2f} {r4['win_rate']:4.1f}% | "
            f"{ro['total_return_pct']:+7.1f}% | {yrs}"
        )


if __name__ == "__main__":
    import time
    t0 = time.time()
    ds = MarketDataset()
    print(f"[加载完成] 交易日={len(ds.dates)}, 可交易标的={len(ds.stock_data)}, 耗时={time.time()-t0:.2f}s")

    # 先验证 v3.2.0 基线复现
    base = evaluate_suite(ds, "v3.2.0_基线", {"stop_mode": "static", "tp_mode": "rr", "trail_mode": "ma_after_tp1"})
    print_table([base], "基线复现检查")
    print("7Y 退出分布:", base["y7"]["by_exit"])
    print("4Y 退出分布:", base["y4"]["by_exit"])
    print("20-22 退出分布:", base["oos20_22"]["by_exit"])
