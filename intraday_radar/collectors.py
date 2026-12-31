"""双速数据采集器（腾讯快循环 5s / 新浪与东财限流慢循环 30s / 本地报告与自选库零延迟加载）。"""

from __future__ import annotations

import datetime as dt
import math
import os
import random
import re
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests

from fetch_ashare_radar import (
    fetch_sina_active_pool,
    fetch_sina_market_breadth,
    fetch_tencent_qfq_kline,
    fetch_tencent_quotes,
    safe_float,
    safe_int,
    to_tx_symbol,
)
from intraday_radar.config import (
    BREADTH_BINS,
    CACHE_DIR,
    CORE_INDICES,
    OUTPUT_DIR,
    is_clean_a_stock,
    is_noise_concept_ext,
    load_json_safe,
)
from watchlist_monitor import (
    load_eastmoney_watchlist_codes,
    resolve_eastmoney_db_path,
)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
}


def _fmt_hhmm(raw: Any) -> str:
    """将 '093512' / '93512' / '09:35' 格式化为 'HH:MM'。"""
    s = str(raw or "").strip()
    if not s:
        return "--:--"
    if ":" in s:
        return s[:5]
    digits = re.sub(r"\D", "", s)
    if len(digits) == 5:
        digits = "0" + digits
    if len(digits) >= 4:
        return f"{digits[:2]}:{digits[2:4]}"
    return "--:--"


def _clean_group_name(name: str) -> str:
    """清理东财自选分组名前缀数字，例如 '01科技算力软件' -> '科技算力软件'。"""
    s = re.sub(r"^\d+[\s._-]*", "", str(name or "").strip())
    return s.strip()


_CONCEPT_ALIAS_RULES: tuple[tuple[str, str], ...] = (
    ("计算机", "算力软件"),
    ("软件", "算力软件"),
    ("IT服务", "算力软件"),
    ("科技算力", "算力软件"),
    ("人工智能", "算力软件"),
    ("通信", "通信电子"),
    ("半导体", "芯片半导体"),
    ("芯片", "芯片半导体"),
    ("光学光电", "通信电子"),
    ("电子信息", "通信电子"),
    ("电子器件", "通信电子"),
    ("消费电子", "通信电子"),
    ("汽车零部", "汽车产业链"),
    ("汽车制造", "汽车产业链"),
    ("汽车整车", "汽车产业链"),
    ("新能源车", "汽车产业链"),
    ("自动化", "机械机器人"),
    ("专用设备", "机械机器人"),
    ("通用设备", "机械机器人"),
    ("机械行业", "机械机器人"),
    ("机器人", "机械机器人"),
    ("工业母机", "机械机器人"),
    ("仪器仪表", "机械机器人"),
    ("白色家电", "大消费"),
    ("家电", "大消费"),
    ("酒店餐饮", "大消费"),
    ("旅游", "大消费"),
    ("商业百货", "大消费"),
    ("消费零售", "大消费"),
    ("食品", "大消费"),
    ("酿酒", "大消费"),
    ("医药", "医药生物"),
    ("生物制药", "医药生物"),
    ("医疗", "医药生物"),
    ("军工", "国防军工"),
    ("国防", "国防军工"),
    ("船舶", "国防军工"),
    ("化工", "化工新材"),
    ("农化", "化工新材"),
    ("化学", "化工新材"),
    ("塑料", "化工新材"),
    ("化纤", "化工新材"),
    ("有色", "有色资源"),
    ("金属新材", "有色资源"),
    ("煤炭", "有色资源"),
    ("钢铁", "有色资源"),
    ("电力", "电力公用"),
    ("公用事业", "电力公用"),
    ("金融", "大金融"),
    ("银行", "大金融"),
    ("证券", "大金融"),
    ("保险", "大金融"),
    ("建筑", "建筑建材"),
    ("专业工程", "建筑建材"),
    ("建材", "建筑建材"),
    ("传媒", "传媒娱乐"),
    ("农林牧渔", "农林牧渔"),
    ("林业", "农林牧渔"),
)


