"""English output adapters. Never mutate the Chinese strategy/report payload."""
from __future__ import annotations

from html import escape
import re
from typing import Any

Row = dict[str, Any]
Section = tuple[str, list[str]]

SLOTS = {
    "盘后复盘": "After close", "09:35开盘": "09:35 Open", "10:00早盘": "10:00 Morning",
    "11:30午盘": "11:30 Midday", "13:30午后": "13:30 Afternoon", "14:30尾盘": "14:30 Late session",
    "17:15盘后终版": "17:15 Final",
}
TRANSITIONS = {
    "[🚨熊市防御切换预警]": "[Bear defense]", "[🔔牛市主升启动]": "[Bull trend]",
    "[⚠️退出牛市·转震荡]": "[Bull to range]", "[🔔解除熊市防御·转震荡]": "[Bear to range]",
    "[⚠️破MA10停开仓]": "[Below MA10 · Pause entries]", "[🔔重返MA10上方]": "[Above MA10]",
}
REGIMES = {
    "牛市主升": "Bull trend", "熊市防御": "Bear defense", "结构震荡": "Range-bound",
    "进攻窗口": "Offensive", "防守观望": "Defensive", "震荡": "Range-bound",
}
SIGNALS = {
    "红线多头": "Bullish trend", "绿线空头": "Bearish trend", "红柱加速": "Accelerating",
    "黄柱减弱": "Slowing", "绿柱下杀": "Falling", "青柱止跌": "Stabilizing",
    "20日突破": "20D breakout", "回踩反包": "Pullback reversal", "东财精选": "Eastmoney",
}
OUTCOMES = {
    "行情暂缺": "Quote unavailable", "跌破参考止损（证伪）": "Below reference stop",
    "低吸触发且达第一止盈（可减仓锁利）": "Entry and TP1 reached", "达第一止盈目标（强势拉升）": "TP1 reached",
    "触发低吸且走强": "Entry reached, strengthening", "触发低吸承接收红": "Entry reached, positive close",
    "触发低吸震荡（未破止损）": "Entry reached, stop intact", "直接高开走强（未给低吸）": "Rallied without entry",
    "高位震荡（未触及低吸区）": "Above entry range",
}
SYNC = {
    "skipped": "Sync skipped", "no_credentials": "Sync credentials unavailable",
    "fetch_error": "Sync fetch failed", "not_found": "No sync message",
    "parse_error": "Invalid sync message", "idempotent_skip": "Already synced", "synced": "Synced",
}


def value(v: Any, suffix: str = "") -> str:
    return "—" if v is None or v == "" else f"{v}{suffix}"


def name(row: Row) -> str:
    return f"{value(row.get('name'))} ({value(row.get('code'))})"


def fields(row: Row, labels: dict[str, str]) -> str:
    return " · ".join(f"{label} {row[key]}" for key, label in labels.items()
                      if row.get(key) is not None and row[key] != "")


def event_reason(reason: str) -> str:
    reasons = {
        "开盘破止损": "Opened below stop", "熊市第一止盈全出": "Bear regime · full exit at TP1",
        "第一止盈减半": "Half exit at TP1", "第一止盈全出(1手)": "One lot · full exit at TP1",
        "保本止损": "Breakeven stop", "破止损": "Stop hit", "ETF破MA20/MA60退出": "ETF below MA20/MA60",
    }
    prefix = "14:50 · " if reason.startswith("14:50尾盘") else ""
    reason = reason.removeprefix("14:50尾盘")
    if reason in reasons:
        return prefix + reasons[reason]
    for pattern, replacement in [
        (r"移动止盈破(MA\d+)", r"Trailing exit below \1"),
        (r"满(\d+)日终极时间止盈", r"Hard time exit after \1 days"),
        (r"满(\d+)日时间换股", r"Time exit after \1 days"),
        (r"低吸成交\(挂单≤(.+)\)", r"Pullback filled at or below \1"),
        (r"ETF动量换强->(.+)", r"ETF rotation to \1"),
        (r"闲置现金停泊\(20日动量(.+)\)", r"Cash allocation · 20D momentum \1"),
    ]:
        match = re.fullmatch(pattern, reason)
        if match:
            return prefix + match.expand(replacement)
    return prefix + reason


def event(row: Row) -> str:
    return " · ".join(filter(None, [
        f"{row.get('action', '')} {name(row)}",
        f"{value(row.get('shares'))} shares @ {value(row.get('price'))}",
        fields(row, {"pnl_yuan": "P&L CNY", "pnl_pct": "P&L %"}),
        event_reason(str(row.get("reason") or "")),
    ]))


