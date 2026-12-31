"""SQLite 盘中时序录制、四象限轨迹存储与 15:05 信号导出。"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator

from intraday_radar.config import DB_PATH, OUTPUT_DIR


class RadarStorage:
    """线程安全的 SQLite 盘中时序存储器。"""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    hhmm TEXT NOT NULL,
                    data_mode TEXT NOT NULL,
                    score REAL,
                    seal_rate REAL,
                    promo_rate REAL,
                    zt_count INTEGER,
                    zb_count INTEGER,
                    dt_count INTEGER,
                    sb_avg_pct REAL,
                    vol_wy REAL,
                    est_vol_wy REAL,
                    payload_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_snapshots_date_hhmm
                    ON snapshots(trade_date, hhmm);

                CREATE TABLE IF NOT EXISTS quadrant_trails (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    hhmm TEXT NOT NULL,
                    concept TEXT NOT NULL,
                    x REAL NOT NULL,
                    y REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trails_date_concept
                    ON quadrant_trails(trade_date, concept, hhmm);

                CREATE TABLE IF NOT EXISTS signals (
                    id TEXT PRIMARY KEY,
                    trade_date TEXT NOT NULL,
                    time_str TEXT NOT NULL,
                    tag TEXT NOT NULL,
                    is_focus INTEGER NOT NULL DEFAULT 0,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    concept TEXT,
                    detail TEXT,
                    blocked_by_gate INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_signals_date
                    ON signals(trade_date, time_str);
                """
            )

    def record_snapshot(self, trade_date: str, snapshot: dict[str, Any], keep_payload: bool = True) -> None:
        """按分钟去重/覆盖写入盘中快照，供全天分时曲线与盘后回放使用。"""
        ts = str(snapshot.get("timestamp") or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        hhmm = ts[11:16] if len(ts) >= 16 else dt.datetime.now().strftime("%H:%M")
        emo = snapshot.get("emotion") or {}
        ysb = snapshot.get("yesterday_sb") or {}
        vol = snapshot.get("volume") or {}
        payload_str = json.dumps(snapshot, ensure_ascii=False) if keep_payload else None

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM snapshots WHERE trade_date=? AND hhmm=? ORDER BY id DESC LIMIT 1",
                (trade_date, hhmm),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE snapshots
                    SET ts=?, data_mode=?, score=?, seal_rate=?, promo_rate=?,
                        zt_count=?, zb_count=?, dt_count=?, sb_avg_pct=?,
                        vol_wy=?, est_vol_wy=?, payload_json=?
                    WHERE id=?
                    """,
                    (
                        ts,
                        str(snapshot.get("data_mode") or "live"),
                        float(emo.get("score") or 0.0),
                        float(emo.get("seal_rate_pct") or 0.0),
                        float(emo.get("promo_rate_pct") or 0.0),
                        int(emo.get("zt_count") or 0),
                        int(emo.get("zb_count") or 0),
                        int(emo.get("dt_count") or 0),
                        float(ysb.get("avg_pct") or 0.0),
                        float(vol.get("current_wy") or 0.0),
                        float(vol.get("est_full_wy") or 0.0),
                        payload_str,
                        existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO snapshots (
                        trade_date, ts, hhmm, data_mode, score, seal_rate, promo_rate,
                        zt_count, zb_count, dt_count, sb_avg_pct, vol_wy, est_vol_wy, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_date,
                        ts,
                        hhmm,
                        str(snapshot.get("data_mode") or "live"),
                        float(emo.get("score") or 0.0),
                        float(emo.get("seal_rate_pct") or 0.0),
                        float(emo.get("promo_rate_pct") or 0.0),
                        int(emo.get("zt_count") or 0),
                        int(emo.get("zb_count") or 0),
                        int(emo.get("dt_count") or 0),
                        float(ysb.get("avg_pct") or 0.0),
                        float(vol.get("current_wy") or 0.0),
                        float(vol.get("est_full_wy") or 0.0),
                        payload_str,
                    ),
                )

    def record_quadrant_points(self, trade_date: str, hhmm: str, bubbles: list[dict[str, Any]]) -> None:
        """记录题材四象限坐标轨迹（建议每 5 分钟调用一次）。"""
        if not bubbles:
            return
        with self._lock, self._connect() as conn:
            for b in bubbles:
                name = str(b.get("name") or "").strip()
                if not name:
                    continue
                x = float(b.get("x") or 0.0)
                y = float(b.get("y") or 0.0)
                existing = conn.execute(
                    "SELECT id FROM quadrant_trails WHERE trade_date=? AND hhmm=? AND concept=?",
                    (trade_date, hhmm, name),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE quadrant_trails SET x=?, y=? WHERE id=?",
                        (x, y, existing["id"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO quadrant_trails (trade_date, hhmm, concept, x, y) VALUES (?, ?, ?, ?, ?)",
                        (trade_date, hhmm, name, x, y),
                    )

    def get_quadrant_trails(self, trade_date: str, max_points: int = 12) -> dict[str, list[dict[str, Any]]]:
        """获取指定交易日各题材的四象限轮动轨迹。"""
        out: dict[str, list[dict[str, Any]]] = {}
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT concept, hhmm, x, y
                FROM quadrant_trails
                WHERE trade_date=?
                ORDER BY hhmm ASC, id ASC
                """,
                (trade_date,),
            ).fetchall()
        for r in rows:
            lst = out.setdefault(r["concept"], [])
            lst.append({"t": r["hhmm"], "x": round(float(r["x"]), 1), "y": round(float(r["y"]), 2)})
        if max_points > 0:
            for k in list(out.keys()):
                out[k] = out[k][-max_points:]
        return out

    def get_intraday_series(self, trade_date: str) -> dict[str, list[dict[str, Any]]]:
        """获取指定交易日的分时曲线序列（情绪/封板率/晋级率/涨停炸板/昨日首板/量能）。"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT hhmm, score, seal_rate, promo_rate, zt_count, zb_count, sb_avg_pct, vol_wy
                FROM snapshots
                WHERE trade_date=?
                ORDER BY hhmm ASC, id ASC
                """,
                (trade_date,),
            ).fetchall()

        score_series: list[dict[str, Any]] = []
        seal_series: list[dict[str, Any]] = []
        promo_series: list[dict[str, Any]] = []
        zb_series: list[dict[str, Any]] = []
        sb_series: list[dict[str, Any]] = []
        vol_series: list[dict[str, Any]] = []

        for r in rows:
            t = r["hhmm"]
            score_series.append({"t": t, "v": round(float(r["score"] or 0.0), 1)})
            seal_series.append({"t": t, "v": round(float(r["seal_rate"] or 0.0), 1)})
            promo_series.append({"t": t, "v": round(float(r["promo_rate"] or 0.0), 1)})
            zb_series.append({"t": t, "zt": int(r["zt_count"] or 0), "zb": int(r["zb_count"] or 0)})
            sb_series.append({"t": t, "v": round(float(r["sb_avg_pct"] or 0.0), 2)})
            vol_series.append({"t": t, "v": round(float(r["vol_wy"] or 0.0), 3)})

        return {
            "score_series": score_series,
            "seal_series": seal_series,
            "promo_series": promo_series,
            "zb_series": zb_series,
            "sb_series": sb_series,
            "vol_series": vol_series,
        }

    def get_latest_snapshot(self, trade_date: str | None = None) -> dict[str, Any] | None:
        """读取最新一条完整快照 JSON（用于盘后恢复或回放）。"""
        with self._lock, self._connect() as conn:
            if trade_date:
                row = conn.execute(
                    "SELECT payload_json FROM snapshots WHERE trade_date=? AND payload_json IS NOT NULL ORDER BY id DESC LIMIT 1",
                    (trade_date,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT payload_json FROM snapshots WHERE payload_json IS NOT NULL ORDER BY id DESC LIMIT 1"
                ).fetchone()
        if not row or not row["payload_json"]:
            return None
        try:
            return json.loads(row["payload_json"])
        except Exception:
            return None

    def get_replay_snapshots(self, trade_date: str | None = None, limit: int = 240) -> list[dict[str, Any]]:
        """读取指定日期的快照序列用于回放。"""
        with self._lock, self._connect() as conn:
            if not trade_date:
                latest = conn.execute(
                    "SELECT trade_date FROM snapshots WHERE payload_json IS NOT NULL ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if not latest:
                    return []
                trade_date = latest["trade_date"]
            rows = conn.execute(
                """
                SELECT payload_json FROM snapshots
                WHERE trade_date=? AND payload_json IS NOT NULL
                ORDER BY hhmm ASC, id ASC
                LIMIT ?
                """,
                (trade_date, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(json.loads(r["payload_json"]))
            except Exception:
                continue
        return out

    def record_signals(self, trade_date: str, items: list[dict[str, Any]]) -> None:
        """持久化写入盘中重点信号流水（按 id 去重）。"""
        if not items:
            return
        now_iso = dt.datetime.now().isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            for item in items:
                sig_id = str(item.get("id") or "")
                if not sig_id:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO signals (
                        id, trade_date, time_str, tag, is_focus, code, name,
                        concept, detail, blocked_by_gate, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sig_id,
                        trade_date,
                        str(item.get("time") or ""),
                        str(item.get("tag") or ""),
                        1 if item.get("is_focus") else 0,
                        str(item.get("code") or ""),
                        str(item.get("name") or ""),
                        str(item.get("concept") or ""),
                        str(item.get("detail") or ""),
                        1 if item.get("blocked_by_gate") else 0,
                        now_iso,
                    ),
                )

    def get_signals(self, trade_date: str, limit: int = 100) -> list[dict[str, Any]]:
        """读取指定交易日的信号流水（最新在前）。"""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, time_str, tag, is_focus, code, name, concept, detail, blocked_by_gate
                FROM signals
                WHERE trade_date=?
                ORDER BY time_str DESC, created_at DESC
                LIMIT ?
                """,
                (trade_date, limit),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "time": r["time_str"],
                "tag": r["tag"],
                "is_focus": bool(r["is_focus"]),
                "code": r["code"],
                "name": r["name"],
                "concept": r["concept"] or "",
                "detail": r["detail"] or "",
                "blocked_by_gate": bool(r["blocked_by_gate"]),
            }
            for r in rows
        ]

    def export_daily_signals(self, trade_date: str, output_dir: Path | None = None) -> Path:
        """导出盘中信号至 output/intraday_signals_YYYYMMDD.json（供 strategy_evolution 复盘验真）。"""
        out_dir = output_dir or OUTPUT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"intraday_signals_{trade_date}.json"
        sigs = self.get_signals(trade_date, limit=500)
        series = self.get_intraday_series(trade_date)
        payload = {
            "trade_date": trade_date,
            "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
            "total_signals": len(sigs),
            "focus_signals": sum(1 for s in sigs if s.get("is_focus")),
            "signals": sigs,
            "emotion_summary": {
                "points": len(series["score_series"]),
                "last_score": series["score_series"][-1]["v"] if series["score_series"] else None,
            },
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return out_path
