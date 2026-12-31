"""Deterministic in-memory market for --demo. Never load accounts, reports or feeds."""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

from intraday_radar import analytics as calc
from intraday_radar.config import BREADTH_BINS, CORE_INDICES, FAST_LOOP_SEC

_THEMES = ("储能", "智能制造", "芯片设计", "光通信", "创新药", "卫星导航")
_REGIME = {"regime_key": "osc", "max_positions": 3, "slot_mult": 1.0, "tp_rr": 2.0}
_PARAMS = {"reference_capital_yuan": 65000.0}
_START = dt.datetime(2026, 3, 30, 10, 30)


def _reports() -> list[dict[str, Any]]:
    reports = []
    day = _START.date()
    for k in range(20):
        day -= dt.timedelta(days=1)
        while day.weekday() >= 5:
            day -= dt.timedelta(days=1)
        wave = math.sin(k * 0.68)
        reports.append({
            "trade_date": day.strftime("%Y%m%d"),
            "market": {
                "indices": {"上证指数": {"close": 3200 + 60 * wave, "pct_chg": wave}},
                "total_turnover_yi": 14200 + round(2400 * wave),
                "sentiment": {
                    "prev_zt_avg_pct": 3 * wave, "zt_count": 43 + round(31 * wave),
                    "zb_count": 21 - round(7 * wave), "dt_count": 12 - round(10 * wave),
                },
            },
            "ladder": {"max_boards": 5 + round(3 * wave)},
        })
    return reports[::-1]


def _universe(tick: int):
    quotes, concepts, previous, limits, failed = {}, {}, [], [], []
    for i, theme in enumerate(_THEMES):
        for j, base_pct in enumerate((10, 10, 6.2, 1.5, -0.8, -3.7)):
            code = f"6099{i}{j}"
            name = f"示例{theme[:2]}{j + 1}"
            concepts[code] = [theme]
            sealed = j == 0 or (j == 1 and i < 3)
            pct = 10.0 if sealed else round(min(7, base_pct) - 0.45 * i + 0.4 * math.sin(tick / 4 + i + j), 2)
            close = 11 + i * 3 + j
            price = round(close * (1 + pct / 100), 2)
            quotes[code] = {
                "code": code, "name": name, "price": price, "close": close,
                "high": max(close, price), "pct_chg": pct, "amount_yi": 9 + i + j,
                "vwap_diff_pct": 0.32, "turnover_rate": 4.5,
            }
            row = {"code": code, "name": name, "industry": theme}
            boards = max(1, 5 - i - j * 2)
            if (sealed and boards > 1) or j in (3, 4):
                previous.append({**row, "boards": boards - 1 if sealed else 1})
            if sealed:
                limits.append({
                    **row, "boards": boards, "seal_yi": round(7 - i - j * 0.6, 1),
                    "first_time": f"09:{31 + i * 4 + j:02}", "open_times": j,
                })
            elif j == 1:
                failed.append(row)
    return quotes, concepts, previous, limits, failed


def _breadth():
    counts = [13, 43, 180, 459, 727, 105, 958, 975, 451, 281, 78]
    return {
        "up": sum(counts[6:]), "flat": counts[5], "down": sum(counts[:5]), "median_pct": 0.68,
        "hist": [{"label": label, "color": color, "count": n}
                 for (label, _, _, color), n in zip(BREADTH_BINS, counts)],
    }