def paper_lines(paper: Row) -> list[str]:
    lines = [
        fields(paper, {"equity": "Equity CNY", "initial_capital": "Initial CNY", "net_pnl_yuan": "Net CNY",
                       "total_return_pct": "Return %", "cash": "Cash CNY", "market_value": "Holdings CNY"}),
        fields(paper, {"position_ratio_pct": "Exposure %", "max_dd_pct": "Max drawdown %",
                       "curr_dd_pct": "Current drawdown %", "closed_trades_count": "Closed trades",
                       "win_rate_pct": "Win rate %", "last_settled_date": "Last settlement",
                       "tail_locked_date": "Last 14:50 lock"}),
    ]
    positions = list(paper.get("positions") or [])
    if paper.get("etf_position"):
        positions.append(paper["etf_position"])
    for pos in positions:
        lines.append(name(pos) + " · " + fields(pos, {
            "shares": "Shares", "buy_price": "Cost", "last_price": "Last", "pnl_pct": "P&L %",
            "pnl_yuan": "P&L CNY", "stop_loss": "Stop", "be_trigger": "1R", "tp1": "TP1",
            "hold_days": "Days",
        }) + (" · Trailing after TP1" if pos.get("tp1_done") else ""))
    if not positions:
        lines.append("No open positions.")
    for order in paper.get("pending_orders") or []:
        lines.append("Pending · " + name(order) + " · " + fields(order, {
            "entry_high": "Entry ≤", "stop_loss_ref": "ATR stop", "take_profit_1": "TP1",
        }))
    lines.extend(event(e) for e in paper.get("today_events") or [])
    return [line for line in lines if line]


def _market(payload: Row) -> list[Section]:
    market = payload.get("market") or {}
    lines = [f"{idx} · " + fields(q, {"close": "Last", "pct_chg": "Change %", "amount_yi": "CNY 100M"})
             for idx, q in (market.get("indices") or {}).items()]
    lines.extend([
        fields(market, {"total_turnover_yi": "Turnover (CNY 100M)", "turnover_diff_yi": "Change (CNY 100M)"}),
        fields(market.get("breadth") or {}, {"up": "Up", "down": "Down", "flat": "Flat", "up_ratio_pct": "Up %"}),
        fields(market.get("sentiment") or {}, {"zt_count": "Limit up", "dt_count": "Limit down",
               "zb_count": "Reopened", "zb_rate_pct": "Reopen %", "prev_zt_avg_pct": "Prior limit-ups %"}),
    ])
    ladder = payload.get("ladder") or {}
    themes = [f"Longest streak {value(ladder.get('max_boards'))} · " + ", ".join(ladder.get("top_leaders") or [])]
    for label, row in (ladder.get("ladder_summary") or {}).items():
        level = str(label).replace("首板", "1B").replace("连板", "B").replace("板", "B").replace("及以上", "+")
        samples = [re.sub(r"\((\d+)板/", r"(\1B/", x) for x in row.get("samples") or []]
        themes.append(f"{level} · {row.get('count', 0)} stocks · " + ", ".join(samples))
    for ind in ladder.get("hot_industries") or []:
        themes.append(f"{ind.get('industry')} · {ind.get('zt_count')} limit-ups · Leader {ind.get('leader')}")
    concepts = payload.get("concepts") or {}
    for key in ("top_concepts", "holding_concepts"):
        for c in concepts.get(key) or []:
            title = c.get("matched_name") or c.get("name") or c.get("query")
            themes.append(f"{title} · " + fields(c, {"pct_chg": "Change %", "up_count": "Up", "down_count": "Down",
                                                      "leader": "Leader", "leader_pct": "Leader %"}))
            for i, tier in enumerate(("tier1_leaders", "tier2_strong", "tier3_first_zt"), start=1):
                if c.get(tier):
                    themes.append(f"Tier {i} · " + ", ".join(c[tier]))
    lhb = payload.get("lhb") or {}
    seats = ["Published after close." if payload.get("is_intraday") else f"Listed stocks {lhb.get('total_listed', 0)}"]
    for key, label in (("watch_hits", "Watched"), ("top_net_buy", "Top net buying")):
        for row in lhb.get(key) or []:
            seats.append(f"{label} · {name(row)} · " + fields(row, {"pct_chg": "Change %", "net_buy_wan": "Net CNY 10k"}))
            for side in ("buy", "sell"):
                if row.get(side + "_seats"):
                    seats.append(side.title() + " · " + ", ".join(row[side + "_seats"]))
    return [("Market and sentiment", lines), ("Limit-up streaks and themes", themes), ("Dragon–Tiger list", seats)]


