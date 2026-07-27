"""Historical, read-only Strategy Replay for Nexora.

The replay reconstructs a selected UTC day from persisted decision snapshots,
paper trade lifecycle events, and paper positions. It never recalculates a
historical decision with today's settings and it never writes to the database.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from typing import Any

from core.database import get_connection


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _loads(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not value:
        return default
    try:
        parsed = json.loads(value)
        return parsed
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _utc_bounds(date_text: str) -> tuple[int, int, str]:
    try:
        day = datetime.strptime(date_text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = int(day.timestamp())
    return start, start + 86_400, day.date().isoformat()


def _timestamp_label(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%H:%M:%S")


def _date_label(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).date().isoformat()


def get_replay_dates(limit: int = 120) -> list[dict[str, Any]]:
    """Return UTC dates that have persisted replayable evidence."""
    limit = max(1, min(int(limit), 366))
    try:
        conn = get_connection(read_only=True)
    except FileNotFoundError:
        return []
    try:
        unions: list[str] = []
        if _table_exists(conn, "decision_history"):
            unions.append("SELECT snapshot_created_at AS ts FROM decision_history WHERE snapshot_created_at IS NOT NULL")
        if _table_exists(conn, "paper_trade_events"):
            unions.append("SELECT created_at AS ts FROM paper_trade_events WHERE created_at IS NOT NULL")
        if _table_exists(conn, "paper_positions"):
            unions.append("SELECT opened_at AS ts FROM paper_positions WHERE opened_at IS NOT NULL")
            unions.append("SELECT closed_at AS ts FROM paper_positions WHERE closed_at IS NOT NULL")
        if not unions:
            return []
        query = f"""
            SELECT date(ts, 'unixepoch') AS replay_date, COUNT(*) AS evidence_count
            FROM ({' UNION ALL '.join(unions)})
            GROUP BY replay_date
            ORDER BY replay_date DESC
            LIMIT ?
        """
        return [
            {"date": row["replay_date"], "evidence_count": _i(row["evidence_count"])}
            for row in conn.execute(query, (limit,)).fetchall()
            if row["replay_date"]
        ]
    except (sqlite3.Error, FileNotFoundError):
        return []
    finally:
        conn.close()


def _decision_events(conn: sqlite3.Connection, start: int, end: int) -> list[dict[str, Any]]:
    if not _table_exists(conn, "decision_history"):
        return []
    rows = conn.execute(
        """
        SELECT * FROM decision_history
        WHERE snapshot_created_at >= ? AND snapshot_created_at < ?
        ORDER BY snapshot_created_at ASC, id ASC
        """,
        (start, end),
    ).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        decision = _loads(item.get("decision_json"), {})
        reasons = _loads(item.get("reasons_json"), [])
        action = str(item.get("action") or decision.get("action") or "WAIT").upper()
        outcome = str(item.get("recommended_outcome") or decision.get("side") or "UNKNOWN").upper()
        timestamp = _i(item.get("snapshot_created_at"))
        score = _f(item.get("decision_score") or decision.get("decision_score"))
        events.append({
            "id": f"decision-{item.get('id')}",
            "timestamp": timestamp,
            "time": _timestamp_label(timestamp),
            "kind": "decision",
            "event_type": "DECISION",
            "market_id": item.get("condition_id") or item.get("signal_uuid"),
            "market_slug": item.get("market_slug"),
            "signal_uuid": item.get("signal_uuid"),
            "outcome": outcome,
            "title": f"{action} {outcome}".strip(),
            "summary": f"Decision score {score:.1f} · grade {item.get('grade') or '—'} · {item.get('confidence_label') or 'unrated'} confidence",
            "action": action,
            "grade": item.get("grade"),
            "confidence": item.get("confidence_label"),
            "score": round(score, 2),
            "entry_price": round(_f(item.get("entry_price")), 4),
            "features": {
                "wallet_quality": round(_f(item.get("wallet_quality")), 2),
                "wallet_count": _i(item.get("wallet_count")),
                "convergence": round(_f(item.get("convergence_score")), 2),
                "pressure": round(_f(item.get("pressure_score")), 2),
                "entry_value": round(_f(item.get("entry_value")), 2),
                "opposition": round(_f(item.get("opposition_score")), 2),
            },
            "reasons": reasons if isinstance(reasons, list) else [],
            "raw": decision if isinstance(decision, dict) else {},
        })
    return events


def _trade_events(conn: sqlite3.Connection, start: int, end: int) -> list[dict[str, Any]]:
    if not _table_exists(conn, "paper_trade_events"):
        return []
    rows = conn.execute(
        """
        SELECT * FROM paper_trade_events
        WHERE created_at >= ? AND created_at < ?
        ORDER BY created_at ASC, id ASC
        """,
        (start, end),
    ).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        timestamp = _i(item.get("created_at"))
        event_type = str(item.get("event_type") or "EVENT").upper()
        pnl = _f(item.get("realized_pnl"))
        roi = _f(item.get("roi_pct"))
        details = _loads(item.get("details_json"), {})
        summary_parts = [str(item.get("reason") or event_type).strip()]
        if abs(pnl) > 0.00001:
            summary_parts.append(f"P/L ${pnl:+.2f}")
        if abs(roi) > 0.00001:
            summary_parts.append(f"ROI {roi:+.2f}%")
        events.append({
            "id": f"trade-event-{item.get('id')}",
            "timestamp": timestamp,
            "time": _timestamp_label(timestamp),
            "kind": "trade",
            "event_type": event_type,
            "market_id": item.get("condition_id") or item.get("signal_uuid"),
            "market_slug": item.get("market_slug"),
            "signal_uuid": item.get("signal_uuid"),
            "position_id": item.get("position_id"),
            "outcome": item.get("outcome"),
            "title": f"{event_type} {item.get('outcome') or ''}".strip(),
            "summary": " · ".join(part for part in summary_parts if part),
            "entry_price": round(_f(item.get("entry_price")), 4),
            "exit_price": round(_f(item.get("exit_price")), 4),
            "position_size": round(_f(item.get("position_size")), 2),
            "realized_pnl": round(pnl, 2),
            "roi_pct": round(roi, 2),
            "risk_code": item.get("risk_code"),
            "details": details if isinstance(details, dict) else {},
        })
    return events


def _position_events(conn: sqlite3.Connection, start: int, end: int) -> list[dict[str, Any]]:
    if not _table_exists(conn, "paper_positions"):
        return []
    columns = _columns(conn, "paper_positions")
    rows = conn.execute(
        """
        SELECT * FROM paper_positions
        WHERE (opened_at >= ? AND opened_at < ?)
           OR (closed_at >= ? AND closed_at < ?)
        ORDER BY COALESCE(opened_at, closed_at) ASC, id ASC
        """,
        (start, end, start, end),
    ).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        base = {
            "market_id": item.get("condition_id") or item.get("signal_uuid"),
            "market_slug": item.get("market_slug"),
            "signal_uuid": item.get("signal_uuid"),
            "position_id": item.get("id"),
            "outcome": item.get("outcome"),
            "entry_price": round(_f(item.get("entry_price")), 4),
            "exit_price": round(_f(item.get("exit_price")), 4),
            "position_size": round(_f(item.get("position_size")), 2),
            "realized_pnl": round(_f(item.get("realized_pnl")), 2),
            "roi_pct": round(_f(item.get("roi_pct")), 2),
            "regime": item.get("regime_label") if "regime_label" in columns else None,
            "opportunity_tier": item.get("opportunity_tier"),
        }
        opened_at = _i(item.get("opened_at"))
        if start <= opened_at < end:
            events.append({
                **base,
                "id": f"position-open-{item.get('id')}",
                "timestamp": opened_at,
                "time": _timestamp_label(opened_at),
                "kind": "position",
                "event_type": "POSITION OPENED",
                "title": f"POSITION OPENED {item.get('outcome') or ''}".strip(),
                "summary": f"${_f(item.get('position_size')):.2f} at {_f(item.get('entry_price')):.4f} · {item.get('opportunity_tier') or 'unrated'} tier",
            })
        closed_at = _i(item.get("closed_at"))
        if start <= closed_at < end:
            pnl = _f(item.get("realized_pnl"))
            events.append({
                **base,
                "id": f"position-close-{item.get('id')}",
                "timestamp": closed_at,
                "time": _timestamp_label(closed_at),
                "kind": "position",
                "event_type": "POSITION CLOSED",
                "title": f"POSITION CLOSED {item.get('outcome') or ''}".strip(),
                "summary": f"{item.get('close_reason') or 'Resolved'} · P/L ${pnl:+.2f} · ROI {_f(item.get('roi_pct')):+.2f}%",
            })
    return events


def _metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    decisions = [event for event in events if event["kind"] == "decision"]
    trade_events = [event for event in events if event["kind"] in {"trade", "position"}]
    opened_positions = [event for event in events if event["event_type"] in {"OPENED", "POSITION OPENED"}]
    closed_positions = [event for event in events if event["event_type"] in {"CLOSED", "POSITION CLOSED"}]
    # Prefer canonical position-close records to avoid double-counting lifecycle close events.
    canonical_closed = [event for event in closed_positions if event["event_type"] == "POSITION CLOSED"]
    if not canonical_closed:
        canonical_closed = [event for event in closed_positions if event["event_type"] == "CLOSED"]
    pnl = sum(_f(event.get("realized_pnl")) for event in canonical_closed)
    wins = sum(1 for event in canonical_closed if _f(event.get("realized_pnl")) > 0)
    action_counts: dict[str, int] = {}
    for event in decisions:
        action = str(event.get("action") or "UNKNOWN")
        action_counts[action] = action_counts.get(action, 0) + 1
    return {
        "events": len(events),
        "decisions": len(decisions),
        "trade_events": len(trade_events),
        "positions_opened": len(opened_positions),
        "positions_closed": len(canonical_closed),
        "realized_pnl": round(pnl, 2),
        "wins": wins,
        "losses": max(0, len(canonical_closed) - wins),
        "win_rate": round((wins / len(canonical_closed) * 100), 2) if canonical_closed else 0.0,
        "action_counts": action_counts,
    }


def build_strategy_replay(date_text: str | None = None) -> dict[str, Any]:
    available_dates = get_replay_dates()
    requested = date_text or (available_dates[0]["date"] if available_dates else None)
    start, end, replay_date = _utc_bounds(requested or datetime.now(timezone.utc).date().isoformat())
    try:
        conn = get_connection(read_only=True)
    except FileNotFoundError:
        return {
            "status": "empty", "date": replay_date, "available_dates": available_dates,
            "events": [], "metrics": _metrics([]),
            "message": "The Nexora database has not been created yet.",
            "mode": "read_only", "timezone": "UTC",
        }
    try:
        events = _decision_events(conn, start, end)
        events.extend(_trade_events(conn, start, end))
        events.extend(_position_events(conn, start, end))
    except sqlite3.Error as exc:
        return {
            "status": "error", "date": replay_date, "available_dates": available_dates,
            "events": [], "metrics": _metrics([]), "message": str(exc),
            "mode": "read_only", "timezone": "UTC",
        }
    finally:
        conn.close()
    kind_order = {"decision": 0, "trade": 1, "position": 2}
    events.sort(key=lambda event: (event["timestamp"], kind_order.get(event["kind"], 9), event["id"]))
    markets = len({event.get("market_id") for event in events if event.get("market_id")})
    return {
        "status": "ok" if events else "empty",
        "date": replay_date,
        "timezone": "UTC",
        "mode": "read_only",
        "available_dates": available_dates,
        "events": events,
        "metrics": {**_metrics(events), "markets": markets},
        "first_timestamp": events[0]["timestamp"] if events else None,
        "last_timestamp": events[-1]["timestamp"] if events else None,
        "message": None if events else "No persisted decisions or paper-trade events were found for this UTC date.",
        "notes": [
            "Replay uses persisted historical snapshots; it does not recalculate the past with current settings.",
            "All timestamps are displayed in UTC to preserve deterministic day boundaries.",
            "Replay is read-only and cannot start, stop, open, close, or modify trades.",
        ],
    }
