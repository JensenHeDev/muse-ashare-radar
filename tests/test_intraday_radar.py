import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from intraday_radar import analytics, config
from intraday_radar.storage import RadarStorage


class TestEmotionAndRegimeGate(unittest.TestCase):
    def test_emotion_score_formula_clamping_and_crash_penalty(self):
        # 构造 4 只干净昨日涨停股：2 只连板大涨、1 只大跌 <= -5%、1 只高位回撤 >7% 且收绿
        prev_zt = [
            {"code": "000001", "name": "平安银行", "boards": 1},
            {"code": "000002", "name": "万科A", "boards": 2},
            {"code": "000004", "name": "国华网安", "boards": 1},
            {"code": "300001", "name": "特锐德", "boards": 1},
            # ST 与北交所应被严格剔除
            {"code": "000005", "name": "*ST星源", "boards": 1},
            {"code": "830799", "name": "艾融软件", "boards": 1},
        ]
        today_zt = [
            {"code": "000001", "name": "平安银行", "boards": 2, "seal_yi": 1.2},
            {"code": "000002", "name": "万科A", "boards": 3, "seal_yi": 2.0},
            {"code": "600519", "name": "贵州茅台", "boards": 1, "seal_yi": 3.0},
            {"code": "000005", "name": "*ST星源", "boards": 2, "seal_yi": 9.9},
        ]
        today_zb = [
            {"code": "600000", "name": "浦发银行"},
            {"code": "830799", "name": "艾融软件"},  # 北交所剔除
        ]
        today_dt = [
            {"code": "000004", "name": "国华网安"},
            {"code": "000007", "name": "ST全新"},  # ST 剔除
        ]
        quotes = {
            "000001": {"price": 11.0, "high": 11.0, "pct_chg": 10.0},
            "000002": {"price": 11.0, "high": 11.0, "pct_chg": 10.0},
            # 跌幅 <= -5% 触发大面
            "000004": {"price": 9.4, "high": 10.1, "pct_chg": -6.0},
            # 日内自最高点回撤 (11.0 - 9.9)/11.0 = 10% > 7% 且收绿 (-1.0%) 触发大面
            "300001": {"price": 9.9, "high": 11.0, "pct_chg": -1.0},
            # 脏数据不应计入
            "000005": {"price": 1.0, "high": 1.0, "pct_chg": -10.0},
            "830799": {"price": 20.0, "high": 20.0, "pct_chg": 30.0},
        }
        res = analytics.compute_emotion_metrics(prev_zt, today_zt, today_zb, today_dt, quotes)

        # 过滤后：zt=3, zb=1 -> seal_rate=75.0%; dt=1
        self.assertEqual(res["zt_count"], 3)
        self.assertEqual(res["zb_count"], 1)
        self.assertEqual(res["dt_count"], 1)
        self.assertAlmostEqual(res["seal_rate_pct"], 75.0, places=1)

        # 昨日涨停有效 4 只：avg_prem = (10+10-6-1)/4 = 3.25%
        self.assertAlmostEqual(res["avg_premium_pct"], 3.25, places=2)
        self.assertAlmostEqual(res["lb_premium_pct"], 10.0, places=2)
        self.assertAlmostEqual(res["sb_premium_pct"], 1.0, places=2)
        self.assertAlmostEqual(res["red_rate_pct"], 50.0, places=1)
        self.assertEqual(res["crash_count"], 2)
        self.assertAlmostEqual(res["crash_rate_pct"], 50.0, places=1)
        self.assertAlmostEqual(res["promo_rate_pct"], 50.0, places=1)

        # 验证公式：0.25*f_prem(3.25) + 0.20*50 + 0.25*75 + 0.30*min(50*2.5, 100) - 0.60*50
        # f_prem = (3.25 + 3.0) * 12.5 = 78.125
        expected = round(0.25 * 78.125 + 0.20 * 50.0 + 0.25 * 75.0 + 0.30 * 100.0 - 0.60 * 50.0, 1)
        self.assertAlmostEqual(res["score"], expected, places=1)

    def test_emotion_score_clamping_upper_and_lower(self):
        # 极端高分 -> 钳位至 100.0
        prev_zt_hi = [{"code": "000001", "name": "标的A", "boards": 1}]
        today_zt_hi = [{"code": "000001", "name": "标的A", "boards": 2}]
        quotes_hi = {"000001": {"price": 11.0, "high": 11.0, "pct_chg": 10.0}}
        res_hi = analytics.compute_emotion_metrics(prev_zt_hi, today_zt_hi, [], [], quotes_hi)
        self.assertEqual(res_hi["score"], 100.0)
        self.assertEqual(res_hi["grade"], "热")

        # 极端低分（全员大面 + 0% 封板 + 0% 晋级） -> 钳位至 0.0
        prev_zt_lo = [
            {"code": "000001", "name": "标的A", "boards": 1},
            {"code": "000002", "name": "标的B", "boards": 1},
        ]
        today_zb_lo = [{"code": "000003", "name": "标的C"}]
        quotes_lo = {
            "000001": {"price": 9.0, "high": 10.0, "pct_chg": -10.0},
            "000002": {"price": 9.1, "high": 10.0, "pct_chg": -9.0},
        }
        res_lo = analytics.compute_emotion_metrics(prev_zt_lo, [], today_zb_lo, [], quotes_lo)
        self.assertEqual(res_lo["score"], 0.0)
        self.assertEqual(res_lo["grade"], "冰点")

    def test_grade_tiers_and_hard_gate_mode_switching(self):
        # 温度档位边界
        self.assertEqual(analytics._grade_from_score(10.0), "冰点")
        self.assertEqual(analytics._grade_from_score(25.0), "冷")
        self.assertEqual(analytics._grade_from_score(42.0), "凉")
        self.assertEqual(analytics._grade_from_score(60.0), "温")
        self.assertEqual(analytics._grade_from_score(75.0), "暖")
        self.assertEqual(analytics._grade_from_score(88.0), "热")

        # 防守熔断 1：情绪分 < 30
        g1 = analytics.evaluate_regime_gate(28.0, crash_rate_pct=5.0, dt_count=2, report_regime_key="bull", ma10_ok=True)
        self.assertEqual(g1["mode"], "defend")

        # 防守熔断 2：熊市态跌破 MA10
        g2 = analytics.evaluate_regime_gate(55.0, crash_rate_pct=5.0, dt_count=2, report_regime_key="bear", ma10_ok=False)
        self.assertEqual(g2["mode"], "defend")

        # 防守熔断 3：跌停 > 15 只
        g3 = analytics.evaluate_regime_gate(72.0, crash_rate_pct=5.0, dt_count=16, report_regime_key="bull", ma10_ok=True)
        self.assertEqual(g3["mode"], "defend")

        # 双模式进攻：情绪 > 65 且 牛/震荡站上 MA10 且 大面率 < 15%
        g4 = analytics.evaluate_regime_gate(70.0, crash_rate_pct=10.0, dt_count=3, report_regime_key="osc", ma10_ok=True)
        self.assertEqual(g4["mode"], "attack")

        # 仅回澜低吸：情绪 > 65 但大面率 >= 15%
        g5 = analytics.evaluate_regime_gate(70.0, crash_rate_pct=15.0, dt_count=3, report_regime_key="bull", ma10_ok=True)
        self.assertEqual(g5["mode"], "pullback")

        # 仅回澜低吸：情绪在 30~65 之间
        g6 = analytics.evaluate_regime_gate(48.0, crash_rate_pct=8.0, dt_count=4, report_regime_key="osc", ma10_ok=True)
        self.assertEqual(g6["mode"], "pullback")

    def test_ignition_signals_blocked_in_defend_and_pullback_modes(self):
        flow_stub = {
            "resonance_picks": [
                {"code": "000001", "name": "低吸标的", "mode": "pullback", "concept": "芯片概念", "pct": 1.2, "reason": "回澜企稳"},
                {"code": "000002", "name": "点火标的", "mode": "ignition", "concept": "芯片概念", "pct": 3.5, "reason": "双窗点火"},
            ]
        }
        # defend 模式下，所有共振与点火信号均被闸门拦截
        sigs_def = analytics.detect_signals("20261209", "10:15:00", {"mode": "defend"}, flow_stub, [], [])
        self.assertTrue(all(s["blocked_by_gate"] for s in sigs_def))
        self.assertTrue(all(not s["is_focus"] for s in sigs_def))

        # pullback 模式下，回澜放行，双窗点火被拦截
        sigs_pb = analytics.detect_signals("20261209", "10:15:00", {"mode": "pullback"}, flow_stub, [], [])
        by_tag = {s["tag"]: s for s in sigs_pb}
        self.assertFalse(by_tag["回澜共振"]["blocked_by_gate"])
        self.assertTrue(by_tag["回澜共振"]["is_focus"])
        self.assertTrue(by_tag["双窗点火"]["blocked_by_gate"])
        self.assertFalse(by_tag["双窗点火"]["is_focus"])

        # attack 模式下，双模式均放行
        sigs_atk = analytics.detect_signals("20261209", "10:15:00", {"mode": "attack"}, flow_stub, [], [])
        self.assertTrue(all(not s["blocked_by_gate"] and s["is_focus"] for s in sigs_atk))


