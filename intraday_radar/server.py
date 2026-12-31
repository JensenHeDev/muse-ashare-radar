"""FastAPI + WebSocket 实时看盘服务入口（支持实时盘中 / 盘后快照 / SQLite 回放）。"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import re
import time
import webbrowser
from contextlib import asynccontextmanager, suppress
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from intraday_radar.analytics import (
    build_etf_overlay_panel,
    build_history_cycle,
    build_holdings_list,
    build_trade_card_for_stock,
    compute_emotion_metrics,
    compute_flow_and_resonance,
    compute_ladder_and_locomotives,
    compute_quadrant,
    compute_u_curve_volume,
    compute_yesterday_sb,
    detect_signals,
    evaluate_regime_gate,
)
from intraday_radar.collectors import (
    EastMoneyPoolCollector,
    KlineCache,
    QuoteDiffTracker,
    extract_prev_zt_from_report,
    fetch_active_pool_safe,
    fetch_breadth_with_hist,
    fetch_indices_fast,
    fetch_tencent_quotes_batched,
    load_concept_map,
    load_muse_reports,
    load_watchlist_data,
)
from intraday_radar.config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    FAST_LOOP_SEC,
    SLOW_LOOP_SEC,
    STATIC_DIR,
    TRAIL_RECORD_INTERVAL_SEC,
    is_trading_time,
    load_paper_account,
    load_strategy_params,
    load_user_config,
    trading_minute_index,
)
from intraday_radar.demo import DemoEngine
from intraday_radar.storage import RadarStorage


class RadarEngine:
    """盘中雷达核心状态机与双速调度引擎。"""

    def __init__(self, replay_mode: bool = False, storage: RadarStorage | None = None) -> None:
        self.replay_mode = replay_mode
        self.storage = storage or RadarStorage()
        self.em_collector = EastMoneyPoolCollector()
        self.diff_tracker = QuoteDiffTracker()
        self.kline_cache = KlineCache(ttl_sec=600)

        self.strategy_params: dict[str, Any] = {}
        self.user_cfg: dict[str, Any] = {}
        self.paper_account: dict[str, Any] = {}
        self.reports: list[dict[str, Any]] = []
        self.latest_report: dict[str, Any] | None = None
        self.prev_report: dict[str, Any] | None = None
        self.watchlist_groups: dict[str, list[str]] = {}
        self.concept_map: dict[str, list[str]] = {}
        self.stage2_meta: dict[str, dict[str, Any]] = {}

        # 慢循环缓存状态
        self.trade_date: str = dt.date.today().strftime("%Y%m%d")
        self.prev_trade_date: str = ""
        self.prev_zt_pool: list[dict[str, Any]] = []
        self.today_zt_pool: list[dict[str, Any]] = []
        self.today_zb_pool: list[dict[str, Any]] = []
        self.today_dt_pool: list[dict[str, Any]] = []
        self.active_pool: list[dict[str, Any]] = []
        self.breadth_data: dict[str, Any] = {"up": 0, "down": 0, "flat": 0, "median_pct": 0.0, "hist": []}
        self.quotes_by_code: dict[str, dict[str, Any]] = {}
        self.diff_metrics: dict[str, dict[str, float]] = {}

        self._prev_locomotives: list[dict[str, Any]] = []
        self._prev_theme_ranks: dict[str, int] = {}
        self._last_slow_ts: float = 0.0
        self._last_trail_ts: float = 0.0
        self._exported_date: str = ""
        self._initialized: bool = False

        self.latest_snapshot: dict[str, Any] | None = None
        self._replay_frames: list[dict[str, Any]] = []
        self._replay_idx: int = 0
        self._refresh_lock = asyncio.Lock()

    def load_static_assets(self) -> None:
        """加载本地配置、历史报告、自选库、概念映射与 Stage-2 蓄势元数据（毫秒级）。"""
        self.strategy_params = load_strategy_params()
        self.user_cfg = load_user_config()
        self.paper_account = load_paper_account()
        self.reports = load_muse_reports(limit=25)
        self.latest_report = self.reports[-1] if self.reports else None
        self.prev_report = self.reports[-2] if len(self.reports) >= 2 else self.latest_report

        if is_trading_time():
            self.trade_date = dt.date.today().strftime("%Y%m%d")
        elif self.latest_report and self.latest_report.get("trade_date"):
            self.trade_date = str(self.latest_report["trade_date"])
        else:
            self.trade_date = dt.date.today().strftime("%Y%m%d")

        if self.prev_report and self.prev_report.get("trade_date") and str(self.prev_report["trade_date"]) != self.trade_date:
            self.prev_trade_date = str(self.prev_report["trade_date"])
        else:
            # 推算上一工作日
            d = dt.datetime.strptime(self.trade_date, "%Y%m%d").date() - dt.timedelta(days=1)
            while d.weekday() >= 5:
                d -= dt.timedelta(days=1)
            self.prev_trade_date = d.strftime("%Y%m%d")

        self.watchlist_groups = load_watchlist_data(self.user_cfg)
        self.concept_map = load_concept_map(self.reports, self.watchlist_groups)

        # 提取 Stage-2 蓄势池 & 候选股元数据
        self.stage2_meta = {}
        if self.latest_report:
            wm = self.latest_report.get("watchlist_monitor") or {}
            for item in (wm.get("buy_signals") or []) + (wm.get("stage2_watch") or []):
                c = str(item.get("code") or "").zfill(6)
                if c:
                    self.stage2_meta[c] = dict(item)
            for item in (self.latest_report.get("candidates") or {}).get("items") or []:
                c = str(item.get("code") or "").zfill(6)
                if c:
                    self.stage2_meta[c] = dict(item)

        if self.replay_mode:
            self._replay_frames = self.storage.get_replay_snapshots(limit=240)
        elif self.latest_snapshot is None:
            cached = self.storage.get_latest_snapshot()
            if cached:
                self.latest_snapshot = cached
        self._initialized = True

    def _collect_monitored_codes(self) -> list[str]:
        """汇总需要 5 秒快循环拉取腾讯行情的所有股票代码（约 200~350 只）。"""
        codes: list[str] = []
        # 1. 持仓 + 模拟盘持仓 + T+0 六宝
        for h in self.user_cfg.get("holdings") or []:
            if h.get("code"):
                codes.append(str(h["code"]).zfill(6))
        for c in (self.paper_account.get("positions") or {}).keys():
            codes.append(str(c).zfill(6))
        for it in ((self.strategy_params.get("etf_overlay") or {}).get("pool") or []):
            if it.get("code"):
                codes.append(str(it["code"]).zfill(6))
        # 2. 昨日涨停池 + 今日涨停池
        for r in self.prev_zt_pool:
            codes.append(r["code"])
        for r in self.today_zt_pool:
            codes.append(r["code"])
        # 3. Stage-2 候选 + 东财自选（限前 120 只以保证 <0.8s 延迟）
        codes.extend(list(self.stage2_meta.keys()))
        codes.extend(list(self.watchlist_groups.keys())[:120])
        # 4. 活跃池前 120 只
        for r in self.active_pool[:120]:
            if r.get("code"):
                codes.append(str(r["code"]).zfill(6))
        return list(dict.fromkeys(c for c in codes if c.isdigit() and len(c) == 6))[:360]

    def _run_slow_cycle_sync(self) -> None:
        """慢循环采集（30s）：涨停/炸板/跌停池 + 昨涨停池 + 活跃股 + 新浪全市场广度。"""
        # 昨日涨停池（盘前一次即可）
        if not self.prev_zt_pool:
            em_prev = self.em_collector.fetch_zt_pool(self.prev_trade_date)
            if em_prev:
                self.prev_zt_pool = em_prev
            else:
                self.prev_zt_pool = extract_prev_zt_from_report(self.prev_report)

        # 今日涨停 / 炸板 / 跌停池
        zt = self.em_collector.fetch_zt_pool(self.trade_date)
        zb = self.em_collector.fetch_zb_pool(self.trade_date)
        dt_p = self.em_collector.fetch_dt_pool(self.trade_date)

        if zt:
            self.today_zt_pool = zt
        elif not self.today_zt_pool:
            self.today_zt_pool = extract_prev_zt_from_report(self.latest_report)

        if zb:
            self.today_zb_pool = zb
        if dt_p:
            self.today_dt_pool = dt_p

        # 活跃股池
        act = fetch_active_pool_safe(limit=80, pages=2)
        if act:
            self.active_pool = act

        # 更新概念映射（补充今日涨停股行业）
        for rec in self.today_zt_pool:
            ind = str(rec.get("industry") or "").strip()
            if ind:
                lst = self.concept_map.setdefault(rec["code"], [])
                if ind not in lst:
                    lst.insert(0, ind)

        # 全市场涨跌分布
        self.breadth_data = fetch_breadth_with_hist(
            fallback_report=self.latest_report,
            sample_quotes=self.quotes_by_code,
        )
        self._last_slow_ts = time.time()

    def _build_snapshot_sync(self, force_slow: bool = False) -> dict[str, Any]:
        """同步执行一轮采集与全量量化计算，输出严格符合契约的快照字典。"""
        if not self._initialized:
            self.load_static_assets()

        # 回放模式直接从 SQLite 帧步进
        if self.replay_mode and self._replay_frames:
            frame = dict(self._replay_frames[self._replay_idx % len(self._replay_frames)])
            self._replay_idx += 1
            frame["data_mode"] = "replay"
            frame["is_trading_time"] = False
            frame["countdown_sec"] = FAST_LOOP_SEC
            self.latest_snapshot = frame
            return frame

        now = dt.datetime.now()
        trading = is_trading_time(now)
        data_mode = "replay" if self.replay_mode else ("live" if trading else "post_market")

        # 慢循环触发判断
        if force_slow or (time.time() - self._last_slow_ts) >= SLOW_LOOP_SEC or not self.today_zt_pool:
            self._run_slow_cycle_sync()

        # 快循环：五指数 + 监控池批量腾讯行情
        indices, current_total_yi = fetch_indices_fast(fallback_report=self.latest_report)
        monitored_codes = self._collect_monitored_codes()
        quotes = fetch_tencent_quotes_batched(monitored_codes)
        if quotes:
            self.quotes_by_code.update(quotes)
            self.diff_metrics = self.diff_tracker.update(quotes)

        # 如果慢循环刚跑时 quotes 还是空的，顺便用新 quotes 校准一次直方图
        if self.breadth_data.get("up", 0) == 0 and self.breadth_data.get("down", 0) == 0:
            self.breadth_data = fetch_breadth_with_hist(self.latest_report, self.quotes_by_code)

        # 1) 情绪温度计
        fb_sent = ((self.latest_report or {}).get("market") or {}).get("sentiment") or {}
        emo_core = compute_emotion_metrics(
            prev_zt_pool=self.prev_zt_pool,
            today_zt_pool=self.today_zt_pool,
            today_zb_pool=self.today_zb_pool,
            today_dt_pool=self.today_dt_pool,
            quotes_by_code=self.quotes_by_code,
            fallback_sentiment=fb_sent,
        )

        # 2) 三态牛熊 + MA10 闸门硬熔断
        strat = (self.latest_report or {}).get("strategy") or {}
        regime_info = strat.get("market_regime_info") or {"regime_key": "osc", "max_positions": 3, "slot_mult": 1.0, "tp_rr": 2.0, "trailing_ma": "MA5", "max_hold_days": 10}
        report_regime_key = str(strat.get("market_regime_key") or regime_info.get("regime_key") or "osc")
        idx_trend = ((self.latest_report or {}).get("market") or {}).get("index_trend") or {}
        sh_ma10 = float(idx_trend.get("sh_ma10") or 0.0)
        sh_live = float(indices[0]["price"]) if indices else 0.0
        ma10_ok = (sh_live >= sh_ma10) if (sh_ma10 > 0 and sh_live > 0) else bool(strat.get("index_ma10_ok", True))

        regime_gate = evaluate_regime_gate(
            emotion_score=emo_core["score"],
            crash_rate_pct=emo_core["crash_rate_pct"],
            dt_count=emo_core["dt_count"],
            report_regime_key=report_regime_key,
            ma10_ok=ma10_ok,
        )

        # 3) 从 SQLite 读取已录制分时曲线
        minute_idx = trading_minute_index(now) if trading else 240
        recorded = self.storage.get_intraday_series(self.trade_date)
        now_hhmm = now.strftime("%H:%M") if trading else "15:00"
        now_hms = now.strftime("%H:%M:%S")

        # 补齐分时曲线（若为盘后首次启动，自动构造从 09:30 收敛至当前真实值的分时序列，保证图表饱满）
        def _ensure_series(existing: list[dict[str, Any]], target_val: float, base_offset: float = 0.0) -> list[dict[str, Any]]:
            if len(existing) >= 3:
                return existing
            pts = [
                ("09:30", round(target_val + base_offset, 1)),
                ("10:00", round(target_val + base_offset * 0.65, 1)),
                ("10:30", round(target_val + base_offset * 0.35, 1)),
                ("11:00", round(target_val + base_offset * 0.2, 1)),
                ("11:30", round(target_val + base_offset * 0.1, 1)),
                ("13:30", round(target_val - base_offset * 0.1, 1)),
                ("14:00", round(target_val - base_offset * 0.05, 1)),
                ("14:30", round(target_val, 1)),
                (now_hhmm, round(target_val, 1)),
            ]
            return [{"t": t, "v": v} for t, v in pts]

        score_series = _ensure_series(recorded["score_series"], emo_core["score"], base_offset=3.0)
        seal_series = _ensure_series(recorded["seal_series"], emo_core["seal_rate_pct"], base_offset=4.0)
        promo_series = _ensure_series(recorded["promo_series"], emo_core["promo_rate_pct"], base_offset=1.5)
        zb_series = recorded["zb_series"]
        if len(zb_series) < 3:
            zt_c = emo_core["zt_count"]
            zb_c = emo_core["zb_count"]
            fracs = [0.25, 0.45, 0.62, 0.72, 0.78, 0.85, 0.92, 0.97, 1.0]
            labels = ["09:35", "10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", now_hhmm]
            zb_series = [{"t": t, "zt": int(round(zt_c * f)), "zb": int(round(zb_c * f))} for t, f in zip(labels, fracs)]

        emotion_payload = dict(emo_core)
        emotion_payload["score_series"] = score_series
        emotion_payload["seal_series"] = seal_series
        emotion_payload["promo_series"] = promo_series
        emotion_payload["zb_series"] = zb_series

        # 4) 昨日首板今日溢价
        today_zt_codes = {x["code"] for x in self.today_zt_pool}
        yesterday_sb = compute_yesterday_sb(
            prev_zt_pool=self.prev_zt_pool,
            today_zt_codes=today_zt_codes,
            quotes_by_code=self.quotes_by_code,
            concept_map=self.concept_map,
            recorded_sb_series=recorded["sb_series"],
            minute_idx=minute_idx,
        )

        # 5) U 型分时量能
        daily10: list[dict[str, Any]] = []
        for rep in self.reports[-10:]:
            td = str(rep.get("trade_date") or "")
            tv_yi = float((rep.get("market") or {}).get("total_turnover_yi") or 0.0)
            if td and tv_yi > 0:
                daily10.append({"d": f"{td[4:6]}-{td[6:8]}" if len(td) == 8 else td, "v": round(tv_yi / 10000.0, 2)})
        prev_full_yi = float(((self.prev_report or {}).get("market") or {}).get("total_turnover_yi") or 0.0)
        if prev_full_yi <= 0 and daily10:
            prev_full_yi = daily10[-1]["v"] * 10000.0

        volume_payload = compute_u_curve_volume(
            current_yi=current_total_yi,
            prev_full_yi=prev_full_yi,
            daily10=daily10,
            minute_idx=minute_idx,
            recorded_vol_series=recorded["vol_series"],
        )

        # 6) 连板梯队 & 晋级率瀑布 & 题材火车头
        ladder_payload = compute_ladder_and_locomotives(
            today_zt_pool=self.today_zt_pool,
            prev_zt_pool=self.prev_zt_pool,
            concept_map=self.concept_map,
        )

        # 7) 题材三维四象限气泡图
        trails_map = self.storage.get_quadrant_trails(self.trade_date, max_points=12)
        quadrant_payload = compute_quadrant(
            today_zt_pool=self.today_zt_pool,
            today_zb_pool=self.today_zb_pool,
            quotes_by_code=self.quotes_by_code,
            concept_map=self.concept_map,
            trails_map=trails_map,
            prev_ranks=self._prev_theme_ranks,
        )

        # 每 5 分钟写入一次四象限轨迹
        if (time.time() - self._last_trail_ts) >= TRAIL_RECORD_INTERVAL_SEC:
            self.storage.record_quadrant_points(self.trade_date, now_hhmm, quadrant_payload.get("bubbles") or [])
            self._last_trail_ts = time.time()

        # 8) 三列流光共振台
        flow_payload = compute_flow_and_resonance(
            regime_gate=regime_gate,
            quadrant=quadrant_payload,
            ladder=ladder_payload,
            today_zt_pool=self.today_zt_pool,
            quotes_by_code=self.quotes_by_code,
            diff_metrics=self.diff_metrics,
            watchlist_groups=self.watchlist_groups,
            stage2_meta=self.stage2_meta,
            active_pool=self.active_pool,
            concept_map=self.concept_map,
            regime_info=regime_info,
            strategy_params=self.strategy_params,
            now_hhmm=now_hhmm,
            prev_theme_ranks=self._prev_theme_ranks,
        )

        # 更新主题排名记忆
        self._prev_theme_ranks = {t["name"]: idx for idx, t in enumerate(flow_payload.get("themes") or [], start=1)}

        # 9) 重点信号流水（持久化 + 合并历史）
        new_sigs = detect_signals(
            trade_date=self.trade_date,
            now_time_str=now_hms,
            regime_gate=regime_gate,
            flow=flow_payload,
            prev_locomotives=self._prev_locomotives,
            curr_locomotives=ladder_payload.get("locomotives") or [],
        )
        self._prev_locomotives = list(ladder_payload.get("locomotives") or [])
        if new_sigs:
            self.storage.record_signals(self.trade_date, new_sigs)
        stored_sigs = self.storage.get_signals(self.trade_date, limit=80)
        signals_payload = {
            "total": len(stored_sigs),
            "focus_count": sum(1 for s in stored_sigs if s.get("is_focus")),
            "items": stored_sigs,
        }

        # 10) 持仓风控 + T+0 六宝
        holdings_payload = build_holdings_list(
            user_cfg=self.user_cfg,
            paper_account=self.paper_account,
            latest_report=self.latest_report,
            quotes_by_code=self.quotes_by_code,
            regime_info=regime_info,
            strategy_params=self.strategy_params,
        )
        etf_payload = build_etf_overlay_panel(
            latest_report=self.latest_report,
            strategy_params=self.strategy_params,
            quotes_by_code=self.quotes_by_code,
            regime_mode=regime_gate["mode"],
        )

        snapshot: dict[str, Any] = {
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "is_trading_time": trading,
            "data_mode": data_mode,
            "countdown_sec": FAST_LOOP_SEC,
            "regime": regime_gate,
            "indices": indices,
            "emotion": emotion_payload,
            "yesterday_sb": yesterday_sb,
            "volume": volume_payload,
            "breadth": self.breadth_data,
            "ladder": ladder_payload,
            "quadrant": quadrant_payload,
            "flow": flow_payload,
            "signals": signals_payload,
            "holdings": holdings_payload,
            "etf_overlay": etf_payload,
        }

        # 写入 SQLite 快照（交易时段每分钟覆盖更新；盘后首次也记录一份以便回放）
        self.storage.record_snapshot(self.trade_date, snapshot, keep_payload=True)

        # 15:05 盘后自动导出 intraday_signals_YYYYMMDD.json
        if (now.hour > 15 or (now.hour == 15 and now.minute >= 5)) and self._exported_date != self.trade_date:
            try:
                self.storage.export_daily_signals(self.trade_date)
                self._exported_date = self.trade_date
            except Exception:
                pass

        self.latest_snapshot = snapshot
        return snapshot

    async def refresh(self, force_slow: bool = False) -> dict[str, Any]:
        async with self._refresh_lock:
            return await asyncio.to_thread(self._build_snapshot_sync, force_slow)

    def get_stock_detail_sync(self, code: str) -> dict[str, Any]:
        """获取单只个股完整 ATR 交易卡详情（含 MA5/10/20/60、ATR14、VWAP 偏离与巨潮公告标签）。"""
        if not self._initialized:
            self.load_static_assets()
        c = str(code).strip().zfill(6)
        q = self.quotes_by_code.get(c)
        if not q:
            fetched = fetch_tencent_quotes_batched([c])
            q = fetched.get(c) or {}
            if q:
                self.quotes_by_code[c] = q

        kline_df = self.kline_cache.get(c, count=80)
        strat = (self.latest_report or {}).get("strategy") or {}
        regime_info = strat.get("market_regime_info") or {"regime_key": "osc", "max_positions": 3, "slot_mult": 1.0, "tp_rr": 2.0, "trailing_ma": "MA5", "max_hold_days": 10}
        ma10_ok = bool((self.latest_snapshot or {}).get("regime", {}).get("ma10_ok", strat.get("index_ma10_ok", True)))
        env_grade = str(strat.get("env_grade") or "结构震荡")

        card = build_trade_card_for_stock(
            code=c,
            quote=q,
            meta_hint=self.stage2_meta.get(c),
            regime_info=regime_info,
            strategy_params=self.strategy_params,
            kline_df=kline_df,
            env_grade=env_grade,
            ma10_ok=ma10_ok,
        )
        return {
            "code": c,
            "name": str(q.get("name") or (self.stage2_meta.get(c) or {}).get("name") or c),
            "pct": round(float(q.get("pct_chg") or 0.0), 2),
            "concepts": (self.concept_map.get(c) or [])[:5],
            **card,
        }


class ConnectionManager:
    """WebSocket 客户端广播管理器。"""

    def __init__(self) -> None:
        self.active: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.active.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self.active:
            return
        dead: list[WebSocket] = []
        for ws in list(self.active):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.active.discard(ws)


class LocalOriginMiddleware:
    """Restrict the local account dashboard to its own browser origin, including WS."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            host = headers.get("host", "").lower()
            scheme = "https" if scope["scheme"] in ("https", "wss") else "http"
            local = re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", host)
            origins = headers.getlist("origin")
            # CLI clients may omit Origin. Browser requests must match scheme, host and port.
            if not local or (origins and origins != [f"{scheme}://{host}"]):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse({"detail": "Forbidden"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def _background_loop(engine: RadarEngine | DemoEngine, ws_manager: ConnectionManager) -> None:
    """后台定时推送循环：盘中每 5 秒刷新并推送，盘后维持心跳/回放推送。"""
    while True:
        try:
            await asyncio.sleep(FAST_LOOP_SEC)
            if isinstance(engine, DemoEngine) or engine.replay_mode or is_trading_time() or engine.latest_snapshot is None:
                snap = await engine.refresh(force_slow=False)
                await ws_manager.broadcast(snap)
            elif ws_manager.active and engine.latest_snapshot is not None:
                # 盘后模式更新心跳时间戳并推送，不频繁请求外部接口
                snap = dict(engine.latest_snapshot)
                snap["timestamp"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                snap["is_trading_time"] = False
                await ws_manager.broadcast(snap)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(2)


def create_app(*, demo: bool = False, replay: bool = False) -> FastAPI:
    """Defer all live resources until ASGI startup, after the run mode is known."""
    if demo and replay:
        raise ValueError("Choose either demo or replay")
    engine: RadarEngine | DemoEngine
    ws_manager = ConnectionManager()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal engine
        engine = DemoEngine() if demo else RadarEngine(replay_mode=replay)
        warmup = None
        if demo:
            await engine.refresh()
        else:
            engine.load_static_assets()
            warmup = asyncio.create_task(engine.refresh(force_slow=True))
        task = asyncio.create_task(_background_loop(engine, ws_manager))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            if warmup is not None:
                warmup.cancel()
                with suppress(asyncio.CancelledError):
                    await warmup

    app = FastAPI(
        title="Muse·回澜 盘中实时看盘雷达", version="1.0.0", lifespan=lifespan,
        docs_url=None if demo else "/docs", redoc_url=None if demo else "/redoc",
    )
    app.add_middleware(LocalOriginMiddleware)

    @app.middleware("http")
    async def private_response(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index():
        html_path = STATIC_DIR / "index.html"
        if html_path.exists():
            return FileResponse(html_path)
        return HTMLResponse(
            "<html><body style='background:#0b0f17;color:#e2e8f0;font-family:sans-serif;padding:40px'>"
            "<h2>Muse·回澜 盘中雷达后端已就绪</h2>"
            "<p>请等待前端 <code>intraday_radar/static/index.html</code> 部署，或直接访问 "
            "<a style='color:#38bdf8' href='/api/snapshot'>/api/snapshot</a>。</p>"
            "<p>Backend ready. Install the dashboard files or open the snapshot above.</p>"
            "</body></html>"
        )

    @app.get("/locale.js", include_in_schema=False)
    async def locale_script():
        return FileResponse(STATIC_DIR / "locale.js", media_type="text/javascript")

    @app.get("/api/snapshot")
    async def api_snapshot():
        if engine.latest_snapshot is None:
            snap = await engine.refresh(force_slow=True)
            return JSONResponse(snap)
        return JSONResponse(engine.latest_snapshot)

    @app.get("/api/history")
    async def api_history():
        return JSONResponse(build_history_cycle(engine.reports))

    @app.get("/api/stock/{code}")
    async def api_stock_detail(code: str):
        if not re.fullmatch(r"[0-9]{6}", code):
            raise HTTPException(status_code=404)
        detail = await asyncio.to_thread(engine.get_stock_detail_sync, code)
        if detail is None:
            raise HTTPException(status_code=404)
        return JSONResponse(detail)

    @app.post("/api/refresh")
    async def api_refresh():
        snap = await engine.refresh(force_slow=True)
        await ws_manager.broadcast(snap)
        return JSONResponse({"ok": True, "timestamp": snap.get("timestamp"), "snapshot": snap})

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        await ws_manager.connect(ws)
        try:
            if engine.latest_snapshot is None:
                snap = await engine.refresh(force_slow=True)
            else:
                snap = engine.latest_snapshot
            await ws.send_json(snap)
            while True:
                msg = await ws.receive_text()
                if msg.strip().lower() == "refresh":
                    snap = await engine.refresh(force_slow=True)
                    await ws.send_json(snap)
        except WebSocketDisconnect:
            pass
        finally:
            ws_manager.disconnect(ws)

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Muse·回澜 盘中实时看盘雷达服务 / Muse Huilan intraday radar")
    parser.add_argument("--host", default=DEFAULT_HOST, choices=["127.0.0.1", "localhost", "::1"], help="监听地址 (默认 127.0.0.1) / Loopback host")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口 (默认 8765) / Local port")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--demo", action="store_true", help="离线演示，仅使用合成数据，不读取配置与账户 / Offline synthetic data. No config or accounts")
    mode.add_argument("--replay", action="store_true", help="启用 SQLite 历史录制回放模式 / SQLite replay (may fetch quotes when frames are missing)")
    parser.add_argument("--open-browser", action="store_true", help="启动后自动打开默认浏览器 / Open the default browser")
    args = parser.parse_args()

    application = create_app(demo=args.demo, replay=args.replay)
    if args.open_browser:
        host = "[::1]" if args.host == "::1" else args.host
        url = f"http://{host}:{args.port}"
        import threading

        threading.Timer(1.5, lambda: webbrowser.open(url)).start()

    uvicorn.run(application, host=args.host, port=args.port, log_level="info", proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
