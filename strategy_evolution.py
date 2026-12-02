#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
策略验真台账与因子归因优化引擎 (strategy_evolution.py)

职责：
1. 读取可配置策略参数 strategy_params.json（避免把阈值写死在代码里）；
2. 每个交易日盘后（收盘定稿）将 T+1 / T+3 验真结果去重写入 output/strategy_ledger.json；
3. 按环境定级、触发方式、成交额、RSI6、量比、公告催化做因子归因统计；
4. 严格防过拟合：累计样本 < min_samples（默认 20 条）只积累不调参；达标后自动输出可执行的策略优化建议。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

DEFAULT_STRATEGY_PARAMS: dict[str, Any] = {
    "version": "1.0.0",
    "min_amount_yi": 3.0,
    "max_rsi6": 80.0,
    "max_pct_10cm": 8.5,
    "max_pct_20cm": 12.0,
    "min_pct_10cm": -3.5,
    "min_pct_20cm": -4.5,
    "min_ma20_ratio": 0.99,
    "candidate_limit": 8,
    "min_samples_for_tuning": 20,
}


def load_strategy_params(base_dir: Path) -> dict[str, Any]:
    params = dict(DEFAULT_STRATEGY_PARAMS)
    fp = base_dir / "strategy_params.json"
    if fp.exists():
        try:
            loaded = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                params.update(loaded)
        except Exception:
            pass
    return params


def _load_ledger(ledger_path: Path) -> dict[str, Any]:
    if ledger_path.exists():
        try:
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("records"), list):
                return data
        except Exception:
            pass
    return {"version": 1, "updated_at": "", "records": []}


