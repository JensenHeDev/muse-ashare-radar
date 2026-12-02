#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
2026 年度 A 股「主线趋势低吸」策略离线回测与迭代引擎 (backtest_strategy.py)

特点：
1. 严格无未来函数：T 日仅用收盘已知数据计算均线/RSI/量比/信号，T+1 模拟真实低吸成交；
2. 真实 50,000 元小资金约束：严格按 A 股 100 股整手买入（买不起 1 手的高价股自动跳过）、遵守 T+1、扣除佣金(最低5元)+印花税(0.05%)+滑点(单边0.05%)；
3. 腾讯前复权日K多线程拉取 + 本地缓存（output/backtest_cache_2026.json），首次拉取约 10 秒，后续每次改参数重跑 < 1 秒；
4. 样本内 (2026-01~08) / 样本外 (2026-09~12) 拆分验真，杜绝过拟合；
5. 与实盘台账 (strategy_ledger.json) 严格隔离，输出独立报告到 output/backtest_2026_report.md。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
CACHE_PATH = OUTPUT_DIR / "cache" / "backtest_cache_2026.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def to_tx_symbol(code: str) -> str:
    c = str(code).strip().lower()
    if c.startswith(("sh", "sz", "bj")):
        return c
    c = c.zfill(6)
    if c.startswith(("6", "9")):
        return f"sh{c}"
    if c.startswith(("4", "8")):
        return f"bj{c}"
    return f"sz{c}"


def is_20cm(code: str) -> bool:
    c = str(code).zfill(6)
    return c.startswith(("300", "301", "688", "689"))


def fetch_universe_codes(target_count: int = 200) -> list[dict[str, str]]:
    """从新浪行情中心拉取高流动性代表性 A 股池（覆盖多行业、免东财限流）。"""
    seen: dict[str, str] = {}
    queries = [
        ("amount", 1, 100),
        ("amount", 2, 100),
        ("turnoverratio", 1, 80),
        ("mktcap", 1, 80),
    ]
    for sort_by, page, num in queries:
        url = (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"Market_Center.getHQNodeData?page={page}&num={num}&sort={sort_by}&asc=0&node=hs_a"
        )
        try:
            r = requests.get(
                url,
                headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
                timeout=10,
            )
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list):
                continue
            for item in rows:
                code = str(item.get("code") or "").zfill(6)
                name = str(item.get("name") or "").strip()
                if not code.startswith(("00", "30", "60")):
                    continue
                if any(bad in name.upper() for bad in ("ST", "退")):
                    continue
                if code not in seen:
                    seen[code] = name
                if len(seen) >= target_count:
                    break
        except Exception:
            continue
        if len(seen) >= target_count:
            break
    return [{"code": k, "name": v} for k, v in seen.items()]


def fetch_tx_kline(symbol: str, count: int = 290) -> list[list[Any]] | None:
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{count},qfq"
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=10)
        r.raise_for_status()
        data = r.json().get("data", {}).get(symbol, {})
        rows = data.get("qfqday") or data.get("day") or []
        if not rows or len(rows) < 60:
            return None
        cleaned = []
        for row in rows:
            if len(row) < 6:
                continue
            cleaned.append([
                str(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
            ])
        return cleaned
    except Exception:
        return None


def load_or_fetch_cache(force_refresh: bool = False, universe_size: int = 200) -> dict[str, Any]:
    if CACHE_PATH.exists() and not force_refresh:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))

    print(f"[缓存] 拉取代表性股票池（目标 {universe_size} 只）与 2026 前复权日 K...")
    universe = fetch_universe_codes(universe_size)
    index_rows = fetch_tx_kline("sh000001", count=290) or []

    stocks: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        fut_map = {
            ex.submit(fetch_tx_kline, to_tx_symbol(u["code"]), 290): u
            for u in universe
        }
        for fut in as_completed(fut_map):
            u = fut_map[fut]
            rows = fut.result()
            if rows:
                stocks[u["code"]] = {"name": u["name"], "rows": rows}

    cache = {
        "index_sh000001": index_rows,
        "stocks": stocks,
    }
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    print(f"[缓存] 完成：共缓存 {len(stocks)} 只股票日 K -> {CACHE_PATH}")
    return cache


