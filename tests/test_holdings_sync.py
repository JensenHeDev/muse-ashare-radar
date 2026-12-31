#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""持仓同步模块与报告渲染边界自动化测试。"""

from __future__ import annotations

from email.message import EmailMessage
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import fetch_ashare_radar as radar
import holdings_sync as hs


def make_sync_email(
    *,
    subject: str = "[持仓同步] 2026-11-30 23:59 持仓名单",
    body_text: str = "",
    attachment_payload: bytes | None = None,
    attachment_name: str = "holdings-sync.json",
    html_body: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "sender@example.com"
    msg["To"] = "user@example.com"
    msg["Date"] = "Mon, 30 Nov 2026 23:59:00 +0800"
    msg.set_content(body_text or "同步测试邮件", subtype="plain", charset="utf-8")
    if html_body:
        msg.add_alternative(html_body, subtype="html", charset="utf-8")
    if attachment_payload is not None:
        msg.add_attachment(
            attachment_payload,
            maintype="application",
            subtype="json",
            filename=attachment_name,
        )
    return msg.as_bytes()


def base_config() -> dict:
    return {
        "holdings_sync": {"enabled": True},
        "email": {
            "enabled": True,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 465,
            "sender_email": "demo@example.invalid",
            "app_password": "",
        },
        "holdings": [
            {
                "code": "300999",
                "name": "示例机电",
                "cost": 72.00,
                "position_pct": 100,
                "stop_loss": 58.0,
                "concepts": ["人形机器人", "减速器", "工业母机"],
            }
        ],
    }


class HoldingsSyncTests(unittest.TestCase):
    def test_attachment_priority_over_body(self) -> None:
        att_json = json.dumps(
            {
                "version": 1,
                "source": "muse-kanpan",
                "updatedAt": "2026-11-30T23:59:00+08:00",
                "holdings": [
                    {"code": "300999", "name": "示例机电"},
                    {"code": "002031", "name": "巨轮智能"},
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        body_text = (
            "当前持仓 1 只\n\n```json\n"
            + json.dumps(
                {
                    "version": 1,
                    "source": "muse-kanpan",
                    "updatedAt": "2026-11-30T23:50:00+08:00",
                    "holdings": [{"code": "600519", "name": "贵州茅台"}],
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        raw = make_sync_email(body_text=body_text, attachment_payload=att_json)
        parsed = hs.parse_sync_email(raw)
        self.assertEqual(parsed["parsed_from"], "attachment")
        self.assertEqual([h["code"] for h in parsed["holdings"]], ["300999", "002031"])

    def test_body_fallback_when_no_attachment(self) -> None:
        body_text = (
            "当前持仓 1 只：巨轮智能 002031\n\n```json\n"
            + json.dumps(
                {
                    "version": 1,
                    "source": "muse-kanpan",
                    "updatedAt": "2026-11-30T23:45:00+08:00",
                    "holdings": [{"code": "002031", "name": "巨轮智能"}],
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        raw = make_sync_email(body_text=body_text)
        parsed = hs.parse_sync_email(raw)
        self.assertEqual(parsed["parsed_from"], "body")
        self.assertEqual(parsed["holdings"], [{"code": "002031", "name": "巨轮智能"}])

    def test_validation_rejects_bad_schema(self) -> None:
        bad_payloads = [
            {"version": 2, "source": "muse-kanpan", "updatedAt": "2026-11-30T23:59:00+08:00", "holdings": []},
            {"version": True, "source": "muse-kanpan", "updatedAt": "2026-11-30T23:59:00+08:00", "holdings": []},
            {"version": 1, "source": "other-app", "updatedAt": "2026-11-30T23:59:00+08:00", "holdings": []},
            {"version": 1, "source": "muse-kanpan", "updatedAt": "not-a-date", "holdings": []},
            {
                "version": 1,
                "source": "muse-kanpan",
                "updatedAt": "2026-11-30T23:59:00+08:00",
                "holdings": [{"code": "30050", "name": "位数不对"}],
            },
            {
                "version": 1,
                "source": "muse-kanpan",
                "updatedAt": "2026-11-30T23:59:00+08:00",
                "holdings": [{"code": 300999, "name": "非字符串代码"}],
            },
        ]
        for bad in bad_payloads:
            raw = make_sync_email(attachment_payload=json.dumps(bad, ensure_ascii=False).encode("utf-8"))
            with self.assertRaises(hs.SyncValidationError):
                hs.parse_sync_email(raw)

    def test_full_lifecycle_add_delete_idempotent_empty_and_offline(self) -> None:
        cfg = base_config()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            # 1) 首封未达 -> 沿用本地名单
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=lambda _: None)
            self.assertEqual([h["code"] for h in holdings], ["300999"])
            self.assertEqual(info["summary_note"], "未收到持仓同步，沿用本地名单")

            # 2) 新增测试持仓 -> 全量覆盖（昊志保留本地 concepts，巨轮新增）
            mail1 = make_sync_email(
                attachment_payload=json.dumps(
                    {
                        "version": 1,
                        "source": "muse-kanpan",
                        "updatedAt": "2026-11-30T23:59:00+08:00",
                        "holdings": [
                            {"code": "300999", "name": "示例机电"},
                            {"code": "002031", "name": "巨轮智能"},
                        ],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=lambda _: mail1)
            self.assertEqual(info["status"], "synced")
            self.assertEqual(info["summary_note"], "持仓名单已同步（23:59）：共 2 只")
            self.assertEqual([h["code"] for h in holdings], ["300999", "002031"])
            self.assertEqual(holdings[0]["concepts"], ["人形机器人", "减速器", "工业母机"])
            self.assertEqual(holdings[1]["concepts"], [])

            # 3) 相同 updatedAt -> 幂等跳过
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=lambda _: mail1)
            self.assertEqual(info["status"], "idempotent_skip")
            self.assertEqual(info["summary_note"], "持仓名单已同步（23:59）：共 2 只")
            self.assertEqual([h["code"] for h in holdings], ["300999", "002031"])

            # 4) 解析失败 -> 整封弃用，沿用上次名单（仍是 2 只）
            bad_mail = make_sync_email(attachment_payload=b'{"version": 99, "source": "bad"}')
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=lambda _: bad_mail)
            self.assertEqual(info["status"], "parse_error")
            self.assertEqual(info["summary_note"], "持仓同步解析失败，沿用上次名单")
            self.assertEqual([h["code"] for h in holdings], ["300999", "002031"])

            # 5) 删除测试持仓（并删除原本地股，仅留 002031）-> 全量覆盖，不保留旧股
            mail2 = make_sync_email(
                attachment_payload=json.dumps(
                    {
                        "version": 1,
                        "source": "muse-kanpan",
                        "updatedAt": "2026-12-01T09:15:00+08:00",
                        "holdings": [{"code": "002031", "name": "巨轮智能"}],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=lambda _: mail2)
            self.assertEqual(info["status"], "synced")
            self.assertEqual(info["summary_note"], "持仓名单已同步（09:15）：共 1 只")
            self.assertEqual([h["code"] for h in holdings], ["002031"])

            # 6) 断网 / 邮箱读取异常 -> 不中断，沿用上次名单（002031）
            def raise_net_err(_: dict) -> bytes:
                raise ConnectionError("IMAP unreachable")

            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=raise_net_err)
            self.assertEqual(info["status"], "fetch_error")
            self.assertEqual(info["summary_note"], "未收到持仓同步，沿用上次名单")
            self.assertEqual([h["code"] for h in holdings], ["002031"])

            # 7) 空仓 holdings: [] -> 合法覆盖为空仓
            mail_empty = make_sync_email(
                attachment_payload=json.dumps(
                    {
                        "version": 1,
                        "source": "muse-kanpan",
                        "updatedAt": "2026-12-01T14:50:00+08:00",
                        "holdings": [],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=lambda _: mail_empty)
            self.assertEqual(info["status"], "synced")
            self.assertEqual(info["summary_note"], "持仓名单已同步（14:50）：共 0 只")
            self.assertEqual(holdings, [])

            # 8) 空仓后断网 -> 仍沿用空仓（绝不回退 config.json 旧持仓）
            holdings, info = hs.sync_holdings_before_report(cfg, tmp, email_fetcher=raise_net_err)
            self.assertEqual(holdings, [])
            self.assertEqual(info["summary_note"], "未收到持仓同步，沿用上次名单")

    def test_empty_holdings_report_rendering(self) -> None:
        payload = {
            "trade_date": "20261201",
            "slot_label": "盘后复盘",
            "generated_at": "2026-12-01T15:35:00",
            "holdings_sync": {
                "status": "synced",
                "summary_note": "持仓名单已同步（14:50）：共 0 只",
                "count": 0,
            },
            "market": {
                "indices": {},
                "total_turnover_yi": 18000.0,
                "turnover_diff_yi": 500.0,
                "breadth": {"up": 3000, "down": 2000, "flat": 100, "up_ratio_pct": 58.8},
                "sentiment": {"zt_count": 70, "dt_count": 5, "zb_count": 15, "zb_rate_pct": 17.6, "prev_zt_avg_pct": 2.1},
                "cycle_hint": "活跃轮动",
                "errors": [],
            },
            "ladder": {"max_boards": 4, "top_leaders": [], "ladder_summary": {}, "hot_industries": [], "errors": []},
            "concepts": {"top_concepts": [], "holding_concepts": [], "errors": []},
            "lhb": {"total_listed": 50, "watch_hits": [], "top_net_buy": [], "errors": []},
            "holdings": [],
        }
        md = radar.render_markdown_report(payload)
        html = radar.render_html_report(payload)
        self.assertIn("持仓名单已同步（14:50）：共 0 只", md)
        self.assertIn("当前无持仓股（空仓状态", md)
        self.assertIn("持仓名单已同步（14:50）：共 0 只", html)
        self.assertIn("当前无持仓股（空仓状态）", html)

    def test_noise_concept_filter(self) -> None:
        self.assertTrue(radar.is_noise_concept("连续亏损"))
        self.assertTrue(radar.is_noise_concept("昨日连板_含一字"))
        self.assertTrue(radar.is_noise_concept("ST股"))
        self.assertFalse(radar.is_noise_concept("人形机器人"))
        self.assertFalse(radar.is_noise_concept("减速器"))

    def test_intraday_report_wording_and_turnover(self) -> None:
        payload = {
            "trade_date": "20261201",
            "slot_label": "10:00早盘",
            "is_intraday": True,
            "generated_at": "2026-12-01T10:00:24",
            "holdings_sync": {
                "status": "synced",
                "summary_note": "持仓名单已同步（09:13）：共 1 只",
                "count": 1,
            },
            "market": {
                "indices": {},
                "total_turnover_yi": 6986.2,
                "turnover_diff_yi": None,
                "breadth": {"up": 1249, "down": 3858, "flat": 109, "up_ratio_pct": 23.9},
                "sentiment": {"zt_count": 40, "dt_count": 3, "zb_count": 11, "zb_rate_pct": 21.6, "prev_zt_avg_pct": 1.4},
                "cycle_hint": "震荡分化期（聚焦核心主线与低吸承接）",
                "errors": [],
            },
            "ladder": {"max_boards": 5, "top_leaders": [], "ladder_summary": {}, "hot_industries": [], "errors": []},
            "concepts": {"top_concepts": [], "holding_concepts": [], "errors": []},
            "lhb": {"total_listed": 0, "watch_hits": [], "top_net_buy": [], "errors": []},
            "holdings": [],
        }
        md = radar.render_markdown_report(payload)
        html = radar.render_html_report(payload)
        self.assertIn("A股四维共振盘中数据包（20261201 · 10:00早盘）", md)
        self.assertIn("盘中实时累计，收盘后对比昨日", md)
        self.assertNotIn("较前日", md)
        self.assertIn("盘中累计（收盘后比昨日）", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
