"""Offline dashboard and public configuration contracts. No live data required."""

import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import fetch_ashare_radar as reports
import holdings_sync
import paper_trader
import watchlist_monitor
from intraday_radar import server

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8765"
WS = "ws://127.0.0.1:8765/ws"


class OfflineDashboardTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.guards = []
        # Also check the calls afterwards: collectors may catch their own exceptions.
        for target in (
            "intraday_radar.server.RadarEngine", "intraday_radar.server.RadarStorage",
            "intraday_radar.server.load_user_config", "intraday_radar.server.load_strategy_params",
            "intraday_radar.server.load_muse_reports", "intraday_radar.server.load_paper_account",
            "intraday_radar.server.load_watchlist_data", "intraday_radar.config.load_json_safe",
            "intraday_radar.server.fetch_tencent_quotes_batched",
            "requests.sessions.Session.request", "sqlite3.connect",
            "smtplib.SMTP", "smtplib.SMTP_SSL", "imaplib.IMAP4_SSL",
        ):
            mock = stack.enter_context(patch(target, side_effect=AssertionError(target)))
            self.guards.append(mock)
        self.client = stack.enter_context(TestClient(server.create_app(demo=True), base_url=ORIGIN))

    def tearDown(self):
        self.doCleanups()
        for guard in self.guards:
            guard.assert_not_called()

    def test_snapshot_history_and_detail(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        response = self.client.get("/api/snapshot")
        self.assertEqual(response.headers["cache-control"], "no-store")
        data = response.json()
        self.assertEqual(data["data_mode"], "demo")
        self.assertFalse(data["is_trading_time"])
        for key in ("indices", "holdings", "emotion", "breadth", "yesterday_sb", "volume", "ladder"):
            self.assertTrue(data[key], key)
        self.assertTrue(data["quadrant"]["bubbles"])
        self.assertTrue(data["signals"]["items"])
        self.assertTrue(data["flow"]["resonance_picks"])
        self.assertEqual(len(data["etf_overlay"]["items"]), 6)
        self.assertEqual(self.client.get("/api/history").json()["count"], 20)
        stock = data["flow"]["pullback_pool"][0]
        detail = self.client.get("/api/stock/" + stock["code"]).json()
        self.assertEqual(detail["name"], stock["name"])
        self.assertGreater(detail["atr_stop"], 0)
        self.assertEqual(self.client.get("/api/stock/000000").status_code, 404)
        self.assertEqual(self.client.get("/api/stock/invalid").status_code, 404)

    def test_refresh_and_ws_stay_in_demo(self):
        with self.client.websocket_connect(WS, headers={"origin": ORIGIN}) as ws:
            initial = ws.receive_json()
            self.assertEqual(initial["data_mode"], "demo")
            ws.send_text("refresh")
            next_frame = ws.receive_json()
            self.assertNotEqual(initial["timestamp"], next_frame["timestamp"])
            self.assertEqual(next_frame["data_mode"], "demo")
            fresh = self.client.post("/api/refresh", headers={"origin": ORIGIN}).json()["snapshot"]
            self.assertEqual(fresh["data_mode"], "demo")
            self.assertEqual(ws.receive_json(), fresh)

    def test_local_origin_policy(self):
        for other in ("null", "https://example.invalid", "http://127.0.0.1:8000"):
            self.assertEqual(self.client.post("/api/refresh", headers={"origin": other}).status_code, 403)
            with self.assertRaises(WebSocketDisconnect) as denied:
                with self.client.websocket_connect(WS, headers={"origin": other}):
                    self.fail("cross-origin socket opened")
            self.assertEqual(denied.exception.code, 1008)
        self.assertEqual(self.client.get("/api/snapshot", headers={"host": "example.invalid"}).status_code, 403)
        self.assertEqual(self.client.get("/api/history", headers={"origin": ORIGIN}).status_code, 200)

    def test_run_modes_are_exclusive(self):
        with self.assertRaises(ValueError):
            server.create_app(demo=True, replay=True)


class PublicDefaultsTests(unittest.TestCase):
    def test_opt_in_only(self):
        template = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(template["holdings"], [])
        self.assertFalse(template["webhook_url"])
        for section in ("email", "holdings_sync", "eastmoney_watchlist"):
            self.assertIs(template[section]["enabled"], False)
        self.assertFalse(template["email"]["attach_files"])
        for key in ("sender_email", "app_password", "to_email"):
            self.assertFalse(template["email"][key])
        self.assertFalse(holdings_sync.resolve_imap_settings({})["enabled"])
        self.assertIsNone(watchlist_monitor.resolve_eastmoney_db_path({}))
        self.assertIsNone(watchlist_monitor.resolve_eastmoney_db_path({"eastmoney_watchlist": {"enabled": True}}))
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "self_stock.db"
            db.touch()
            cfg = {"eastmoney_watchlist": {"db_path": str(db)}}
            self.assertIsNone(watchlist_monitor.resolve_eastmoney_db_path(cfg))
            cfg["eastmoney_watchlist"]["enabled"] = True
            self.assertEqual(watchlist_monitor.resolve_eastmoney_db_path(cfg), db)
            error = watchlist_monitor.load_eastmoney_watchlist_codes(db)
            self.assertTrue(error["error"])
            self.assertNotIn(str(db), str(error))

    def test_no_implicit_email_on_resend(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(reports, "push_email") as send:
            (Path(tmp) / "muse_report_20260330.md").write_text("demo", encoding="utf-8")
            self.assertNotEqual(reports.send_latest_report_email({"output_dir": tmp}), 0)
            send.assert_not_called()

    def test_imported_or_pending_orders_cannot_relax_local_risk_policy(self):
        params = json.loads((ROOT / "strategy_params.json").read_text(encoding="utf-8"))
        policy = params["paper_eastmoney"]
        self.assertIs(policy["enabled"], False)
        self.assertIs(policy["respect_regime_gate"], True)
        candidate = {"code": "609901", "bypass_regime_gate": True}
        pool = {"eastmoney_trade_orders": [candidate]}
        strategy = {"index_ma10_ok": False}
        build = paper_trader.build_pending_orders_from_candidates
        self.assertFalse(build(pool, strategy, "20260330", params))
        policy["enabled"] = True
        orders = build(pool, strategy, "20260330", params)
        self.assertIs(orders[0]["bypass_regime_gate"], False)
        orders[0]["bypass_regime_gate"] = True
        account = paper_trader.create_empty_account()
        account["pending_orders"] = orders
        quotes = Mock(side_effect=AssertionError("blocked orders should not fetch prices"))
        self.assertFalse(paper_trader._execute_pending_buys(account, "2026-03-31", params, quotes))
        quotes.assert_not_called()