class TestUCurveVolumeEstimator(unittest.TestCase):
    def test_u_curve_weights_properties(self):
        w = config.U_CURVE_WEIGHTS
        self.assertEqual(len(w), 240)
        self.assertEqual(w[-1], 1.0)
        # 严格单调递增
        for i in range(1, len(w)):
            self.assertGreaterEqual(w[i], w[i - 1])
        # 开盘 30 分钟显著高于线性 12.5% (30/240)
        w30 = config.get_u_curve_weight(30)
        self.assertGreater(w30, 0.20)
        self.assertLess(w30, 0.35)
        # 上午收盘 120 分钟高于线性 50%
        w120 = config.get_u_curve_weight(120)
        self.assertGreater(w120, 0.54)
        self.assertLess(w120, 0.66)
        # 尾盘 30 分钟翘尾权重高于午后平缓段 30 分钟 (13:30-14:00)
        tail_30 = w[239] - w[209]
        mid_pm_30 = w[179] - w[149]
        self.assertGreater(tail_30, mid_pm_30)

    def test_u_curve_non_linear_accuracy_vs_raw_linear(self):
        # 假设真实全天成交额 1.50 万亿（15000 亿），10:00（第 30 分钟）按 U 型实际累计成交额约 15000 * W(30)
        true_full_yi = 15000.0
        m30 = 30
        w30 = config.get_u_curve_weight(m30)
        current_30_yi = true_full_yi * w30
        daily10 = [{"d": f"12-0{i}", "v": 1.60} for i in range(1, 6)]

        vol = analytics.compute_u_curve_volume(
            current_yi=current_30_yi,
            prev_full_yi=16000.0,
            daily10=daily10,
            minute_idx=m30,
        )
        # U 型预估应精确接近 1.50 万亿，而朴素线性外推 (current / (30/240)) 会严重高估到 >2.5 万亿
        raw_linear_est_wy = (current_30_yi / 10000.0) / (m30 / 240.0)
        self.assertAlmostEqual(vol["est_full_wy"], 1.50, delta=0.05)
        self.assertGreater(abs(raw_linear_est_wy - 1.50), 0.8)
        self.assertLess(abs(vol["est_full_wy"] - 1.50), abs(raw_linear_est_wy - 1.50))

        # 校验同比量能比与进度
        self.assertEqual(vol["progress_pct"], int(round(w30 * 100)))
        self.assertLess(vol["ratio"], 1.0)
        self.assertLess(vol["diff_yi"], 0)
        self.assertTrue(len(vol["today_series"]) >= 2)
        self.assertEqual(len(vol["today_series"]), len(vol["prev_series"]))


