import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import fetch_ashare_radar as radar
import strategy_evolution as evo


class TestStrategyEngine(unittest.TestCase):
    def test_offensive_window_and_concentration_alert(self):
        market = {
            "turnover_diff_yi": 1500.0,
            "total_turnover_yi": 19500.0,
            "breadth": {"up_ratio_pct": 72.0},
            "sentiment": {
                "zt_count": 82,
                "dt_count": 3,
                "zb_rate_pct": 18.5,
                "prev_zt_avg_pct": 2.4,
            },
        }
        concepts = {
            "holding_concepts": [
                {"query": "人形机器人", "matched_name": "人形机器人", "pct_chg": 3.2},
            ]
        }
        holdings = [
            {
                "code": "300503",
                "name": "昊志机电",
                "concepts": ["人形机器人"],
                "position_info": {"position_pct": 100.0, "stop_loss": 58.0},
                "latest": {"close": 68.0, "pct_chg": 11.2},
                "indicators": {"ma5": 64.0, "ma10": 63.0, "ma20": 70.0, "rsi6": 68.0},
                "regime": "超跌强反包 / 突破试盘（已站上MA5/MA10，正冲击MA20，严禁机械判定破位止损）",
                "announcements": [{"date": "2026-11-28", "title": "重大合同中标公告", "tag": "重要催化"}],
                "error": None,
            }
        ]
        out = radar.evaluate_strategy_signals(market, concepts, holdings)
        self.assertEqual(out["env_grade"], "进攻窗口")
        self.assertEqual(out["suggested_total_position"], "60% ~ 80%")
        chk = out["holding_checks"][0]
        self.assertIn("强阳反包试盘", chk["action_hint"])
        self.assertTrue(any("集中度偏高" in a for a in chk["alerts"]))
        self.assertTrue(any("重要催化" in a for a in chk["alerts"]))
        self.assertTrue(any("强势共振" in a for a in chk["alerts"]))

    def test_defensive_window_and_hard_stop_loss(self):
        market = {
            "turnover_diff_yi": -2000.0,
            "total_turnover_yi": 11000.0,
            "breadth": {"up_ratio_pct": 22.0},
            "sentiment": {
                "zt_count": 28,
                "dt_count": 35,
                "zb_rate_pct": 46.0,
                "prev_zt_avg_pct": -1.8,
            },
        }
        holdings = [
            {
                "code": "300503",
                "name": "昊志机电",
                "concepts": [],
                "position_info": {"position_pct": 30.0, "stop_loss": 58.0},
                "latest": {"close": 57.5, "pct_chg": -4.2},
                "indicators": {"ma5": 60.0, "ma10": 61.0, "ma20": 62.0, "rsi6": 25.0},
                "regime": "触发硬止损红线（纪律优先，禁止补仓摊平）",
                "announcements": [{"date": "2026-11-30", "title": "控股股东减持计划公告", "tag": "风险关注"}],
                "error": None,
            }
        ]
        out = radar.evaluate_strategy_signals(market, {}, holdings)
        self.assertEqual(out["env_grade"], "防守观望")
        self.assertIn("0% ~ 20%", out["suggested_total_position"])
        chk = out["holding_checks"][0]
        self.assertIn("硬止损红线", chk["action_hint"])
        self.assertTrue(any("风险关注" in a for a in chk["alerts"]))
        self.assertFalse(any("集中度偏高" in a for a in chk["alerts"]))

    def test_render_markdown_and_html_with_strategy(self):
        payload = {
            "trade_date": "20261201",
            "slot_label": "盘后复盘",
            "is_intraday": False,
            "generated_at": "2026-12-01T17:35:00",
            "holdings_sync": {},
            "market": {
                "indices": {},
                "total_turnover_yi": 16000.0,
                "turnover_diff_yi": 500.0,
                "breadth": {"up": 3000, "down": 2000, "flat": 100, "up_ratio_pct": 58.8},
                "sentiment": {"zt_count": 65, "dt_count": 5, "zb_count": 15, "zb_rate_pct": 18.8, "prev_zt_avg_pct": 1.6},
                "cycle_hint": "温和发酵",
                "errors": [],
            },
            "ladder": {"max_boards": 4, "top_leaders": ["测试龙"], "ladder_summary": {}, "hot_industries": [], "errors": []},
            "concepts": {"top_concepts": [], "holding_concepts": [], "errors": []},
            "lhb": {"total_listed": 0, "watch_hits": [], "top_net_buy": [], "errors": []},
            "holdings": [],
        }
        payload["strategy"] = radar.evaluate_strategy_signals(payload["market"], payload["concepts"], payload["holdings"])
        md = radar.render_markdown_report(payload)
        html = radar.render_html_report(payload)
        self.assertIn("策略纪律与仓位闸门", md)
        self.assertIn("策略纪律与仓位闸门", html)
        self.assertIn("进攻窗口", md)
        self.assertIn("进攻窗口", html)

    def test_verify_prev_candidates_t1_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            prev_report = {
                "trade_date": "20261130",
                "strategy": {"env_grade": "结构震荡"},
                "candidates": {
                    "items": [
                        {
                            "code": "300503",
                            "name": "昊志机电",
                            "board": "人形机器人",
                            "close": 65.0,
                            "entry_low": 63.0,
                            "entry_high": 64.5,
                            "take_profit_1": 71.0,
                            "stop_loss_ref": 60.0,
                        },
                        {
                            "code": "002475",
                            "name": "立讯精密",
                            "board": "消费电子",
                            "close": 40.0,
                            "entry_low": 39.0,
                            "entry_high": 39.8,
                            "take_profit_1": 43.0,
                            "stop_loss_ref": 38.0,
                        },
                    ]
                },
            }
            (tmp_dir / "muse_report_20261130.json").write_text(
                json.dumps(prev_report, ensure_ascii=False), encoding="utf-8"
            )
            fake_quotes = {
                "sz300503": {"close": 67.6, "low": 64.2, "high": 71.5, "pct_chg": 4.0},
                "sz002475": {"close": 37.5, "low": 37.2, "high": 39.5, "pct_chg": -6.25},
            }
            with patch.object(radar, "fetch_tencent_quotes", return_value=fake_quotes):
                rev = radar.verify_prev_candidates(tmp_dir, "20261201")

            self.assertIsNotNone(rev)
            self.assertEqual(rev["prev_date"], "20261130")
            self.assertEqual(rev["up_count"], 1)
            self.assertEqual(rev["win_rate_pct"], 50.0)
            self.assertEqual(rev["triggered_count"], 1)
            self.assertEqual(rev["tp_hit_count"], 1)
            self.assertEqual(rev["stop_hit_count"], 1)
            self.assertEqual(rev["items"][0]["trigger_status"], "低吸触发且达第一止盈（可减仓锁利）")
            self.assertEqual(rev["items"][1]["trigger_status"], "跌破参考止损（证伪）")

    def test_strategy_ledger_and_optimization_proposals(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 模拟 20 条历史收盘样本：RSI6>=70 表现差，RSI6<70 表现强
            records = []
            for i in range(10):
                records.append({
                    "signal_date": f"202611{i+1:02d}",
                    "code": f"300{i:03d}",
                    "env_grade": "结构震荡",
                    "amount_yi": 8.0,
                    "rsi6": 75.0,
                    "t1_pct": -2.0,
                    "triggered": True,
                    "stop_hit": True,
                })
            for i in range(10):
                records.append({
                    "signal_date": f"202611{i+11:02d}",
                    "code": f"002{i:03d}",
                    "env_grade": "进攻窗口",
                    "amount_yi": 10.0,
                    "rsi6": 58.0,
                    "t1_pct": 2.5,
                    "triggered": True,
                    "stop_hit": False,
                })
            (tmp_dir / "strategy_ledger.json").write_text(
                json.dumps({"version": 1, "records": records}, ensure_ascii=False),
                encoding="utf-8",
            )
            rep = evo.build_evolution_report(tmp_dir, params={"version": "1.0.0", "max_rsi6": 80.0, "min_samples_for_tuning": 20})
            self.assertTrue(rep["ready_for_tuning"])
            self.assertEqual(rep["sample_count"], 20)
            self.assertTrue(any("收紧 RSI6" in s for s in rep["suggestions"]))

    def test_seasonal_profile_and_theme_matching(self):
        p5 = radar.get_seasonal_profile("20260518")
        self.assertEqual(p5["month"], 5)
        self.assertTrue(p5["is_caution_month"])
        self.assertIn("电力", p5["keywords"])
        self.assertTrue(radar.match_seasonal_theme("电力行业", "长江电力", p5))
        self.assertFalse(radar.match_seasonal_theme("人形机器人", "昊志机电", p5))

        p7 = radar.get_seasonal_profile("2026-07-15")
        self.assertEqual(p7["month"], 7)
        self.assertFalse(p7["is_caution_month"])
        self.assertTrue(radar.match_seasonal_theme("光模块", "中际旭创", p7))

    def test_market_regime_classification_and_ma10_gate(self):
        bull = radar.classify_market_regime({
            "sh_close": 3400.0, "sh_ma10": 3350.0, "sh_ma20": 3300.0,
            "sh_ma60": 3180.0, "sh_ma60_slope_pct": 1.2, "breadth_ma60_pct": 66.7,
        })
        self.assertEqual(bull["regime_label"], "牛市主升")
        self.assertEqual(bull["trailing_ma"], "MA10")
        self.assertEqual(bull["max_hold_days"], 15)
        self.assertTrue(bull["sh_above_ma10"])

        bear = radar.classify_market_regime({
            "sh_close": 2900.0, "sh_ma10": 2960.0, "sh_ma20": 3000.0,
            "sh_ma60": 3080.0, "sh_ma60_slope_pct": -1.5, "breadth_ma60_pct": 16.7,
        })
        self.assertEqual(bear["regime_label"], "熊市防御")
        self.assertEqual(bear["max_positions"], 2)
        self.assertEqual(bear["slot_mult"], 0.5)
        self.assertTrue(bear["tp_full_exit"])
        self.assertEqual(bear["max_hold_days"], 8)
        self.assertFalse(bear["sh_above_ma10"])

        osc = radar.classify_market_regime({
            "sh_close": 3150.0, "sh_ma10": 3140.0, "sh_ma20": 3160.0,
            "sh_ma60": 3120.0, "sh_ma60_slope_pct": 0.4, "breadth_ma60_pct": 40.0,
        })
        self.assertEqual(osc["regime_label"], "结构震荡")
        self.assertEqual(osc["trailing_ma"], "MA5")
        self.assertEqual(osc["max_hold_days"], 10)

    def test_tradable_board_filter_excludes_star_and_bse(self):
        self.assertTrue(radar.is_tradable_code("000001"))
        self.assertTrue(radar.is_tradable_code("002475"))
        self.assertTrue(radar.is_tradable_code("300503"))
        self.assertTrue(radar.is_tradable_code("301236"))
        self.assertTrue(radar.is_tradable_code("600519"))
        self.assertFalse(radar.is_tradable_code("688825"))
        self.assertFalse(radar.is_tradable_code("689009"))
        self.assertFalse(radar.is_tradable_code("830799"))
        self.assertFalse(radar.is_tradable_code("430047"))
        self.assertFalse(radar.is_tradable_code("920207"))

    def test_regime_transition_alert_and_rendering(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # 无历史报告时不误报
            tr_empty = radar.detect_regime_transition(tmp_dir, "20261201", {"market_regime": "熊市防御", "index_ma10_ok": True})
            self.assertFalse(tr_empty["changed"])
            self.assertEqual(tr_empty["subject_tag"], "")

            # 写入前一日「结构震荡」报告 -> 今日切入「熊市防御」触发红色预警
            (tmp_dir / "muse_report_20261130.json").write_text(
                json.dumps({"strategy": {"market_regime": "结构震荡", "index_ma10_ok": True}}, ensure_ascii=False),
                encoding="utf-8",
            )
            tr_bear = radar.detect_regime_transition(
                tmp_dir,
                "20261201",
                {"market_regime": "熊市防御", "index_ma10_ok": False},
                index_trend={"sh_close": 3650.0, "breadth_ma60_pct": 14.3},
            )
            self.assertTrue(tr_bear["changed"])
            self.assertEqual(tr_bear["level"], "danger")
            self.assertEqual(tr_bear["subject_tag"], "[🚨熊市防御切换预警]")
            self.assertTrue(tr_bear["ma10_changed"])

            # 写入前一日「熊市防御」-> 今日切入「牛市主升」触发启动提醒
            (tmp_dir / "muse_report_20261130.json").write_text(
                json.dumps({"strategy": {"market_regime": "熊市防御", "index_ma10_ok": False}}, ensure_ascii=False),
                encoding="utf-8",
            )
            tr_bull = radar.detect_regime_transition(
                tmp_dir,
                "20261201",
                {"market_regime": "牛市主升", "index_ma10_ok": True},
                index_trend={"sh_close": 4100.0, "breadth_ma60_pct": 71.4},
            )
            self.assertTrue(tr_bull["changed"])
            self.assertEqual(tr_bull["level"], "bull")
            self.assertEqual(tr_bull["subject_tag"], "[🔔牛市主升启动]")

            # 验证 20cm 持仓 10% 保本线 + 熊市提示 + Markdown/HTML 顶部预警横幅渲染
            payload = {
                "trade_date": "20261201",
                "slot_label": "盘后复盘",
                "is_intraday": False,
                "generated_at": "2026-12-01T17:35:00",
                "holdings_sync": {},
                "market": {
                    "indices": {},
                    "index_trend": {"sh_close": 3650.0, "sh_ma10": 3700.0, "sh_ma20": 3720.0, "sh_ma60": 3800.0, "sh_ma60_slope_pct": -1.2, "breadth_ma60_pct": 14.3},
                    "total_turnover_yi": 13000.0,
                    "turnover_diff_yi": -500.0,
                    "breadth": {"up": 1800, "down": 3200, "flat": 100, "up_ratio_pct": 35.3},
                    "sentiment": {"zt_count": 40, "dt_count": 12, "zb_count": 15, "zb_rate_pct": 27.3, "prev_zt_avg_pct": 0.2},
                    "cycle_hint": "震荡分化",
                    "errors": [],
                },
                "ladder": {"max_boards": 3, "top_leaders": [], "ladder_summary": {}, "hot_industries": [], "errors": []},
                "concepts": {"top_concepts": [], "holding_concepts": [], "errors": []},
                "lhb": {"total_listed": 0, "watch_hits": [], "top_net_buy": [], "errors": []},
                "holdings": [{
                    "code": "300503",
                    "name": "昊志机电",
                    "is_20cm": True,
                    "concepts": [],
                    "position_info": {"position_pct": 25.0, "pnl_pct": 12.5, "stop_loss": 58.0},
                    "latest": {"close": 68.0, "pct_chg": 2.1},
                    "indicators": {"ma5": 66.0, "ma10": 65.0, "ma20": 63.0, "rsi6": 55.0},
                    "levels": {},
                    "bullish_points": [],
                    "bearish_points": [],
                    "regime": "多头趋势",
                    "announcements": [],
                    "error": None,
                }],
            }
            strat = radar.evaluate_strategy_signals(payload["market"], payload["concepts"], payload["holdings"])
            strat["regime_transition"] = tr_bear
            payload["strategy"] = strat
            chk_alerts = strat["holding_checks"][0]["alerts"]
            self.assertTrue(any("20cm专属保本线已触发" in a for a in chk_alerts))
            self.assertTrue(any("当前为熊市防御态" in a for a in chk_alerts))
            md = radar.render_markdown_report(payload)
            html = radar.render_html_report(payload)
            self.assertIn("熊市防御切换预警", md)
            self.assertIn("熊市防御切换预警", html)
            self.assertIn("牛熊体制切换强预警横幅", html)

    def test_v33_dynamic_trade_plan_and_lot_sizing(self):
        params = evo.load_strategy_params(ROOT_DIR)
        self.assertEqual(params["version"], "4.0.1")
        osc_regime = radar.classify_market_regime({
            "sh_close": 3150.0, "sh_ma10": 3140.0, "sh_ma20": 3160.0,
            "sh_ma60": 3120.0, "sh_ma60_slope_pct": 0.4, "breadth_ma60_pct": 40.0,
        }, params)

        # 主板 10cm: 1.5 * ATR14 = 1.5 * 0.8 = 1.2 (约 6%)，6.5万3仓单仓~2.16万 -> 买 1000 股(10手)
        plan_10 = radar.compute_dynamic_trade_plan(
            code="600105", close=20.0, ma5=20.1, ma10=19.8, ma20=19.2, atr14=0.8,
            regime_info=osc_regime, params=params, is_caution_month=False,
            env_grade="结构震荡", index_ma10_ok=True,
        )
        self.assertIn("主板1.5×ATR14", plan_10["stop_formula_note"])
        self.assertAlmostEqual(plan_10["stop_loss_ref"], round((plan_10["entry_low"] + plan_10["entry_high"]) / 2.0 - 1.2, 2), places=2)
        self.assertGreater(plan_10["breakeven_trigger"], plan_10["entry_high"])
        self.assertGreater(plan_10["take_profit_1"], plan_10["breakeven_trigger"])
        self.assertGreaterEqual(plan_10["suggested_shares"], 1000)
        self.assertEqual(plan_10["suggested_shares"] % 100, 0)
        self.assertIn("浮盈≥3%豁免", plan_10["trailing_rule"])

        # 创业板 20cm: 2.0 * ATR14 = 2.0 * 3.0 = 6.0 (约 10%)，带 12% 上限保护
        plan_20 = radar.compute_dynamic_trade_plan(
            code="300503", close=60.0, ma5=60.2, ma10=59.5, ma20=57.0, atr14=3.0,
            regime_info=osc_regime, params=params, is_caution_month=True,
            env_grade="结构震荡", index_ma10_ok=True,
        )
        self.assertIn("创业板2.0×ATR14", plan_20["stop_formula_note"])
        # 谨慎月半仓单仓预算 ~1.08万，60元股恰好 100 股(1手)
        self.assertEqual(plan_20["suggested_shares"], 100)

        # 大盘破 MA10 时强制 0 手停开新仓
        plan_halt = radar.compute_dynamic_trade_plan(
            code="600105", close=20.0, ma5=20.1, ma10=19.8, ma20=19.2, atr14=0.8,
            regime_info=osc_regime, params=params, is_caution_month=False,
            env_grade="结构震荡", index_ma10_ok=False,
        )
        self.assertEqual(plan_halt["suggested_shares"], 0)
        self.assertIn("0手", plan_halt["order_hint"])

    def test_v33_holding_dynamic_exit_1r_tp1_and_time_exemption(self):
        params = evo.load_strategy_params(ROOT_DIR)
        osc_regime = radar.classify_market_regime({
            "sh_close": 3150.0, "sh_ma10": 3140.0, "sh_ma20": 3160.0,
            "sh_ma60": 3120.0, "sh_ma60_slope_pct": 0.4, "breadth_ma60_pct": 40.0,
        }, params)

        # 场景 1：主板成本 20，止损 18.8 (R=1.2)，现价 21.5 (>= 1R=21.2，未达 2R=22.4) + 持有满10日且浮盈+7.5%>=3% -> 触发1R保本 + 盈利豁免
        h_1r = {
            "code": "600105",
            "name": "永鼎股份",
            "position_info": {"cost": 20.0, "stop_loss": 18.8, "buy_date": "2026-11-12", "pnl_pct": 7.5},
            "latest": {"close": 21.5, "date": "2026-12-01"},
            "indicators": {"ma5": 21.1, "ma10": 20.7, "atr14": 0.8},
        }
        d1 = radar.compute_holding_dynamic_exit(h_1r, osc_regime, params, trade_date="20261201")
        self.assertIsNotNone(d1)
        self.assertTrue(d1["be_triggered"])
        self.assertFalse(d1["tp1_triggered"])
        self.assertTrue(any("v3.3触发1R保本" in a for a in d1["alerts"]))
        self.assertTrue(any("触发盈利豁免" in a for a in d1["alerts"]))

        # 场景 2：现价 22.8 (>= 2R=22.4) -> 触发第一止盈减半锁利提醒
        h_tp1 = {
            "code": "600105",
            "name": "永鼎股份",
            "position_info": {"cost": 20.0, "stop_loss": 18.8, "pnl_pct": 14.0},
            "latest": {"close": 22.8, "date": "2026-12-01"},
            "indicators": {"ma5": 22.0, "ma10": 21.2, "atr14": 0.8},
        }
        d2 = radar.compute_holding_dynamic_exit(h_tp1, osc_regime, params, trade_date="20261201")
        self.assertTrue(d2["tp1_triggered"])
        self.assertTrue(any("v3.3达第一止盈" in a for a in d2["alerts"]))

    def test_render_action_plan_email_compact_template(self):
        payload = {
            "trade_date": "20261201",
            "generated_at": "2026-12-01T17:15:00",
            "strategy": {
                "market_regime": "熊市防御",
                "market_regime_key": "bear",
                "index_ma10_ok": True,
                "env_grade": "结构震荡",
                "suggested_total_position": "15% ~ 30%（熊市防御半仓）",
                "market_regime_info": {
                    "regime_key": "bear",
                    "breadth_ma60_pct": 0.0,
                    "rule_note": "熊市防御态：最多2仓半仓，1.5:1第一止盈全出落袋",
                },
                "regime_transition": {
                    "changed": True,
                    "level": "danger",
                    "subject_tag": "[🚨熊市防御切换预警]",
                    "headline": "切入熊市防御态",
                    "action": "收缩总仓位至30%以内",
                },
                "holding_checks": [{
                    "code": "300503",
                    "name": "昊志机电",
                    "action_hint": "沿 MA5/MA10 持股",
                    "dynamic_exit": {"summary_line": "ATR参考损 65.40 ｜ 1R保本触发 90.64"},
                    "alerts": ["单票集中度偏高"],
                }],
            },
            "candidates": {
                "seasonal": {"month": 12, "phase": "跨年行情", "is_caution_month": True},
                "items": [{
                    "code": "601288",
                    "name": "农业银行",
                    "close": 7.69,
                    "pct_chg": 0.0,
                    "amount_yi": 30.0,
                    "entry_zone": "7.57 ~ 7.69",
                    "stop_loss_ref": 7.31,
                    "breakeven_trigger": 7.95,
                    "breakeven_stop": 7.67,
                    "take_profit_1": 8.11,
                    "rr_ratio": 1.5,
                    "order_hint": "参考10手(1000股≈0.76万)",
                }],
            },
            "paper_account": {
                "equity": 65000.0,
                "cash": 65000.0,
                "market_value": 0.0,
                "position_ratio_pct": 0.0,
                "net_pnl_yuan": 0.0,
                "total_return_pct": 0.0,
                "max_dd_pct": 0.0,
                "positions": [],
                "today_events": [],
                "pending_orders": [],
                "mode_note": "盘后已结算",
            },
        }
        subj, txt, html = radar.render_action_plan_email(payload)
        self.assertIn("[🚨熊市防御切换预警][🎯交易计划]", subj)
        self.assertIn("候选1只", subj)
        self.assertIn("模拟6.50万", subj)
        self.assertIn("农业银行", txt)
        self.assertIn("参考10手(1000股≈0.76万)", html)
        self.assertIn("6.5 万本地模拟账户看板", html)
        self.assertIn("切入熊市防御态", html)
        self.assertIn("明日交易计划 · 2026-12-01", html)
        self.assertIn("2026-12-01 17:15", html)
        self.assertNotIn("2026-12-01T17:15:00", html)
        self.assertNotIn("-0.00%", html)
        self.assertNotIn("-0.00%", txt)
        self.assertIn("#D97706", html)
        self.assertIn("按序挂单 · 最多", html)

    def test_v33_holding_buy_sell_analysis_with_shares(self):
        params = evo.load_strategy_params(ROOT_DIR)
        bear_regime = radar.classify_market_regime({
            "sh_close": 3650.0, "sh_ma10": 3567.0, "sh_ma20": 3609.0,
            "sh_ma60": 3745.0, "sh_ma60_slope_pct": -1.5, "breadth_ma60_pct": 0.0,
        }, params)
        # 场景 1：1200 股深套满仓 -> 控仓防守 + 严禁补仓 + 具体减仓股数
        h_deep = {
            "code": "300503", "name": "昊志机电",
            "position_info": {"shares": 1200, "cost": 74.32, "position_pct": 100.0, "stop_loss": 58.0, "pnl_pct": -20.99},
            "latest": {"close": 58.72, "pct_chg": -4.58},
            "indicators": {"ma5": 54.77, "ma10": 53.36, "ma20": 56.57, "ma60": 59.61, "rsi6": 59.1, "atr14": 4.8},
            "levels": {"nearest_support": "56.57 (MA20)", "nearest_resistance": "59.61 (MA60)"},
            "announcements": [],
        }
        dx1 = radar.compute_holding_dynamic_exit(h_deep, bear_regime, params, trade_date="20261201")
        self.assertTrue(dx1["is_deep_underwater"])
        self.assertEqual(dx1["shares"], 1200)
        an1 = radar.compute_holding_v33_analysis(h_deep, dx1, bear_regime, "结构震荡", params)
        self.assertEqual(an1["verdict_badge"], "控仓防守")
        self.assertFalse(an1["add_allowed"])
        self.assertIn("严禁补仓", an1["add_verdict"])
        self.assertEqual(len(an1["scenarios"]), 3)
        self.assertTrue(any("400~800 股" in sc["text"] for sc in an1["scenarios"]))
        self.assertEqual(an1["clean_slate"]["status"], "skip")
        self.assertEqual(an1["clean_slate"]["passed"], 1)
        self.assertIn("暂不买", an1["clean_slate"]["headline"])
        self.assertIn("均线未多头", an1["clean_slate"]["missing"])
        self.assertTrue(any("跌幅超限" in m for m in an1["clean_slate"]["missing"]))
        self.assertTrue(any("偏离MA5" in m for m in an1["clean_slate"]["missing"]))
        self.assertTrue(any("RSI6偏高" in m for m in an1["clean_slate"]["missing"]))
        self.assertRegex(an1["clean_slate"]["plan"]["entry_zone"], r"^\d+\.\d{2}~\d+\.\d{2}$")
        self.assertIn("ATR损", an1["clean_slate"]["plan_line"])

        # 验证渲染后的未达标 2 列卡片与硬止损安全垫文案
        _, _, plan_html = radar.render_action_plan_email({
            "trade_date": "20261201",
            "generated_at": "2026-12-01T23:04:48",
            "strategy": {
                "market_regime": "熊市防御",
                "market_regime_key": "bear",
                "index_ma10_ok": True,
                "env_grade": "结构震荡",
                "suggested_total_position": "15% ~ 30%（熊市防御半仓）",
                "market_regime_info": bear_regime,
                "holding_checks": [{
                    "code": "300503",
                    "name": "昊志机电",
                    "dynamic_exit": dx1,
                    "v33_analysis": an1,
                    "alerts": [],
                }],
            },
            "candidates": {"items": []},
            "paper_account": {"initial_capital": 65000.0, "equity": 65000.0, "cash": 65000.0, "market_value": 0.0, "position_ratio_pct": 0.0, "total_return_pct": 0.0, "max_dd_pct": 0.0},
        })
        self.assertIn("安全垫1.2%", plan_html)
        self.assertIn("空仓视角", plan_html)
        self.assertIn("参考低吸", plan_html)
        self.assertIn("持≤8日 · 破MA5走", plan_html)
        self.assertEqual(radar.fmt_dd(0.0), "0.00%")
        self.assertEqual(radar.fmt_dd(3.45), "-3.45%")

        # 场景 2：震荡态 600 股健康盈利仓 -> 沿线持股 + 第一止盈先减半卖 300 股
        osc_regime = radar.classify_market_regime({
            "sh_close": 3150.0, "sh_ma10": 3140.0, "sh_ma20": 3160.0,
            "sh_ma60": 3120.0, "sh_ma60_slope_pct": 0.4, "breadth_ma60_pct": 40.0,
        }, params)
        h_win = {
            "code": "600105", "name": "永鼎股份",
            "position_info": {"shares": 600, "cost": 20.0, "position_pct": 20.0, "stop_loss": 18.8, "pnl_pct": 7.5},
            "latest": {"close": 21.5, "pct_chg": -0.8},
            "indicators": {"ma5": 21.1, "ma10": 20.7, "ma20": 20.1, "ma60": 19.0, "ma60_up": True, "rsi6": 52.0, "vol_ratio_5d": 1.1, "atr14": 0.8},
            "levels": {"nearest_support": "21.10 (MA5)", "nearest_resistance": "22.50 (20日高点)"},
            "announcements": [],
        }
        dx2 = radar.compute_holding_dynamic_exit(h_win, osc_regime, params, trade_date="20261201")
        an2 = radar.compute_holding_v33_analysis(h_win, dx2, osc_regime, "结构震荡", params)
        self.assertEqual(an2["clean_slate"]["status"], "buy")
        self.assertEqual(an2["clean_slate"]["passed"], 6)
        self.assertTrue(any("减半卖 300 股" in sc["text"] for sc in an2["scenarios"]))

        # 场景 3：站稳 MA60 但 ma60_up 缺失时不重复算通过，应提示待确认
        h_no_slope = {
            **h_win,
            "indicators": {k: v for k, v in h_win["indicators"].items() if k != "ma60_up"},
        }
        an3 = radar.compute_holding_v33_analysis(h_no_slope, dx2, osc_regime, "结构震荡", params)
        self.assertEqual(an3["clean_slate"]["status"], "near")
        self.assertEqual(an3["clean_slate"]["passed"], 5)
        self.assertIn("MA60斜率待确认", an3["clean_slate"]["missing"])

    def test_candidate_fallback_expands_to_top400_and_tags_hot_industry(self) -> None:
        from unittest.mock import patch
        import pandas as pd

        params = radar.load_strategy_params(radar.BASE_DIR)
        # 构造满足全部 Stage-2 + RSI6<58 + 阴线回踩条件的 80 日模拟 K 线
        closes = [10.0 + 0.06 * i for i in range(74)] + [14.55, 14.65, 14.50, 14.60, 14.52, 14.45]
        df_mock = pd.DataFrame({
            "date": [f"2026-09-{i:02d}" for i in range(1, 81)],
            "open": closes,
            "close": closes,
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "volume": [100000.0] * 79 + [80000.0],
        })
        sina_rows = [
            {"code": "600410", "name": "华胜天成", "pct_chg": -0.8, "amount_yi": 12.5, "price": 13.90},
            {"code": "601288", "name": "农业银行", "pct_chg": -0.3, "amount_yi": 18.0, "price": 13.90},
        ]
        ladder = {"hot_industries": [{"industry": "电子信息Ⅱ", "zt_count": 10, "leader": "龙头"}]}
        strategy = {
            "env_grade": "结构震荡",
            "index_ma10_ok": True,
            "market_regime_info": radar.classify_market_regime({
                "sh_close": 3150.0, "sh_ma10": 3140.0, "sh_ma20": 3160.0,
                "sh_ma60": 3120.0, "sh_ma60_slope_pct": 0.4, "breadth_ma60_pct": 40.0,
            }, params),
        }
        # Test the fallback with a known industry map, never the developer's live cache.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = Path(tmp.name) / "output" / "cache"
        cache.mkdir(parents=True)
        (cache / "stock_industry_cache.json").write_text(
            json.dumps({"600410": "电子信息", "601288": "银行"}), encoding="utf-8"
        )
        with patch.object(radar, "BASE_DIR", Path(tmp.name)), \
             patch.object(radar, "fetch_sina_active_pool", return_value=sina_rows) as mock_sina, \
             patch.object(radar, "fetch_tencent_qfq_kline", return_value=df_mock), \
             patch.object(radar, "fetch_cninfo_announcements", return_value=[]):
            res = radar.screen_mainline_candidates(
                {"top_concepts": []},
                strategy,
                [],
                "20261202",
                params=params,
                lhb={"top_net_buy": []},
                ladder=ladder,
            )
        mock_sina.assert_called_once_with(limit=80, sort="amount", pages=5)
        self.assertIn("全市场成交容量回踩池(Top400)", res["source_boards"])
        self.assertIn("涨停热点行业回踩兜底", res["source_boards"])
        boards_by_code = {it["code"]: it["board"] for it in res["items"]}
        self.assertEqual(boards_by_code.get("600410"), "热点行业[电子信息]")

    def test_v40_etf_overlay_plan_and_rendering(self) -> None:
        from unittest.mock import patch
        import pandas as pd

        params = radar.load_strategy_params(radar.BASE_DIR)
        # 518880 强势多头，513100 次强多头，其余下跌破位
        df_gold = pd.DataFrame({
            "date": [f"2026-09-{i:02d}" for i in range(1, 81)],
            "close": [5.0 + 0.03 * i for i in range(80)],
        })
        df_ndx = pd.DataFrame({
            "date": [f"2026-09-{i:02d}" for i in range(1, 81)],
            "close": [1.5 + 0.005 * i for i in range(80)],
        })
        df_down = pd.DataFrame({
            "date": [f"2026-09-{i:02d}" for i in range(1, 81)],
            "close": [2.0 - 0.005 * i for i in range(80)],
        })

        def fake_kline(code: str, count: int = 90):
            if code == "518880":
                return df_gold
            if code == "513100":
                return df_ndx
            return df_down

        with patch.object(radar, "fetch_tencent_qfq_kline", side_effect=fake_kline):
            plan = radar.compute_etf_overlay_plan("20261202", params=params, available_cash=50000.0)
        self.assertTrue(plan["enabled"])
        self.assertEqual(plan["qualified_count"], 2)
        self.assertEqual(plan["target"]["code"], "518880")
        self.assertEqual(plan["runner_up"]["code"], "513100")
        self.assertGreater(plan["target"]["suggested_shares"], 0)

    def test_missing_index_data_inherits_prev_regime_without_false_transition(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            prev_payload = {
                "trade_date": "20261201",
                "strategy": {
                    "market_regime": "熊市防御",
                    "market_regime_key": "bear",
                    "market_regime_info": {"regime_key": "bear", "regime_label": "熊市防御", "max_positions": 2, "breadth_ma60_pct": 0.0},
                    "suggested_total_position": "15% ~ 30%（熊市防御半仓）",
                    "index_ma10_ok": True,
                },
            }
            (out_dir / "muse_report_20261201.json").write_text(json.dumps(prev_payload, ensure_ascii=False), encoding="utf-8")

            # 模拟接口限频导致宽基 breadth_ma60_pct 为 None、默认落回结构震荡
            curr_strat = {
                "market_regime": "结构震荡",
                "market_regime_key": "osc",
                "market_regime_info": {"regime_key": "osc", "regime_label": "结构震荡", "max_positions": 3, "breadth_ma60_pct": None},
                "suggested_total_position": "60% ~ 80%",
                "index_ma10_ok": None,
                "reasons": [],
            }
            trans = radar.detect_regime_transition(out_dir, "20261202", curr_strat, index_trend={"breadth_ma60_pct": None})
            self.assertFalse(trans["changed"])
            self.assertFalse(trans["ma10_changed"])
            self.assertEqual(curr_strat["market_regime"], "熊市防御")
            self.assertEqual(curr_strat["market_regime_key"], "bear")
            self.assertEqual(curr_strat["suggested_total_position"], "15% ~ 30%（熊市防御半仓）")


if __name__ == "__main__":
    unittest.main()
