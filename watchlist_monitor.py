#!/usr/bin/env python3
"""东方财富本地自选股只读加载 + Muse·回澜 v4.0.1 自动监控扫描模块。

设计原则：
1. 仅使用 SQLite 只读模式 (?mode=ro) 读取东方财富本地 self_stock.db，不修改源数据；
2. 行情与前复权 K 线统一复用腾讯源（免东财 push2 限流封 IP）；
3. 严格读取 strategy_params.json 中的 Muse·回澜 v4.0.1 参数（Stage-2 多头 + 阴线回踩 + RSI6 + 缩量 + 分板 ATR 动态止损）；
4. 若未显式启用并指定数据库，优雅降级返回 enabled=False，绝不影响主流程。
"""

from __future__ import annotations

import math
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from eastmoney_signals import screen_eastmoney_pool


def resolve_eastmoney_db_path(config: dict[str, Any] | None = None) -> Path | None:
    """Only use the database the user explicitly selected. Never scan account folders."""
    wcfg = (config or {}).get("eastmoney_watchlist") or {}
    if wcfg.get("enabled") is not True:
        return None
    raw_path = str(wcfg.get("db_path") or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    return path if path.is_file() else None


def load_eastmoney_watchlist_codes(
    db_path: Path,
    allowed_prefixes: tuple[str, ...] = ("00", "30", "60"),
) -> dict[str, Any]:
    """只读解析东方财富 self_stock.db，返回可交易 A 股代码及其所属自定义分组列表。"""
    out: dict[str, Any] = {
        "group_count": 0,
        "code_groups": {},  # code -> list[group_name]
        "error": None,
    }
    if not db_path.exists():
        out["error"] = "自选库不存在"
        return out

    conn = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT group_name, group_type, stock_code_arr FROM selfstock ORDER BY rowid"
        ).fetchall()
        code_groups: dict[str, list[str]] = {}
        non_empty_groups = 0
        for gname, gtype, codes_str in rows:
            gname_s = str(gname or "").strip()
            codes = [c.strip() for c in str(codes_str or "").split(",") if c.strip()]
            if not codes:
                continue
            non_empty_groups += 1
            for secid in codes:
                if "." not in secid:
                    continue
                mkt, code = secid.split(".", 1)
                if mkt not in ("0", "1"):
                    continue
                code6 = code.strip().zfill(6)
                if not code6.isdigit() or not code6.startswith(allowed_prefixes):
                    continue
                glist = code_groups.setdefault(code6, [])
                if gname_s and gname_s not in ("自选股", "持仓股") and gname_s not in glist:
                    glist.append(gname_s)
        out["group_count"] = non_empty_groups
        out["code_groups"] = code_groups
    except Exception as exc:
        out["error"] = f"读取东方财富自选库失败: {type(exc).__name__}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