def _risk(payload: Row) -> Section:
    s = payload.get("strategy") or {}
    info = s.get("market_regime_info") or {}
    transition = s.get("regime_transition") or {}
    ma10 = {True: "Above MA10", False: "Below MA10 · Pause new entries"}.get(s.get("index_ma10_ok"), "MA10 unconfirmed")
    regime = REGIMES.get(s.get("market_regime"), "Unconfirmed")
    grade = REGIMES.get(s.get("env_grade"), "Unconfirmed")
    cap = str(s.get("suggested_total_position") or "—").split("（")[0]
    lines = [TRANSITIONS.get(transition.get("subject_tag"), ""), f"{regime} · {ma10} · Exposure band {cap}",
             f"Sentiment {grade} · Score {value(s.get('env_score'))}",
             fields(info, {"breadth_ma60_pct": "Above MA60 %", "trailing_ma": "Trail", "max_hold_days": "Day limit"})]
    if s.get("env_grade") == "防守观望":
        lines.append("Defensive watch only. Pause new entries.")
    if payload.get("holdings_sync"):
        lines.append(SYNC.get(payload["holdings_sync"].get("status"), "Sync status unavailable"))
    for check in s.get("holding_checks") or []:
        verdict = check.get("v33_analysis") or {}
        status = {"danger": "Stop triggered", "trim": "Trim at target", "defend": "Reduce exposure",
                  "buy_ok": "Pullback allowed", "hold": "Hold along the trend"}.get(verdict.get("verdict_level"), "Review")
        lines.append(f"{name(check)} · {status} · " + fields(check.get("dynamic_exit") or {}, {
            "shares": "Shares", "effective_stop": "Effective stop", "atr_stop_ref": "ATR stop",
            "be_trigger_price": "1R trigger", "be_stop_price": "Breakeven stop", "tp1_price": "TP1",
            "trail_ma_name": "Trail", "trail_ma_val": "Level",
        }))
        exit_plan = check.get("dynamic_exit") or {}
        if exit_plan.get("be_triggered"):
            lines.append("1R reached. The breakeven stop is active.")
        if exit_plan.get("tp1_triggered"):
            lines.append("TP1 reached. Check the remaining position and trailing level.")
        if exit_plan.get("is_deep_underwater"):
            lines.append("Large unrealized loss. Check the effective stop.")
        signals = check.get("eastmoney_signals") or {}
        lines.append(" · ".join(SIGNALS.get(signals.get(k), "") for k in ("trend_state", "hist_state")).strip(" ·"))
        if "add_allowed" in verdict:
            lines.append("Adding allowed by position rules." if verdict["add_allowed"] else "Do not add.")
        slate = verdict.get("clean_slate") or {}
        if slate:
            lines.append(f"Fresh-entry checks passed {slate.get('passed', 0)}/{slate.get('total', 0)}")
            lines.append(fields(slate.get("plan") or {}, {"entry_zone": "Entry", "stop_loss_ref": "Stop",
                                                         "take_profit_1": "TP1", "breakeven_trigger": "1R"}))
    return "Risk controls", lines


def _holdings(payload: Row) -> Section:
    lines = []
    for h in payload.get("holdings") or []:
        if h.get("error"):
            lines.append(name(h) + " · Quote unavailable. Check the data source.")
            continue
        lines.append(name(h) + " · " + fields(h.get("latest") or {}, {
            "close": "Last", "pct_chg": "Change %", "relative_to_sh_pct": "vs SSE (pp)",
            "turnover_rate_pct": "Turnover %", "amount_yi": "CNY 100M",
        }))
        lines.append(fields(h.get("position_info") or {}, {
            "shares": "Shares", "cost": "Cost", "market_value": "Value CNY", "position_pct": "Weight %",
            "pnl_pct": "P&L %", "pnl_yuan": "P&L CNY", "stop_loss": "Hard stop", "dist_to_stop_pct": "Stop distance %",
        }))
        levels = fields(h.get("levels") or {}, {"nearest_support": "Support", "nearest_resistance": "Resistance"})
        lines.append(levels.replace("20日低点", "20D low").replace("20日高点", "20D high")
                     .replace("5%防守参考", "5% buffer").replace("上方无近端均线压制", "no nearby MA above"))
        indicators = ("ma5", "ma10", "ma20", "ma60", "macd_dif", "macd_dea", "macd_hist", "kdj_k",
                      "kdj_d", "kdj_j", "rsi6", "rsi14", "vol_ratio_5d", "atr14")
        lines.append(fields(h.get("indicators") or {}, {k: k.upper().replace("_", " ") for k in indicators}))
        if h.get("concepts"):
            lines.append("Themes · " + ", ".join(h["concepts"]))
        for a in h.get("announcements") or []:
            tag = {"风险关注": "Risk", "重要催化": "Catalyst"}.get(a.get("tag"), "Filing")
            lines.append(f"{tag} · {a.get('date', '')} · {a.get('title', '')}")
    return "Holdings and filings", lines or ["No tracked holdings."]