class TestSTAndBJFiltering(unittest.TestCase):
    def test_stock_clean_filters(self):
        self.assertTrue(config.is_st_stock("*ST星源"))
        self.assertTrue(config.is_st_stock("ST全新"))
        self.assertTrue(config.is_st_stock("退市博天"))
        self.assertFalse(config.is_st_stock("贵州茅台"))

        self.assertTrue(config.is_bj_stock("830799"))
        self.assertTrue(config.is_bj_stock("430047"))
        self.assertTrue(config.is_bj_stock("920001"))
        self.assertFalse(config.is_bj_stock("300750"))

        self.assertFalse(config.is_clean_a_stock("000005", "*ST星源"))
        self.assertFalse(config.is_clean_a_stock("830799", "艾融软件"))
        self.assertTrue(config.is_clean_a_stock("688981", "中芯国际", exclude_kcb=False))
        self.assertFalse(config.is_clean_a_stock("688981", "中芯国际", exclude_kcb=True))
        self.assertTrue(config.is_clean_a_stock("002268", "电科网安", exclude_kcb=True))

    def test_ladder_locomotives_and_takeover_filter_st_and_bj(self):
        today_zt = [
            # 最高板是 *ST 与北交所，必须全部剔除
            {"code": "000005", "name": "*ST星源", "boards": 7, "seal_yi": 5.0, "industry": "芯片概念", "first_time": "09:25", "open_times": 0},
            {"code": "830799", "name": "艾融软件", "boards": 6, "seal_yi": 3.0, "industry": "芯片概念", "first_time": "09:25", "open_times": 0},
            # 真实空间板 3B
            {"code": "002268", "name": "电科网安", "boards": 3, "seal_yi": 1.8, "industry": "信创", "first_time": "09:31", "open_times": 0},
            {"code": "000001", "name": "芯片龙一", "boards": 2, "seal_yi": 1.5, "industry": "芯片概念", "first_time": "09:32", "open_times": 0},
            {"code": "000002", "name": "芯片助攻", "boards": 1, "seal_yi": 0.9, "industry": "芯片概念", "first_time": "09:40", "open_times": 1},
        ]
        prev_zt = [
            {"code": "002268", "name": "电科网安", "boards": 2},
            {"code": "000001", "name": "芯片龙一", "boards": 1},
            {"code": "000005", "name": "*ST星源", "boards": 6},
        ]
        concept_map = {
            "002268": ["信创"],
            "000001": ["芯片概念"],
            "000002": ["芯片概念"],
            "000005": ["芯片概念"],
            "830799": ["芯片概念"],
        }
        ladder = analytics.compute_ladder_and_locomotives(today_zt, prev_zt, concept_map)

        # 空间板绝不能是 *ST 或北交所
        self.assertEqual(ladder["max_board"], 3)
        self.assertEqual(ladder["space_board"]["code"], "002268")
        all_codes = {s["code"] for lv in ladder["levels"] for s in lv["stocks"]}
        self.assertNotIn("000005", all_codes)
        self.assertNotIn("830799", all_codes)

        # 题材火车头中芯片概念龙一应为 000001
        chip_loc = next(loc for loc in ladder["locomotives"] if loc["concept"] == "芯片概念")
        self.assertEqual(chip_loc["leader"]["code"], "000001")
        self.assertEqual(chip_loc["count"], 2)

        # 龙头卡位检测：ST 股试图卡位应被忽略，合法非 ST 股更大封单卡位应生成信号
        prev_locs = [
            {"concept": "芯片概念", "leader": {"code": "000001", "name": "芯片龙一", "boards": 2, "seal_yi": 1.0, "first_time": "09:35"}},
            {"concept": "信创", "leader": {"code": "002268", "name": "电科网安", "boards": 3, "seal_yi": 1.0, "first_time": "09:35"}},
        ]
        curr_locs = [
            # 脏 ST 股不可触发卡位
            {"concept": "芯片概念", "leader": {"code": "000005", "name": "*ST星源", "boards": 2, "seal_yi": 5.0, "first_time": "09:25"}},
            # 合法非 ST 股同 3B 更大封单卡位
            {"concept": "信创", "leader": {"code": "600588", "name": "用友网络", "boards": 3, "seal_yi": 2.5, "first_time": "09:33"}},
        ]
        sigs = analytics.detect_signals("20261209", "10:05:00", {"mode": "pullback"}, {"resonance_picks": []}, prev_locs, curr_locs)
        takeovers = [s for s in sigs if s["tag"] == "龙一卡位"]
        self.assertEqual(len(takeovers), 1)
        self.assertEqual(takeovers[0]["code"], "600588")
        self.assertEqual(takeovers[0]["concept"], "信创")


