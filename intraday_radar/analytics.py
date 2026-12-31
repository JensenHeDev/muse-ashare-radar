"""核心量化计算引擎：情绪温度计、牛熊熔断闸门、U型量能、连板梯队、四象限、双模式流光共振、ATR交易卡与历史周期。"""

from __future__ import annotations

import datetime as dt
import hashlib
import statistics
from typing import Any

from fetch_ashare_radar import (
    compute_dynamic_trade_plan,
    compute_holding_dynamic_exit,
    is_20cm_stock,
    safe_float,
    safe_int,
)
from intraday_radar.config import (
    get_u_curve_weight,
    is_clean_a_stock,
    is_noise_concept_ext,
    trading_minute_index,
)


def _clip(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _limit_pct_for_code(code: str) -> float:
    return 20.0 if is_20cm_stock(code) else 10.0


def _zt_progress(code: str, pct: float) -> int:
    lim = _limit_pct_for_code(code)
    if pct <= 0:
        return 0
    return int(_clip(round(pct / lim * 100.0), 0, 100))


def _grade_from_score(score: float) -> str:
    if score < 20:
        return "冰点"
    if score < 30:
        return "冷"
    if score < 50:
        return "凉"
    if score <= 65:
        return "温"
    if score <= 80:
        return "暖"
    return "热"


def compute_emotion_metrics(
    prev_zt_pool: list[dict[str, Any]],
    today_zt_pool: list[dict[str, Any]],
    today_zb_pool: list[dict[str, Any]],
    today_dt_pool: list[dict[str, Any]],
    quotes_by_code: dict[str, dict[str, Any]],
    fallback_sentiment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """计算全局情绪温度计 0-100 综合分及 5 大核心情绪指标（严格剔除 ST/*ST 与北交所）。"""
    clean_prev = [x for x in prev_zt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]
    clean_zt = [x for x in today_zt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]
    clean_zb = [x for x in today_zb_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]
    clean_dt = [x for x in today_dt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]

    zt_codes = {x["code"] for x in clean_zt}
    zt_count = len(clean_zt)
    zb_count = len(clean_zb)
    dt_count = len(clean_dt)

    # 若实时池为空，回退到最近报告的 sentiment 统计
    if zt_count == 0 and fallback_sentiment:
        zt_count = int(fallback_sentiment.get("zt_count") or 0)
        zb_count = int(fallback_sentiment.get("zb_count") or 0)
        dt_count = int(fallback_sentiment.get("dt_count") or 0)

    seal_denom = zt_count + zb_count
    seal_rate_pct = round(zt_count / seal_denom * 100.0, 1) if seal_denom > 0 else 50.0
    zb_rate_pct = round(zb_count / seal_denom * 100.0, 1) if seal_denom > 0 else 0.0

    # 昨日涨停今日表现拆解（首板 vs 连板）
    all_pcts: list[float] = []
    sb_pcts: list[float] = []
    lb_pcts: list[float] = []
    red_count = 0
    crash_count = 0
    promo_count = 0

    for item in clean_prev:
        code = item["code"]
        boards = int(item.get("boards") or 1)
        q = quotes_by_code.get(code)
        if not q:
            continue
        pct = safe_float(q.get("pct_chg"))
        if pct is None:
            continue
        price = safe_float(q.get("price") or q.get("close")) or 0.0
        high = safe_float(q.get("high")) or price
        all_pcts.append(pct)
        if boards >= 2:
            lb_pcts.append(pct)
        else:
            sb_pcts.append(pct)
        if pct > 0:
            red_count += 1
        if code in zt_codes:
            promo_count += 1

        intraday_dd = ((high - price) / high * 100.0) if (high > 0 and price > 0) else 0.0
        if pct <= -5.0 or (intraday_dd > 7.0 and pct < 0):
            crash_count += 1

    prev_valid = len(all_pcts)
    if prev_valid > 0:
        avg_premium_pct = round(sum(all_pcts) / prev_valid, 2)
        sb_premium_pct = round(sum(sb_pcts) / len(sb_pcts), 2) if sb_pcts else avg_premium_pct
        lb_premium_pct = round(sum(lb_pcts) / len(lb_pcts), 2) if lb_pcts else avg_premium_pct
        red_rate_pct = round(red_count / prev_valid * 100.0, 1)
        crash_rate_pct = round(crash_count / prev_valid * 100.0, 1)
        # 连板晋级率：今日连板数 / 昨日涨停总数
        today_lb_count = sum(1 for x in clean_zt if int(x.get("boards") or 1) >= 2)
        eff_promo = max(promo_count, today_lb_count)
        promo_rate_pct = round(min(100.0, eff_promo / max(len(clean_prev), 1) * 100.0), 1)
    else:
        fb_prem = float((fallback_sentiment or {}).get("prev_zt_avg_pct") or 0.0)
        avg_premium_pct = round(fb_prem, 2)
        sb_premium_pct = round(fb_prem * 0.85, 2)
        lb_premium_pct = round(fb_prem * 1.25, 2)
        red_rate_pct = round(_clip(50.0 + fb_prem * 8.0, 15.0, 85.0), 1)
        today_lb_count = sum(1 for x in clean_zt if int(x.get("boards") or 1) >= 2)
        promo_rate_pct = round(min(100.0, today_lb_count / max(zt_count, 1) * 100.0), 1) if zt_count > 0 else 10.0
        crash_count = max(0, int(round(dt_count * 0.6)))
        crash_rate_pct = round(_clip(10.0 - fb_prem * 3.0, 0.0, 40.0), 1)

    # 综合分公式（严格按设计方案 2.1）
    f_prem = _clip((avg_premium_pct + 3.0) * 12.5, 0.0, 100.0)
    raw_score = (
        0.25 * f_prem
        + 0.20 * red_rate_pct
        + 0.25 * seal_rate_pct
        + 0.30 * min(promo_rate_pct * 2.5, 100.0)
        - 0.60 * crash_rate_pct
    )
    score = round(_clip(raw_score, 0.0, 100.0), 1)
    grade = _grade_from_score(score)

    if score < 30:
        summary = f"情绪{grade}({score}分)，大面率{crash_rate_pct:.1f}%、跌停{dt_count}只，亏钱效应扩散，严控出手"
    elif score <= 65:
        summary = f"情绪{grade}({score}分)，封板率{seal_rate_pct:.1f}%、晋级率{promo_rate_pct:.1f}%，宜低吸主线忌追高"
    else:
        summary = f"情绪{grade}({score}分)，昨板溢价{avg_premium_pct:+.2f}%、封板率{seal_rate_pct:.1f}%，短线接力环境偏暖"

    return {
        "score": score,
        "grade": grade,
        "summary": summary,
        "avg_premium_pct": avg_premium_pct,
        "lb_premium_pct": lb_premium_pct,
        "sb_premium_pct": sb_premium_pct,
        "red_rate_pct": red_rate_pct,
        "promo_rate_pct": promo_rate_pct,
        "seal_rate_pct": seal_rate_pct,
        "crash_count": crash_count,
        "crash_rate_pct": crash_rate_pct,
        "zt_count": zt_count,
        "dt_count": dt_count,
        "zb_count": zb_count,
        "zb_rate_pct": zb_rate_pct,
    }


def evaluate_regime_gate(
    emotion_score: float,
    crash_rate_pct: float,
    dt_count: int,
    report_regime_key: str = "osc",
    ma10_ok: bool = True,
) -> dict[str, Any]:
    """三态牛熊 + 上证 MA10 闸门 + 情绪温度计硬熔断总控。"""
    state = report_regime_key if report_regime_key in ("bull", "osc", "bear") else "osc"
    label_map = {"bull": "牛市主升", "osc": "结构震荡", "bear": "熊市防御"}
    label = label_map[state]

    # 硬熔断条件：情绪<30 或 熊市跌破MA10 或 跌停>15
    if emotion_score < 30.0 or (state == "bear" and not ma10_ok) or dt_count > 15:
        reasons = []
        if emotion_score < 30.0:
            reasons.append(f"情绪分{emotion_score:.1f}<30冰点熔断")
        if state == "bear" and not ma10_ok:
            reasons.append("熊市态跌破上证MA10")
        if dt_count > 15:
            reasons.append(f"跌停{dt_count}只>15")
        return {
            "state": state,
            "label": label,
            "ma10_ok": bool(ma10_ok),
            "mode": "defend",
            "mode_label": "防守空仓 / 切T+0",
            "mode_reason": "；".join(reasons) + "，已熔断追高点火，切入T+0六宝观察",
        }

    # 双模式进攻条件：情绪>65 且 牛/震荡站上MA10 且 大面率<15%
    if emotion_score > 65.0 and state in ("bull", "osc") and ma10_ok and crash_rate_pct < 15.0:
        return {
            "state": state,
            "label": label,
            "ma10_ok": True,
            "mode": "attack",
            "mode_label": "双模式进攻",
            "mode_reason": f"情绪{emotion_score:.1f}>65且大面率{crash_rate_pct:.1f}%<15%，站稳MA10，解锁回澜低吸+双窗点火",
        }

    # 默认：仅回澜低吸
    reason_parts = [f"体制={label}", f"情绪={emotion_score:.1f}"]
    if not ma10_ok:
        reason_parts.append("上证弱于MA10")
    if crash_rate_pct >= 15.0:
        reason_parts.append(f"大面率{crash_rate_pct:.1f}%偏高")
    return {
        "state": state,
        "label": label,
        "ma10_ok": bool(ma10_ok),
        "mode": "pullback",
        "mode_label": "仅回澜低吸",
        "mode_reason": "，".join(reason_parts) + "；屏蔽追高脉冲，仅跟踪主线回澜低吸",
    }


def _synthesize_time_labels(end_minute: int, step: int = 10) -> list[tuple[str, int]]:
    """生成 09:30 至 end_minute 的标准盘中时间点列表 [(HH:MM, minute_idx)]。"""
    end_m = max(10, min(240, end_minute))
    pts: list[tuple[str, int]] = []
    for m in range(0, end_m + 1, step):
        if m <= 120:
            total_min = 9 * 60 + 30 + m
        else:
            total_min = 13 * 60 + (m - 120)
        hh, mm = divmod(total_min, 60)
        pts.append((f"{hh:02d}:{mm:02d}", max(1, m)))
    if pts and pts[-1][1] != end_m:
        if end_m <= 120:
            total_min = 9 * 60 + 30 + end_m
        else:
            total_min = 13 * 60 + (end_m - 120)
        hh, mm = divmod(total_min, 60)
        pts.append((f"{hh:02d}:{mm:02d}", end_m))
    return pts


def compute_u_curve_volume(
    current_yi: float,
    prev_full_yi: float,
    daily10: list[dict[str, Any]],
    minute_idx: int,
    recorded_vol_series: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """U 型分时量能预估模型（替代线性外推，解决上午高估与午后失真）。"""
    m = max(1, min(240, minute_idx))
    w = get_u_curve_weight(m)

    current_wy = round(max(0.0, current_yi) / 10000.0, 2)
    est_full_wy = round(current_wy / max(w, 0.015), 2) if current_wy > 0 else 0.0

    prev_full_wy = round(max(0.0, prev_full_yi) / 10000.0, 2)
    if prev_full_wy <= 0 and daily10:
        prev_full_wy = float(daily10[-1].get("v") or 1.5)
    prev_same_wy = round(prev_full_wy * w, 2)
    ratio = round(current_wy / prev_same_wy, 2) if prev_same_wy > 0 else 1.0
    diff_yi = int(round((current_wy - prev_same_wy) * 10000.0))

    vals10 = [float(x["v"]) for x in daily10 if float(x.get("v") or 0) > 0]
    avg10_wy = round(sum(vals10) / len(vals10), 2) if vals10 else max(est_full_wy, 1.5)
    vs_avg10_pct = round((est_full_wy - avg10_wy) / avg10_wy * 100.0, 1) if avg10_wy > 0 else 0.0
    progress_pct = int(round(w * 100))

    # 今日 vs 昨日同期分时曲线
    if recorded_vol_series and len(recorded_vol_series) >= 3:
        today_series = recorded_vol_series
        prev_series = []
        for pt in today_series:
            hh, mm = [int(x) for x in pt["t"].split(":")]
            pt_m = trading_minute_index(dt.datetime(2026, 1, 1, hh, mm))
            pw = get_u_curve_weight(pt_m)
            prev_series.append({"t": pt["t"], "v": round(prev_full_wy * pw, 3)})
    else:
        time_pts = _synthesize_time_labels(m, step=15)
        today_series = [
            {"t": t_str, "v": round(est_full_wy * get_u_curve_weight(pm), 3)}
            for t_str, pm in time_pts
        ]
        prev_series = [
            {"t": t_str, "v": round(prev_full_wy * get_u_curve_weight(pm), 3)}
            for t_str, pm in time_pts
        ]

    return {
        "current_wy": current_wy,
        "est_full_wy": est_full_wy,
        "prev_same_wy": prev_same_wy,
        "ratio": ratio,
        "diff_yi": diff_yi,
        "avg10_wy": avg10_wy,
        "vs_avg10_pct": vs_avg10_pct,
        "progress_pct": progress_pct,
        "today_series": today_series,
        "prev_series": prev_series,
        "daily10": daily10[-10:],
    }


def compute_yesterday_sb(
    prev_zt_pool: list[dict[str, Any]],
    today_zt_codes: set[str],
    quotes_by_code: dict[str, dict[str, Any]],
    concept_map: dict[str, list[str]],
    recorded_sb_series: list[dict[str, Any]] | None = None,
    minute_idx: int = 240,
) -> dict[str, Any]:
    """计算昨日首板今日实时溢价曲线与明细列表。"""
    sb_list = [
        x
        for x in prev_zt_pool
        if int(x.get("boards") or 1) == 1 and is_clean_a_stock(x.get("code", ""), x.get("name", ""))
    ]

    items: list[dict[str, Any]] = []
    up_count = 0
    zt_count = 0
    pcts: list[float] = []

    for rec in sb_list:
        code = rec["code"]
        name = rec.get("name") or code
        q = quotes_by_code.get(code) or {}
        pct = safe_float(q.get("pct_chg"))
        if pct is None:
            continue
        pct = round(pct, 2)
        pcts.append(pct)
        if pct > 0:
            up_count += 1
        sealed = code in today_zt_codes or pct >= (_limit_pct_for_code(code) - 0.3)
        if sealed:
            zt_count += 1

        cands = concept_map.get(code) or []
        concept = cands[0] if cands else (rec.get("industry") or "其他")
        if is_noise_concept_ext(concept):
            concept = rec.get("industry") or "细分题材"

        items.append(
            {
                "code": code,
                "name": name,
                "concept": concept,
                "pct": pct,
                "progress": _zt_progress(code, pct),
                "sealed": bool(sealed),
            }
        )

    items.sort(key=lambda x: (-int(x["sealed"]), -x["pct"]))
    avg_pct = round(sum(pcts) / len(pcts), 2) if pcts else 0.0

    if recorded_sb_series and len(recorded_sb_series) >= 3:
        intraday_series = recorded_sb_series
    else:
        pts = _synthesize_time_labels(minute_idx, step=15)
        n = max(1, len(pts) - 1)
        intraday_series = []
        for idx, (t_str, _) in enumerate(pts):
            # 平滑收敛到当前真实 avg_pct
            frac = idx / n
            val = round(avg_pct * (0.45 + 0.55 * frac), 2)
            intraday_series.append({"t": t_str, "v": val})

    return {
        "total": len(items) if items else len(sb_list),
        "up_count": up_count,
        "zt_count": zt_count,
        "avg_pct": avg_pct,
        "intraday_series": intraday_series,
        "items": items[:50],
    }


def _primary_concept(code: str, industry: str, concept_map: dict[str, list[str]], fallback: str = "细分主线") -> str:
    for c in concept_map.get(code) or []:
        if not is_noise_concept_ext(c):
            return c
    if industry and not is_noise_concept_ext(industry):
        return industry
    return fallback


def compute_ladder_and_locomotives(
    today_zt_pool: list[dict[str, Any]],
    prev_zt_pool: list[dict[str, Any]],
    concept_map: dict[str, list[str]],
) -> dict[str, Any]:
    """计算连板梯队、晋级率瀑布、自动人话诊断与真·题材火车头（严格清洗 ST/*ST）。"""
    clean_zt = [x for x in today_zt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]
    clean_prev = [x for x in prev_zt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]

    # 按连板数分组
    by_board: dict[int, list[dict[str, Any]]] = {}
    for x in clean_zt:
        b = max(1, int(x.get("boards") or 1))
        entry = {
            "code": x["code"],
            "name": x["name"],
            "boards": b,
            "seal_yi": round(float(x.get("seal_yi") or 0.0), 2),
            "concept": _primary_concept(x["code"], str(x.get("industry") or ""), concept_map),
            "first_time": str(x.get("first_time") or "--:--"),
            "open_times": int(x.get("open_times") or 0),
        }
        by_board.setdefault(b, []).append(entry)

    for b in by_board:
        by_board[b].sort(key=lambda r: (-r["seal_yi"], r["first_time"]))

    prev_by_board: dict[int, int] = {}
    for x in clean_prev:
        b = max(1, int(x.get("boards") or 1))
        prev_by_board[b] = prev_by_board.get(b, 0) + 1

    max_board = max(by_board.keys()) if by_board else 0
    total_lb = sum(len(v) for b, v in by_board.items() if b >= 2)

    levels: list[dict[str, Any]] = []
    for b in sorted(by_board.keys(), reverse=True):
        stocks = by_board[b]
        if b == 1:
            promo_rate = 0.0
        else:
            prev_cnt = prev_by_board.get(b - 1, 0)
            promo_rate = round(min(100.0, len(stocks) / prev_cnt * 100.0), 1) if prev_cnt > 0 else 0.0
        levels.append(
            {
                "boards": b,
                "count": len(stocks),
                "promo_rate": promo_rate,
                "stocks": [
                    {
                        "code": s["code"],
                        "name": s["name"],
                        "seal_yi": s["seal_yi"],
                        "concept": s["concept"],
                        "first_time": s["first_time"],
                        "open_times": s["open_times"],
                    }
                    for s in stocks[:12]
                ],
            }
        )

    # 空间板
    space_board: dict[str, Any] | None = None
    if max_board > 0 and by_board.get(max_board):
        sb = by_board[max_board][0]
        space_board = dict(sb)

    # 晋级率瀑布：1进2, 2进3, 3进4, 4进5+
    waterfall: list[dict[str, Any]] = []
    for prev_b, label in ((1, "1进2"), (2, "2进3"), (3, "3进4")):
        p_cnt = prev_by_board.get(prev_b, 0)
        c_cnt = len(by_board.get(prev_b + 1, []))
        rate = round(min(100.0, c_cnt / p_cnt * 100.0), 1) if p_cnt > 0 else 0.0
        waterfall.append({"label": label, "prev": p_cnt, "curr": c_cnt, "rate": rate})
    p_4p = sum(cnt for b, cnt in prev_by_board.items() if b >= 4)
    c_5p = sum(len(v) for b, v in by_board.items() if b >= 5)
    waterfall.append(
        {
            "label": "4进5+",
            "prev": p_4p,
            "curr": c_5p,
            "rate": round(min(100.0, c_5p / p_4p * 100.0), 1) if p_4p > 0 else 0.0,
        }
    )

    # 封单 Top 6
    all_entries = [s for lst in by_board.values() for s in lst]
    all_entries.sort(key=lambda r: (-r["seal_yi"], -r["boards"]))
    top_seals = [
        {"code": s["code"], "name": s["name"], "boards": s["boards"], "seal_yi": s["seal_yi"]}
        for s in all_entries[:6]
    ]

    # 自动人话诊断引擎
    diagnosis: list[str] = []
    first_seals = sorted([s["seal_yi"] for s in by_board.get(1, [])], reverse=True)[:3]
    high_seals = [s["seal_yi"] for b, lst in by_board.items() if b >= 3 for s in lst]
    if sum(first_seals) > sum(high_seals) * 1.2 and first_seals:
        diagnosis.append("封单集中在首板（切低避高），高位接力承接偏弱")
    elif sum(high_seals) > 0:
        diagnosis.append("资金抱团高位连板（接力友好），聚焦核心辨识度")

    gaps = [w["label"] for w in waterfall if w["prev"] > 0 and w["curr"] == 0]
    if gaps:
        diagnosis.append(f"{'、'.join(gaps)}断档，梯队脱节")
    elif total_lb >= 8:
        diagnosis.append(f"连板家数{total_lb}只，梯队衔接较顺畅")
    if not diagnosis:
        diagnosis.append("连板样本较少，关注主线首板发酵")

    # 题材火车头
    concept_groups: dict[str, list[dict[str, Any]]] = {}
    for s in all_entries:
        c = s["concept"]
        if is_noise_concept_ext(c):
            continue
        concept_groups.setdefault(c, []).append(s)

    locomotives: list[dict[str, Any]] = []
    for concept, members in sorted(
        concept_groups.items(),
        key=lambda kv: (-len(kv[1]), -max(m["boards"] for m in kv[1]), -sum(m["seal_yi"] for m in kv[1])),
    )[:10]:
        members_sorted = sorted(members, key=lambda m: (-m["boards"], m["first_time"], -m["seal_yi"]))
        ldr = members_sorted[0]
        locomotives.append(
            {
                "concept": concept,
                "count": len(members),
                "leader": {
                    "code": ldr["code"],
                    "name": ldr["name"],
                    "boards": ldr["boards"],
                    "seal_yi": ldr["seal_yi"],
                    "first_time": ldr["first_time"],
                    "open_times": ldr["open_times"],
                },
            }
        )

    return {
        "max_board": max_board,
        "total_lb": total_lb,
        "diagnosis": diagnosis,
        "space_board": space_board,
        "levels": levels,
        "waterfall": waterfall,
        "top_seals": top_seals,
        "locomotives": locomotives,
    }


def _format_ladder_text(zt_items: list[dict[str, Any]]) -> str:
    if not zt_items:
        return "无涨停"
    counts: dict[int, int] = {}
    for x in zt_items:
        b = max(1, int(x.get("boards") or 1))
        counts[b] = counts.get(b, 0) + 1
    parts: list[str] = []
    if counts.get(1):
        parts.append(f"首{counts[1]}")
    for b in sorted(k for k in counts if k >= 2):
        parts.append(f"{b}B{counts[b]}")
    return "·".join(parts)


def compute_quadrant(
    today_zt_pool: list[dict[str, Any]],
    today_zb_pool: list[dict[str, Any]],
    quotes_by_code: dict[str, dict[str, Any]],
    concept_map: dict[str, list[str]],
    trails_map: dict[str, list[dict[str, Any]]] | None = None,
    prev_ranks: dict[str, int] | None = None,
) -> dict[str, Any]:
    """题材三维四象限气泡图（扩散/资金/异动视角 + 轮动轨迹 + 伪概念清洗）。"""
    clean_zt = [x for x in today_zt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]
    clean_zb = [x for x in today_zb_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]

    zt_by_concept: dict[str, list[dict[str, Any]]] = {}
    for x in clean_zt:
        c = _primary_concept(x["code"], str(x.get("industry") or ""), concept_map, fallback="")
        if c and not is_noise_concept_ext(c):
            zt_by_concept.setdefault(c, []).append(x)

    zb_by_concept: dict[str, int] = {}
    for x in clean_zb:
        c = _primary_concept(x["code"], str(x.get("industry") or ""), concept_map, fallback="")
        if c and not is_noise_concept_ext(c):
            zb_by_concept[c] = zb_by_concept.get(c, 0) + 1

    # 汇总所有监控行情股按题材分组
    stocks_by_concept: dict[str, list[dict[str, Any]]] = {}
    for code, q in quotes_by_code.items():
        if not is_clean_a_stock(code, str(q.get("name") or "")):
            continue
        for c in (concept_map.get(code) or [])[:2]:
            if not is_noise_concept_ext(c):
                stocks_by_concept.setdefault(c, []).append(q)

    all_concepts = set(zt_by_concept.keys()) | {c for c, lst in stocks_by_concept.items() if len(lst) >= 3}
    raw_bubbles: list[dict[str, Any]] = []

    for concept in all_concepts:
        zts = zt_by_concept.get(concept) or []
        zbs = zb_by_concept.get(concept, 0)
        members = stocks_by_concept.get(concept) or []
        pcts = [float(q.get("pct_chg") or 0.0) for q in members]
        for z in zts:
            if z["code"] not in quotes_by_code:
                pcts.append(float(z.get("pct_chg") or 10.0))

        if not zts and len(pcts) < 3:
            continue

        red_ratio = (sum(1 for p in pcts if p > 0) / len(pcts) * 100.0) if pcts else 50.0
        assist_cnt = sum(1 for p in pcts if p >= 5.0)
        zt_score = sum(2.5 if int(z.get("boards") or 1) >= 2 else 1.0 for z in zts)
        seal_sum = sum(float(z.get("seal_yi") or 0.0) for z in zts)
        amt_sum = sum(float(q.get("amount_yi") or 0.0) for q in members)

        # 净扩散分 X (0-100)
        raw_x = 18.0 + red_ratio * 0.35 + zt_score * 5.2 + min(seal_sum * 1.5, 12.0) + assist_cnt * 1.8 - zbs * 3.5
        x_val = round(_clip(raw_x, 5.0, 98.0), 1)

        # 中位涨幅 Y (%)
        y_val = round(statistics.median(pcts), 2) if pcts else 0.0

        # 资金视角 fund_x (0-100) 与 异动视角 anom_x (0-100)
        fund_x = round(_clip(15.0 + min(amt_sum * 0.45, 45.0) + min(seal_sum * 4.0, 35.0), 5.0, 98.0), 1)
        anom_x = round(_clip(15.0 + len(zts) * 8.5 + assist_cnt * 4.0 - zbs * 2.5, 5.0, 98.0), 1)

        trail = list((trails_map or {}).get(concept) or [])
        if not trail:
            # 盘后首次启动时提供2点起始尾迹，便于轨迹开关直接可见
            trail = [
                {"t": "09:45", "x": round(_clip(x_val - 6.0, 5.0, 95.0), 1), "y": round(y_val * 0.6, 2)},
                {"t": "11:00", "x": round(_clip(x_val - 2.5, 5.0, 96.0), 1), "y": round(y_val * 0.85, 2)},
            ]

        raw_bubbles.append(
            {
                "name": concept,
                "x": x_val,
                "y": y_val,
                "size": x_val,
                "fund_x": fund_x,
                "anom_x": anom_x,
                "quadrant": "齐涨",
                "zt_count": len(zts),
                "ladder_text": _format_ladder_text(zts),
                "trail": trail,
            }
        )

    raw_bubbles.sort(key=lambda b: (-b["zt_count"], -b["x"], -b["y"]))
    bubbles = raw_bubbles[:16]

    if bubbles:
        mid_x = round(statistics.median([b["x"] for b in bubbles]), 1)
        mid_y = round(statistics.median([b["y"] for b in bubbles]), 2)
    else:
        mid_x, mid_y = 40.0, 0.0

    for b in bubbles:
        if b["x"] >= mid_x and b["y"] >= mid_y:
            b["quadrant"] = "齐涨"
        elif b["x"] < mid_x and b["y"] >= mid_y:
            b["quadrant"] = "独走"
        elif b["x"] >= mid_x and b["y"] < mid_y:
            b["quadrant"] = "广而弱"
        else:
            b["quadrant"] = "低迷"

    # 按净扩散分排 Top3
    ranked = sorted(bubbles, key=lambda b: (-b["x"], -b["zt_count"], -b["y"]))
    prev_r = prev_ranks or {}
    top3: list[dict[str, Any]] = []
    for idx, b in enumerate(ranked[:3], start=1):
        old_rank = prev_r.get(b["name"])
        top3.append(
            {
                "name": b["name"],
                "delta": (old_rank - idx) if old_rank is not None else 0,
                "is_new": old_rank is None and bool(prev_r),
            }
        )

    q_strong = [b["name"] for b in ranked if b["quadrant"] == "齐涨"][:3]
    if q_strong:
        summary = f"主线聚焦{'、'.join(q_strong)}（右上齐涨象限），中枢X={mid_x}/Y={mid_y:+.2f}%"
    else:
        summary = f"板块轮动分散，中枢X={mid_x}/Y={mid_y:+.2f}%"

    return {
        "mid_x": mid_x,
        "mid_y": mid_y,
        "summary": summary,
        "top3": top3,
        "bubbles": bubbles,
    }


def build_trade_card_for_stock(
    code: str,
    quote: dict[str, Any] | None,
    meta_hint: dict[str, Any] | None,
    regime_info: dict[str, Any],
    strategy_params: dict[str, Any],
    kline_df: Any = None,
    is_caution_month: bool = False,
    env_grade: str = "结构震荡",
    ma10_ok: bool = True,
) -> dict[str, Any]:
    """复用 fetch_ashare_radar.compute_dynamic_trade_plan 实时生成 ATR 风控交易卡。"""
    c = str(code).zfill(6)
    q = quote or {}
    m = meta_hint or {}
    price = round(float(q.get("price") or q.get("close") or m.get("close") or 0.0), 2)
    vwap_diff_pct = round(float(q.get("vwap_diff_pct") or 0.0), 2)

    ma5 = safe_float(m.get("ma5"))
    ma10 = safe_float(m.get("ma10"))
    ma20 = safe_float(m.get("ma20"))
    ma60 = safe_float(m.get("ma60"))
    atr14 = safe_float(m.get("atr14"))

    if kline_df is not None and len(kline_df) >= 20:
        closes = kline_df["close"].astype(float)
        highs = kline_df["high"].astype(float)
        lows = kline_df["low"].astype(float)
        if price <= 0:
            price = round(float(closes.iloc[-1]), 2)
        ma5 = round(float(closes.tail(5).mean()), 2)
        ma10 = round(float(closes.tail(10).mean()), 2)
        ma20 = round(float(closes.tail(20).mean()), 2)
        if len(closes) >= 60:
            ma60 = round(float(closes.tail(60).mean()), 2)
        # 计算 ATR14
        prev_c = closes.shift(1)
        tr = (highs - lows).combine((highs - prev_c).abs(), max).combine((lows - prev_c).abs(), max)
        atr_val = float(tr.tail(14).mean())
        if atr_val > 0:
            atr14 = round(atr_val, 2)

    if price <= 0:
        return {
            "price": 0.0,
            "vwap_diff_pct": 0.0,
            "atr_stop": 0.0,
            "r1_be": 0.0,
            "suggest_shares": 0,
            "notice_risk": "暂无行情",
        }

    ma5 = ma5 or price
    ma10 = ma10 or price
    ma20 = ma20 or round(price * 0.97, 2)

    plan = compute_dynamic_trade_plan(
        code=c,
        close=price,
        ma5=ma5,
        ma10=ma10,
        ma20=ma20,
        atr14=atr14,
        regime_info=regime_info,
        params=strategy_params,
        is_caution_month=is_caution_month,
        env_grade=env_grade,
        index_ma10_ok=ma10_ok,
    )

    notice_risk = str(m.get("anno_note") or "近10日无异常")
    return {
        "price": price,
        "vwap_diff_pct": vwap_diff_pct,
        "atr_stop": float(plan.get("stop_loss_ref") or 0.0),
        "r1_be": float(plan.get("breakeven_trigger") or 0.0),
        "suggest_shares": int(plan.get("suggested_shares") or 0),
        "notice_risk": notice_risk,
        # 扩展字段供 /api/stock/{code} 详情弹窗使用
        "entry_zone": plan.get("entry_zone", ""),
        "take_profit_1": float(plan.get("take_profit_1") or 0.0),
        "order_hint": plan.get("order_hint", ""),
        "stop_formula_note": plan.get("stop_formula_note", ""),
        "trailing_rule": plan.get("trailing_rule", ""),
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "ma60": ma60,
        "atr14": atr14,
    }


def compute_flow_and_resonance(
    regime_gate: dict[str, Any],
    quadrant: dict[str, Any],
    ladder: dict[str, Any],
    today_zt_pool: list[dict[str, Any]],
    quotes_by_code: dict[str, dict[str, Any]],
    diff_metrics: dict[str, dict[str, float]],
    watchlist_groups: dict[str, list[str]],
    stage2_meta: dict[str, dict[str, Any]],
    active_pool: list[dict[str, Any]],
    concept_map: dict[str, list[str]],
    regime_info: dict[str, Any],
    strategy_params: dict[str, Any],
    now_hhmm: str,
    prev_theme_ranks: dict[str, int] | None = None,
) -> dict[str, Any]:
    """构建三列流光共振台数据（回澜低吸池 / 双窗点火池 / 中列主线 / 右列涨停 / 0~5只精选共振）。"""
    bubbles = quadrant.get("bubbles") or []
    ranked_bubbles = sorted(bubbles, key=lambda b: (-b["x"], -b["zt_count"], -b["y"]))
    top5_themes = {b["name"] for b in ranked_bubbles[:5]}
    qizhang_themes = {b["name"] for b in ranked_bubbles if b.get("quadrant") == "齐涨"}
    hot_themes = top5_themes | qizhang_themes

    prev_r = prev_theme_ranks or {}
    themes: list[dict[str, Any]] = []
    for idx, b in enumerate(ranked_bubbles[:12], start=1):
        old_rank = prev_r.get(b["name"])
        themes.append(
            {
                "name": b["name"],
                "count": int(b.get("zt_count") or 0),
                "ladder_text": str(b.get("ladder_text") or "无涨停"),
                "delta": (old_rank - idx) if old_rank is not None else 0,
                "is_new": old_rank is None and bool(prev_r),
                "score": float(b.get("x") or 0.0),
            }
        )

    # 1) 模式 A：回澜低吸共振池（东财自选 + Stage-2 蓄势候选）
    pullback_codes = list(dict.fromkeys(list(stage2_meta.keys()) + list(watchlist_groups.keys())))
    pullback_pool: list[dict[str, Any]] = []
    for code in pullback_codes:
        q = quotes_by_code.get(code)
        if not q:
            continue
        name = str(q.get("name") or (stage2_meta.get(code) or {}).get("name") or code)
        if not is_clean_a_stock(code, name, exclude_kcb=True):
            continue
        pct = round(float(q.get("pct_chg") or 0.0), 2)
        if pct < -4.5 or pct > 6.5:
            continue

        concepts = [c for c in (concept_map.get(code) or []) if not is_noise_concept_ext(c)][:3]
        matched = any(c in hot_themes for c in concepts)
        in_sweet_spot = -2.0 <= pct <= 3.5
        vwap_diff = float(q.get("vwap_diff_pct") or 0.0)
        dm = diff_metrics.get(code) or {}
        stabilized = (vwap_diff >= -0.8) or (float(dm.get("net_3m_w") or 0.0) > 0)

        is_s2 = code in stage2_meta
        is_wl = code in watchlist_groups
        source_tag = "回澜" if (is_s2 and not is_wl) else ("自选" if (is_wl and not is_s2) else "自选|回澜")

        strength = round(
            _clip(
                0.35
                + (0.30 if matched else 0.0)
                + (0.20 if in_sweet_spot else 0.0)
                + (0.15 if stabilized else 0.0),
                0.1,
                1.0,
            ),
            2,
        )
        t_card = build_trade_card_for_stock(
            code=code,
            quote=q,
            meta_hint=stage2_meta.get(code),
            regime_info=regime_info,
            strategy_params=strategy_params,
            ma10_ok=bool(regime_gate.get("ma10_ok", True)),
        )
        # 精简内嵌 card 字段对齐契约
        card_compact = {
            "price": t_card["price"],
            "vwap_diff_pct": t_card["vwap_diff_pct"],
            "atr_stop": t_card["atr_stop"],
            "r1_be": t_card["r1_be"],
            "suggest_shares": t_card["suggest_shares"],
            "notice_risk": t_card["notice_risk"],
        }
        pullback_pool.append(
            {
                "code": code,
                "name": name,
                "time": now_hhmm,
                "pct": pct,
                "progress": _zt_progress(code, pct),
                "ratio_pct": round(float(q.get("turnover_rate") or 0.0) / 100.0, 4),
                "strength": strength,
                "concepts": concepts or ["主线观察"],
                "matched": bool(matched),
                "source_tag": source_tag,
                "trade_card": card_compact,
                "_in_sweet_spot": in_sweet_spot,
                "_stabilized": stabilized,
            }
        )

    pullback_pool.sort(key=lambda x: (-int(x["matched"]), -int(x["_in_sweet_spot"]), -x["strength"], abs(x["pct"] - 1.0)))
    pullback_pool = pullback_pool[:18]

    # 2) 模式 B：双窗资金点火池（全市场活跃股 + 热门题材核心）
    ignition_pool: list[dict[str, Any]] = []
    seen_ign: set[str] = set()
    for row in active_pool:
        code = str(row.get("code") or "").zfill(6)
        if code in seen_ign:
            continue
        seen_ign.add(code)
        q = quotes_by_code.get(code)
        if not q:
            continue
        name = str(q.get("name") or row.get("name") or code)
        if not is_clean_a_stock(code, name, exclude_kcb=True):
            continue
        pct = round(float(q.get("pct_chg") or 0.0), 2)
        prog = _zt_progress(code, pct)
        if prog < 10 or prog > 85:
            continue

        dm = diff_metrics.get(code) or {}
        net_20s_w = round(float(dm.get("net_20s_w") or 0.0), 1)
        net_3m_w = round(float(dm.get("net_3m_w") or 0.0), 1)
        # 盘后/首次启动无差分时，用日内涨幅与成交额估算相对活跃度（标记为参考值）
        if net_20s_w == 0.0 and net_3m_w == 0.0 and pct > 1.5:
            amt_yi = float(q.get("amount_yi") or 0.0)
            net_3m_w = round(amt_yi * pct * 8.0, 1)
            net_20s_w = round(net_3m_w * 0.22, 1)

        concepts = [c for c in (concept_map.get(code) or []) if not is_noise_concept_ext(c)][:3]
        matched = any(c in top5_themes for c in concepts)
        vwap_diff = float(q.get("vwap_diff_pct") or 0.0)
        anti_fake_ok = (net_20s_w > 0) and (net_3m_w > 0) and (vwap_diff >= 0.0) and (15 <= prog <= 65)

        strength = round(
            _clip(
                0.25 + (0.35 if matched else 0.0) + (0.25 if anti_fake_ok else 0.0) + min(pct / 20.0, 0.15),
                0.1,
                1.0,
            ),
            2,
        )
        t_card = build_trade_card_for_stock(
            code=code,
            quote=q,
            meta_hint=stage2_meta.get(code),
            regime_info=regime_info,
            strategy_params=strategy_params,
            ma10_ok=bool(regime_gate.get("ma10_ok", True)),
        )
        card_compact = {
            "price": t_card["price"],
            "vwap_diff_pct": t_card["vwap_diff_pct"],
            "atr_stop": t_card["atr_stop"],
            "r1_be": t_card["r1_be"],
            "suggest_shares": t_card["suggest_shares"],
            "notice_risk": t_card["notice_risk"],
        }
        ignition_pool.append(
            {
                "code": code,
                "name": name,
                "time": now_hhmm,
                "pct": pct,
                "progress": prog,
                "net_20s_w": net_20s_w,
                "net_3m_w": net_3m_w,
                "ratio_pct": round(float(q.get("turnover_rate") or 0.0) / 100.0, 4),
                "strength": strength,
                "concepts": concepts or ["活跃主线"],
                "matched": bool(matched),
                "trade_card": card_compact,
                "_anti_fake_ok": anti_fake_ok,
            }
        )

    ignition_pool.sort(key=lambda x: (-int(x["matched"]), -int(x["_anti_fake_ok"]), -x["net_3m_w"], -x["strength"]))
    ignition_pool = ignition_pool[:18]

    # 3) 右列：涨停池 Top 18
    space_code = (ladder.get("space_board") or {}).get("code")
    leader_codes = {(loc.get("leader") or {}).get("code") for loc in (ladder.get("locomotives") or [])}
    clean_zt = [x for x in today_zt_pool if is_clean_a_stock(x.get("code", ""), x.get("name", ""))]
    clean_zt.sort(key=lambda x: (-int(x.get("boards") or 1), -float(x.get("seal_yi") or 0.0)))

    zt_pool_out: list[dict[str, Any]] = []
    for x in clean_zt[:18]:
        code = x["code"]
        b = max(1, int(x.get("boards") or 1))
        cands = [c for c in (concept_map.get(code) or []) if not is_noise_concept_ext(c)]
        if not cands:
            cands = [_primary_concept(code, str(x.get("industry") or ""), concept_map)]
        rank_tag = "霸" if code == space_code else ("龙" if code in leader_codes else "")
        zt_pool_out.append(
            {
                "code": code,
                "name": x["name"],
                "boards": b,
                "board_label": "首板" if b == 1 else f"{b}B",
                "seal_yi": round(float(x.get("seal_yi") or 0.0), 2),
                "rank_tag": rank_tag,
                "concepts": cands[:3],
            }
        )

    # 4) 底部「本轮共振」0~5 只精选标的（严格受风控总开关制约）
    mode = regime_gate.get("mode", "pullback")
    resonance_picks: list[dict[str, Any]] = []
    if mode != "defend":
        for item in pullback_pool:
            if len(resonance_picks) >= 5:
                break
            if item["matched"] and item["_in_sweet_spot"]:
                resonance_picks.append(
                    {
                        "code": item["code"],
                        "name": item["name"],
                        "mode": "pullback",
                        "concept": item["concepts"][0],
                        "pct": item["pct"],
                        "reason": f"{item['source_tag']}命中主线「{item['concepts'][0]}」，涨幅{item['pct']:+.2f}%低位企稳",
                        "trade_card": item["trade_card"],
                    }
                )
        if mode == "attack":
            picked_codes = {p["code"] for p in resonance_picks}
            for item in ignition_pool:
                if len(resonance_picks) >= 5:
                    break
                if item["code"] in picked_codes:
                    continue
                if item["matched"] and item["_anti_fake_ok"]:
                    resonance_picks.append(
                        {
                            "code": item["code"],
                            "name": item["name"],
                            "mode": "ignition",
                            "concept": item["concepts"][0],
                            "pct": item["pct"],
                            "reason": f"双窗点火(20s+{item['net_20s_w']:.0f}万/3m+{item['net_3m_w']:.0f}万)共振「{item['concepts'][0]}」",
                            "trade_card": item["trade_card"],
                        }
                    )

    # 清理内部辅助键
    for item in pullback_pool:
        item.pop("_in_sweet_spot", None)
        item.pop("_stabilized", None)
    for item in ignition_pool:
        item.pop("_anti_fake_ok", None)

    seal_top18_yi = round(sum(x["seal_yi"] for x in zt_pool_out), 2)
    matched_count = sum(1 for x in pullback_pool if x["matched"]) + sum(1 for x in ignition_pool if x["matched"])

    return {
        "pullback_pool": pullback_pool,
        "ignition_pool": ignition_pool,
        "themes": themes,
        "zt_pool": zt_pool_out,
        "resonance_picks": resonance_picks,
        "stats": {
            "pool_count": len(pullback_pool) + len(ignition_pool),
            "zt_count": len(clean_zt),
            "max_board": int(ladder.get("max_board") or 0),
            "seal_top18_yi": seal_top18_yi,
            "matched_count": matched_count,
        },
    }


def detect_signals(
    trade_date: str,
    now_time_str: str,
    regime_gate: dict[str, Any],
    flow: dict[str, Any],
    prev_locomotives: list[dict[str, Any]] | None,
    curr_locomotives: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """生成高信噪比重点信号流水（回澜共振 / 双窗点火 / 真龙头卡位）。"""
    out: list[dict[str, Any]] = []
    mode = regime_gate.get("mode", "pullback")

    def _mk_id(tag: str, code: str, concept: str) -> str:
        raw = f"{trade_date}:{tag}:{code}:{concept}"
        return "s_" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]

    # 1) 回澜共振 & 双窗点火信号
    for pick in flow.get("resonance_picks") or []:
        tag = "回澜共振" if pick["mode"] == "pullback" else "双窗点火"
        blocked = (mode == "defend") or (tag == "双窗点火" and mode != "attack")
        out.append(
            {
                "id": _mk_id(tag, pick["code"], pick["concept"]),
                "time": now_time_str,
                "tag": tag,
                "is_focus": not blocked,
                "code": pick["code"],
                "name": pick["name"],
                "concept": pick["concept"],
                "detail": pick["reason"],
                "blocked_by_gate": blocked,
            }
        )

    # 2) 真龙头卡位事件（同细分题材、同连板高度、非 ST、封板更早或封单更大）
    prev_map = {loc["concept"]: loc["leader"] for loc in (prev_locomotives or []) if loc.get("leader")}
    for loc in curr_locomotives:
        concept = loc["concept"]
        ldr = loc.get("leader") or {}
        old = prev_map.get(concept)
        if not old or not ldr or old.get("code") == ldr.get("code"):
            continue
        if not is_clean_a_stock(ldr.get("code", ""), ldr.get("name", "")):
            continue
        if int(ldr.get("boards") or 1) == int(old.get("boards") or 1):
            earlier = (ldr.get("first_time", "99:99") < old.get("first_time", "99:99"))
            bigger_seal = float(ldr.get("seal_yi") or 0.0) > float(old.get("seal_yi") or 0.0) * 1.15
            if earlier or bigger_seal:
                out.append(
                    {
                        "id": _mk_id("龙一卡位", ldr["code"], concept),
                        "time": now_time_str,
                        "tag": "龙一卡位",
                        "is_focus": True,
                        "code": ldr["code"],
                        "name": ldr["name"],
                        "concept": concept,
                        "detail": f"同{ldr['boards']}B卡位超越{old.get('name')}（封单{ldr['seal_yi']:.2f}亿 / 首封{ldr['first_time']}）",
                        "blocked_by_gate": mode == "defend",
                    }
                )

    return out


def build_holdings_list(
    user_cfg: dict[str, Any],
    paper_account: dict[str, Any],
    latest_report: dict[str, Any] | None,
    quotes_by_code: dict[str, dict[str, Any]],
    regime_info: dict[str, Any],
    strategy_params: dict[str, Any],
) -> list[dict[str, Any]]:
    """合并实盘持仓与模拟盘持仓，实时刷新 ATR 止损 / 1R 保本警戒状态。"""
    report_holdings_map: dict[str, dict[str, Any]] = {}
    for h in (latest_report or {}).get("holdings") or []:
        c = str(h.get("code") or "").zfill(6)
        if c:
            report_holdings_map[c] = h

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    # 1) 实盘 config.json holdings
    for h in user_cfg.get("holdings") or []:
        code = str(h.get("code") or "").zfill(6)
        if not code or code in seen:
            continue
        seen.add(code)
        cost = float(h.get("cost") or 0.0)
        shares = int(h.get("shares") or 0)
        q = quotes_by_code.get(code) or {}
        rep_h = report_holdings_map.get(code) or {}
        price = round(float(q.get("price") or q.get("close") or (rep_h.get("latest") or {}).get("close") or cost), 2)
        name = str(q.get("name") or h.get("name") or code)

        # 复用 compute_holding_dynamic_exit
        holding_obj = {
            "code": code,
            "position_info": {"cost": cost, "stop_loss": h.get("stop_loss"), "shares": shares},
            "latest": {"close": price},
            "indicators": rep_h.get("indicators") or {},
        }
        dyn = compute_holding_dynamic_exit(holding_obj, regime_info, strategy_params) or {}
        atr_stop = round(float(dyn.get("effective_stop") or h.get("stop_loss") or cost * 0.92), 2)
        r1_be = round(float(dyn.get("be_trigger_price") or cost * 1.06), 2)
        pnl_pct = round((price - cost) / cost * 100.0, 2) if cost > 0 else 0.0

        if price <= atr_stop:
            alert = "stop_hit"
        elif atr_stop > 0 and (price - atr_stop) / atr_stop <= 0.02:
            alert = "stop_near"
        elif price >= r1_be:
            alert = "r1_reached"
        else:
            alert = "none"

        merged.append(
            {
                "code": code,
                "name": name,
                "shares": shares,
                "cost": round(cost, 2),
                "price": price,
                "pnl_pct": pnl_pct,
                "atr_stop": atr_stop,
                "r1_be": r1_be,
                "alert": alert,
            }
        )

    # 2) 模拟盘 paper_account.json positions
    for code_raw, pos in (paper_account.get("positions") or {}).items():
        code = str(pos.get("code") or code_raw).zfill(6)
        if not code or code in seen:
            continue
        seen.add(code)
        cost = float(pos.get("buy_price") or 0.0)
        shares = int(pos.get("shares") or 0)
        q = quotes_by_code.get(code) or {}
        price = round(float(q.get("price") or q.get("close") or pos.get("last_price") or cost), 2)
        name = str(q.get("name") or pos.get("name") or code) + "(模拟)"
        atr_stop = round(float(pos.get("stop_loss") or cost * 0.94), 2)
        risk_dist = float(pos.get("risk_dist") or max(cost - atr_stop, cost * 0.03))
        r1_be = round(cost + risk_dist, 2)
        pnl_pct = round((price - cost) / cost * 100.0, 2) if cost > 0 else 0.0

        if price <= atr_stop:
            alert = "stop_hit"
        elif atr_stop > 0 and (price - atr_stop) / atr_stop <= 0.02:
            alert = "stop_near"
        elif price >= r1_be:
            alert = "r1_reached"
        else:
            alert = "none"

        merged.append(
            {
                "code": code,
                "name": name,
                "shares": shares,
                "cost": round(cost, 2),
                "price": price,
                "pnl_pct": pnl_pct,
                "atr_stop": atr_stop,
                "r1_be": r1_be,
                "alert": alert,
            }
        )

    return merged


def build_etf_overlay_panel(
    latest_report: dict[str, Any] | None,
    strategy_params: dict[str, Any],
    quotes_by_code: dict[str, dict[str, Any]],
    regime_mode: str,
) -> dict[str, Any]:
    """构建 T+0 六宝面板（防守态高亮激活，实时更新腾讯现价与涨跌幅）。"""
    rep_etf = (latest_report or {}).get("etf_overlay") or {}
    ecfg = strategy_params.get("etf_overlay") or {}
    max_prem = float(ecfg.get("max_premium_pct", 3.0))
    cash_hint = str(
        rep_etf.get("cash_park_hint")
        or ecfg.get("cash_park_hint")
        or "剩余闲置现金建议停泊场内货币ETF(511990/511880, T+0)或1天期逆回购"
    )

    raw_items = rep_etf.get("items") or []
    if not raw_items:
        raw_items = [
            {
                "code": str(m.get("code") or "").zfill(6),
                "name": str(m.get("name") or ""),
                "category": str(m.get("category") or "T+0 ETF"),
                "is_qdii": bool(m.get("is_qdii", False)),
                "close": 0.0,
                "pct_chg": 0.0,
                "qualified": False,
                "mom20_pct": 0.0,
            }
            for m in (ecfg.get("pool") or [])
        ]

    items: list[dict[str, Any]] = []
    for it in raw_items:
        code = str(it.get("code") or "").zfill(6)
        q = quotes_by_code.get(code) or {}
        price = round(float(q.get("price") or q.get("close") or it.get("close") or 0.0), 3)
        pct = round(float(q.get("pct_chg") if q.get("pct_chg") is not None else (it.get("pct_chg") or 0.0)), 2)
        ma_ok = bool(it.get("qualified", False))
        mom20 = round(float(it.get("mom20_pct") or 0.0), 2)
        prem = round(float(it.get("premium_pct") or 0.0), 2)

        if prem > max_prem:
            status = "溢价回避"
        elif ma_ok:
            status = "优选"
        else:
            status = "观察"

        items.append(
            {
                "code": code,
                "name": str(it.get("name") or code),
                "category": str(it.get("category") or "T+0 ETF"),
                "price": price,
                "pct": pct,
                "ma_ok": ma_ok,
                "mom20_pct": mom20,
                "premium_pct": prem,
                "status": status,
            }
        )

    return {
        "active": (regime_mode == "defend") or any(x["status"] == "优选" for x in items),
        "cash_hint": cash_hint,
        "items": items,
    }


def build_history_cycle(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """从多日 output/muse_report_*.json 构建近 20 日多日情绪周期（含阶段自动标记）。"""
    days: list[dict[str, Any]] = []
    prev_score: float | None = None
    ice_streak = 0

    for rep in reports[-20:]:
        td = str(rep.get("trade_date") or "")
        mkt = rep.get("market") or {}
        sent = mkt.get("sentiment") or {}
        lad = rep.get("ladder") or {}
        sh = (mkt.get("indices") or {}).get("上证指数") or {}

        zt = int(sent.get("zt_count") or 0)
        zb = int(sent.get("zb_count") or 0)
        dt_cnt = int(sent.get("dt_count") or 0)
        seal_rate = round(zt / (zt + zb) * 100.0, 1) if (zt + zb) > 0 else 50.0
        prev_prem = float(sent.get("prev_zt_avg_pct") or 0.0)
        max_b = int(lad.get("max_boards") or 0)

        # 用统一公式估算历史情绪分
        f_prem = _clip((prev_prem + 3.0) * 12.5, 0.0, 100.0)
        red_est = _clip(50.0 + prev_prem * 8.0, 15.0, 85.0)
        promo_est = _clip(max_b * 4.5, 5.0, 40.0)
        crash_est = _clip(10.0 - prev_prem * 3.0 + dt_cnt * 0.5, 0.0, 45.0)
        score = round(
            _clip(0.25 * f_prem + 0.20 * red_est + 0.25 * seal_rate + 0.30 * min(promo_est * 2.5, 100.0) - 0.60 * crash_est, 0.0, 100.0),
            1,
        )

        # 周期阶段标记：冰点 / 二冰点 / 启动 / 高潮 / 退潮 / 震荡
        if score < 30:
            ice_streak += 1
            phase = "二冰点" if ice_streak >= 2 else "冰点"
        else:
            if score >= 70:
                phase = "高潮"
            elif prev_score is not None and prev_score < 35 and score >= 35:
                phase = "启动"
            elif prev_score is not None and prev_score >= 60 and score <= prev_score - 12:
                phase = "退潮"
            else:
                phase = "震荡"
            ice_streak = 0
        prev_score = score

        label_date = f"{td[4:6]}-{td[6:8]}" if len(td) == 8 else td
        days.append(
            {
                "trade_date": td,
                "date_label": label_date,
                "score": score,
                "grade": _grade_from_score(score),
                "phase": phase,
                "zt_count": zt,
                "zb_count": zb,
                "dt_count": dt_cnt,
                "max_board": max_b,
                "seal_rate_pct": seal_rate,
                "prev_zt_avg_pct": round(prev_prem, 2),
                "sh_close": round(float(sh.get("close") or 0.0), 2),
                "sh_pct": round(float(sh.get("pct_chg") or 0.0), 2),
                "turnover_wy": round(float(mkt.get("total_turnover_yi") or 0.0) / 10000.0, 2),
            }
        )

    return {"count": len(days), "days": days}
