"""
Nexora Phase 7.3 — Order Lifecycle Persistence

Stores canonical order snapshots and append-only lifecycle events in SQLite.

This module uses core.database.get_connection() and creates its own tables
idempotently. It does not submit orders or make trade decisions.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from core.database import get_connection


PHASE = "7.3-order-lifecycle-persistence"


def _json_dumps(value: Any) -> str:
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return "{}"


def _json_loads(value: Any, default: Any) -> Any:
    if not isinstance(value, str) or not value.strip():
        return default

    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default

    return parsed


def ensure_order_lifecycle_tables() -> None:
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_uuid TEXT NOT NULL UNIQUE,
                account_id INTEGER,
                position_id INTEGER,

                signal_uuid TEXT,
                condition_id TEXT,
                market_slug TEXT,
                outcome TEXT,

                state TEXT NOT NULL,
                terminal INTEGER NOT NULL DEFAULT 0,
                mode TEXT NOT NULL DEFAULT 'paper_only',

                entry_price REAL NOT NULL DEFAULT 0,
                position_size_dollars REAL NOT NULL DEFAULT 0,
                filled_price REAL,
                filled_size_dollars REAL NOT NULL DEFAULT 0,
                filled_quantity REAL NOT NULL DEFAULT 0,
                exit_price REAL,
                realized_pnl REAL NOT NULL DEFAULT 0,
                roi_pct REAL NOT NULL DEFAULT 0,

                orchestration_json TEXT NOT NULL DEFAULT '{}',
                order_json TEXT NOT NULL DEFAULT '{}',

                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                submitted_at INTEGER,
                filled_at INTEGER,
                monitoring_started_at INTEGER,
                closed_at INTEGER
            )
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_paper_orders_account_state
            ON paper_orders (account_id, state)
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_paper_orders_signal
            ON paper_orders (signal_uuid)
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_paper_orders_condition
            ON paper_orders (condition_id)
            """
        )

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_order_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_uuid TEXT NOT NULL UNIQUE,
                order_uuid TEXT NOT NULL,

                account_id INTEGER,
                position_id INTEGER,
                signal_uuid TEXT,
                condition_id TEXT,
                market_slug TEXT,

                from_state TEXT,
                to_state TEXT NOT NULL,
                reason TEXT,
                actor TEXT,

                metadata_json TEXT NOT NULL DEFAULT '{}',
                event_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL
            )
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_paper_order_events_order
            ON paper_order_events (order_uuid, created_at, id)
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_paper_order_events_account
            ON paper_order_events (account_id, created_at)
            """
        )

        conn.commit()

    finally:
        conn.close()


def save_order_snapshot(
    order: dict,
    *,
    account_id: int | None = None,
    position_id: int | None = None,
) -> dict:
    ensure_order_lifecycle_tables()

    order_uuid = str(order.get("order_uuid") or "").strip()

    if not order_uuid:
        return {
            "status": "error",
            "reason": "Order UUID is missing.",
        }

    history = order.get("history", [])
    orchestration = order.get("orchestration", {})

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        cur.execute(
            """
            INSERT INTO paper_orders (
                order_uuid,
                account_id,
                position_id,
                signal_uuid,
                condition_id,
                market_slug,
                outcome,
                state,
                terminal,
                mode,
                entry_price,
                position_size_dollars,
                filled_price,
                filled_size_dollars,
                filled_quantity,
                exit_price,
                realized_pnl,
                roi_pct,
                orchestration_json,
                order_json,
                created_at,
                updated_at,
                submitted_at,
                filled_at,
                monitoring_started_at,
                closed_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(order_uuid) DO UPDATE SET
                account_id = COALESCE(excluded.account_id, paper_orders.account_id),
                position_id = COALESCE(excluded.position_id, paper_orders.position_id),
                signal_uuid = excluded.signal_uuid,
                condition_id = excluded.condition_id,
                market_slug = excluded.market_slug,
                outcome = excluded.outcome,
                state = excluded.state,
                terminal = excluded.terminal,
                mode = excluded.mode,
                entry_price = excluded.entry_price,
                position_size_dollars = excluded.position_size_dollars,
                filled_price = excluded.filled_price,
                filled_size_dollars = excluded.filled_size_dollars,
                filled_quantity = excluded.filled_quantity,
                exit_price = excluded.exit_price,
                realized_pnl = excluded.realized_pnl,
                roi_pct = excluded.roi_pct,
                orchestration_json = excluded.orchestration_json,
                order_json = excluded.order_json,
                updated_at = excluded.updated_at,
                submitted_at = excluded.submitted_at,
                filled_at = excluded.filled_at,
                monitoring_started_at = excluded.monitoring_started_at,
                closed_at = excluded.closed_at
            """,
            (
                order_uuid,
                account_id,
                position_id,
                order.get("signal_uuid"),
                order.get("condition_id"),
                order.get("market_slug"),
                order.get("outcome"),
                order.get("state") or "CREATED",
                1 if order.get("terminal") else 0,
                order.get("mode") or "paper_only",
                float(order.get("entry_price") or 0),
                float(order.get("position_size_dollars") or 0),
                order.get("filled_price"),
                float(order.get("filled_size_dollars") or 0),
                float(order.get("filled_quantity") or 0),
                order.get("exit_price"),
                float(order.get("realized_pnl") or 0),
                float(order.get("roi_pct") or 0),
                _json_dumps(orchestration),
                _json_dumps(order),
                int(order.get("created_at") or 0),
                int(order.get("updated_at") or 0),
                order.get("submitted_at"),
                order.get("filled_at"),
                order.get("monitoring_started_at"),
                order.get("closed_at"),
            ),
        )

        for event in history if isinstance(history, list) else []:
            event_uuid = str(event.get("event_uuid") or "").strip()

            if not event_uuid:
                continue

            cur.execute(
                """
                INSERT OR IGNORE INTO paper_order_events (
                    event_uuid,
                    order_uuid,
                    account_id,
                    position_id,
                    signal_uuid,
                    condition_id,
                    market_slug,
                    from_state,
                    to_state,
                    reason,
                    actor,
                    metadata_json,
                    event_json,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_uuid,
                    order_uuid,
                    account_id,
                    position_id,
                    order.get("signal_uuid"),
                    order.get("condition_id"),
                    order.get("market_slug"),
                    event.get("from_state"),
                    event.get("to_state") or order.get("state"),
                    event.get("reason"),
                    event.get("actor"),
                    _json_dumps(event.get("metadata", {})),
                    _json_dumps(event),
                    int(event.get("timestamp") or order.get("updated_at") or 0),
                ),
            )

        conn.commit()

        return {
            "status": "ok",
            "order_uuid": order_uuid,
            "state": order.get("state"),
            "events_seen": len(history) if isinstance(history, list) else 0,
        }

    except sqlite3.Error as exc:
        conn.rollback()
        return {
            "status": "error",
            "reason": str(exc),
            "order_uuid": order_uuid,
        }

    finally:
        conn.close()