class TestNoiseConceptAndQuadrant(unittest.TestCase):
    def test_noise_concept_filtering(self):
        for noise in ("融资融券", "深股通", "国企改革", "昨日首板", "中证500", "高股息", "其他", ""):
            self.assertTrue(config.is_noise_concept_ext(noise), f"Expected noise: {noise}")
        for real_theme in ("人形机器人", "低空经济", "芯片概念", "商业航天", "固态电池"):
            self.assertFalse(config.is_noise_concept_ext(real_theme), f"Expected real theme: {real_theme}")

    def test_quadrant_four_way_classification_with_median_crosshair(self):
        # 构造 4 个真题材（覆盖四象限）+ 1 个伪概念（应被过滤）
        today_zt = [
            # 强题材 A：多涨停、高涨幅 -> 齐涨 (high X, high Y)
            {"code": "000001", "name": "机A", "boards": 2, "seal_yi": 2.0, "pct_chg": 10.0, "industry": "人形机器人"},
            {"code": "000002", "name": "机B", "boards": 1, "seal_yi": 1.5, "pct_chg": 10.0, "industry": "人形机器人"},
            {"code": "000003", "name": "机C", "boards": 1, "seal_yi": 1.0, "pct_chg": 10.0, "industry": "人形机器人"},
            # 广而弱 B：有涨停但多数成分小绿/微红 -> high X, low Y
            {"code": "000011", "name": "电A", "boards": 2, "seal_yi": 1.2, "pct_chg": 10.0, "industry": "固态电池"},
            {"code": "000012", "name": "电B", "boards": 1, "seal_yi": 1.0, "pct_chg": 10.0, "industry": "固态电池"},
            # 伪概念涨停（只挂国企改革）
            {"code": "000099", "name": "伪A", "boards": 1, "seal_yi": 1.0, "pct_chg": 10.0, "industry": "国企改革"},
        ]
        quotes = {
            # 人形机器人：全红高涨幅 -> high X, high Y (齐涨)
            "000001": {"name": "机A", "pct_chg": 10.0, "amount_yi": 15.0},
            "000002": {"name": "机B", "pct_chg": 10.0, "amount_yi": 12.0},
            "000003": {"name": "机C", "pct_chg": 6.5, "amount_yi": 10.0},
            # 固态电池：2只涨停拉高 X，但多数成分微跌拉低中位 Y -> high X, low Y (广而弱)
            "000011": {"name": "电A", "pct_chg": 10.0, "amount_yi": 10.0},
            "000012": {"name": "电B", "pct_chg": 10.0, "amount_yi": 10.0},
            "000013": {"name": "电C", "pct_chg": -0.5, "amount_yi": 5.0},
            "000014": {"name": "电D", "pct_chg": -0.8, "amount_yi": 5.0},
            "000015": {"name": "电E", "pct_chg": -1.0, "amount_yi": 5.0},
            # 商业航天：无涨停（低 X），但成分中位涨幅较高 (+3.5%) -> low X, high Y (独走)
            "000021": {"name": "航A", "pct_chg": 3.8, "amount_yi": 6.0},
            "000022": {"name": "航B", "pct_chg": 3.5, "amount_yi": 6.0},
            "000023": {"name": "航C", "pct_chg": 3.2, "amount_yi": 6.0},
            # 煤炭：无涨停且普遍下跌 -> low X, low Y (低迷)
            "000031": {"name": "煤A", "pct_chg": -2.5, "amount_yi": 4.0},
            "000032": {"name": "煤B", "pct_chg": -3.0, "amount_yi": 4.0},
            "000033": {"name": "煤C", "pct_chg": -2.0, "amount_yi": 4.0},
            # 伪概念
            "000099": {"name": "伪A", "pct_chg": 10.0, "amount_yi": 8.0},
        }
        concept_map = {
            "000001": ["人形机器人", "融资融券"],
            "000002": ["人形机器人"],
            "000003": ["人形机器人"],
            "000011": ["固态电池"],
            "000012": ["固态电池"],
            "000013": ["固态电池"],
            "000014": ["固态电池"],
            "000015": ["固态电池"],
            "000021": ["商业航天"],
            "000022": ["商业航天"],
            "000023": ["商业航天"],
            "000031": ["煤炭"],
            "000032": ["煤炭"],
            "000033": ["煤炭"],
            "000099": ["国企改革", "融资融券"],
        }
        trails = {"人形机器人": [{"t": "09:40", "x": 55.0, "y": 4.2}, {"t": "10:00", "x": 68.0, "y": 7.5}]}
        qres = analytics.compute_quadrant(today_zt, [], quotes, concept_map, trails_map=trails, prev_ranks={"商业航天": 1})

        names = {b["name"] for b in qres["bubbles"]}
        self.assertNotIn("融资融券", names)
        self.assertNotIn("国企改革", names)
        self.assertEqual(names, {"人形机器人", "固态电池", "商业航天", "煤炭"})

        by_name = {b["name"]: b for b in qres["bubbles"]}
        self.assertEqual(by_name["人形机器人"]["quadrant"], "齐涨")
        self.assertEqual(by_name["固态电池"]["quadrant"], "广而弱")
        self.assertEqual(by_name["商业航天"]["quadrant"], "独走")
        self.assertEqual(by_name["煤炭"]["quadrant"], "低迷")
        self.assertEqual(by_name["人形机器人"]["trail"], trails["人形机器人"])
        self.assertEqual(len(qres["top3"]), 3)


