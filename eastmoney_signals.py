"""
东方财富经典版「3+1 全能公式」Python 镜像计算引擎（只读辅助信号，不改变 v4.0 核心决策）。
包含：
1. 全能趋势买卖主图：生命线(EMA10)、牛熊线(EMA30)、压力轨/支撑轨(20日布林)、低吸/启动/减仓
2. 量价动能共振副图：4色MACD动能状态、共振买/转弱
3. 全能趋势启动选股(精选版)：回踩反包 / 20日新高突破
"""
from __future__ import annotations

from typing import Any

import pandas as pd


def compute_eastmoney_kline_signals(
    df: pd.DataFrame | None,
    amount_yi: float | None = None,
) -> dict[str, Any]:
    """基于前复权日K DataFrame 计算东方财富主副图与选股信号。"""
    if df is None or len(df) < 35:
        return {}

    work = df.copy()
    for col in ("open", "close", "high", "low", "volume"):
        if col not in work.columns:
            return {}
        work[col] = pd.to_numeric(work[col], errors="coerce")

    if work["close"].isna().iloc[-1]:
        return {}

    c = work["close"]
    o = work["open"]
    h = work["high"]
    l = work["low"]
    v = work["volume"].fillna(0.0)

    ema5 = c.ewm(span=5, adjust=False).mean()
    ema10 = c.ewm(span=10, adjust=False).mean()
    ema30 = c.ewm(span=30, adjust=False).mean()
    ema60 = c.ewm(span=60, adjust=False).mean() if len(work) >= 60 else ema30

    mid20 = c.rolling(20).mean()
    std20 = c.rolling(20).std()
    upper20 = mid20 + 2.0 * std20
    lower20 = mid20 - 2.0 * std20

    vma5 = v.rolling(5).mean()
    vma20 = v.rolling(20).mean()

    dif = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    macd = (dif - dea) * 2.0

    # 当日与前两日标量
    c0, o0, h0, l0, v0 = float(c.iloc[-1]), float(o.iloc[-1]), float(h.iloc[-1]), float(l.iloc[-1]), float(v.iloc[-1])
    c1 = float(c.iloc[-2])
    l1 = float(l.iloc[-2])
    v1 = float(v.iloc[-2])

    e5_0 = float(ema5.iloc[-1])
    e10_0, e10_1 = float(ema10.iloc[-1]), float(ema10.iloc[-2])
    e30_0, e30_1 = float(ema30.iloc[-1]), float(ema30.iloc[-2])
    e60_0 = float(ema60.iloc[-1])

    up_0 = float(upper20.iloc[-1]) if pd.notna(upper20.iloc[-1]) else c0
    lo_0 = float(lower20.iloc[-1]) if pd.notna(lower20.iloc[-1]) else c0
    vm5_0 = float(vma5.iloc[-1]) if pd.notna(vma5.iloc[-1]) and float(vma5.iloc[-1]) > 0 else v0
    vm20_0 = float(vma20.iloc[-1]) if pd.notna(vma20.iloc[-1]) and float(vma20.iloc[-1]) > 0 else v0

    dif0, dif1 = float(dif.iloc[-1]), float(dif.iloc[-2])
    dea0, dea1 = float(dea.iloc[-1]), float(dea.iloc[-2])
    m0, m1 = float(macd.iloc[-1]), float(macd.iloc[-2])
    m2 = float(macd.iloc[-3]) if len(macd) >= 3 else m1

    hhv10_prev = float(c.iloc[-11:-1].max()) if len(c) >= 11 else c1
    hhv20_prev = float(c.iloc[-21:-1].max()) if len(c) >= 21 else hhv10_prev
    zf = (c0 - c1) / max(c1, 0.01)

    # 1. 主图趋势与信号
    is_bull_line = (e10_0 >= e30_0) and (e10_0 >= e10_1)
    trend_up = (e10_0 >= e30_0) and (e30_0 >= e30_1)
    big_vol = v0 > vm5_0 * 1.5

    qd_raw = trend_up and (c0 > hhv10_prev) and big_vol and (c0 > o0) and (zf < 0.095)
    dx_raw = (
        trend_up
        and (l0 <= e10_0 * 1.015)
        and (c0 >= e10_0)
        and (c0 > o0)
        and (c1 <= e10_1 * 1.03)
        and (not qd_raw)
    )
    jc_raw = ((c1 >= e10_1) and (c0 < e10_0)) or (
        (h0 > up_0) and (c0 < o0) and ((h0 - c0) > (c0 - l0) * 1.5)
    )

    main_signals: list[str] = []
    if qd_raw:
        main_signals.append("启动")
    if dx_raw:
        main_signals.append("低吸")
    if jc_raw:
        main_signals.append("减仓")

    # 2. 副图动能状态与信号
    if m0 >= 0:
        hist_state = "红柱加速" if m0 >= m1 else "黄柱减弱"
    else:
        hist_state = "绿柱下杀" if m0 <= m1 else "青柱止跌"

    vol_up = (v0 > vm5_0 * 1.3) and (v0 > vm20_0 * 1.2)
    gz_raw = (
        ((dif1 <= dea1 and dif0 > dea0) or (dif0 > 0 and m0 > 0 and m0 > m1 and m1 <= m2))
        and vol_up
        and (c0 > o0)
    )
    risk_raw = (dif1 >= dea1 and dif0 < dea0) and (dif0 > 0)

    sub_signals: list[str] = []
    if gz_raw:
        sub_signals.append("共振买")
    if risk_raw:
        sub_signals.append("转弱")

    # 3. 条件选股(精选版)
    if amount_yi is None and "amount" in work.columns and pd.notna(work["amount"].iloc[-1]):
        amount_yi = float(work["amount"].iloc[-1]) / 1e8
    amt_ok = True if amount_yi is None else (amount_yi > 1.5)
    base_ok = (
        amt_ok
        and (v0 > 0)
        and (c0 > 5.0)
        and (0.015 < zf < 0.075)
        and (c0 > o0)
        and ((h0 - c0) < (c0 - o0) * 0.8)
    )
    strict_trend = (
        (e5_0 >= e10_0 >= e30_0)
        and (e30_0 > e30_1)
        and (c0 > e60_0)
        and (dif0 > 0)
        and (dif0 > dea0)
    )
    scr_dx = (
        (l0 <= e10_0 * 1.008)
        and (c0 > e10_0)
        and (l1 <= e10_1 * 1.02)
        and (v0 > v1 * 1.2)
        and (v0 > vm5_0 * 1.1)
    )
    scr_qd = (
        (c0 > hhv20_prev)
        and (v0 > vm5_0 * 1.8)
        and (v0 > vm20_0 * 1.5)
        and (v0 > v1 * 1.4)
        and ((dif0 - dea0) > (dif1 - dea1))
    )
    screener_hit = bool(base_ok and strict_trend and (scr_dx or scr_qd))
    screener_type = "20日突破" if (screener_hit and scr_qd) else ("回踩反包" if screener_hit else "")

    dist_upper_pct = round((up_0 - c0) / max(c0, 0.01) * 100.0, 1)
    dist_ema10_pct = round((c0 - e10_0) / max(e10_0, 0.01) * 100.0, 1)
    trend_state = "红线多头" if is_bull_line else "绿线空头"

    sig_all = main_signals + sub_signals
    sig_str = " · ".join(sig_all) if sig_all else hist_state
    summary_tag = f"{trend_state} | 生命线{e10_0:.2f} / 压力轨{up_0:.2f}(距{dist_upper_pct:+.1f}%) | {sig_str}"

    return {
        "ema10": round(e10_0, 2),
        "ema30": round(e30_0, 2),
        "upper_band": round(up_0, 2),
        "lower_band": round(lo_0, 2),
        "dist_upper_pct": dist_upper_pct,
        "dist_ema10_pct": dist_ema10_pct,
        "trend_state": trend_state,
        "is_bull_line": bool(is_bull_line),
        "hist_state": hist_state,
        "main_signals": main_signals,
        "sub_signals": sub_signals,
        "screener_hit": screener_hit,
        "screener_type": screener_type,
        "summary_tag": summary_tag,
    }