def _candidate(row: Row) -> str:
    board = row.get("board") or row.get("screener_type")
    parts = [name(row), SIGNALS.get(board, board), ", ".join(row.get("groups") or [])]
    signals = row.get("eastmoney_signals") or row
    parts.extend(SIGNALS.get(signals.get(k)) for k in ("trend_state", "hist_state"))
    if row.get("is_held"):
        parts.append("Already held")
    if row.get("is_resonance"):
        parts.append("Also in main pool")
    parts.append(fields(row, {
        "close": "Last", "pct_chg": "Change %", "amount_yi": "CNY 100M", "rsi6": "RSI6",
        "vol_ratio": "Volume ratio", "vol_ratio_5d": "5D volume ratio", "mom20_pct": "20D momentum %",
        "entry_zone": "Entry", "stop_loss_ref": "ATR stop", "breakeven_trigger": "1R",
        "breakeven_stop": "Breakeven stop", "take_profit_1": "TP1", "rr_ratio": "Reward/risk",
        "suggested_shares": "Shares", "suggested_amount_yuan": "CNY",
    }))
    for missing in row.get("missing") or []:
        parts.append(missing.replace("涨跌", "Change ").replace("非回踩", " outside pullback range")
                     .replace("放量", "High volume ").replace("乖离", "Deviation "))
    if row.get("anno_note"):
        parts.append({"含重要催化公告": "Catalyst filing", "近10日无风险公告": "No risk filings in 10 days"}
                     .get(row["anno_note"], row["anno_note"]))
    return " · ".join(str(x) for x in parts if x)


def _screens(payload: Row, plan: bool) -> list[Section]:
    c = payload.get("candidates") or {}
    lines = [fields(c, {"scanned_count": "Scanned", "excluded_by_anno": "Excluded by filings"})]
    if c.get("env_warning"):
        lines.append("Watch only. The market filter blocks new positions.")
    if c.get("source_boards"):
        lines.append("Sources · " + ", ".join(c["source_boards"]))
    if (c.get("seasonal") or {}).get("is_caution_month"):
        lines.append("Seasonal caution month.")
    lines.extend(_candidate(x) for x in c.get("items") or [])
    if not c.get("items"):
        lines.append("No qualifying pullbacks.")
    sections = [("Pullback candidates", lines)]
    if not plan:
        review = []
        for key, label in (("prev_review", "T+1"), ("prev_review_t3", "T+3")):
            r = c.get(key)
            if r:
                review.append(label + " · " + fields(r, {
                    "prev_date": "From", "total": "Total", "up_count": "Up", "win_rate_pct": "Win %",
                    "avg_pct": "Mean %", "triggered_count": "Filled", "tp_hit_count": "TP1", "stop_hit_count": "Stops",
                }))
                for item in r.get("items") or []:
                    review.append(name(item) + " · " + fields(item, {
                        "prev_close": "Prior", "today_close": "Last", "t1_pct": "T+1 %", "t3_pct": "T+3 %",
                    }))
                    if item.get("trigger_status") in OUTCOMES:
                        review[-1] += " · " + OUTCOMES[item["trigger_status"]]
        evolution = c.get("evolution") or {}
        for key, label in (("overall_t1", "T+1"), ("overall_t3", "T+3")):
            if evolution.get(key):
                review.append("Ledger " + label + " · " + fields(evolution[key], {
                    "count": "Samples", "win_rate_pct": "Win %", "avg_pct": "Mean %", "stop_rate_pct": "Stops %",
                }))
        if review:
            sections.append(("Candidate review", review))
    w = payload.get("watchlist_monitor") or {}
    if w.get("enabled"):
        watch = [fields(w, {"total_watchlist_codes": "Total", "active_scanned_count": "Active",
                            "stage2_total_count": "Stage 2"})]
        for key, label in (("buy_signals", "Pullback"), ("stage2_watch", "Stage 2")):
            watch.extend(f"{label} · " + _candidate(x) for x in w.get(key) or [])
        sections.append(("Eastmoney watchlist", watch))
    if c.get("eastmoney_picks") or c.get("eastmoney_trade_orders") or w.get("eastmoney_picks"):
        picks = [fields(c, {"eastmoney_market_scanned": "Scanned", "eastmoney_total_hits": "Hits"})]
        seen = set()
        for x in [*(c.get("eastmoney_picks") or []), *(w.get("eastmoney_picks") or [])]:
            if x.get("code") not in seen:
                picks.append(_candidate(x))
                seen.add(x.get("code"))
        picks.extend("Paper order · " + _candidate(x) for x in c.get("eastmoney_trade_orders") or [])
        sections.append(("Eastmoney screen", picks))
    etf = payload.get("etf_overlay") or {}
    if etf.get("enabled"):
        target = etf.get("target")
        rotation = ["Target · " + _candidate(target) if target else "No qualifying ETF. Stay in cash.",
                    fields(etf, {"max_premium_pct": "Premium limit %", "available_cash_ref": "Cash CNY"})]
        if etf.get("idle_alloc_pct") is not None:
            rotation.append(f"Idle cash allocation {etf['idle_alloc_pct']:.0%}. Stock orders take priority.")
        if etf.get("runner_up"):
            rotation.append("Alternative · " + name(etf["runner_up"]))
        for item in etf.get("items") or []:
            rotation.append(name(item) + (" · Qualified · " if item.get("qualified") else " · Watch · ")
                            + fields(item, {"close": "Last", "ma20": "MA20", "ma60": "MA60", "mom20_pct": "20D %"}))
        sections.append(("T+0 ETF rotation", rotation))
    return sections