def _save_ledger(ledger_path: Path, ledger: dict[str, Any]) -> None:
    ledger["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ledger_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(ledger_path)


def _load_signal_features(output_dir: Path, signal_date: str) -> dict[str, dict[str, Any]]:
    fp = output_dir / f"muse_report_{signal_date}.json"
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        items = ((data.get("candidates") or {}).get("items")) or []
        return {str(x.get("code", "")).zfill(6): x for x in items if x.get("code")}
    except Exception:
        return {}


def record_verification_to_ledger(
    output_dir: Path,
    trade_date: str,
    prev_review: dict[str, Any] | None,
    prev_review_t3: dict[str, Any] | None,
    params_version: str = "1.0.0",
) -> int:
    """
    将收盘后的 T+1 / T+3 验真结果写入持久化台账 output/strategy_ledger.json。
    按 (signal_date, code) 去重更新，返回当前台账总样本数。
    """
    ledger_path = output_dir / "strategy_ledger.json"
    ledger = _load_ledger(ledger_path)
    by_key: dict[tuple[str, str], dict[str, Any]] = {
        (str(r.get("signal_date", "")), str(r.get("code", "")).zfill(6)): r
        for r in ledger["records"]
    }
    changed = False

    if prev_review and prev_review.get("prev_date"):
        sig_date = str(prev_review["prev_date"])
        feat_map = _load_signal_features(output_dir, sig_date)
        env_grade = str(prev_review.get("prev_env_grade") or "未知")
        for rv in (prev_review.get("items") or []):
            code = str(rv.get("code", "")).zfill(6)
            if rv.get("t1_pct") is None:
                continue
            feat = feat_map.get(code) or {}
            status = str(rv.get("trigger_status") or "")
            key = (sig_date, code)
            rec = by_key.get(key) or {"signal_date": sig_date, "code": code}
            rec.update({
                "name": rv.get("name") or feat.get("name") or code,
                "board": rv.get("board") or feat.get("board") or "",
                "env_grade": env_grade,
                "params_version": params_version,
                "signal_score": feat.get("score"),
                "amount_yi": feat.get("amount_yi"),
                "rsi6": feat.get("rsi6"),
                "vol_ratio_5d": feat.get("vol_ratio_5d"),
                "anno_note": feat.get("anno_note") or "",
                "market_regime": str(feat.get("market_regime") or "结构震荡"),
                "seasonal_theme_hit": bool(feat.get("seasonal_theme_hit", False)),
                "seasonal_theme_matched": str(feat.get("seasonal_theme_matched") or ""),
                "t1_date": trade_date,
                "t1_pct": rv.get("t1_pct"),
                "trigger_status": status,
                "triggered": "触发低吸" in status or "低吸触发" in status,
                "tp_hit": bool(rv.get("tp_hit")),
                "stop_hit": "止损" in status,
            })
            by_key[key] = rec
            changed = True

    if prev_review_t3 and prev_review_t3.get("prev_date"):
        sig_date3 = str(prev_review_t3["prev_date"])
        for rv in (prev_review_t3.get("items") or []):
            code = str(rv.get("code", "")).zfill(6)
            if rv.get("t1_pct") is None:
                continue
            key = (sig_date3, code)
            if key in by_key:
                by_key[key]["t3_date"] = trade_date
                by_key[key]["t3_pct"] = rv.get("t1_pct")
                changed = True

    if changed:
        records = sorted(by_key.values(), key=lambda x: (x.get("signal_date", ""), x.get("code", "")))
        ledger["records"] = records
        _save_ledger(ledger_path, ledger)
        return len(records)

    return len(ledger["records"])


def _calc_stats(rows: list[dict[str, Any]], key: str = "t1_pct") -> dict[str, Any]:
    vals = [float(r[key]) for r in rows if r.get(key) is not None]
    n = len(vals)
    if n == 0:
        return {"count": 0, "win_rate_pct": None, "avg_pct": None, "stop_rate_pct": None}
    wins = sum(1 for v in vals if v > 0)
    stops = sum(1 for r in rows if r.get(key) is not None and r.get("stop_hit"))
    return {
        "count": n,
        "win_rate_pct": round(wins / n * 100.0, 1),
        "avg_pct": round(sum(vals) / n, 2),
        "stop_rate_pct": round(stops / n * 100.0, 1),
    }


def build_evolution_report(
    output_dir: Path,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    基于持久化台账生成累计表现、因子归因与防过拟合优化建议。
    """
    cfg = params or DEFAULT_STRATEGY_PARAMS
    min_samples = int(cfg.get("min_samples_for_tuning") or 20)
    ledger = _load_ledger(output_dir / "strategy_ledger.json")
    records = ledger.get("records") or []

    overall_t1 = _calc_stats(records, "t1_pct")
    overall_t3 = _calc_stats(records, "t3_pct")
    n = overall_t1["count"]

    if n == 0:
        return {
            "params_version": str(cfg.get("version") or "1.0.0"),
            "sample_count": 0,
            "min_samples_for_tuning": min_samples,
            "ready_for_tuning": False,
            "overall_t1": overall_t1,
            "overall_t3": overall_t3,
            "suggestions": [f"策略台账已就绪（0/{min_samples} 条样本），连续积累收盘验真数据后将自动启动因子归因与调参建议。"],
        }

    # 按关键维度归因
    by_env = {
        g: _calc_stats([r for r in records if r.get("env_grade") == g], "t1_pct")
        for g in ("进攻窗口", "结构震荡", "防守观望")
    }
    by_regime = {
        g: _calc_stats([r for r in records if r.get("market_regime") == g], "t1_pct")
        for g in ("牛市主升", "结构震荡", "熊市防御")
    }
    trig_yes = _calc_stats([r for r in records if r.get("triggered")], "t1_pct")
    trig_no = _calc_stats([r for r in records if not r.get("triggered")], "t1_pct")

    small_amt = _calc_stats([r for r in records if (r.get("amount_yi") or 0) < 5.0], "t1_pct")
    big_amt = _calc_stats([r for r in records if (r.get("amount_yi") or 0) >= 5.0], "t1_pct")

    high_rsi = _calc_stats([r for r in records if (r.get("rsi6") or 0) >= 70.0], "t1_pct")
    mid_rsi = _calc_stats([r for r in records if 0 < (r.get("rsi6") or 0) < 70.0], "t1_pct")

    seas_hit = _calc_stats([r for r in records if r.get("seasonal_theme_hit") is True], "t1_pct")
    seas_miss = _calc_stats([r for r in records if r.get("seasonal_theme_hit") is False], "t1_pct")

    suggestions: list[str] = []
    ready = n >= min_samples
    if not ready:
        suggestions.append(
            f"样本积累中（当前 {n}/{min_samples} 条，T+1 胜率 {overall_t1['win_rate_pct']}% / 均涨跌 {overall_t1['avg_pct']:+.2f}%），未达统计门槛暂不调参以防过拟合。"
        )
    else:
        # 1. RSI6 过热过滤建议
        if high_rsi["count"] >= 6 and mid_rsi["count"] >= 6:
            if (high_rsi["avg_pct"] or 0) < (mid_rsi["avg_pct"] or 0) - 0.8 and (high_rsi["win_rate_pct"] or 0) < 45.0:
                suggestions.append(
                    f"【建议收紧 RSI6】RSI6≥70 组胜率仅 {high_rsi['win_rate_pct']}%（均涨跌 {high_rsi['avg_pct']:+.2f}%），显著弱于 RSI6<70 组（{mid_rsi['avg_pct']:+.2f}%），建议将 strategy_params.json 的 max_rsi6 从 {cfg.get('max_rsi6')} 下调至 70。"
                )

        # 2. 流动性门槛建议
        if small_amt["count"] >= 6 and big_amt["count"] >= 6:
            if (small_amt["avg_pct"] or 0) < (big_amt["avg_pct"] or 0) - 0.8:
                suggestions.append(
                    f"【建议提高流动性门槛】成交额 <5亿 组均涨跌 {small_amt['avg_pct']:+.2f}%，跑输 ≥5亿 容量票（{big_amt['avg_pct']:+.2f}%），建议将 min_amount_yi 提高至 5.0。"
                )

        # 3. 防守期过滤验证
        def_stat = by_env.get("防守观望") or {}
        if def_stat.get("count", 0) >= 5 and (def_stat.get("win_rate_pct") or 100) < 45.0:
            suggestions.append(
                f"【防守期纪律有效】防守观望期候选胜率仅 {def_stat['win_rate_pct']}%（均涨跌 {def_stat['avg_pct']:+.2f}%），请坚持防守期只观察不开新仓。"
            )

        # 4. 低吸触发效果验证
        if trig_yes["count"] >= 6 and trig_no["count"] >= 6:
            if (trig_yes["avg_pct"] or 0) > (trig_no["avg_pct"] or 0) + 0.5:
                suggestions.append(
                    f"【低吸买点优势明显】触发低吸组均涨跌 {trig_yes['avg_pct']:+.2f}% > 未给低吸组 {trig_no['avg_pct']:+.2f}%，继续坚持不追高、等回踩。"
                )
            elif (trig_yes["stop_rate_pct"] or 0) >= 25.0:
                suggestions.append(
                    f"【止损偏紧或支撑偏高】触发低吸组止损率达 {trig_yes['stop_rate_pct']}%，建议检查低吸区间是否偏高或适当放宽至 MA10/MA20 附近。"
                )

        # 5. 月度主题因子有效率验证
        if seas_hit["count"] >= 6 and seas_miss["count"] >= 6:
            diff_s = (seas_hit["avg_pct"] or 0) - (seas_miss["avg_pct"] or 0)
            if diff_s >= 0.5:
                suggestions.append(
                    f"【月度主题因子有效】命中当月主题组 T+1 胜率 {seas_hit['win_rate_pct']}%（均涨跌 {seas_hit['avg_pct']:+.2f}%），跑赢未命中组（{seas_miss['avg_pct']:+.2f}%），继续保持。"
                )
            elif diff_s <= -0.8:
                suggestions.append(
                    f"【月度主题因子暂未跑赢】命中组均涨跌 {seas_hit['avg_pct']:+.2f}% 弱于未命中组 {seas_miss['avg_pct']:+.2f}%，建议在 strategy_params.json 中将 seasonal_theme_bonus 调低或关闭。"
                )

        if not suggestions:
            suggestions.append(
                f"当前参数表现稳定（累计 {n} 条样本，T+1 胜率 {overall_t1['win_rate_pct']}% / 均涨跌 {overall_t1['avg_pct']:+.2f}%），维持现有参数继续跟踪。"
            )

    return {
        "params_version": str(cfg.get("version") or "1.0.0"),
        "sample_count": n,
        "min_samples_for_tuning": min_samples,
        "ready_for_tuning": ready,
        "overall_t1": overall_t1,
        "overall_t3": overall_t3,
        "by_env": by_env,
        "by_regime": by_regime,
        "triggered_vs_untriggered": {"triggered": trig_yes, "untriggered": trig_no},
        "seasonal_theme": {"hit": seas_hit, "miss": seas_miss},
        "suggestions": suggestions,
    }