def prepare_frames(cache: dict[str, Any]) -> tuple[pd.DataFrame, dict[str, pd.DataFrame], dict[str, str]]:
    idx_rows = cache.get("index_sh000001") or []
    idx_df = pd.DataFrame(idx_rows, columns=["date", "open", "close", "high", "low", "volume"])
    idx_df["ma5"] = idx_df["close"].rolling(5).mean()
    idx_df["ma10"] = idx_df["close"].rolling(10).mean()
    idx_df["ma20"] = idx_df["close"].rolling(20).mean()
    idx_df["ma60"] = idx_df["close"].rolling(60).mean()
    idx_df["ma60_slope"] = idx_df["ma60"] - idx_df["ma60"].shift(10)
    idx_df["pct_chg"] = idx_df["close"].pct_change() * 100.0
    idx_df = idx_df.set_index("date")

    frames: dict[str, pd.DataFrame] = {}
    names: dict[str, str] = {}
    for code, info in (cache.get("stocks") or {}).items():
        df = pd.DataFrame(info["rows"], columns=["date", "open", "close", "high", "low", "volume"])
        df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
        if len(df) < 60:
            continue
        df["prev_close"] = df["close"].shift(1)
        df["pct_chg"] = (df["close"] / df["prev_close"] - 1.0) * 100.0
        df["ma5"] = df["close"].rolling(5).mean()
        df["ma10"] = df["close"].rolling(10).mean()
        df["ma20"] = df["close"].rolling(20).mean()
        df["ma60"] = df["close"].rolling(60).mean()
        df["ma60_prev10"] = df["ma60"].shift(10)

        delta = df["close"].diff()
        gain = delta.clip(lower=0.0).rolling(6).mean()
        loss = (-delta.clip(upper=0.0)).rolling(6).mean()
        rs6 = gain / loss.replace(0, np.nan)
        df["rsi6"] = (100.0 - 100.0 / (1.0 + rs6)).fillna(100.0)

        prev5_vol = df["volume"].shift(1).rolling(5).mean()
        df["vol_ratio_5d"] = df["volume"] / prev5_vol.replace(0, np.nan)

        # 近似成交额（亿元）：科创板(688/689)腾讯 volume 单位为股，其余为手(100股)
        mult = 1.0 if code.startswith(("688", "689")) else 100.0
        df["amount_yi"] = df["volume"] * mult * df["close"] / 1e8
        df["mom5"] = (df["close"] / df["close"].shift(5) - 1.0) * 100.0
        tr = pd.concat(
            [
                df["high"] - df["low"],
                (df["high"] - df["prev_close"]).abs(),
                (df["low"] - df["prev_close"]).abs(),
            ],
            axis=1,
        ).max(axis=1)
        df["atr14"] = tr.rolling(14).mean()

        frames[code] = df.set_index("date")
        names[code] = info["name"]
    return idx_df, frames, names


