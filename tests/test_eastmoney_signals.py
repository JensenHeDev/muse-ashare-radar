import unittest
import pandas as pd

from eastmoney_signals import compute_eastmoney_kline_signals, score_eastmoney_pick, screen_eastmoney_pool
from fetch_ashare_radar import render_action_plan_email
import paper_trader as pt


def _make_breakout_df(n: int = 70) -> pd.DataFrame:
    rows = []
    px = 20.0
    for i in range(n - 1):
        px += 0.12
        rows.append({
            "open": px - 0.1,
            "close": px,
            "high": px + 0.2,
            "low": px - 0.2,
            "volume": 100000.0,
            "amount": 2.0e8,
        })
    # Last bar: 20-day high breakout with strong volume & clean body
    last_close = px * 1.04
    rows.append({
        "open": px * 1.005,
        "close": last_close,
        "high": last_close * 1.005,
        "low": px * 1.0,
        "volume": 240000.0,
        "amount": 5.0e8,
    })
    return pd.DataFrame(rows)


class TestEastmoneySignals(unittest.TestCase):
    def test_kline_signals_breakout(self):
        df = _make_breakout_df()
        sig = compute_eastmoney_kline_signals(df, amount_yi=5.0)
        self.assertTrue(sig["is_bull_line"])
        self.assertEqual(sig["trend_state"], "红线多头")
        self.assertIn("启动", sig["main_signals"])
        self.assertTrue(sig["screener_hit"])
        self.assertEqual(sig["screener_type"], "20日突破")
        self.assertGreater(sig["upper_band"], sig["ema10"])

    def test_screen_eastmoney_pool(self):
        df = _make_breakout_df()
        hits = screen_eastmoney_pool(
            {"300503": df, "000001": df.iloc[:10]},
            {
                "300503": {"name": "昊志机电", "board": "通用设备", "amount_yi": 5.0, "pct_chg": 4.0},
                "000001": {"name": "短数据", "board": "银行", "amount_yi": 5.0, "pct_chg": 1.0},
            },
        )
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["code"], "300503")
        self.assertEqual(hits[0]["screener_type"], "20日突破")

    def test_render_action_plan_email_includes_eastmoney_sections(self):
        payload = {
            "trade_date": "20261224",
            "generated_at": "2026-12-24T17:15:00",
            "strategy": {
                "market_regime": "结构震荡",
                "market_regime_key": "osc",
                "index_ma10_ok": True,
                "suggested_total_position": "30% ~ 50%",
                "env_grade": "结构震荡",
                "market_regime_info": {"regime_key": "osc", "breadth_ma60_pct": 55.0},
                "holding_checks": [{
                    "code": "300503",
                    "name": "昊志机电",
                    "action_hint": "持有观察",
                    "eastmoney_signals": {
                        "ema10": 58.35,
                        "upper_band": 62.44,
                        "dist_upper_pct": 1.1,
                        "trend_state": "红线多头",
                        "is_bull_line": True,
                        "hist_state": "红柱加速",
                        "main_signals": ["低吸"],
                        "sub_signals": ["共振买"],
                        "summary_tag": "红线多头 | 生命线58.35 / 压力轨62.44(距+1.1%) | 低吸 · 共振买",
                    },
                }],
            },
            "candidates": {
                "items": [],
                "scanned_count": 80,
                "eastmoney_picks": [{
                    "code": "300124",
                    "name": "汇川技术",
                    "close": 60.29,
                    "pct_chg": 4.11,
                    "screener_type": "20日突破",
                    "ema10": 58.10,
                    "upper_band": 62.00,
                    "dist_upper_pct": 2.8,
                    "sub_signals": ["共振买"],
                }],
            },
        }
        subj, plain, html = render_action_plan_email(payload)
        self.assertIn("[🎯交易计划]", subj)
        self.assertIn("东财同款信号：红线多头", plain)
        self.assertIn("东方财富同款·精选启动池（1 只）", plain)
        self.assertIn("东财主副图", html)
        self.assertIn("汇川技术", html)
        self.assertIn("20日突破", html)

    def test_score_eastmoney_pick_filters_risk(self):
        sc_bad, ok_bad, reason_bad = score_eastmoney_pick(
            {"main_signals": ["减仓"], "sub_signals": [], "dist_upper_pct": 5.0}, 2.0, 5.0
        )
        self.assertFalse(ok_bad)
        self.assertEqual(sc_bad, 0.0)
        self.assertIn("减仓", reason_bad)

        sc_near, ok_near, _ = score_eastmoney_pick(
            {"main_signals": [], "sub_signals": ["共振买"], "dist_upper_pct": 0.4}, 3.0, 5.0
        )
        self.assertFalse(ok_near)

        sc_good, ok_good, reason_good = score_eastmoney_pick(
            {"main_signals": [], "sub_signals": ["共振买"], "screener_type": "20日突破", "hist_state": "红柱加速", "dist_upper_pct": 4.5},
            3.5,
            10.0,
        )
        self.assertTrue(ok_good)
        self.assertGreater(sc_good, 100.0)
        self.assertIn("共振买", reason_good)

    def test_paper_trader_eastmoney_scheme_b_bypasses_regime_gate(self):
        cands = {
            "items": [],
            "eastmoney_trade_orders": [{
                "code": "300124",
                "name": "汇川技术",
                "board": "全市场活跃",
                "close": 60.0,
                "entry_low": 58.8,
                "entry_high": 60.2,
                "stop_loss_ref": 55.0,
                "breakeven_trigger": 64.0,
                "breakeven_stop": 60.3,
                "take_profit_1": 68.0,
            }],
        }
        strat = {"index_ma10_ok": False, "env_grade": "防守观望", "market_regime_info": {"regime_key": "bear", "max_positions": 2}}
        params = {"paper_eastmoney": {"enabled": True, "respect_regime_gate": False}}
        orders = pt.build_pending_orders_from_candidates(cands, strat, "20261224", params=params)
        self.assertEqual(len(orders), 1)
        self.assertTrue(orders[0]["bypass_regime_gate"])

        acc = pt.create_empty_account(65000.0)
        acc["pending_orders"] = orders
        evs = pt._execute_pending_buys(
            acc,
            "20261225",
            {**params, "dynamic_exit": {"min_sl_pct": 0.03}},
            lambda code, td: {"open": 59.5, "high": 61.0, "low": 59.0, "close": 60.5, "prev_close": 60.0},
        )
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["code"], "300124")


if __name__ == "__main__":
    unittest.main()