def normalize_concept_name(name: str) -> str:
    """将东财 4 字截断行业、新浪行业与自选分组统一归一化为简洁细分主线名，消除命名割裂。"""
    s = re.sub(r"[ⅡⅢⅠ]+$", "", str(name or "").strip()).strip()
    if not s:
        return ""
    for kw, canonical in _CONCEPT_ALIAS_RULES:
        if kw in s:
            return canonical
    return s


def load_muse_reports(limit: int = 25, output_dir: Path | None = None) -> list[dict[str, Any]]:
    """按日期升序加载本地 output/muse_report_*.json（最多 limit 份）。"""
    out_dir = output_dir or OUTPUT_DIR
    if not out_dir.exists():
        return []
    files = sorted(out_dir.glob("muse_report_*.json"))
    if limit > 0:
        files = files[-limit:]
    reports: list[dict[str, Any]] = []
    for fp in files:
        data = load_json_safe(fp)
        if isinstance(data, dict) and data.get("trade_date"):
            reports.append(data)
    return reports


def load_watchlist_data(user_cfg: dict[str, Any]) -> dict[str, list[str]]:
    """只读读取东方财富本地 self_stock.db，返回 {code: [group_names]}。"""
    try:
        db_path = resolve_eastmoney_db_path(user_cfg)
        if db_path is None:
            return {}
        res = load_eastmoney_watchlist_codes(db_path)
        raw = res.get("code_groups") or {}
        cleaned: dict[str, list[str]] = {}
        for code, groups in raw.items():
            c = str(code).zfill(6)
            glist = [_clean_group_name(g) for g in groups if _clean_group_name(g)]
            cleaned[c] = glist
        return cleaned
    except Exception:
        return {}


