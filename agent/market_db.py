"""
Lightweight SQLite (WAL mode) Local Market Data Store (本地行情与行业分类数据库).
Replaces fragile JSON flat files (kline_disk_cache.json & hushen_universe_cache.json) with:
  1. Concurrent-safe WAL-mode SQLite storage for multi-timeframe K-lines (1d / 30m / 15m / 5m)
  2. Full A-share universe snapshot table (eliminating survivorship bias in cross-sectional scans)
  3. Real EastMoney industry classification table (replacing stock-name keyword guessing)
  4. Automatic one-time migration from legacy JSON caches on first startup.
"""

import json
import os
import sqlite3
import threading
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "market_cache.db"
LEGACY_KLINE_JSON = BASE_DIR / "kline_disk_cache.json"
LEGACY_UNIVERSE_JSON = BASE_DIR / "hushen_universe_cache.json"


class MarketDB:
    """Thread-safe SQLite (WAL) cache for multi-timeframe K-lines, universe snapshots, and real industry maps."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else DB_PATH
        self._lock = threading.RLock()
        self._init_schema()
        self._migrate_legacy_json_if_needed()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS klines (
                        code TEXT NOT NULL,
                        period TEXT NOT NULL DEFAULT '1d',
                        date TEXT NOT NULL,
                        open REAL NOT NULL,
                        close REAL NOT NULL,
                        high REAL NOT NULL,
                        low REAL NOT NULL,
                        volume REAL DEFAULT 0,
                        amount REAL DEFAULT 0,
                        amplitude REAL DEFAULT 0,
                        change_pct REAL DEFAULT 0,
                        change REAL DEFAULT 0,
                        turnover REAL DEFAULT 0,
                        PRIMARY KEY (code, period, date)
                    );
                    CREATE INDEX IF NOT EXISTS idx_klines_code_period_date
                        ON klines(code, period, date DESC);

                    CREATE TABLE IF NOT EXISTS universe_snapshot (
                        code TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        sector TEXT DEFAULT '',
                        price REAL DEFAULT 0,
                        change_pct REAL DEFAULT 0,
                        volume_ratio REAL DEFAULT 0,
                        turnover_rate REAL DEFAULT 0,
                        market_cap_billion REAL DEFAULT 0,
                        raw_json TEXT DEFAULT '{}',
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS industry_map (
                        code TEXT PRIMARY KEY,
                        industry TEXT NOT NULL,
                        source TEXT DEFAULT 'eastmoney',
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS meta_kv (
                        k TEXT PRIMARY KEY,
                        v TEXT NOT NULL
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _migrate_legacy_json_if_needed(self) -> None:
        """One-time migration of legacy JSON caches into SQLite if klines/universe tables are empty."""
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("SELECT v FROM meta_kv WHERE k='migrated_legacy_v1'")
                if cur.fetchone():
                    return
                if LEGACY_KLINE_JSON.exists():
                    try:
                        raw = json.loads(LEGACY_KLINE_JSON.read_text(encoding="utf-8"))
                        if isinstance(raw, dict):
                            rows = []
                            for code, bars in raw.items():
                                if not isinstance(bars, list):
                                    continue
                                for b in bars:
                                    d = str(b.get("date") or "")
                                    if not d:
                                        continue
                                    rows.append((
                                        str(code),
                                        "1d",
                                        d,
                                        float(b.get("open") or 0.0),
                                        float(b.get("close") or 0.0),
                                        float(b.get("high") or 0.0),
                                        float(b.get("low") or 0.0),
                                        float(b.get("volume") or 0.0),
                                        float(b.get("amount") or 0.0),
                                        float(b.get("amplitude") or 0.0),
                                        float(b.get("change_pct") or 0.0),
                                        float(b.get("change") or 0.0),
                                        float(b.get("turnover") or 0.0),
                                    ))
                            if rows:
                                conn.executemany(
                                    """INSERT OR REPLACE INTO klines
                                    (code, period, date, open, close, high, low, volume, amount, amplitude, change_pct, change, turnover)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                    rows,
                                )
                    except Exception:
                        pass

                if LEGACY_UNIVERSE_JSON.exists():
                    try:
                        u_data = json.loads(LEGACY_UNIVERSE_JSON.read_text(encoding="utf-8"))
                        items = (
                            (u_data.get("snapshots") or u_data.get("items"))
                            if isinstance(u_data, dict)
                            else (u_data if isinstance(u_data, list) else [])
                        )
                        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        u_rows = []
                        for it in (items or []):
                            c = str(it.get("code") or "")
                            if not c:
                                continue
                            u_rows.append((
                                c,
                                str(it.get("name") or c),
                                str(it.get("sector") or ""),
                                float(it.get("price") or 0.0),
                                float(it.get("change_pct") or 0.0),
                                float(it.get("volume_ratio") or 0.0),
                                float(it.get("turnover_rate") or 0.0),
                                float(it.get("market_cap_billion") or 0.0),
                                json.dumps(it, ensure_ascii=False),
                                now_s,
                            ))
                        if u_rows:
                            conn.executemany(
                                """INSERT OR REPLACE INTO universe_snapshot
                                (code, name, sector, price, change_pct, volume_ratio, turnover_rate, market_cap_billion, raw_json, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                u_rows,
                            )
                    except Exception:
                        pass

                conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('migrated_legacy_v1', ?)", (datetime.datetime.now().isoformat(),))
                conn.commit()
            finally:
                conn.close()

    def save_klines(self, code: str, bars: List[Dict[str, Any]], period: str = "1d") -> None:
        if not code or not bars:
            return
        rows = []
        for b in bars:
            d = str(b.get("date") or "")
            if not d:
                continue
            rows.append((
                str(code),
                str(period),
                d,
                float(b.get("open") or 0.0),
                float(b.get("close") or 0.0),
                float(b.get("high") or 0.0),
                float(b.get("low") or 0.0),
                float(b.get("volume") or 0.0),
                float(b.get("amount") or 0.0),
                float(b.get("amplitude") or 0.0),
                float(b.get("change_pct") or 0.0),
                float(b.get("change") or 0.0),
                float(b.get("turnover") or 0.0),
            ))
        if not rows:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """INSERT OR REPLACE INTO klines
                    (code, period, date, open, close, high, low, volume, amount, amplitude, change_pct, change, turnover)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()

    def load_klines(self, code: str, limit: int = 180, period: str = "1d") -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """SELECT date, open, close, high, low, volume, amount, amplitude, change_pct, change, turnover
                    FROM klines WHERE code=? AND period=? ORDER BY date DESC LIMIT ?""",
                    (str(code), str(period), int(limit)),
                )
                rows = cur.fetchall()
            finally:
                conn.close()
        rows.reverse()
        return [
            {
                "date": r[0],
                "open": r[1],
                "close": r[2],
                "high": r[3],
                "low": r[4],
                "volume": r[5],
                "amount": r[6],
                "amplitude": r[7],
                "change_pct": r[8],
                "change": r[9],
                "turnover": r[10],
            }
            for r in rows
        ]

    def save_universe(self, items: List[Dict[str, Any]]) -> None:
        if not items:
            return
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        u_rows = []
        ind_rows = []
        for it in items:
            c = str(it.get("code") or "")
            if not c:
                continue
            sec = str(it.get("sector") or "")
            u_rows.append((
                c,
                str(it.get("name") or c),
                sec,
                float(it.get("price") or 0.0),
                float(it.get("change_pct") or 0.0),
                float(it.get("volume_ratio") or 0.0),
                float(it.get("turnover_rate") or 0.0),
                float(it.get("market_cap_billion") or 0.0),
                json.dumps(it, ensure_ascii=False),
                now_s,
            ))
            if sec and sec not in ("A股", "沪主板·A股", "深主板·A股", "创业板·A股", "沪深A股"):
                ind_rows.append((c, sec, "eastmoney", now_s))
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """INSERT OR REPLACE INTO universe_snapshot
                    (code, name, sector, price, change_pct, volume_ratio, turnover_rate, market_cap_billion, raw_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    u_rows,
                )
                if ind_rows:
                    conn.executemany(
                        """INSERT OR REPLACE INTO industry_map (code, industry, source, updated_at)
                        VALUES (?, ?, ?, ?)""",
                        ind_rows,
                    )
                conn.commit()
            finally:
                conn.close()

    def load_universe(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("SELECT raw_json FROM universe_snapshot")
                rows = cur.fetchall()
            finally:
                conn.close()
        out = []
        for (rj,) in rows:
            try:
                out.append(json.loads(rj))
            except Exception:
                pass
        return out

    def save_industry(self, code: str, industry: str, source: str = "eastmoney") -> None:
        if not code or not industry:
            return
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO industry_map (code, industry, source, updated_at) VALUES (?, ?, ?, ?)",
                    (str(code), str(industry), str(source), now_s),
                )
                conn.commit()
            finally:
                conn.close()

    def get_industry(self, code: str) -> Optional[str]:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("SELECT industry FROM industry_map WHERE code=?", (str(code),))
                row = cur.fetchone()
                return str(row[0]) if row and row[0] else None
            finally:
                conn.close()

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                k_cnt = conn.execute("SELECT COUNT(*) FROM klines").fetchone()[0]
                k_codes = conn.execute("SELECT COUNT(DISTINCT code) FROM klines").fetchone()[0]
                u_cnt = conn.execute("SELECT COUNT(*) FROM universe_snapshot").fetchone()[0]
                i_cnt = conn.execute("SELECT COUNT(*) FROM industry_map").fetchone()[0]
            finally:
                conn.close()
        return {
            "db_path": str(self.db_path),
            "kline_rows": k_cnt,
            "kline_symbols": k_codes,
            "universe_rows": u_cnt,
            "industry_rows": i_cnt,
        }