def scan_eastmoney_watchlist_v4(
    config: dict[str, Any],
    trade_date: str,
    params: dict[str, Any],
    strategy: dict[str, Any] | None,
    holdings_cfg: list[dict[str, Any]],
    fetch_quotes_fn: Callable[[list[str]], dict[str, dict[str, Any]]],
    fetch_kline_fn: Callable[[str, int], pd.DataFrame | None],
    to_tx_symbol_fn: Callable[[str], str],
    seasonal_profile: dict[str, Any] | None = None,
    trade_plan_fn: Callable[..., dict[str, Any]] | None = None,
    mainline_candidate_codes: set[str] | None = None,
) -> dict[str, Any]:
    """用 Muse·回澜 v4.0.1 规则全量扫描东方财富本地自选股，输出买点信号与 Stage-2 蓄势监控池。"""
    wcfg = (config or {}).get("eastmoney_watchlist") or {}
    if wcfg.get("enabled") is not True:
        return {"enabled": False, "reason": "config disabled"}

    db_path = resolve_eastmoney_db_path(config)
    if db_path is None:
        return {"enabled": False, "reason": "eastmoney self_stock.db not found"}

    prefixes = tuple(str(p) for p in (params.get("allowed_code_prefixes") or ["00", "30", "60"]))
    loaded = load_eastmoney_watchlist_codes(db_path, allowed_prefixes=prefixes)
    if loaded.get("error"):
        return {
            "enabled": True,
            "total_watchlist_codes": 0,
            "active_scanned_count": 0,
            "buy_signals": [],
            "stage2_watch": [],
            "errors": [loaded["error"]],
        }

    code_groups: dict[str, list[str]] = loaded["code_groups"]
    all_codes = sorted(code_groups.keys())
    held_codes = {str(h.get("code", "")).zfill(6) for h in (holdings_cfg or []) if h.get("code")}

    min_amount_yi = float(params.get("min_amount_yi", 3.0))
    max_rsi6 = float(params.get("max_rsi6", 58.0))
    max_vol_ratio_5d = float(params.get("max_vol_ratio_5d", 1.8))
    max_dist_ma5_pct = float(params.get("max_dist_ma5_pct", 2.5))
    min_ma20_ratio = float(params.get("min_ma20_ratio", 0.99))
    max_pullback_pct = float(params.get("max_pullback_pct", 0.0))
    min_pct_10cm = float(params.get("min_pct_10cm", -3.5))
    min_pct_20cm = float(params.get("min_pct_20cm", -4.5))
    require_multi_ma = bool(params.get("require_multi_ma", True))
    require_stock_ma60 = bool(params.get("require_stock_ma60", True))
    require_ma60_up = bool(params.get("require_ma60_up", True))
    require_pullback_day = bool(params.get("require_pullback_day", True))
    dcfg = params.get("dynamic_exit") or {}
    reg_info = (strategy or {}).get("market_regime_info") or {}
    rr_ratio = float(reg_info.get("tp_rr") or 2.0)

    # 1. 批量拉取腾讯实时/盘后行情，前置过滤 ST/退市 与 成交额 < min_amount_yi
    quotes: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    batch_size = 60
    for i in range(0, len(all_codes), batch_size):
        syms = [to_tx_symbol_fn(c) for c in all_codes[i:i + batch_size]]
        try:
            q_part = fetch_quotes_fn(syms) or {}
            quotes.update(q_part)
        except Exception as exc:
            errors.append(f"自选批量行情拉取失败(批次{i // batch_size + 1}): {type(exc).__name__}")

    active_cands: list[dict[str, Any]] = []
    for code in all_codes:
        sym = to_tx_symbol_fn(code)
        q = quotes.get(sym) or {}
        name = str(q.get("name") or "").strip()
        if not name or any(bad in name.upper() for bad in ("ST", "退")):
            continue
        try:
            amt_yi = float(q.get("amount_yi") or 0.0)
        except Exception:
            amt_yi = 0.0
        if amt_yi < min_amount_yi:
            continue
        active_cands.append({
            "code": code,
            "name": name,
            "amount_yi": round(amt_yi, 2),
            "groups": code_groups.get(code) or [],
            "is_held": code in held_codes,
        })

    # 2. 并发拉取腾讯 85 日前复权 K 线并执行 v4.0.1 严格筛选
    kline_map: dict[str, pd.DataFrame | None] = {}
    max_workers = int(wcfg.get("max_workers") or 10)
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_kline_fn, c["code"], 85): c["code"] for c in active_cands}
        for fut, code_k in futs.items():
            try:
                kline_map[code_k] = fut.result()
            except Exception:
                kline_map[code_k] = None

    seasonal_kws = [str(k).upper() for k in ((seasonal_profile or {}).get("keywords") or [])]
    buy_signals: list[dict[str, Any]] = []
    stage2_watch: list[dict[str, Any]] = []

    for c in active_cands:
        df = kline_map.get(c["code"])
        if df is None or len(df) < 70:
            continue
        closes = df["close"].astype(float)
        vols = df["volume"].astype(float)
        highs = df["high"].astype(float)
        lows = df["low"].astype(float)
        close = float(closes.iloc[-1])
        prev_c = float(closes.iloc[-2])
        if close <= 0 or prev_c <= 0:
            continue
        pct = round((close - prev_c) / prev_c * 100.0, 2)
        ma5 = float(closes.tail(5).mean())
        ma10 = float(closes.tail(10).mean())
        ma20 = float(closes.tail(20).mean())
        ma60_s = closes.rolling(60).mean()
        ma60 = float(ma60_s.iloc[-1]) if not np.isnan(ma60_s.iloc[-1]) else None
        ma60_p10 = float(ma60_s.iloc[-11]) if not np.isnan(ma60_s.iloc[-11]) else None
        ma60_up = bool(ma60 is not None and ma60_p10 is not None and ma60 > ma60_p10)

        # Stage-2 中长期多头结构检查
        if close < ma20 * min_ma20_ratio:
            continue
        if require_multi_ma and not (ma5 >= ma10 >= ma20):
            continue
        if require_stock_ma60 and (ma60 is None or close < ma60):
            continue
        if require_ma60_up and not ma60_up:
            continue

        # ATR14 与分板动态交易计划（优先复用主引擎 compute_dynamic_trade_plan 保证 100% 口径一致）
        prev_c_s = closes.shift(1)
        tr_s = pd.concat([(highs - lows), (highs - prev_c_s).abs(), (lows - prev_c_s).abs()], axis=1).max(axis=1)
        atr_val = float(tr_s.rolling(14).mean().iloc[-1])
        is_20 = c["code"].startswith("30")
        if trade_plan_fn is not None:
            plan = trade_plan_fn(
                code=c["code"],
                close=close,
                ma5=ma5,
                ma10=ma10,
                ma20=ma20,
                atr14=atr_val if (not np.isnan(atr_val) and atr_val > 0) else None,
                regime_info=reg_info,
                params=params,
                is_caution_month=bool((seasonal_profile or {}).get("is_caution_month", False)),
                env_grade=str((strategy or {}).get("env_grade") or "结构震荡"),
                index_ma10_ok=(strategy or {}).get("index_ma10_ok", True),
            )
            entry_zone = str(plan.get("entry_zone") or "")
            sl_price = float(plan.get("stop_loss_ref") or round(close * 0.95, 2))
            sl_pct_disp = float(plan.get("risk_pct") or 5.0)
            be_price = float(plan.get("breakeven_trigger") or round(close * 1.05, 2))
            tp1_price = float(plan.get("take_profit_1") or round(close * 1.10, 2))
            eff_rr = float(plan.get("rr_ratio") or rr_ratio)
            order_hint = str(plan.get("order_hint") or plan.get("max_pos_hint") or "")
        else:
            sl_mult = float(dcfg.get("sl_atr_20cm", 2.0) if is_20 else dcfg.get("sl_atr_10cm", 1.5))
            min_sl = float(dcfg.get("min_sl_pct", 0.03))
            max_sl = float(dcfg.get("max_sl_pct_20cm", 0.12) if is_20 else dcfg.get("max_sl_pct_10cm", 0.09))
            raw_sl_pct = (sl_mult * atr_val) / close if (atr_val > 0 and close > 0) else 0.05
            sl_pct = min(max(raw_sl_pct, min_sl), max_sl)
            entry_high = round(min(close, max(ma5, ma10) * 1.01), 2)
            entry_low = round(min(entry_high * 0.985, min(ma5, ma10) * 0.995), 2)
            entry_zone = f"{entry_low:.2f} ~ {entry_high:.2f}"
            sl_price = round(close * (1.0 - sl_pct), 2)
            sl_pct_disp = round(sl_pct * 100.0, 1)
            be_price = round(close * (1.0 + sl_pct), 2)
            tp1_price = round(close * (1.0 + sl_pct * rr_ratio), 2)
            eff_rr = rr_ratio
            order_hint = ""

        # RSI6、5日量比、MA5乖离
        delta = closes.diff()
        gain = delta.clip(lower=0.0).rolling(6).mean()
        loss = (-delta.clip(upper=0.0)).rolling(6).mean()
        rs6 = gain.iloc[-1] / loss.iloc[-1] if (loss.iloc[-1] and loss.iloc[-1] > 0) else 99.0
        rsi6 = round(100.0 - 100.0 / (1.0 + rs6), 1)
        prev5_vol = float(vols.iloc[-6:-1].mean())
        vol_ratio = round(float(vols.iloc[-1]) / prev5_vol, 2) if prev5_vol > 0 else 1.0
        dist_ma5 = round((close - ma5) / ma5 * 100.0, 2)
        base_20 = float(closes.iloc[-21]) if len(closes) >= 21 else float(closes.iloc[0])
        mom20_pct = round((close / base_20 - 1.0) * 100.0, 2) if base_20 > 0 else 0.0

        min_pct = min_pct_20cm if is_20 else min_pct_10cm
        missing: list[str] = []
        if require_pullback_day and not (min_pct <= pct <= max_pullback_pct):
            missing.append(f"涨跌{pct:+.1f}%非回踩")
        if rsi6 >= max_rsi6:
            missing.append(f"RSI6={rsi6}≥{int(max_rsi6)}")
        if vol_ratio > max_vol_ratio_5d:
            missing.append(f"放量{vol_ratio}x")
        if dist_ma5 > max_dist_ma5_pct:
            missing.append(f"乖离+{dist_ma5}%")

        hay = f"{c['name']} {' '.join(c['groups'])}".upper()
        seasonal_hit = any(kw in hay for kw in seasonal_kws) if seasonal_kws else False
        # 综合蓄势强度分：一步之遥优先 + 20日动量趋势 + 当月主线(+6) + 容量流动性 - 极端超买惩罚
        near_bonus = 20.0 if len(missing) == 1 else (8.0 if len(missing) == 2 else 0.0)
        mom_score = min(max(mom20_pct, -5.0), 35.0)
        theme_score = float(params.get("seasonal_theme_bonus", 6.0)) if seasonal_hit else 0.0
        liq_score = min(math.log10(max(c["amount_yi"], 1.0)) * 5.0, 10.0)
        overheat_pen = -12.0 if rsi6 >= 80.0 else 0.0
        strength_score = round(near_bonus + mom_score + theme_score + liq_score + overheat_pen, 1)

        is_resonance = bool(mainline_candidate_codes and c["code"] in mainline_candidate_codes)
        item = {
            "code": c["code"],
            "name": c["name"],
            "groups": c["groups"],
            "is_held": c["is_held"],
            "is_resonance": is_resonance,
            "close": round(close, 2),
            "pct_chg": pct,
            "amount_yi": c["amount_yi"],
            "ma5": round(ma5, 2),
            "ma10": round(ma10, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2) if ma60 is not None else None,
            "rsi6": rsi6,
            "vol_ratio": vol_ratio,
            "dist_ma5_pct": dist_ma5,
            "mom20_pct": mom20_pct,
            "strength_score": strength_score,
            "entry_zone": entry_zone,
            "order_hint": order_hint,
            "stop_loss_ref": sl_price,
            "sl_pct": sl_pct_disp,
            "breakeven_trigger": be_price,
            "take_profit_1": tp1_price,
            "rr_ratio": eff_rr,
            "seasonal_hit": seasonal_hit,
            "missing": missing,
        }

        if not missing:
            buy_signals.append(item)
        else:
            stage2_watch.append(item)

    buy_signals.sort(key=lambda x: (x["is_resonance"], x["seasonal_hit"], x["mom20_pct"], x["amount_yi"]), reverse=True)
    stage2_watch.sort(key=lambda x: (x["strength_score"], x["mom20_pct"], x["amount_yi"]), reverse=True)

    max_watch_show = int(wcfg.get("max_stage2_display") or 5)
    return {
        "enabled": True,
        "version": str(params.get("version") or "4.0.1"),
        "group_count": loaded["group_count"],
        "total_watchlist_codes": len(all_codes),
        "active_scanned_count": len(active_cands),
        "buy_signals": buy_signals,
        "stage2_total_count": len(stage2_watch),
        "stage2_watch": stage2_watch[:max_watch_show],
        "eastmoney_picks": screen_eastmoney_pool(kline_map, {c["code"]: c for c in active_cands}, limit=12),
        "errors": errors,
    }