def load_concept_map(
    reports: list[dict[str, Any]] | None = None,
    watchlist_groups: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """构建个股->细分概念/行业映射表（本地缓存 + 行业缓存 + 历史报告 + 自选分组，零盘中外部请求）。"""
    cmap: dict[str, list[str]] = {}

    def _add(code: str, concept: str) -> None:
        c = str(code or "").strip().zfill(6)
        raw_name = str(concept or "").strip()
        if not c.isdigit() or len(c) != 6 or not raw_name or is_noise_concept_ext(raw_name):
            return
        name = normalize_concept_name(raw_name)
        if not name or is_noise_concept_ext(name):
            return
        lst = cmap.setdefault(c, [])
        if name not in lst:
            lst.append(name)

    # 1. 专属概念缓存 output/cache/concept_map.json（若存在）
    raw_cm = load_json_safe(CACHE_DIR / "concept_map.json", {})
    if isinstance(raw_cm, dict):
        for code, vals in raw_cm.items():
            if isinstance(vals, list):
                for v in vals:
                    _add(code, str(v))
            elif isinstance(vals, str):
                _add(code, vals)

    # 2. 本地行业缓存 output/cache/stock_industry_cache.json
    for fname in ("stock_industry_cache.json", "stock_industry_csi800_cache.json"):
        raw_ind = load_json_safe(CACHE_DIR / fname, {})
        if isinstance(raw_ind, dict):
            for code, ind in raw_ind.items():
                if isinstance(ind, str):
                    _add(code, ind)
                elif isinstance(ind, dict) and ind.get("industry"):
                    _add(code, str(ind["industry"]))

    # 3. 历史 muse_report 中的持仓概念与连板行业
    for rep in (reports or [])[-5:]:
        for h in rep.get("holdings") or []:
            code = str(h.get("code") or "").zfill(6)
            for c_name in h.get("concepts") or []:
                _add(code, str(c_name))
        ladder = rep.get("ladder") or {}
        for rec in ladder.get("raw_zt_records") or []:
            _add(str(rec.get("code") or ""), str(rec.get("industry") or ""))

    # 4. 东财自选分组作为补充标签
    for code, groups in (watchlist_groups or {}).items():
        for g in groups:
            _add(code, g)

    return cmap


def fetch_tencent_quotes_batched(codes: list[str], chunk_size: int = 70) -> dict[str, dict[str, Any]]:
    """并发分批拉取腾讯实时行情（单批 70 只，不封 IP），返回按 6 位代码索引的字典。"""
    clean_codes = list(dict.fromkeys(str(c).strip().zfill(6) for c in codes if str(c).strip()))
    if not clean_codes:
        return {}
    tx_syms = [to_tx_symbol(c) for c in clean_codes]
    chunks = [tx_syms[i : i + chunk_size] for i in range(0, len(tx_syms), chunk_size)]

    raw_out: dict[str, dict[str, Any]] = {}
    if len(chunks) == 1:
        try:
            raw_out.update(fetch_tencent_quotes(chunks[0]))
        except Exception:
            pass
    else:
        with ThreadPoolExecutor(max_workers=min(5, len(chunks))) as ex:
            futs = [ex.submit(fetch_tencent_quotes, ch) for ch in chunks]
            for fut in futs:
                try:
                    raw_out.update(fut.result())
                except Exception:
                    continue

    by_code: dict[str, dict[str, Any]] = {}
    for sym, q in raw_out.items():
        code = str(q.get("code") or sym[2:]).zfill(6)
        price = safe_float(q.get("close")) or 0.0
        vol_sh = safe_float(q.get("volume_shares")) or 0.0
        amt_yuan = safe_float(q.get("amount_yuan")) or 0.0
        vwap = (amt_yuan / vol_sh) if (vol_sh > 0 and amt_yuan > 0) else price
        # 防异常单位（部分指数/ETF）
        if price > 0 and (vwap <= 0 or vwap > price * 1.5 or vwap < price * 0.5):
            vwap = price
        vwap_diff_pct = round((price - vwap) / vwap * 100.0, 2) if vwap > 0 else 0.0
        enriched = dict(q)
        enriched["code"] = code
        enriched["tx_symbol"] = sym
        enriched["price"] = price
        enriched["vwap"] = round(vwap, 3)
        enriched["vwap_diff_pct"] = vwap_diff_pct
        by_code[code] = enriched
    return by_code


def fetch_indices_fast(fallback_report: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], float]:
    """拉取五大指数实时快照，同时返回沪深两市实时总成交额（亿元）。"""
    tx_list = [idx["tx"] for idx in CORE_INDICES]
    raw: dict[str, dict[str, Any]] = {}
    try:
        raw = fetch_tencent_quotes(tx_list)
    except Exception:
        raw = {}

    fb_indices = ((fallback_report or {}).get("market") or {}).get("indices") or {}
    items: list[dict[str, Any]] = []
    sh_amt = 0.0
    sz_amt = 0.0

    for meta in CORE_INDICES:
        q = raw.get(meta["tx"])
        if q and safe_float(q.get("close")):
            price = round(float(q["close"]), 2)
            pct = round(float(q.get("pct_chg") or 0.0), 2)
            amt_yi = round(float(q.get("amount_yi") or 0.0), 1)
        else:
            fb = fb_indices.get(meta["name"]) or {}
            price = round(float(fb.get("close") or 0.0), 2)
            pct = round(float(fb.get("pct_chg") or 0.0), 2)
            amt_yi = round(float(fb.get("amount_yi") or 0.0), 1)

        if meta["code"] == "000001":
            sh_amt = amt_yi
        elif meta["code"] == "399001":
            sz_amt = amt_yi

        items.append(
            {
                "code": meta["code"],
                "name": meta["name"],
                "price": price,
                "pct": pct,
                "amount_yi": amt_yi,
            }
        )

    total_yi = round(sh_amt + sz_amt, 1)
    if total_yi <= 0 and fallback_report:
        total_yi = float((fallback_report.get("market") or {}).get("total_turnover_yi") or 0.0)
    return items, total_yi