class TestDualModeResonanceAndTradeCard(unittest.TestCase):
    def _base_fixtures(self):
        quadrant = {
            "bubbles": [
                {"name": "芯片概念", "x": 78.0, "y": 3.5, "quadrant": "齐涨", "zt_count": 6, "ladder_text": "首4·2B2"},
                {"name": "低空经济", "x": 65.0, "y": 2.1, "quadrant": "齐涨", "zt_count": 4, "ladder_text": "首4"},
            ]
        }
        ladder = {"max_board": 2, "space_board": {"code": "000090"}, "locomotives": []}
        today_zt = [{"code": "000090", "name": "芯片空间板", "boards": 2, "seal_yi": 2.2, "industry": "芯片概念"}]
        quotes = {
            # 回澜低吸理想标的：涨幅 +1.5% 在 [-2.0, +3.5]，命中芯片概念
            "002001": {"name": "回澜标的A", "price": 20.0, "pct_chg": 1.5, "vwap_diff_pct": 0.4, "turnover_rate": 4.2, "amount_yi": 6.5},
            # 回澜追高超标：涨幅 +5.8% 超出 3.5%，不应进入 pullback resonance_picks
            "002002": {"name": "回澜追高B", "price": 15.0, "pct_chg": 5.8, "vwap_diff_pct": 1.2, "turnover_rate": 6.0, "amount_yi": 5.0},
            # 双窗点火理想标的：涨幅 +3.2% (prog=32 ∈ [15,65]), 20s>0, 3m>0, vwap>=0, 命中芯片概念
            "300101": {"name": "点火真龙C", "price": 30.0, "pct_chg": 6.0, "vwap_diff_pct": 0.9, "turnover_rate": 8.0, "amount_yi": 12.0},
            # 骗炮标的：20s>0 但 3m<0（一笔钓鱼线），不应进入 ignition resonance_picks
            "002003": {"name": "钓鱼骗炮D", "price": 18.0, "pct_chg": 3.0, "vwap_diff_pct": 0.5, "turnover_rate": 5.0, "amount_yi": 7.0},
            # 临封板追高标的：涨幅 +8.8% (prog=88 > 65)，应被过滤
            "002004": {"name": "临板追高E", "price": 25.0, "pct_chg": 8.8, "vwap_diff_pct": 2.0, "turnover_rate": 9.0, "amount_yi": 10.0},
            # 科创板应被排除
            "688981": {"name": "中芯国际", "price": 80.0, "pct_chg": 2.0, "vwap_diff_pct": 0.5, "turnover_rate": 3.0, "amount_yi": 20.0},
        }
        diff_metrics = {
            "002001": {"net_20s_w": 50.0, "net_3m_w": 180.0},
            "300101": {"net_20s_w": 420.0, "net_3m_w": 1250.0},
            "002003": {"net_20s_w": 300.0, "net_3m_w": -150.0},
            "002004": {"net_20s_w": 500.0, "net_3m_w": 1500.0},
        }
        watchlist_groups = {"002001": ["自选"], "688981": ["自选"]}
        stage2_meta = {
            "002001": {"name": "回澜标的A", "ma5": 19.6, "ma10": 19.2, "ma20": 18.8, "atr14": 0.8, "anno_note": "近10日无异常"},
            "002002": {"name": "回澜追高B", "ma5": 14.5, "ma10": 14.2, "ma20": 14.0, "atr14": 0.6},
            "300101": {"name": "点火真龙C", "ma5": 28.5, "ma10": 27.8, "ma20": 27.0, "atr14": 1.5},
        }
        active_pool = [
            {"code": "300101", "name": "点火真龙C"},
            {"code": "002003", "name": "钓鱼骗炮D"},
            {"code": "002004", "name": "临板追高E"},
            {"code": "688981", "name": "中芯国际"},
        ]
        concept_map = {
            "002001": ["芯片概念"],
            "002002": ["芯片概念"],
            "300101": ["芯片概念"],
            "002003": ["芯片概念"],
            "002004": ["芯片概念"],
            "688981": ["芯片概念"],
            "000090": ["芯片概念"],
        }
        regime_info = {"regime_key": "osc", "regime_label": "结构震荡", "single_stock_max_pct": 30.0}
        strategy_params = config.load_strategy_params()
        return (
            quadrant, ladder, today_zt, quotes, diff_metrics,
            watchlist_groups, stage2_meta, active_pool, concept_map,
            regime_info, strategy_params,
        )

    def test_pullback_vs_attack_vs_defend_resonance_and_trade_cards(self):
        (
            quadrant, ladder, today_zt, quotes, diff_metrics,
            watchlist_groups, stage2_meta, active_pool, concept_map,
            regime_info, strategy_params,
        ) = self._base_fixtures()

        # 1) pullback 模式：仅放行回澜低吸池，不放行双窗点火
        flow_pb = analytics.compute_flow_and_resonance(
            regime_gate={"mode": "pullback", "ma10_ok": True},
            quadrant=quadrant, ladder=ladder, today_zt_pool=today_zt,
            quotes_by_code=quotes, diff_metrics=diff_metrics,
            watchlist_groups=watchlist_groups, stage2_meta=stage2_meta,
            active_pool=active_pool, concept_map=concept_map,
            regime_info=regime_info, strategy_params=strategy_params,
            now_hhmm="10:30",
        )
        pb_codes = [p["code"] for p in flow_pb["resonance_picks"]]
        self.assertEqual(pb_codes, ["002001"])
        self.assertEqual(flow_pb["resonance_picks"][0]["mode"], "pullback")
        # 科创板 688981 已被过滤
        self.assertNotIn("688981", [x["code"] for x in flow_pb["pullback_pool"]])
        self.assertNotIn("688981", [x["code"] for x in flow_pb["ignition_pool"]])
        # ATR 交易卡字段完整
        card = flow_pb["resonance_picks"][0]["trade_card"]
        self.assertEqual(card["price"], 20.0)
        self.assertGreater(card["atr_stop"], 0.0)
        self.assertLess(card["atr_stop"], card["price"])
        self.assertGreater(card["r1_be"], card["price"])
        self.assertGreaterEqual(card["suggest_shares"], 0)
        self.assertEqual(card["notice_risk"], "近10日无异常")

        # 2) attack 模式：回澜 + 双窗点火同时放行，且钓鱼骗炮(002003)和临板追高(002004)被拦截
        flow_atk = analytics.compute_flow_and_resonance(
            regime_gate={"mode": "attack", "ma10_ok": True},
            quadrant=quadrant, ladder=ladder, today_zt_pool=today_zt,
            quotes_by_code=quotes, diff_metrics=diff_metrics,
            watchlist_groups=watchlist_groups, stage2_meta=stage2_meta,
            active_pool=active_pool, concept_map=concept_map,
            regime_info=regime_info, strategy_params=strategy_params,
            now_hhmm="10:30",
        )
        atk_codes = [p["code"] for p in flow_atk["resonance_picks"]]
        self.assertIn("002001", atk_codes)
        self.assertIn("300101", atk_codes)
        self.assertNotIn("002003", atk_codes)
        self.assertNotIn("002004", atk_codes)
        self.assertLessEqual(len(flow_atk["resonance_picks"]), 5)

        ign_pick = next(p for p in flow_atk["resonance_picks"] if p["code"] == "300101")
        self.assertEqual(ign_pick["mode"], "ignition")
        self.assertGreater(ign_pick["trade_card"]["atr_stop"], 0.0)
        self.assertLess(ign_pick["trade_card"]["atr_stop"], ign_pick["trade_card"]["price"])

        # 3) defend 模式：熔断所有共振推送
        flow_def = analytics.compute_flow_and_resonance(
            regime_gate={"mode": "defend", "ma10_ok": False},
            quadrant=quadrant, ladder=ladder, today_zt_pool=today_zt,
            quotes_by_code=quotes, diff_metrics=diff_metrics,
            watchlist_groups=watchlist_groups, stage2_meta=stage2_meta,
            active_pool=active_pool, concept_map=concept_map,
            regime_info=regime_info, strategy_params=strategy_params,
            now_hhmm="10:30",
        )
        self.assertEqual(flow_def["resonance_picks"], [])