def score_eastmoney_pick(
    sig: dict[str, Any],
    pct_chg: float = 0.0,
    amount_yi: float = 0.0,
) -> tuple[float, bool, str]:
    """用公式 2/3（主副图指标）对公式 4 选出的标的做二次打分与风控过滤。"""
    if not sig:
        return 0.0, False, "指标缺失"
    main_sigs = sig.get("main_signals") or []
    sub_sigs = sig.get("sub_signals") or []
    if "减仓" in main_sigs:
        return 0.0, False, "主图出减仓"
    if "转弱" in sub_sigs:
        return 0.0, False, "副图转弱"
    dist_up = float(sig.get("dist_upper_pct") or 0.0)
    if dist_up <= 1.0:
        return 0.0, False, f"临近压力轨({dist_up:+.1f}%)"

    score = 50.0
    reasons: list[str] = []
    if "共振买" in sub_sigs:
        score += 30.0
        reasons.append("共振买")
    if sig.get("screener_type") == "20日突破":
        score += 20.0
        reasons.append("20日突破")
    elif sig.get("screener_type") == "回踩反包":
        score += 15.0
        reasons.append("回踩反包")
    if "低吸" in main_sigs:
        score += 10.0
        reasons.append("低吸")
    if sig.get("hist_state") == "红柱加速":
        score += 10.0
        reasons.append("红柱加速")
    score += min(max(float(amount_yi), 0.0), 30.0) * 0.5
    if 1.5 <= float(pct_chg) <= 6.5:
        score += 5.0
    return round(score, 2), True, " · ".join(reasons) if reasons else "多头趋势"