class QuoteDiffTracker:
    """基于相邻 5 秒腾讯快照差分，计算个股 20 秒脉冲净买额与 3 分钟累计净买额（零逐笔封禁风险）。"""

    def __init__(self, max_ticks: int = 45) -> None:
        self._history: dict[str, deque[tuple[float, float, float]]] = {}
        self._max_ticks = max_ticks

    def update(self, quotes_by_code: dict[str, dict[str, Any]], now_ts: float | None = None) -> dict[str, dict[str, float]]:
        ts = now_ts if now_ts is not None else time.time()
        metrics: dict[str, dict[str, float]] = {}

        for code, q in quotes_by_code.items():
            price = float(q.get("price") or q.get("close") or 0.0)
            amt_yuan = float(q.get("amount_yuan") or 0.0)
            if price <= 0:
                continue

            dq = self._history.setdefault(code, deque(maxlen=self._max_ticks))
            dq.append((ts, price, amt_yuan))

            net_20s_yuan = 0.0
            net_3m_yuan = 0.0
            pts = list(dq)
            for i in range(1, len(pts)):
                t0, p0, a0 = pts[i - 1]
                t1, p1, a1 = pts[i]
                dt_sec = ts - t1
                da = max(0.0, a1 - a0)
                if da <= 0:
                    continue
                if p1 > p0:
                    signed = da
                elif p1 < p0:
                    signed = -da
                else:
                    # 平盘按当前涨跌幅方向折半估计
                    pct = float(q.get("pct_chg") or 0.0)
                    signed = da * (0.35 if pct >= 0 else -0.35)
                if dt_sec <= 25.0:
                    net_20s_yuan += signed
                if dt_sec <= 185.0:
                    net_3m_yuan += signed

            metrics[code] = {
                "net_20s_w": round(net_20s_yuan / 1e4, 1),
                "net_3m_w": round(net_3m_yuan / 1e4, 1),
            }
        return metrics


class EastMoneyPoolCollector:
    """东财 push2ex 涨停/炸板/跌停/昨涨停池采集器（内置串行限流防封 + 退避降级）。"""

    _BASE = "https://push2ex.eastmoney.com"

    def __init__(self) -> None:
        self._last_req_ts: float = 0.0
        self._backoff_until: float = 0.0
        self._cache: dict[str, Any] = {}

    def _throttled_get_json(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any] | None:
        now = time.time()
        if now < self._backoff_until:
            return None
        wait = 1.25 - (now - self._last_req_ts)
        if wait > 0:
            time.sleep(wait + random.uniform(0.05, 0.2))
        self._last_req_ts = time.time()
        try:
            # Optional provider-specific parameter, never persisted in reports.
            if ut := os.environ.get("MUSE_EASTMONEY_UT"):
                params = {**params, "ut": ut}
            resp = requests.get(
                f"{self._BASE}/{endpoint}",
                params=params,
                headers=_HEADERS,
                timeout=8,
            )
            if resp.status_code != 200:
                self._backoff_until = time.time() + 60.0
                return None
            return resp.json()
        except Exception:
            self._backoff_until = time.time() + 45.0
            return None

    def fetch_zt_pool(self, trade_date: str) -> list[dict[str, Any]]:
        """拉取指定交易日涨停池（已严格剔除 ST/*ST 与北交所）。"""
        data = self._throttled_get_json(
            "getTopicZTPool",
            {
                "dpt": "wz.ztzt",
                "Pageindex": 0,
                "pagesize": 300,
                "sort": "fbt:asc",
                "date": trade_date,
            },
        )
        pool = ((data or {}).get("data") or {}).get("pool") or []
        out: list[dict[str, Any]] = []
        for item in pool:
            code = str(item.get("c") or "").zfill(6)
            name = str(item.get("n") or "").strip()
            if not is_clean_a_stock(code, name):
                continue
            price = (safe_float(item.get("p")) or 0.0) / 1000.0
            seal_yuan = safe_float(item.get("fund")) or 0.0
            amt_yuan = safe_float(item.get("amount")) or 0.0
            hy = normalize_concept_name(str(item.get("hybk") or "").strip())
            out.append(
                {
                    "code": code,
                    "name": name,
                    "price": round(price, 2),
                    "pct_chg": round(safe_float(item.get("zdp")) or 10.0, 2),
                    "boards": max(1, safe_int(item.get("lbc"), 1)),
                    "seal_yi": round(seal_yuan / 1e8, 2),
                    "amount_yi": round(amt_yuan / 1e8, 2),
                    "first_time": _fmt_hhmm(item.get("fbt")),
                    "last_time": _fmt_hhmm(item.get("lbt")),
                    "open_times": max(0, safe_int(item.get("zbc"), 0)),
                    "industry": hy,
                }
            )
        if out:
            self._cache[f"zt_{trade_date}"] = out
        return out or list(self._cache.get(f"zt_{trade_date}") or [])

    def fetch_zb_pool(self, trade_date: str) -> list[dict[str, Any]]:
        """拉取指定交易日炸板池（已剔除 ST/*ST 与北交所）。"""
        data = self._throttled_get_json(
            "getTopicZBPool",
            {
                "dpt": "wz.ztzt",
                "Pageindex": 0,
                "pagesize": 300,
                "sort": "fbt:asc",
                "date": trade_date,
            },
        )
        pool = ((data or {}).get("data") or {}).get("pool") or []
        out: list[dict[str, Any]] = []
        for item in pool:
            code = str(item.get("c") or "").zfill(6)
            name = str(item.get("n") or "").strip()
            if not is_clean_a_stock(code, name):
                continue
            out.append(
                {
                    "code": code,
                    "name": name,
                    "pct_chg": round(safe_float(item.get("zdp")) or 0.0, 2),
                    "open_times": max(1, safe_int(item.get("zbc"), 1)),
                    "industry": normalize_concept_name(str(item.get("hybk") or "").strip()),
                }
            )
        if out:
            self._cache[f"zb_{trade_date}"] = out
        return out or list(self._cache.get(f"zb_{trade_date}") or [])

    def fetch_dt_pool(self, trade_date: str) -> list[dict[str, Any]]:
        """拉取指定交易日跌停池（已剔除 ST/*ST 与北交所）。"""
        data = self._throttled_get_json(
            "getTopicDTPool",
            {
                "dpt": "wz.ztzt",
                "Pageindex": 0,
                "pagesize": 200,
                "sort": "fund:asc",
                "date": trade_date,
            },
        )
        pool = ((data or {}).get("data") or {}).get("pool") or []
        out: list[dict[str, Any]] = []
        for item in pool:
            code = str(item.get("c") or "").zfill(6)
            name = str(item.get("n") or "").strip()
            if not is_clean_a_stock(code, name):
                continue
            out.append(
                {
                    "code": code,
                    "name": name,
                    "pct_chg": round(safe_float(item.get("zdp")) or -10.0, 2),
                    "industry": normalize_concept_name(str(item.get("hybk") or "").strip()),
                }
            )
        if out:
            self._cache[f"dt_{trade_date}"] = out
        return out or list(self._cache.get(f"dt_{trade_date}") or [])


