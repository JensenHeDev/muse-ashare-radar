#!/usr/bin/env python3
"""东方财富自选池 v4.0.1 监控模块离线单元测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

import fetch_ashare_radar as radar
from watchlist_monitor import load_eastmoney_watchlist_codes, scan_eastmoney_watchlist_v4


def _make_kline(closes: list[float], vols: list[float] | None = None) -> pd.DataFrame:
    n = len(closes)
    if vols is None:
        vols = [100000.0] * n
    dates = pd.date_range("2026-07-01", periods=n, freq="B").strftime("%Y-%m-%d").tolist()
    c = np.array(closes, dtype=float)
    return pd.DataFrame({
        "date": dates,
        "open": c * 0.998,
        "high": c * 1.015,
        "low": c * 0.985,
        "close": c,
        "volume": np.array(vols, dtype=float),
    })


class TestWatchlistMonitor(unittest.TestCase):
    def _create_mock_db(self, db_path: Path) -> None:
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE selfstock(group_key TEXT primary key, group_name TEXT, group_id TEXT, "
            "group_type int, group_version int, stock_code_arr TEXT, stock_price_arr TEXT)"
        )
        rows = [
            ("0_自选股", "自选股", "1", 0, 1, "1.600919,0.002077,1.603236,1.688017,0.920221,116.01810,0.002217,", ""),
            ("0_03银行券商金融", "03银行券商金融", "2", 0, 1, "1.600919,", ""),
            ("0_01科技算力软件", "01科技算力软件", "3", 0, 1, "0.002077,1.603236,", ""),
        ]
        conn.executemany("INSERT INTO selfstock VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

    def test_readonly_sqlite_load_and_board_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "self_stock.db"
            self._create_mock_db(db_path)
            res = load_eastmoney_watchlist_codes(db_path)
            self.assertIsNone(res["error"])
            cg = res["code_groups"]
            # 仅保留 00/30/60，自动剔除科创板(688017)、北交所(920221)、港股(01810)
            self.assertIn("600919", cg)
            self.assertIn("002077", cg)
            self.assertIn("603236", cg)
            self.assertNotIn("688017", cg)
            self.assertNotIn("920221", cg)
            self.assertNotIn("01810", cg)
            self.assertEqual(cg["600919"], ["03银行券商金融"])
            self.assertEqual(cg["002077"], ["01科技算力软件"])

    def test_v401_buy_signal_resonance_trade_plan_and_top5(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "self_stock.db"
            self._create_mock_db(db_path)

            # 构造 80 根 K 线：
            # 600919 / 002077：稳步上行(Stage-2) + 末尾小幅回踩阴线 + RSI6 < 58 -> 触发买点
            base_up = list(np.linspace(10.0, 15.0, 74))
            pullback_closes = base_up + [15.4, 15.6, 15.3, 15.5, 15.1, 14.95]  # 末日 -0.99% 阴线，RSI6 < 58
            # 603236：稳步上行 + 末日收阳 -> 落入 Stage-2 蓄势池
            rally_closes = list(np.linspace(20.0, 30.0, 78)) + [30.5, 31.8]

            klines = {
                "600919": _make_kline(pullback_closes),
                "002077": _make_kline([x * 1.05 for x in pullback_closes]),
                "603236": _make_kline(rally_closes),
            }
            quotes = {
                "sh600919": {"name": "江苏银行", "amount_yi": 12.0},
                "sz002077": {"name": "大港股份", "amount_yi": 9.5},
                "sh603236": {"name": "移远通信", "amount_yi": 25.0},
                "sz002217": {"name": "ST合力泰", "amount_yi": 5.0},  # 应被 ST 过滤
            }

            cfg = {
                "eastmoney_watchlist": {
                    "enabled": True,
                    "db_path": str(db_path),
                    "max_stage2_display": 5,
                }
            }
            sp = radar.load_strategy_params(radar.BASE_DIR)
            strategy = {
                "env_grade": "结构震荡",
                "index_ma10_ok": True,
                "market_regime_info": {
                    "regime_key": "osc",
                    "max_positions": 3,
                    "slot_mult": 1.0,
                    "tp_rr": 2.0,
                    "max_hold_days": 10,
                    "trailing_ma": "MA5",
                },
            }

            res = scan_eastmoney_watchlist_v4(
                config=cfg,
                trade_date="20261208",
                params=sp,
                strategy=strategy,
                holdings_cfg=[],
                fetch_quotes_fn=lambda syms: {s: quotes[s] for s in syms if s in quotes},
                fetch_kline_fn=lambda code, n: klines.get(code),
                to_tx_symbol_fn=radar.to_tx_symbol,
                seasonal_profile={"is_caution_month": True, "keywords": ["银行", "算力"]},
                trade_plan_fn=radar.compute_dynamic_trade_plan,
                mainline_candidate_codes={"002077"},  # 模拟 002077 双向共振
            )
            self.assertTrue(res["enabled"])
            self.assertEqual(res["active_scanned_count"], 3)  # ST合力泰已被剔除
            buys = res["buy_signals"]
            self.assertEqual(len(buys), 2)
            # 002077 命中双向共振，应排在第一位
            self.assertEqual(buys[0]["code"], "002077")
            self.assertTrue(buys[0]["is_resonance"])
            self.assertTrue(bool(buys[0]["entry_zone"]))
            self.assertTrue(bool(buys[0]["order_hint"]))
            # 603236 应落入 Stage-2 蓄势池
            self.assertEqual(len(res["stage2_watch"]), 1)
            self.assertEqual(res["stage2_watch"][0]["code"], "603236")
            self.assertIn("mom20_pct", res["stage2_watch"][0])

    def test_disabled_or_missing_db_graceful_fallback(self) -> None:
        res_off = scan_eastmoney_watchlist_v4(
            config={"eastmoney_watchlist": {"enabled": False}},
            trade_date="20261208",
            params={},
            strategy={},
            holdings_cfg=[],
            fetch_quotes_fn=lambda syms: {},
            fetch_kline_fn=lambda c, n: None,
            to_tx_symbol_fn=radar.to_tx_symbol,
        )
        self.assertFalse(res_off["enabled"])


if __name__ == "__main__":
    unittest.main()