def screen_eastmoney_pool(
    kline_map: dict[str, pd.DataFrame | None],
    meta_map: dict[str, dict[str, Any]],
    limit: int = 12,
) -> list[dict[str, Any]]:
    """复用活跃股池 K 线，运行东方财富「全能趋势启动选股(精选版)+主副图二次打分」。"""
    hits: list[dict[str, Any]] = []
    for code, df in kline_map.items():
        if df is None or len(df) < 35:
            continue
        meta = meta_map.get(code) or {}
        amt_yi = meta.get("amount_yi")
        sig = compute_eastmoney_kline_signals(df, amount_yi=amt_yi)
        if not sig.get("screener_hit"):
            continue
        c = df["close"].astype(float)
        h = df["high"].astype(float)
        l = df["low"].astype(float)
        v = df["volume"].astype(float)
        c0 = float(c.iloc[-1])
        c1 = float(c.iloc[-2])
        pct = meta.get("pct_chg")
        if pct is None:
            pct = round((c0 - c1) / max(c1, 0.01) * 100.0, 2)
        amt_val = round(float(amt_yi), 2) if amt_yi is not None else 0.0
        sc, passed_ind, filter_reason = score_eastmoney_pick(sig, float(pct), amt_val)

        # 计算ATR14与短均线，供模拟盘生成动态挂单价位
        prev_c = c.shift(1)
        tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
        atr14 = float(tr.rolling(14).mean().iloc[-1]) if len(df) >= 15 else round(c0 * 0.03, 2)
        ma5 = float(c.tail(5).mean())
        ma10 = float(c.tail(10).mean())
        ma20 = float(c.tail(20).mean())
        vma5_prev = float(v.iloc[-6:-1].mean()) if len(v) >= 6 else float(v.mean())
        vol_ratio = round(float(v.iloc[-1]) / max(vma5_prev, 1.0), 2)

        hits.append({
            "code": code,
            "name": str(meta.get("name") or code),
            "board": str(meta.get("board") or ""),
            "close": round(c0, 2),
            "pct_chg": round(float(pct), 2),
            "amount_yi": amt_val,
            "screener_type": sig["screener_type"],
            "ema10": sig["ema10"],
            "ema30": sig["ema30"],
            "upper_band": sig["upper_band"],
            "lower_band": sig["lower_band"],
            "dist_upper_pct": sig["dist_upper_pct"],
            "main_signals": sig["main_signals"],
            "sub_signals": sig["sub_signals"],
            "hist_state": sig["hist_state"],
            "score": sc,
            "passed_indicator_filter": passed_ind,
            "filter_reason": filter_reason,
            "atr14": round(atr14, 2),
            "ma5": round(ma5, 2),
            "ma10": round(ma10, 2),
            "ma20": round(ma20, 2),
            "vol_ratio_5d": vol_ratio,
        })
    hits.sort(
        key=lambda x: (x["passed_indicator_filter"], x["score"], x["screener_type"] == "20日突破", x["amount_yi"]),
        reverse=True,
    )
    return hits[:limit]