class TestRadarStorageAndExport(unittest.TestCase):
    def test_sqlite_roundtrip_and_daily_signal_export(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            store = RadarStorage(db_path=tmp / "test_radar.db")
            trade_date = "20261209"

            # 1) 快照录制 + 同分钟去重更新
            snap1 = {
                "timestamp": "2026-12-09 09:35:00",
                "data_mode": "live",
                "emotion": {"score": 45.0, "seal_rate_pct": 62.0, "promo_rate_pct": 12.0, "zt_count": 15, "zb_count": 9, "dt_count": 2},
                "yesterday_sb": {"avg_pct": 1.1},
                "volume": {"current_wy": 0.25, "est_full_wy": 1.45},
            }
            snap1_updated = {
                "timestamp": "2026-12-09 09:35:45",
                "data_mode": "live",
                "emotion": {"score": 48.5, "seal_rate_pct": 65.0, "promo_rate_pct": 14.0, "zt_count": 18, "zb_count": 9, "dt_count": 2},
                "yesterday_sb": {"avg_pct": 1.35},
                "volume": {"current_wy": 0.28, "est_full_wy": 1.52},
            }
            snap2 = {
                "timestamp": "2026-12-09 10:00:00",
                "data_mode": "live",
                "emotion": {"score": 56.0, "seal_rate_pct": 70.0, "promo_rate_pct": 18.0, "zt_count": 26, "zb_count": 11, "dt_count": 3},
                "yesterday_sb": {"avg_pct": 1.8},
                "volume": {"current_wy": 0.42, "est_full_wy": 1.60},
            }
            store.record_snapshot(trade_date, snap1)
            store.record_snapshot(trade_date, snap1_updated)
            store.record_snapshot(trade_date, snap2)

            series = store.get_intraday_series(trade_date)
            self.assertEqual(len(series["score_series"]), 2)
            self.assertEqual(series["score_series"][0], {"t": "09:35", "v": 48.5})
            self.assertEqual(series["score_series"][1], {"t": "10:00", "v": 56.0})

            latest = store.get_latest_snapshot(trade_date)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["emotion"]["score"], 56.0)

            replay = store.get_replay_snapshots(trade_date)
            self.assertEqual(len(replay), 2)

            # 2) 四象限轮动轨迹读写
            store.record_quadrant_points(trade_date, "09:40", [{"name": "芯片概念", "x": 52.0, "y": 1.8}])
            store.record_quadrant_points(trade_date, "09:45", [{"name": "芯片概念", "x": 64.5, "y": 2.9}])
            trails = store.get_quadrant_trails(trade_date)
            self.assertEqual(len(trails["芯片概念"]), 2)
            self.assertEqual(trails["芯片概念"][-1], {"t": "09:45", "x": 64.5, "y": 2.9})

            # 3) 信号写入（按 id 去重）与 intraday_signals_YYYYMMDD.json 导出
            sig_items = [
                {
                    "id": "s_001",
                    "time": "10:05:12",
                    "tag": "回澜共振",
                    "is_focus": True,
                    "code": "002001",
                    "name": "回澜标的A",
                    "concept": "芯片概念",
                    "detail": "回澜命中主线",
                    "blocked_by_gate": False,
                },
                {
                    "id": "s_002",
                    "time": "10:06:00",
                    "tag": "双窗点火",
                    "is_focus": False,
                    "code": "300101",
                    "name": "点火真龙C",
                    "concept": "芯片概念",
                    "detail": "闸门拦截",
                    "blocked_by_gate": True,
                },
            ]
            store.record_signals(trade_date, sig_items)
            store.record_signals(trade_date, sig_items)  # 重复写入应去重
            loaded_sigs = store.get_signals(trade_date)
            self.assertEqual(len(loaded_sigs), 2)

            out_path = store.export_daily_signals(trade_date, output_dir=tmp)
            self.assertEqual(out_path.name, f"intraday_signals_{trade_date}.json")
            self.assertTrue(out_path.exists())
            exported = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(exported["trade_date"], trade_date)
            self.assertEqual(exported["total_signals"], 2)
            self.assertEqual(exported["focus_signals"], 1)
            self.assertEqual(len(exported["signals"]), 2)
            self.assertEqual(exported["emotion_summary"]["points"], 2)
            self.assertEqual(exported["emotion_summary"]["last_score"], 56.0)


if __name__ == "__main__":
    unittest.main()
