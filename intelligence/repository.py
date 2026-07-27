from __future__ import annotations

import json
import math
import time
from typing import Any, Iterable

from core.database import get_connection

SCHEMA_VERSION = 20


def _json(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def init_intelligence_schema() -> None:
    now = int(time.time())
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.executescript("""
        CREATE TABLE IF NOT EXISTS intelligence_trade_features (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_trade_id INTEGER NOT NULL UNIQUE,
            position_id INTEGER,
            signal_uuid TEXT,
            condition_id TEXT,
            market_slug TEXT,
            market_question TEXT,
            market_category TEXT NOT NULL DEFAULT 'other',
            market_timeframe TEXT NOT NULL DEFAULT 'unknown',
            outcome TEXT,
            opportunity_tier TEXT,
            result TEXT,
            close_reason TEXT,
            entry_price REAL DEFAULT 0,
            exit_price REAL DEFAULT 0,
            position_size REAL DEFAULT 0,
            realized_pnl REAL DEFAULT 0,
            roi_pct REAL DEFAULT 0,
            duration_seconds INTEGER DEFAULT 0,
            opened_hour_utc INTEGER,
            opened_weekday INTEGER,
            market_volume REAL DEFAULT 0,
            market_liquidity REAL DEFAULT 0,
            signal_confidence REAL DEFAULT 0,
            decision_score REAL DEFAULT 0,
            entry_value REAL DEFAULT 0,
            wallet_count INTEGER DEFAULT 0,
            wallet_quality REAL DEFAULT 0,
            convergence_score REAL DEFAULT 0,
            pressure_score REAL DEFAULT 0,
            conviction_score REAL DEFAULT 0,
            opposition_score REAL DEFAULT 0,
            regime TEXT NOT NULL DEFAULT 'unknown',
            feature_version INTEGER NOT NULL DEFAULT 1,
            features_json TEXT NOT NULL DEFAULT '{}',
            opened_at INTEGER,
            closed_at INTEGER NOT NULL,
            extracted_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_itf_closed ON intelligence_trade_features(closed_at);
        CREATE INDEX IF NOT EXISTS idx_itf_category ON intelligence_trade_features(market_category);
        CREATE INDEX IF NOT EXISTS idx_itf_timeframe ON intelligence_trade_features(market_timeframe);
        CREATE INDEX IF NOT EXISTS idx_itf_result ON intelligence_trade_features(result);

        CREATE TABLE IF NOT EXISTS intelligence_segments (
            segment_key TEXT PRIMARY KEY,
            segment_type TEXT NOT NULL,
            segment_label TEXT NOT NULL,
            filters_json TEXT NOT NULL,
            sample_size INTEGER NOT NULL,
            wins INTEGER NOT NULL,
            losses INTEGER NOT NULL,
            win_rate REAL NOT NULL,
            avg_roi_pct REAL NOT NULL,
            median_roi_pct REAL NOT NULL,
            expectancy_pct REAL NOT NULL,
            total_pnl REAL NOT NULL,
            profit_factor REAL,
            max_drawdown REAL NOT NULL,
            confidence_low REAL NOT NULL,
            confidence_high REAL NOT NULL,
            confidence_grade TEXT NOT NULL,
            first_trade_at INTEGER,
            last_trade_at INTEGER,
            calculated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_is_type ON intelligence_segments(segment_type);
        CREATE INDEX IF NOT EXISTS idx_is_expectancy ON intelligence_segments(expectancy_pct DESC);

        CREATE TABLE IF NOT EXISTS intelligence_alpha_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            segment_key TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            thesis TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'EXPERIMENTAL',
            sample_size INTEGER NOT NULL,
            win_rate REAL NOT NULL,
            expectancy_pct REAL NOT NULL,
            confidence_grade TEXT NOT NULL,
            score REAL NOT NULL,
            evidence_json TEXT NOT NULL,
            discovered_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS intelligence_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_type TEXT NOT NULL,
            status TEXT NOT NULL,
            extracted INTEGER DEFAULT 0,
            segments INTEGER DEFAULT 0,
            candidates INTEGER DEFAULT 0,
            error TEXT,
            details_json TEXT NOT NULL DEFAULT '{}',
            started_at INTEGER NOT NULL,
            finished_at INTEGER NOT NULL
        );
        """)
        cur.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY, description TEXT NOT NULL, applied_at INTEGER NOT NULL)""")
        cur.execute("INSERT OR IGNORE INTO schema_migrations(version,description,applied_at) VALUES(?,?,?)",
                    (SCHEMA_VERSION, "Phase 2A market intelligence engine", now))
        conn.commit()
    finally:
        conn.close()


def table_columns(conn, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def fetch_dicts(sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    conn = get_connection(read_only=True)
    try:
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


def scalar(sql: str, params: Iterable[Any] = (), default: Any = 0) -> Any:
    conn = get_connection(read_only=True)
    try:
        row = conn.execute(sql, tuple(params)).fetchone()
        return row[0] if row and row[0] is not None else default
    finally:
        conn.close()


def record_run(run_type: str, status: str, *, extracted=0, segments=0, candidates=0,
               error: str | None = None, details: dict[str, Any] | None = None,
               started_at: int | None = None) -> None:
    finished = int(time.time())
    started = started_at or finished
    conn = get_connection()
    try:
        conn.execute("""INSERT INTO intelligence_runs
            (run_type,status,extracted,segments,candidates,error,details_json,started_at,finished_at)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (run_type,status,extracted,segments,candidates,error,_json(details or {}),started,finished))
        conn.commit()
    finally:
        conn.close()