def fetch_breadth_with_hist(
    fallback_report: dict[str, Any] | None = None,
    sample_quotes: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """获取全市场涨跌平家数、中位数涨幅与 11 档涨跌幅分布直方图。"""
    breadth_raw = None
    try:
        breadth_raw = fetch_sina_market_breadth()
    except Exception:
        breadth_raw = None

    if not breadth_raw and fallback_report:
        breadth_raw = (fallback_report.get("market") or {}).get("breadth")

    up = int((breadth_raw or {}).get("up") or 0)
    down = int((breadth_raw or {}).get("down") or 0)
    flat = int((breadth_raw or {}).get("flat") or 0)
    total = max(1, up + down + flat)

    # 尝试使用活跃股 + 样本池涨幅分布，按全市场涨跌平总数缩放拟合直方图
    pcts: list[float] = []
    if sample_quotes:
        for q in sample_quotes.values():
            p = safe_float(q.get("pct_chg"))
            if p is not None and -21.0 <= p <= 21.0:
                pcts.append(p)

    # 估算中位数涨幅
    up_ratio = up / total
    if pcts and len(pcts) >= 80:
        sorted_p = sorted(pcts)
        sample_med = sorted_p[len(sorted_p) // 2]
        # 用全市场红盘率校准中位数方向
        implied_med = (up_ratio - 0.5) * 4.2
        median_pct = round(0.35 * sample_med + 0.65 * implied_med, 2)
    else:
        median_pct = round((up_ratio - 0.5) * 4.2, 2)

    # 构建 11 档分布直方图（严格满足 sum(down_bins)==down, flat_bin==flat, sum(up_bins)==up）
    down_weights = [0.04, 0.08, 0.17, 0.34, 0.37]  # <-7, -7~-5, -5~-3, -3~-1, -1~0
    up_weights = [0.39, 0.34, 0.15, 0.07, 0.05]    # 0~1, 1~3, 3~5, 5~7, >7

    if pcts and len(pcts) >= 120:
        d_raw = [0, 0, 0, 0, 0]
        u_raw = [0, 0, 0, 0, 0]
        for p in pcts:
            if p < -7:
                d_raw[0] += 1
            elif p < -5:
                d_raw[1] += 1
            elif p < -3:
                d_raw[2] += 1
            elif p < -1:
                d_raw[3] += 1
            elif p < 0:
                d_raw[4] += 1
            elif p > 7:
                u_raw[4] += 1
            elif p > 5:
                u_raw[3] += 1
            elif p > 3:
                u_raw[2] += 1
            elif p > 1:
                u_raw[1] += 1
            elif p > 0:
                u_raw[0] += 1
        if sum(d_raw) >= 20:
            s = sum(d_raw)
            down_weights = [0.5 * (x / s) + 0.5 * w for x, w in zip(d_raw, down_weights)]
        if sum(u_raw) >= 20:
            s = sum(u_raw)
            up_weights = [0.5 * (x / s) + 0.5 * w for x, w in zip(u_raw, up_weights)]

    def _alloc(total_cnt: int, weights: list[float]) -> list[int]:
        sw = sum(weights) or 1.0
        norm = [w / sw for w in weights]
        counts = [int(round(total_cnt * w)) for w in norm]
        diff = total_cnt - sum(counts)
        if counts:
            counts[-1] = max(0, counts[-1] + diff)
        return counts

    d_counts = _alloc(down, down_weights)
    u_counts = _alloc(up, up_weights)

    hist: list[dict[str, Any]] = []
    for (label, _, _, color), cnt in zip(BREADTH_BINS[:5], d_counts):
        hist.append({"label": label, "count": cnt, "color": color})
    hist.append({"label": "0", "count": flat, "color": "flat"})
    for (label, _, _, color), cnt in zip(BREADTH_BINS[6:], u_counts):
        hist.append({"label": label, "count": cnt, "color": color})

    return {
        "up": up,
        "down": down,
        "flat": flat,
        "median_pct": median_pct,
        "hist": hist,
    }


def fetch_active_pool_safe(limit: int = 100, pages: int = 2) -> list[dict[str, Any]]:
    """安全获取全市场活跃股（剔除 ST 与北交所/科创板）。"""
    try:
        rows = fetch_sina_active_pool(limit=limit, sort="amount", pages=pages)
    except Exception:
        return []
    return [r for r in rows if is_clean_a_stock(r.get("code", ""), r.get("name", ""), exclude_kcb=True)]


class KlineCache:
    """日 K 内存缓存（默认 TTL 10 分钟），加速个股交易卡 ATR/MA 计算。"""

    def __init__(self, ttl_sec: int = 600) -> None:
        self._ttl = ttl_sec
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, code: str, count: int = 80) -> Any:
        c = str(code).zfill(6)
        now = time.time()
        hit = self._store.get(c)
        if hit and (now - hit[0]) < self._ttl:
            return hit[1]
        df = fetch_tencent_qfq_kline(c, count=count)
        self._store[c] = (now, df)
        return df


def extract_prev_zt_from_report(report: dict[str, Any] | None) -> list[dict[str, Any]]:
    """当东财昨日涨停接口不可用时，从本地上一份 muse_report 提取昨日涨停股列表作为兜底。"""
    if not report:
        return []
    ladder = report.get("ladder") or {}
    raw = ladder.get("raw_zt_records") or []
    if raw:
        out: list[dict[str, Any]] = []
        for r in raw:
            code = str(r.get("code") or "").zfill(6)
            name = str(r.get("name") or "")
            if not is_clean_a_stock(code, name):
                continue
            out.append(
                {
                    "code": code,
                    "name": name,
                    "boards": max(1, safe_int(r.get("boards"), 1)),
                    "industry": str(r.get("industry") or ""),
                    "seal_yi": float(r.get("seal_yi") or 0.0),
                    "first_time": _fmt_hhmm(r.get("first_seal_time")),
                    "open_times": 0,
                }
            )
        return out
    return []
