"""Synthetic data only. SMTP and the local environment are isolated."""
import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import fetch_ashare_radar as reports
import paper_trader
import report_locale
from intraday_radar.server import create_app


def sample():
    stock = {"name": "示例<芯片>", "code": "609923", "close": 13.28, "pct_chg": 1.2,
             "stop_loss_ref": 12.25, "entry_zone": "13.20 ~ 13.40", "suggested_shares": 300}
    return {
        "trade_date": "20260302", "slot_label": "盘后复盘", "is_intraday": False,
        "strategy": {"market_regime": "结构震荡", "index_ma10_ok": False,
                     "suggested_total_position": "≤ 30%（上证破MA10停开新仓）",
                     "regime_transition": {"subject_tag": "[⚠️破MA10停开仓]"}},
        "market": {"indices": {"上证指数": {"close": 3200}}, "total_turnover_yi": 12345},
        "ladder": {}, "concepts": {}, "lhb": {},
        "holdings": [{**stock, "latest": {"close": 13.28}, "announcements": [
            {"title": "公告<原文>：热度 & 风险", "tag": "风险关注"}]}],
        "candidates": {"items": [stock], "prev_review": {"total": 3}},
        "watchlist_monitor": {"enabled": True, "buy_signals": [{**stock, "groups": ["观察", "分组"]}]},
        "etf_overlay": {"enabled": True, "items": [], "idle_alloc_pct": 0.5},
        "paper_account": {"equity": 65000, "cash": 65000, "pending_orders": [stock]},
    }


class LocalizationTests(unittest.TestCase):
    def test_static_resources_are_served_by_demo(self):
        with TestClient(create_app(demo=True), base_url="http://127.0.0.1") as client:
            page = client.get("/")
            self.assertIn('src="/locale.js"', page.text)
            self.assertIn('id="btnSettings"', page.text)
            script = client.get("/locale.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("javascript", script.headers["content-type"])
            self.assertEqual(script.headers["cache-control"], "no-store")
            self.assertEqual(client.get("/static/config.json").status_code, 404)

    def test_structured_output_preserves_raw_fields_and_escapes_html(self):
        data = sample()
        original = copy.deepcopy(data)
        md = reports.render_markdown_report(data, language="en")
        html = reports.render_html_report(data, language="en")
        subject, plan, formatted = reports.render_action_plan_email(data, language="en")
        for out in (md, html, plan, formatted):
            for token in ("Pause new entries", "12.25", "观察, 分组", "13.20 ~ 13.40",
                          "Paper account", "T+0 ETF rotation", "50%"):
                self.assertIn(token, out)
            self.assertNotIn("上证破MA10停开新仓", out)
        self.assertIn("上证指数", md)
        self.assertIn("公告<原文>：热度 & 风险", plan)
        self.assertIn("公告&lt;原文&gt;：热度 &amp; 风险", formatted)
        self.assertNotIn("<芯片>", html)
        self.assertIn("Trading plan", subject)
        self.assertIn("Below MA10", subject)
        self.assertIn("Candidate review", md)
        self.assertEqual(data, original)

    def test_legacy_empty_payload_and_defaults(self):
        data = {"trade_date": "20260302", "market": {}, "holdings": [], "concepts": {}, "lhb": {}, "ladder": {}}
        self.assertIn("盘后", reports.render_markdown_report(data))
        self.assertIn("No tracked holdings", reports.render_markdown_report(data, language="en"))
        self.assertIn("No qualifying", reports.render_action_plan_email(data, language="en")[1])
        self.assertEqual(report_locale.event_reason("14:50尾盘移动止盈破MA5"), "14:50 · Trailing exit below MA5")

    @patch.dict(os.environ, {}, clear=True)
    @patch("smtplib.SMTP_SSL")
    def test_resend_renders_english_from_saved_json_without_rewriting_files(self, smtp):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "muse_report_20260302.md"
            path.write_text("旧版报告", encoding="utf-8")
            cfg = {"language": "en", "output_dir": tmp, "email": {
                "enabled": True, "sender_email": "demo@example.invalid",
                "app_password": "test-only", "attach_files": True}}
            self.assertEqual(reports.send_latest_report_email(cfg), 1)
            smtp.assert_not_called()
            path.with_suffix(".json").write_text(json.dumps(sample()), encoding="utf-8")
            self.assertEqual(reports.send_latest_report_email(cfg), 0)
            full, plan = [c.args[0] for c in smtp.return_value.__enter__.return_value.send_message.call_args_list]
            self.assertIn("After close", full["Subject"])
            self.assertIn("Trading plan", plan["Subject"])
            self.assertIn("A-share radar", full.get_body(("plain",)).get_content())
            self.assertIn("ATR stop", next(full.iter_attachments()).get_payload(decode=True).decode())
            self.assertEqual(path.read_text(encoding="utf-8"), "旧版报告")

    @patch.dict(os.environ, {}, clear=True)
    @patch("paper_trader._append_tail_log")
    @patch("smtplib.SMTP_SSL")
    def test_paper_and_tail_email(self, smtp, log):
        snap = {"equity": 65000, "total_return_pct": 0, "cash": 40000, "today_events": [
            {"action": "SELL", "name": "合成<样例>", "code": "609903", "shares": 100,
             "price": 13.2, "reason": "14:50尾盘破止损"}]}
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            paper_trader._print_dashboard(snap, "en")
        self.assertIn("14:50 · Stop hit", stdout.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.json"
            path.write_text(json.dumps({"language": "en", "email": {
                "enabled": True, "sender_email": "demo@example.invalid", "app_password": "test-only"}}))
            self.assertTrue(paper_trader.send_tail_alert_email(snap, "20260302", path))
        msg = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        self.assertIn("paper exit", msg["Subject"])
        self.assertIn("合成&lt;样例&gt;", msg.get_body(("html",)).get_content())
        self.assertIn("Stop hit", msg.get_body(("plain",)).get_content())