def run_backtest(
    idx_df: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    names: dict[str, str],
    cfg: dict[str, Any],
    start_date: str = "2026-01-01",
    end_date: str = "2026-12-01",
    initial_capital: float = 50000.0,
) -> dict[str, Any]:
    dates = [d for d in idx_df.index if start_date <= d <= end_date]
    if len(dates) < 5:
        return {"error": "日期区间交易日不足"}

    cash = float(initial_capital)
    peak_equity = float(initial_capital)
    positions: dict[str, dict[str, Any]] = {}
    trades: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = []

    min_amount_yi = float(cfg.get("min_amount_yi", 3.0))
    max_rsi6 = float(cfg.get("max_rsi6", 80.0))
    min_rsi6 = float(cfg.get("min_rsi6", 0.0))
    max_vol_ratio_5d = float(cfg.get("max_vol_ratio_5d", 99.0))
    max_pullback_pct = float(cfg.get("max_pullback_pct", 0.0))
    max_pct_10cm = float(cfg.get("max_pct_10cm", 8.5))
    max_pct_20cm = float(cfg.get("max_pct_20cm", 12.0))
    min_pct_10cm = float(cfg.get("min_pct_10cm", -3.5))
    min_pct_20cm = float(cfg.get("min_pct_20cm", -4.5))
    min_ma20_ratio = float(cfg.get("min_ma20_ratio", 0.99))
    max_dist_ma5_pct = float(cfg.get("max_dist_ma5_pct", 99.0))
    require_multi_ma = bool(cfg.get("require_multi_ma", False))
    require_stock_ma60 = bool(cfg.get("require_stock_ma60", False))
    require_ma60_up = bool(cfg.get("require_ma60_up", False))
    require_pullback_day = bool(cfg.get("require_pullback_day", False))
    stop_ma20_mult = float(cfg.get("stop_ma20_mult", 0.98))
    stop_entry_mult = float(cfg.get("stop_entry_mult", 0.97))
    tp_rr = float(cfg.get("tp_rr", 2.0))
    trailing_ma = str(cfg.get("trailing_ma", "ma5")).lower()  # "ma5" or "ma10"
    max_hold_days = int(cfg.get("max_hold_days", 12))
    max_positions = int(cfg.get("max_positions", 3))
    dd_throttle_pct = float(cfg.get("dd_throttle_pct", 0.0))
    use_index_gate = bool(cfg.get("use_index_gate", True))
    index_ma_col = str(cfg.get("index_ma_col", "ma20"))
    seasonal_enabled = bool(cfg.get("seasonal_enabled", False))
    caution_months = set(int(m) for m in (cfg.get("seasonal_caution_months") or [])) if seasonal_enabled else set()
    caution_mult = float(cfg.get("seasonal_caution_mult", 0.5))
    rcfg = cfg.get("market_regime") or {}
    regime_enabled = bool(rcfg.get("enabled", False))
    bull_th = float(rcfg.get("bull_breadth_pct", 55.0))
    bear_th = float(rcfg.get("bear_breadth_pct", 30.0))
    dcfg = cfg.get("dynamic_exit") or {}
    dyn_enabled = bool(dcfg.get("enabled", False))
    sl_atr_10cm = float(dcfg.get("sl_atr_10cm", 1.5))
    sl_atr_20cm = float(dcfg.get("sl_atr_20cm", 2.0))
    min_sl_pct = float(dcfg.get("min_sl_pct", 0.03))
    max_sl_pct_10cm = float(dcfg.get("max_sl_pct_10cm", 0.09))
    max_sl_pct_20cm = float(dcfg.get("max_sl_pct_20cm", 0.12))
    reanchor_to_fill = bool(dcfg.get("reanchor_to_fill", dyn_enabled))
    be_trigger_r = float(dcfg.get("be_trigger_r", 1.0 if dyn_enabled else 0.0))
    be_buffer_pct = float(dcfg.get("be_buffer_pct", 0.005))
    profit_exempt_time = bool(dcfg.get("profit_exempt_time", dyn_enabled))
    profit_exempt_pct = float(dcfg.get("profit_exempt_pct", 0.03))
    hard_max_hold_days = int(dcfg.get("hard_max_hold_days", 22))
    slippage = float(cfg.get("slippage", 0.0005))
    comm_rate = 0.00025
    stamp_duty = 0.0005

    # 预计算每日三态牛熊（与 backtest_dynamic_exits.py / 实盘口径一致，盘中决策仅用前一日体制，零未来函数）
    daily_regime: dict[str, str] = {}
    if regime_enabled:
        for d in dates:
            valid_cnt = 0
            bull_cnt = 0
            for df in frames.values():
                if d not in df.index:
                    continue
                r_s = df.loc[d]
                m60 = r_s["ma60"]
                m60p = r_s["ma60_prev10"]
                if not np.isnan(m60) and not np.isnan(m60p):
                    valid_cnt += 1
                    if float(r_s["close"]) >= float(m60) and float(m60) > float(m60p):
                        bull_cnt += 1
            b60 = (bull_cnt / valid_cnt * 100.0) if valid_cnt > 0 else 50.0
            idx_r = idx_df.loc[d]
            sh_c = float(idx_r["close"])
            sh_m20 = idx_r.get("ma20", np.nan)
            sh_m60 = idx_r.get("ma60", np.nan)
            sh_slope = idx_r.get("ma60_slope", np.nan)
            reg = "osc"
            if not any(pd.isna(x) for x in (sh_m20, sh_m60, sh_slope)):
                if b60 >= bull_th and sh_c >= float(sh_m20) and float(sh_slope) > 0:
                    reg = "bull"
                elif b60 < bear_th and sh_c < float(sh_m60) and float(sh_slope) < 0:
                    reg = "bear"
            daily_regime[d] = reg
    else:
        for d in dates:
            daily_regime[d] = "osc"

    regime_days = {"bull": 0, "osc": 0, "bear": 0}
    pending_signals: list[dict[str, Any]] = []

    def calc_fee(amount: float, is_sell: bool) -> float:
        comm = max(5.0, amount * comm_rate)
        tax = amount * stamp_duty if is_sell else 0.0
        return comm + tax

    def regime_params(reg_key: str) -> tuple[int, float, str, int, float, bool]:
        if not regime_enabled:
            return max_positions, 1.0, trailing_ma, max_hold_days, tp_rr, False
        if reg_key == "bull":
            return (
                int(rcfg.get("bull_max_positions", 3)),
                float(rcfg.get("bull_slot_mult", 1.0)),
                str(rcfg.get("bull_trailing_ma", "MA10")).lower(),
                int(rcfg.get("bull_max_hold_days", 15)),
                tp_rr,
                False,
            )
        if reg_key == "bear":
            return (
                int(rcfg.get("bear_max_positions", 2)),
                float(rcfg.get("bear_slot_mult", 0.5)),
                "ma5",
                int(rcfg.get("bear_max_hold_days", 8)),
                float(rcfg.get("bear_tp_rr", 1.5)),
                bool(rcfg.get("bear_tp_full_exit", True)),
            )
        return (
            int(rcfg.get("osc_max_positions", 3)),
            1.0,
            str(rcfg.get("osc_trailing_ma", "MA5")).lower(),
            int(rcfg.get("osc_max_hold_days", 10)),
            tp_rr,
            False,
        )

    for i, today in enumerate(dates):
        prev_day = dates[i - 1] if i > 0 else today
        prev_reg = daily_regime[prev_day]
        curr_reg = daily_regime[today]
        regime_days[curr_reg] = regime_days.get(curr_reg, 0) + 1
        eff_max_pos, eff_slot_mult, eff_trail_ma, eff_hold_days, eff_tp_rr, eff_tp_full = regime_params(prev_reg)
        month = int(today[5:7])

        # 1) 盘中/收盘管理已有持仓（遵守 A 股 T+1：买入当天不卖）
        for code in list(positions.keys()):
            pos = positions[code]
            df = frames.get(code)
            if df is None or today not in df.index:
                continue
            row = df.loc[today]
            pos["hold_days"] += 1
            if pos["buy_date"] == today:
                continue

            open_p = float(row["open"])
            high_p = float(row["high"])
            low_p = float(row["low"])
            close_p = float(row["close"])
            ma_trail = float(row[eff_trail_ma]) if not np.isnan(row[eff_trail_ma]) else None

            # 检查跌停封死无法卖出（近似：全天一字跌停）
            prev_c = float(row["prev_close"]) if not np.isnan(row["prev_close"]) else close_p
            limit_down = prev_c * (0.805 if is_20cm(code) else 0.905)
            is_locked_down = (high_p <= limit_down and low_p <= limit_down)
            if is_locked_down:
                continue

            # (a) 硬止损：开盘直接破位按开盘卖；盘中/收盘有效跌破按收盘卖
            if open_p <= pos["stop_loss"]:
                sell_p = open_p * (1.0 - slippage)
                proceeds = sell_p * pos["shares"]
                fee = calc_fee(proceeds, is_sell=True)
                cash += proceeds - fee
                trades.append({
                    **pos["meta"],
                    "code": code,
                    "name": names.get(code, code),
                    "buy_date": pos["buy_date"],
                    "sell_date": today,
                    "buy_price": pos["buy_price"],
                    "sell_price": round(sell_p, 3),
                    "shares": pos["shares"],
                    "pnl_yuan": round((proceeds - fee) - pos["cost_basis"], 2),
                    "pnl_pct": round(((proceeds - fee) / pos["cost_basis"] - 1.0) * 100.0, 2),
                    "exit_reason": "开盘破止损",
                    "hold_days": pos["hold_days"],
                })
                del positions[code]
                continue

            # (b) 第一止盈目标（熊市防御全出落袋；牛/震荡卖一半锁利，仅 100 股时直接全卖）
            if not pos["tp1_done"] and high_p >= pos["tp1"]:
                tp_price = max(open_p, pos["tp1"]) * (1.0 - slippage)
                half_lots = (pos["shares"] // 100) // 2
                if (not eff_tp_full) and half_lots >= 1:
                    sell_sh = half_lots * 100
                    proceeds = tp_price * sell_sh
                    fee = calc_fee(proceeds, is_sell=True)
                    cash += proceeds - fee
                    part_cost = pos["cost_basis"] * (sell_sh / pos["shares"])
                    trades.append({
                        **pos["meta"],
                        "code": code,
                        "name": names.get(code, code),
                        "buy_date": pos["buy_date"],
                        "sell_date": today,
                        "buy_price": pos["buy_price"],
                        "sell_price": round(tp_price, 3),
                        "shares": sell_sh,
                        "pnl_yuan": round((proceeds - fee) - part_cost, 2),
                        "pnl_pct": round(((proceeds - fee) / part_cost - 1.0) * 100.0, 2),
                        "exit_reason": "第一止盈减半",
                        "hold_days": pos["hold_days"],
                    })
                    pos["shares"] -= sell_sh
                    pos["cost_basis"] -= part_cost
                    pos["tp1_done"] = True
                    # 锁利后把余仓止损上移到成本价（保本止损）
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                else:
                    # 熊市 1.5R 全出或只有 100 股时，达到第一止盈直接落袋
                    proceeds = tp_price * pos["shares"]
                    fee = calc_fee(proceeds, is_sell=True)
                    cash += proceeds - fee
                    trades.append({
                        **pos["meta"],
                        "code": code,
                        "name": names.get(code, code),
                        "buy_date": pos["buy_date"],
                        "sell_date": today,
                        "buy_price": pos["buy_price"],
                        "sell_price": round(tp_price, 3),
                        "shares": pos["shares"],
                        "pnl_yuan": round((proceeds - fee) - pos["cost_basis"], 2),
                        "pnl_pct": round(((proceeds - fee) / pos["cost_basis"] - 1.0) * 100.0, 2),
                        "exit_reason": "熊市第一止盈全出" if eff_tp_full else "第一止盈全出(1手)",
                        "hold_days": pos["hold_days"],
                    })
                    del positions[code]
                    continue

            # (c) 收盘跌破止损 / 移动止盈破线 / 条件式时间止损
            exit_reason = None
            if close_p <= pos["stop_loss"]:
                exit_reason = "保本止损" if (pos["tp1_done"] or pos["stop_loss"] >= pos["buy_price"]) else "收盘破止损"
            elif pos["tp1_done"] and ma_trail is not None and close_p < ma_trail:
                exit_reason = f"移动止盈破{eff_trail_ma.upper()}"
            elif pos["hold_days"] >= eff_hold_days:
                cur_pnl_pct = close_p / pos["buy_price"] - 1.0
                if profit_exempt_time and cur_pnl_pct >= profit_exempt_pct:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))
                    if pos["hold_days"] >= hard_max_hold_days:
                        exit_reason = f"满{hard_max_hold_days}日终极时间止盈"
                else:
                    exit_reason = f"满{eff_hold_days}日时间止盈/止损"

            if exit_reason:
                sell_p = close_p * (1.0 - slippage)
                proceeds = sell_p * pos["shares"]
                fee = calc_fee(proceeds, is_sell=True)
                cash += proceeds - fee
                trades.append({
                    **pos["meta"],
                    "code": code,
                    "name": names.get(code, code),
                    "buy_date": pos["buy_date"],
                    "sell_date": today,
                    "buy_price": pos["buy_price"],
                    "sell_price": round(sell_p, 3),
                    "shares": pos["shares"],
                    "pnl_yuan": round((proceeds - fee) - pos["cost_basis"], 2),
                    "pnl_pct": round(((proceeds - fee) / pos["cost_basis"] - 1.0) * 100.0, 2),
                    "exit_reason": exit_reason,
                    "hold_days": pos["hold_days"],
                })
                del positions[code]
                continue

            # (d) v3.3.0: 收盘浮盈达 1R 自动将止损位永久上移至保本线（只升不降）
            if be_trigger_r > 0 and pos.get("risk_dist", 0) > 0:
                if (close_p - pos["buy_price"]) / pos["risk_dist"] >= be_trigger_r:
                    pos["stop_loss"] = max(pos["stop_loss"], pos["buy_price"] * (1.0 + be_buffer_pct))

        # 2) 用昨日(T-1)收盘生成的 pending_signals 在今日(T)尝试低吸买入
        idx_row = idx_df.loc[today]
        idx_ok = True
        if use_index_gate and not np.isnan(idx_row.get(index_ma_col, np.nan)):
            # 昨日收盘大盘是否在均线上方（无未来函数：用昨日大盘）
            if i > 0:
                prev_idx = idx_df.loc[dates[i - 1]]
                if not np.isnan(prev_idx.get(index_ma_col, np.nan)):
                    idx_ok = float(prev_idx["close"]) >= float(prev_idx[index_ma_col])

        if idx_ok and pending_signals and len(positions) < eff_max_pos:
            # 估算当前总资产以决定单票仓位上限（三态倍率 + 谨慎月半仓 + 回撤熔断）
            mkt_val = sum(
                float(frames[c].loc[today, "close"]) * p["shares"]
                for c, p in positions.items()
                if today in frames[c].index
            )
            total_eq = cash + mkt_val
            peak_equity = max(peak_equity, total_eq)
            curr_dd_pct = (peak_equity - total_eq) / peak_equity * 100.0 if peak_equity > 0 else 0.0
            slot_budget = (total_eq / max(eff_max_pos, 1)) * eff_slot_mult
            if month in caution_months:
                slot_budget *= caution_mult
            if dd_throttle_pct > 0 and curr_dd_pct >= dd_throttle_pct:
                slot_budget *= 0.5

            for sig in pending_signals:
                if len(positions) >= eff_max_pos:
                    break
                code = sig["code"]
                if code in positions:
                    continue
                df = frames.get(code)
                if df is None or today not in df.index:
                    continue
                row = df.loc[today]
                open_p = float(row["open"])
                low_p = float(row["low"])
                prev_c = float(row["prev_close"]) if not np.isnan(row["prev_close"]) else sig["close"]

                # 跳过一字涨停或大幅低开直接破止损的票
                limit_up = prev_c * (1.195 if is_20cm(code) else 1.095)
                if open_p >= limit_up:
                    continue
                if open_p <= sig["stop_loss_ref"]:
                    continue

                # 必须今日最低价回踩到低吸区间上沿以下（且未盘中直接砸穿止损才买）
                if low_p <= sig["entry_high"]:
                    fill_p = min(open_p, sig["entry_high"]) * (1.0 + slippage)
                    if fill_p <= sig["stop_loss_ref"]:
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
                    actual_risk = max(fill_p - sig["stop_loss_ref"], fill_p * min_sl_pct)
                    eff_tp1 = sig["take_profit_1"]
                    if reanchor_to_fill:
                        eff_tp1 = round(max(fill_p + eff_tp_rr * actual_risk, fill_p * 1.05), 2)
                    positions[code] = {
                        "buy_date": today,
                        "buy_price": round(fill_p, 3),
                        "shares": shares,
                        "cost_basis": cost_amt + fee,
                        "stop_loss": sig["stop_loss_ref"],
                        "tp1": eff_tp1,
                        "risk_dist": actual_risk,
                        "tp1_done": False,
                        "hold_days": 0,
                        "meta": {
                            "signal_date": sig["signal_date"],
                            "rsi6": sig["rsi6"],
                            "amount_yi": sig["amount_yi"],
                            "vol_ratio_5d": sig["vol_ratio_5d"],
                            "dist_ma5_pct": sig["dist_ma5_pct"],
                        },
                    }

        # 3) 记录每日净值
        mkt_val = 0.0
        for c, p in positions.items():
            if today in frames[c].index:
                mkt_val += float(frames[c].loc[today, "close"]) * p["shares"]
            else:
                mkt_val += p["buy_price"] * p["shares"]
        eq_today = round(cash + mkt_val, 2)
        peak_equity = max(peak_equity, eq_today)
        equity_curve.append({"date": today, "equity": eq_today})

        # 4) 收盘后基于今日(T)已知数据筛选明日(T+1)候选池（严格无未来函数）
        _, _, _, _, next_tp_rr, _ = regime_params(curr_reg)
        scored: list[dict[str, Any]] = []
        for code, df in frames.items():
            if today not in df.index:
                continue
            row = df.loc[today]
            close = float(row["close"])
            ma5 = row["ma5"]
            ma10 = row["ma10"]
            ma20 = row["ma20"]
            ma60 = row["ma60"]
            ma60_prev10 = row["ma60_prev10"]
            rsi6 = row["rsi6"]
            pct = row["pct_chg"]
            amt_yi = row["amount_yi"]
            vol_ratio = row["vol_ratio_5d"]
            if any(np.isnan(x) for x in (ma5, ma10, ma20, rsi6, pct, amt_yi, vol_ratio)):
                continue

            if amt_yi < min_amount_yi:
                continue
            max_p = max_pct_20cm if is_20cm(code) else max_pct_10cm
            min_p = min_pct_20cm if is_20cm(code) else min_pct_10cm
            if not (min_p <= pct <= max_p):
                continue
            if require_pullback_day and pct > max_pullback_pct:
                continue
            if vol_ratio > max_vol_ratio_5d:
                continue
            if close < ma20 * min_ma20_ratio:
                continue
            if require_multi_ma and not (ma5 >= ma10 >= ma20):
                continue
            if require_stock_ma60 and (np.isnan(ma60) or close < ma60):
                continue
            if require_ma60_up and (np.isnan(ma60) or np.isnan(ma60_prev10) or ma60 <= ma60_prev10):
                continue
            if not (min_rsi6 <= rsi6 < max_rsi6):
                continue

            dist_ma5 = (close - ma5) / ma5 * 100.0
            dist_ma10 = (close - ma10) / ma10 * 100.0
            if dist_ma5 > max_dist_ma5_pct:
                continue

            score = 0
            if -2.0 <= dist_ma5 <= 3.5 or -2.0 <= dist_ma10 <= 3.0:
                score += 35
            elif close >= ma5:
                score += 15
            if ma5 >= ma10 >= ma20:
                score += 20
            else:
                score += 8
            if 0.7 <= vol_ratio <= 2.2:
                score += 15
            if amt_yi >= 10.0:
                score += 15
            elif amt_yi >= 5.0:
                score += 8

            ref_ma_high = max(ma5, ma10)
            ref_ma_low = min(ma5, ma10)
            entry_high = round(min(close, ref_ma_high * 1.01), 2)
            entry_low = round(min(entry_high * 0.985, ref_ma_low * 0.995), 2)
            entry_mid = (entry_low + entry_high) / 2.0
            atr14 = row.get("atr14", np.nan)
            if dyn_enabled and not np.isnan(atr14) and float(atr14) > 0:
                is20 = is_20cm(code)
                k_atr = sl_atr_20cm if is20 else sl_atr_10cm
                max_sl = max_sl_pct_20cm if is20 else max_sl_pct_10cm
                raw_sl = entry_mid - k_atr * float(atr14)
                stop_loss_ref = round(min(entry_mid * (1.0 - min_sl_pct), max(raw_sl, entry_mid * (1.0 - max_sl))), 2)
            else:
                stop_loss_ref = round(min(ma20 * stop_ma20_mult, entry_low * stop_entry_mult), 2)
            risk_dist = max(entry_mid - stop_loss_ref, entry_mid * min_sl_pct)
            tp1 = round(max(entry_mid + next_tp_rr * risk_dist, close * 1.05), 2)

            scored.append({
                "signal_date": today,
                "code": code,
                "score": score,
                "close": close,
                "amount_yi": round(float(amt_yi), 2),
                "rsi6": round(float(rsi6), 1),
                "vol_ratio_5d": round(float(vol_ratio), 2),
                "dist_ma5_pct": round(float(dist_ma5), 2),
                "entry_low": entry_low,
                "entry_high": entry_high,
                "stop_loss_ref": stop_loss_ref,
                "take_profit_1": tp1,
            })

        scored.sort(key=lambda x: (x["score"], x["amount_yi"]), reverse=True)
        pending_signals = scored[: int(cfg.get("candidate_limit", 8))]

    # 汇总统计
    final_equity = equity_curve[-1]["equity"] if equity_curve else initial_capital
    total_return_pct = round((final_equity / initial_capital - 1.0) * 100.0, 2)

    peak = initial_capital
    max_dd = 0.0
    for pt in equity_curve:
        eq = pt["equity"]
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

    # 基准上证指数同期涨幅
    idx_ret = round(
        (float(idx_df.loc[dates[-1], "close"]) / float(idx_df.loc[dates[0], "close"]) - 1.0) * 100.0,
        2,
    )

    n_trades = len(trades)
    wins = [t for t in trades if t["pnl_yuan"] > 0]
    losses = [t for t in trades if t["pnl_yuan"] <= 0]
    win_rate = round(len(wins) / n_trades * 100.0, 1) if n_trades else 0.0
    avg_win = round(sum(t["pnl_pct"] for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(t["pnl_pct"] for t in losses) / len(losses), 2) if losses else 0.0
    gross_profit = sum(t["pnl_yuan"] for t in wins)
    gross_loss = abs(sum(t["pnl_yuan"] for t in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else 99.0

    # 按退出原因统计
    by_exit: dict[str, int] = {}
    for t in trades:
        r = t["exit_reason"]
        by_exit[r] = by_exit.get(r, 0) + 1

    return {
        "period": f"{dates[0]} ~ {dates[-1]}",
        "trading_days": len(dates),
        "initial_capital": initial_capital,
        "final_equity": final_equity,
        "net_profit_yuan": round(final_equity - initial_capital, 2),
        "total_return_pct": total_return_pct,
        "benchmark_sh_pct": idx_ret,
        "alpha_pct": round(total_return_pct - idx_ret, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "total_trades": n_trades,
        "win_rate_pct": win_rate,
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "profit_factor": profit_factor,
        "by_exit": by_exit,
        "regime_days": regime_days,
        "trades": trades,
    }


def print_summary(label: str, res: dict[str, Any]) -> None:
    print(f"\n=== {label} ({res['period']}, {res['trading_days']}交易日) ===")
    print(
        f"本金: {res['initial_capital']:.0f} -> 终值: {res['final_equity']:.2f} "
        f"(净盈亏 {res['net_profit_yuan']:+.2f}元 / {res['total_return_pct']:+.2f}%)"
    )
    print(
        f"同期上证: {res['benchmark_sh_pct']:+.2f}% | 超额Alpha: {res['alpha_pct']:+.2f}% | "
        f"最大回撤: -{res['max_drawdown_pct']:.2f}%"
    )
    print(
        f"总成交笔数: {res['total_trades']} | 胜率: {res['win_rate_pct']}% | "
        f"均盈: {res['avg_win_pct']:+.2f}% / 均亏: {res['avg_loss_pct']:+.2f}% | "
        f"盈亏比(PF): {res['profit_factor']}"
    )
    rd = res.get("regime_days") or {}
    if rd:
        print(f"体制分布: 牛市 {rd.get('bull', 0)}天 / 震荡 {rd.get('osc', 0)}天 / 熊市 {rd.get('bear', 0)}天")
    print(f"退出分布: {res['by_exit']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="2026 A股主线趋势低吸策略回测引擎")
    parser.add_argument("--refresh", action="store_true", help="强制重新拉取 2026 日K缓存")
    parser.add_argument("--capital", type=float, default=50000.0, help="初始本金（元）")
    args = parser.parse_args()

    cache = load_or_fetch_cache(force_refresh=args.refresh)
    idx_df, frames, names = prepare_frames(cache)
    print(f"[数据] 有效股票数: {len(frames)} | 上证指数交易日: {len(idx_df)}")

    params_path = BASE_DIR / "strategy_params.json"
    base_cfg = json.loads(params_path.read_text(encoding="utf-8")) if params_path.exists() else {}

    res_all = run_backtest(idx_df, frames, names, base_cfg, "2026-01-01", "2026-12-01", args.capital)
    res_is = run_backtest(idx_df, frames, names, base_cfg, "2026-01-01", "2026-08-31", args.capital)
    res_oos = run_backtest(idx_df, frames, names, base_cfg, "2026-09-01", "2026-12-01", args.capital)

    ver = base_cfg.get("version", "3.3.0")
    print_summary(f"v{ver} · 2026 全年", res_all)
    print_summary(f"v{ver} · 样本内 (1~8月)", res_is)
    print_summary(f"v{ver} · 样本外 (9~12月)", res_oos)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