def render(title: str, sections: list[Section]) -> tuple[str, str]:
    """Format the same rows for Markdown and email. Escape all HTML at the boundary."""
    plain = ["# " + title]
    html = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width,initial-scale=1"></head>',
            '<body style="background:#f1f5f9;color:#14243b;font:15px/1.55 Arial,sans-serif;margin:0;padding:12px">',
            '<main style="max-width:760px;margin:auto;overflow-wrap:anywhere">',
            f'<h1 style="background:#10233e;color:white;padding:18px;font-size:20px">{escape(title)}</h1>']
    for heading, rows in sections:
        plain.extend(["", "## " + heading])
        html.extend(['<section style="background:white;margin:12px 0;padding:12px 18px">',
                     f'<h2 style="color:#036486;font-size:17px;margin:0">{escape(heading)}</h2>'])
        for line in filter(None, rows):
            plain.append("- " + line)
            html.append(f'<p style="border-top:1px solid #e2e8f0;padding-top:8px;margin:8px 0">{escape(line)}</p>')
        html.append("</section>")
    html.append("</main></body></html>")
    return "\n".join(plain), "\n".join(html)


def english_report(payload: Row, *, plan: bool = False, compact: bool = False) -> tuple[str, str, str]:
    day = payload.get("trade_date", "")
    s = payload.get("strategy") or {}
    transition = (s.get("regime_transition") or {}).get("subject_tag")
    slot = payload.get("slot_label") or ("Intraday" if payload.get("is_intraday") else "After close")
    title = "Trading plan" if plan else "A-share radar · " + SLOTS.get(slot, slot)
    title += f" · {day}"
    subject = " ".join(filter(None, [TRANSITIONS.get(transition), "[Muse]", title, REGIMES.get(s.get("market_regime"))]))
    sections = [_risk(payload)]
    if not plan:
        sections.extend(_market(payload))
    sections.append(_holdings(payload))
    if not compact:
        sections.extend(_screens(payload, plan))
        if payload.get("paper_account"):
            sections.append(("Paper account", paper_lines(payload["paper_account"])))
    warnings = [f"{key} · {len(payload[key]['errors'])} data source error(s). Results may be incomplete."
                for key in ("market", "ladder", "concepts", "lhb", "candidates", "etf_overlay", "watchlist_monitor")
                if (payload.get(key) or {}).get("errors")]
    if warnings:
        sections.append(("Data quality", warnings))
    sections.append(("Research only", ["Prices are in CNY. Paper fills are simulated. No brokerage orders are sent."]))
    return subject, *render("Muse · " + title, sections)