def load_order(order_uuid: str) -> dict | None:
    ensure_order_lifecycle_tables()

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT order_json
            FROM paper_orders
            WHERE order_uuid = ?
            LIMIT 1
            """,
            (order_uuid,),
        )

        row = cur.fetchone()

        if not row:
            return None

        return _json_loads(row["order_json"], None)

    finally:
        conn.close()


def get_recent_orders(
    *,
    account_id: int | None = None,
    limit: int = 100,
) -> list[dict]:
    ensure_order_lifecycle_tables()

    safe_limit = max(1, min(int(limit), 1000))
    conn = get_connection()

    try:
        cur = conn.cursor()

        if account_id is None:
            cur.execute(
                """
                SELECT *
                FROM paper_orders
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (safe_limit,),
            )
        else:
            cur.execute(
                """
                SELECT *
                FROM paper_orders
                WHERE account_id = ?
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (account_id, safe_limit),
            )

        return [dict(row) for row in cur.fetchall()]

    finally:
        conn.close()


def get_order_events(
    order_uuid: str,
    *,
    limit: int = 500,
) -> list[dict]:
    ensure_order_lifecycle_tables()

    safe_limit = max(1, min(int(limit), 5000))
    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT *
            FROM paper_order_events
            WHERE order_uuid = ?
            ORDER BY created_at ASC, id ASC
            LIMIT ?
            """,
            (order_uuid, safe_limit),
        )

        rows = [dict(row) for row in cur.fetchall()]

        for row in rows:
            row["metadata"] = _json_loads(
                row.pop("metadata_json", "{}"),
                {},
            )
            row["event"] = _json_loads(
                row.pop("event_json", "{}"),
                {},
            )

        return rows

    finally:
        conn.close()


def order_identity_exists(
    *,
    account_id: int,
    signal_uuid: str | None = None,
    condition_id: str | None = None,
) -> dict:
    ensure_order_lifecycle_tables()

    conn = get_connection()

    try:
        cur = conn.cursor()

        duplicate_signal = False
        market_order_exists = False

        if signal_uuid:
            cur.execute(
                """
                SELECT 1
                FROM paper_orders
                WHERE account_id = ?
                  AND signal_uuid = ?
                LIMIT 1
                """,
                (account_id, signal_uuid),
            )
            duplicate_signal = cur.fetchone() is not None

        if condition_id:
            cur.execute(
                """
                SELECT 1
                FROM paper_orders
                WHERE account_id = ?
                  AND condition_id = ?
                  AND terminal = 0
                LIMIT 1
                """,
                (account_id, condition_id),
            )
            market_order_exists = cur.fetchone() is not None

        return {
            "duplicate_signal_exists": duplicate_signal,
            "market_order_exists": market_order_exists,
        }

    finally:
        conn.close()


def get_order_persistence_health() -> dict:
    ensure_order_lifecycle_tables()

    return {
        "status": "ok",
        "phase": PHASE,
        "tables": [
            "paper_orders",
            "paper_order_events",
        ],
        "append_only_events": True,
        "idempotent_schema": True,
    }