import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import fetch_ashare_radar as radar
import paper_trader as pt
from strategy_evolution import load_strategy_params


class TestPaperTrader(unittest.TestCase):
    def setUp(self) -> None:
        self.params = load_strategy_params(ROOT_DIR)

    def test_buy_t1_1r_breakeven_tp1_half_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            pp = Path(tmp) / "paper_account.json"
            # Day 1 (2026-12-01): 盘后产生挂单（无旧持仓）
            cands_d1 = {
                "env_grade": "结构震荡",
                "seasonal": {"is_caution_month": False},
                "items": [{
                    "code": "600105",
                    "name": "永鼎股份",
                    "board": "容量活跃核心",
                    "close": 20.0,
                    "entry_low": 19.6,
                    "entry_high": 20.0,
                    "stop_loss_ref": 18.8,
                    "take_profit_1": 22.4,
                    "breakeven_trigger": 21.2,
                    "breakeven_stop": 20.1,
                }],
            }
            strat_osc = {
                "env_grade": "结构震荡",
                "index_ma10_ok": True,
                "market_regime": "结构震荡",
                "market_regime_key": "osc",
                "market_regime_info": {
                    "regime_key": "osc",
                    "regime_label": "结构震荡",
                    "max_positions": 3,
                    "slot_mult": 1.0,
                    "tp_rr": 2.0,
                    "tp_full_exit": False,
                    "trailing_ma": "MA5",
                    "max_hold_days": 10,
                },
            }

            snap1 = pt.settle_post_close("2026-12-01", cands_d1, strat_osc, self.params, pp, bar_provider=lambda c, d: None)
            self.assertEqual(snap1["equity"], 65000.0)
            self.assertEqual(len(snap1["pending_orders"]), 1)

            # Day 2 (2026-12-02): 低吸成交 (open=19.9, low=19.7 <= 20.0) -> 65000/3=21666 -> 买 1000 股
            bars_d2 = {
                ("600105", "2026-12-02"): {
                    "date": "2026-12-02", "open": 19.9, "high": 20.4, "low": 19.7,
                    "close": 20.2, "prev_close": 20.0, "ma5": 20.0, "ma10": 19.8,
                }
            }
            snap2 = pt.settle_post_close("2026-12-02", {"items": []}, strat_osc, self.params, pp, bar_provider=lambda c, d: bars_d2.get((c, d)))
            self.assertEqual(len(snap2["positions"]), 1)
            pos = snap2["positions"][0]
            self.assertEqual(pos["shares"], 1000)
            self.assertEqual(len(snap2["today_events"]), 1)
            self.assertEqual(snap2["today_events"][0]["action"], "BUY")

            # 同日重复结算必须幂等，绝不重复买入
            snap2_dup = pt.settle_post_close("2026-12-02", {"items": []}, strat_osc, self.params, pp, bar_provider=lambda c, d: bars_d2.get((c, d)))
            self.assertEqual(snap2_dup["cash"], snap2["cash"])
            self.assertEqual(len(snap2_dup["positions"]), 1)

            # Day 3 (2026-12-03): 收盘涨至 21.3 (>= 1R)，尚未触及 TP1 (~22.1) -> 自动将止损抬至保本线 (> buy_price)
            bars_d3 = {
                ("600105", "2026-12-03"): {
                    "date": "2026-12-03", "open": 20.3, "high": 21.5, "low": 20.2,
                    "close": 21.3, "prev_close": 20.2, "ma5": 20.5, "ma10": 20.0,
                }
            }
            snap3 = pt.settle_post_close("2026-12-03", {"items": []}, strat_osc, self.params, pp, bar_provider=lambda c, d: bars_d3.get((c, d)))
            self.assertGreater(snap3["positions"][0]["stop_loss"], snap3["positions"][0]["buy_price"])

            # Day 4 (2026-12-04): 盘中冲高至 22.8 (>= TP1) -> 第一止盈自动减半(卖500股留500股)
            bars_d4 = {
                ("600105", "2026-12-04"): {
                    "date": "2026-12-04", "open": 21.5, "high": 22.8, "low": 21.4,
                    "close": 22.2, "prev_close": 21.3, "ma5": 21.0, "ma10": 20.4,
                }
            }
            snap4 = pt.settle_post_close("2026-12-04", {"items": []}, strat_osc, self.params, pp, bar_provider=lambda c, d: bars_d4.get((c, d)))
            self.assertEqual(snap4["positions"][0]["shares"], 500)
            self.assertTrue(snap4["positions"][0]["tp1_done"])
            self.assertEqual(snap4["today_events"][0]["reason"], "第一止盈减半")

    def test_zero_lookahead_1450_tail_lock_honored_by_1715_post_close(self):
        """验证真·零后视镜：14:50 尾盘跌破止损并锁单卖出后，哪怕 15:00 收盘拉回，17:15 也绝不反悔改单！"""
        with tempfile.TemporaryDirectory() as tmp:
            pp = Path(tmp) / "paper_account.json"
            acc = pt.create_empty_account(65000.0, "2026-12-01")
            acc["cash"] = 45000.0
            acc["last_settled_date"] = "2026-12-01"
            acc["positions"]["600105"] = {
                "code": "600105", "name": "永鼎股份", "board": "容量活跃核心", "is20": False,
                "buy_date": "2026-12-01", "buy_price": 20.0, "shares": 1000, "cost_basis": 20005.0,
                "stop_loss": 18.8, "init_stop": 18.8, "tp1": 22.4, "risk_dist": 1.2,
                "tp1_done": False, "hold_days": 0, "last_price": 20.0, "last_date": "2026-12-01",
            }
            pt.save_paper_account(acc, pp)

            # 14:50 实时价 18.60 <= 18.80 止损 -> 当场锁死卖出
            tail_bar = {
                "date": "2026-12-02", "open": 19.5, "high": 19.6, "low": 18.5,
                "close": 18.60, "prev_close": 20.0, "ma5": 19.4, "ma10": 19.2,
            }
            snap_tail = pt.settle_tail_lock("2026-12-02", None, self.params, pp, bar_provider=lambda c, d: tail_bar)
            self.assertEqual(len(snap_tail["positions"]), 0)
            self.assertEqual(snap_tail["today_events"][0]["reason"], "14:50尾盘破止损")
            cash_after_tail = snap_tail["cash"]

            # 17:15 盘后：假设最后 5 分钟拉回到 19.50，17:15 必须严格尊重 14:50 锁死结果，绝不把卖单撤销或重算
            close_bar = {
                "date": "2026-12-02", "open": 19.5, "high": 19.6, "low": 18.5,
                "close": 19.50, "prev_close": 20.0, "ma5": 19.4, "ma10": 19.2,
            }
            snap_close = pt.settle_post_close("2026-12-02", {"items": []}, {}, self.params, pp, bar_provider=lambda c, d: close_bar)
            self.assertEqual(len(snap_close["positions"]), 0)
            self.assertEqual(snap_close["cash"], cash_after_tail)
            self.assertIn("14:50尾盘锁价", snap_close["mode_note"])

    def test_intraday_preview_is_strictly_readonly_and_renders_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            pp = Path(tmp) / "paper_account.json"
            acc = pt.create_empty_account(65000.0, "2026-12-01")
            acc["cash"] = 50000.0
            acc["positions"]["601288"] = {
                "code": "601288", "name": "农业银行", "board": "容量活跃核心", "is20": False,
                "buy_date": "2026-12-01", "buy_price": 7.50, "shares": 2000, "cost_basis": 15005.0,
                "stop_loss": 7.20, "init_stop": 7.20, "tp1": 8.00, "risk_dist": 0.30,
                "tp1_done": False, "hold_days": 1, "last_price": 7.50, "last_date": "2026-12-01",
            }
            pt.save_paper_account(acc, pp)
            raw_before = pp.read_text(encoding="utf-8")

            snap = pt.preview_intraday("2026-12-02", self.params, pp, quote_provider=lambda cs: {"601288": {"close": 7.80}})
            self.assertEqual(snap["positions"][0]["last_price"], 7.80)
            self.assertGreater(snap["net_pnl_yuan"], 500.0)
            # 磁盘文件一字未改
            self.assertEqual(pp.read_text(encoding="utf-8"), raw_before)

            # 验证 Markdown & HTML 看板渲染
            payload = {
                "trade_date": "20261202",
                "slot_label": "盘中预览",
                "is_intraday": True,
                "generated_at": "2026-12-02T14:30:00",
                "holdings_sync": {},
                "market": {"indices": {}, "breadth": {}, "sentiment": {}, "cycle_hint": "震荡", "errors": []},
                "ladder": {"max_boards": 2, "top_leaders": [], "ladder_summary": {}, "hot_industries": [], "errors": []},
                "concepts": {"top_concepts": [], "holding_concepts": [], "errors": []},
                "lhb": {"total_listed": 0, "watch_hits": [], "top_net_buy": [], "errors": []},
                "holdings": [],
                "paper_account": snap,
            }
            md = radar.render_markdown_report(payload)
            html = radar.render_html_report(payload)
            self.assertIn("6.5 万本地模拟账户实时看板", md)
            self.assertIn("农业银行", md)
            self.assertIn("6.5 万本地模拟账户看板", html)
            self.assertIn("农业银行", html)

    def test_tail_alert_email_skips_when_no_sell_event(self):
        snap_empty = {"equity": 65000.0, "cash": 65000.0, "total_return_pct": 0.0, "today_events": []}
        self.assertFalse(pt.send_tail_alert_email(snap_empty, "2026-12-02"))

    def test_v40_etf_overlay_buy_cash_release_and_ma60_exit(self):
        with tempfile.TemporaryDirectory() as td:
            pp = Path(td) / "paper_account.json"
            params = radar.load_strategy_params(radar.BASE_DIR)
            strategy = {
                "env_grade": "进攻窗口",
                "index_ma10_ok": True,
                "market_regime_info": {"regime_key": "osc", "regime_label": "结构震荡", "max_positions": 3, "slot_mult": 1.0, "tp_rr": 2.0, "tp_full_exit": False, "trailing_ma": "MA5", "max_hold_days": 10},
            }
            etf_ov_day1 = {
                "enabled": True,
                "target": {"code": "518880", "name": "黄金ETF", "close": 6.0, "ma20": 5.8, "ma60": 5.5, "mom20_pct": 5.2},
                "items": [{"code": "518880", "qualified": True}],
            }
            # Day 1: 写入明日 ETF 停泊计划
            pt.settle_post_close("2026-12-01", {"items": []}, strategy, params=params, paper_path=pp, bar_provider=lambda c, d: None, etf_overlay=etf_ov_day1)

            # Day 2: 按 50% 闲置现金买入黄金ETF，然后写入明日 ETF 破位退出信号
            bars_d2 = {"518880": {"date": "2026-12-02", "open": 6.0, "high": 6.1, "low": 5.95, "close": 6.05, "prev_close": 6.0}}
            etf_ov_day2_exit = {"enabled": True, "target": None, "items": [{"code": "518880", "qualified": False}]}
            snap2 = pt.settle_post_close("2026-12-02", {"items": []}, strategy, params=params, paper_path=pp, bar_provider=lambda c, d: bars_d2.get(c), etf_overlay=etf_ov_day2_exit)
            self.assertIsNotNone(snap2["etf_position"])
            self.assertEqual(snap2["etf_position"]["code"], "518880")
            self.assertGreater(snap2["etf_position"]["shares"], 0)

            # Day 3: 黄金ETF 破位自动全部卖出回笼现金
            bars_d3 = {"518880": {"date": "2026-12-03", "open": 6.1, "high": 6.15, "low": 6.0, "close": 6.05, "prev_close": 6.05}}
            snap3 = pt.settle_post_close("2026-12-03", {"items": []}, strategy, params=params, paper_path=pp, bar_provider=lambda c, d: bars_d3.get(c), etf_overlay=etf_ov_day2_exit)
            self.assertIsNone(snap3["etf_position"])
            self.assertTrue(any(e["action"] == "ETF_SELL" for e in snap3["today_events"]))


if __name__ == "__main__":
    unittest.main()