class DemoEngine:
    """Use the dashboard's regular calculations with an isolated virtual clock."""

    def __init__(self) -> None:
        self.tick = 0
        self.latest_snapshot: dict[str, Any] | None = None
        self.details: dict[str, dict[str, Any]] = {}
        self.reports = _reports()

    def get_stock_detail_sync(self, code: str) -> dict[str, Any] | None:
        return self.details.get(code)

    async def refresh(self, force_slow: bool = False) -> dict[str, Any]:
        tick = self.tick
        now = _START + dt.timedelta(seconds=tick * FAST_LOOP_SEC)
        minute = 60 + (tick * FAST_LOOP_SEC) // 60
        quotes, concepts, previous, limits, failed = _universe(tick)
        emotion = calc.compute_emotion_metrics(previous, limits, failed, [], quotes)
        gate = calc.evaluate_regime_gate(emotion["score"], emotion["crash_rate_pct"], 0)
        for field, key in (("score", "score_series"), ("seal_rate_pct", "seal_series"),
                           ("promo_rate_pct", "promo_series")):
            emotion[key] = [
                {"t": (now - dt.timedelta(minutes=i * 3)).strftime("%H:%M"),
                 "v": round(max(0, min(100, emotion[field] + 4 * math.sin(i / 2) - 0.3 * i)), 1)}
                for i in range(20, -1, -1)
            ]
        emotion["zb_series"] = [
            {"t": pt["t"], "zt": round(len(limits) * i / 20), "zb": round(len(failed) * i / 20)}
            for i, pt in enumerate(emotion["score_series"])
        ]
        ladder = calc.compute_ladder_and_locomotives(limits, previous, concepts)
        quadrant = calc.compute_quadrant(limits, failed, quotes, concepts)
        flow = calc.compute_flow_and_resonance(
            regime_gate=gate, quadrant=quadrant, ladder=ladder, today_zt_pool=limits,
            quotes_by_code=quotes, diff_metrics={c: {"net_20s_w": 960, "net_3m_w": 3100} for c in quotes},
            watchlist_groups={c: concepts[c] for c in quotes if c.endswith("4")},
            stage2_meta={c: {"atr14": 0.51} for c in quotes if c.endswith("3")},
            active_pool=list(quotes.values()), concept_map=concepts, regime_info=_REGIME,
            strategy_params=_PARAMS, now_hhmm=now.strftime("%H:%M"),
        )
        signals = calc.detect_signals(now.strftime("%Y%m%d"), now.strftime("%H:%M:%S"),
                                      gate, flow, [], ladder["locomotives"])
        holdings = calc.build_holdings_list({"holdings": [
            {"code": "609903", "cost": 13.0, "shares": 400},
            {"code": "609914", "cost": 19.0, "shares": 200, "stop_loss": 17.7},
        ]}, {}, None, quotes, _REGIME, _PARAMS)
        etfs = [
            {"name": f"示例{name}ETF", "code": f"51999{i}", "category": name,
             "close": 1 + 0.25 * i, "pct_chg": 0.7 - i * 0.2, "mom20_pct": 3.2 - i,
             "premium_pct": 0.2 + i * 0.6, "qualified": i < 3}
            for i, name in enumerate(("黄金", "国债", "能源", "科技", "宽基", "消费"))
        ]
        daily = [{"d": r["trade_date"][4:6] + "-" + r["trade_date"][6:],
                  "v": round(r["market"]["total_turnover_yi"] / 10000, 2)} for r in self.reports[-10:]]
        self.details = {
            code: {"code": code, "name": q["name"], "pct": q["pct_chg"], "concepts": concepts[code],
                   **calc.build_trade_card_for_stock(code, q, {"atr14": 0.51}, _REGIME, _PARAMS)}
            for code, q in quotes.items()
        }
        self.latest_snapshot = {
            "data_mode": "demo", "is_trading_time": False, "countdown_sec": FAST_LOOP_SEC,
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "indices": [{**idx, "price": round(base + math.sin(tick / 5 + i), 2),
                         "pct": round(0.9 - i * 0.3, 2), "amount_yi": 2250 + 400 * i}
                        for i, (idx, base) in enumerate(zip(CORE_INDICES, (3200, 10200, 2060, 4065, 1050)))],
            "regime": gate, "emotion": emotion, "breadth": _breadth(),
            "yesterday_sb": calc.compute_yesterday_sb(previous, {s["code"] for s in limits},
                                                       quotes, concepts, minute_idx=minute),
            "volume": calc.compute_u_curve_volume(5650 + tick * 4, daily[-1]["v"] * 10000, daily, minute),
            "ladder": ladder, "quadrant": quadrant, "flow": flow, "holdings": holdings,
            "etf_overlay": calc.build_etf_overlay_panel({"etf_overlay": {"items": etfs}}, _PARAMS, {}, gate["mode"]),
            "signals": {"items": signals, "total": len(signals),
                        "focus_count": sum(s["is_focus"] for s in signals)},
        }
        self.tick = (tick + 1) % (3600 // FAST_LOOP_SEC)
        return self.latest_snapshot
