import json
import sqlite3
import time
from typing import Any

from core.database import get_connection

PHASE = "7.4-trade-decision-inspector"
MODE = "paper_only"


def _int(value: Any, default: int = 0) -> int:
    try:
        return default if value is None else int(float(value))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _dump(value: Any) -> str:
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return "{}"


def _load(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def ensure_decision_inspector_tables() -> None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS trade_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                signal_uuid TEXT,
                condition_id TEXT,
                market_slug TEXT,
                outcome TEXT,
                final_status TEXT NOT NULL,
                final_reason TEXT,
                rejection_code TEXT,
                decision_action TEXT,
                decision_score REAL,
                adaptive_score REAL,
                conviction_score REAL,
                entry_price REAL,
                position_size REAL,
                order_created INTEGER NOT NULL DEFAULT 0,
                order_uuid TEXT,
                position_id INTEGER,
                phase TEXT NOT NULL,
                mode TEXT NOT NULL,
                opportunity_json TEXT NOT NULL DEFAULT '{}',
                orchestration_json TEXT NOT NULL DEFAULT '{}',
                risk_json TEXT NOT NULL DEFAULT '{}',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS trade_decision_gates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                decision_id INTEGER NOT NULL,
                gate_name TEXT NOT NULL,
                gate_order INTEGER NOT NULL,
                gate_status TEXT NOT NULL,
                gate_reason TEXT,
                actual_value TEXT,
                threshold_value TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                FOREIGN KEY(decision_id) REFERENCES trade_decisions(id)
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_decisions_created "
            "ON trade_decisions(created_at DESC)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_decisions_status "
            "ON trade_decisions(final_status)"
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_gates_decision "
            "ON trade_decision_gates(decision_id)"
        )
        conn.commit()
    finally:
        conn.close()


def gate(
    name: str,
    status: str,
    reason: str = "",
    actual_value: Any = None,
    threshold_value: Any = None,
    metadata: dict | None = None,
) -> dict:
    return {
        "name": str(name).strip(),
        "status": str(status or "NOT_RUN").strip().upper(),
        "reason": str(reason or "").strip(),
        "actual_value": actual_value,
        "threshold_value": threshold_value,
        "metadata": metadata or {},
    }


def record_trade_decision(
    *,
    opportunity_signal: dict,
    final_status: str,
    final_reason: str,
    rejection_code: str | None = None,
    gates: list[dict] | None = None,
    account_id: int | None = None,
    orchestration: dict | None = None,
    risk: dict | None = None,
    order: dict | None = None,
    position_id: int | None = None,
    order_created: bool = False,
    metadata: dict | None = None,
) -> dict:
    ensure_decision_inspector_tables()

    signal = opportunity_signal if isinstance(opportunity_signal, dict) else {}
    opportunity = signal.get("opportunity", {})
    decision = signal.get("decision", {})
    orchestration = orchestration if isinstance(orchestration, dict) else {}
    risk = risk if isinstance(risk, dict) else {}
    order = order if isinstance(order, dict) else {}
    opportunity = opportunity if isinstance(opportunity, dict) else {}
    decision = decision if isinstance(decision, dict) else {}
    order_plan = orchestration.get("order_plan", {})
    order_plan = order_plan if isinstance(order_plan, dict) else {}
    now = int(time.time())

    values = (
        account_id,
        str(signal.get("signal_uuid") or "").strip() or None,
        str(signal.get("condition_id") or "").strip() or None,
        str(signal.get("market_slug") or "").strip() or None,
        str(
            opportunity.get("recommended_outcome")
            or signal.get("outcome")
            or ""
        ).strip() or None,
        str(final_status or "UNKNOWN").upper(),
        str(final_reason or ""),
        str(rejection_code).upper() if rejection_code else None,
        str(
            order_plan.get("decision_action")
            or decision.get("action")
            or signal.get("action")
            or ""
        ).strip() or None,
        _float(
            opportunity.get("score")
            or decision.get("decision_score")
            or signal.get("decision_score")
        ),
        _float(
            opportunity.get("adaptive_score")
            or decision.get("adaptive_score")
            or signal.get("adaptive_score")
        ),
        _float(
            signal.get("conviction_score")
            or opportunity.get("conviction_score")
        ),
        _float(
            opportunity.get("entry_price")
            or order_plan.get("entry_price")
            or signal.get("avg_entry")
        ),
        _float(risk.get("position_size") or opportunity.get("position_size")),
        1 if order_created else 0,
        str(order.get("order_uuid") or "").strip() or None,
        position_id,
        PHASE,
        MODE,
        _dump(signal),
        _dump(orchestration),
        _dump(risk),
        _dump(metadata or {}),
        now,
    )

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("""
            INSERT INTO trade_decisions (
                account_id, signal_uuid, condition_id, market_slug, outcome,
                final_status, final_reason, rejection_code, decision_action,
                decision_score, adaptive_score, conviction_score, entry_price,
                position_size, order_created, order_uuid, position_id, phase,
                mode, opportunity_json, orchestration_json, risk_json,
                metadata_json, created_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?
            )
        """, values)
        decision_id = cur.lastrowid

        for index, item in enumerate(gates or [], start=1):
            if not isinstance(item, dict):
                continue
            cur.execute("""
                INSERT INTO trade_decision_gates (
                    decision_id, gate_name, gate_order, gate_status,
                    gate_reason, actual_value, threshold_value,
                    metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                decision_id,
                str(item.get("name") or f"gate_{index}"),
                index,
                str(item.get("status") or "NOT_RUN").upper(),
                str(item.get("reason") or ""),
                None if item.get("actual_value") is None
                else str(item.get("actual_value")),
                None if item.get("threshold_value") is None
                else str(item.get("threshold_value")),
                _dump(item.get("metadata") or {}),
                now,
            ))

        conn.commit()
        return {
            "status": "ok",
            "decision_id": decision_id,
            "gate_count": len(gates or []),
        }
    except sqlite3.Error as exc:
        conn.rollback()
        return {"status": "error", "reason": str(exc)}
    finally:
        conn.close()


def _hydrate(row: sqlite3.Row | dict) -> dict:
    item = dict(row)
    item["order_created"] = bool(item.get("order_created"))
    for source, target in (
        ("opportunity_json", "opportunity"),
        ("orchestration_json", "orchestration"),
        ("risk_json", "risk"),
        ("metadata_json", "metadata"),
    ):
        item[target] = _load(item.pop(source, "{}"))
    return item


def get_recent_trade_decisions(
    limit: int = 100,
    final_status: str | None = None,
) -> list[dict]:
    ensure_decision_inspector_tables()
    conn = get_connection()
    try:
        cur = conn.cursor()
        params: list[Any] = []
        where = ""
        if final_status:
            where = "WHERE final_status = ?"
            params.append(str(final_status).upper())
        params.append(max(1, min(_int(limit, 100), 500)))
        cur.execute(
            f"SELECT * FROM trade_decisions {where} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            tuple(params),
        )
        decisions = [_hydrate(row) for row in cur.fetchall()]
        for item in decisions:
            cur.execute("""
                SELECT * FROM trade_decision_gates
                WHERE decision_id = ?
                ORDER BY gate_order ASC, id ASC
            """, (item["id"],))
            item["gates"] = [
                {
                    **dict(row),
                    "metadata": _load(dict(row).get("metadata_json", "{}")),
                }
                for row in cur.fetchall()
            ]
        return decisions
    finally:
        conn.close()


def get_trade_decision(decision_id: int) -> dict:
    rows = get_recent_trade_decisions(limit=500)
    for item in rows:
        if _int(item.get("id")) == _int(decision_id):
            return {"status": "ok", "decision": item}
    return {"status": "not_found", "decision_id": _int(decision_id)}


def get_decision_inspector_summary(
    window_seconds: int = 86400,
) -> dict:
    ensure_decision_inspector_tables()
    now = int(time.time())
    window_seconds = max(60, _int(window_seconds, 86400))
    since = now - window_seconds
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT
                COUNT(*) AS processed,
                SUM(CASE WHEN final_status = 'OPENED' THEN 1 ELSE 0 END) opened,
                SUM(CASE WHEN final_status = 'SKIPPED' THEN 1 ELSE 0 END) skipped,
                SUM(CASE WHEN final_status = 'DUPLICATE' THEN 1 ELSE 0 END) duplicates,
                SUM(CASE WHEN final_status = 'REJECTED' THEN 1 ELSE 0 END) rejected,
                SUM(CASE WHEN final_status = 'ERROR' THEN 1 ELSE 0 END) errors,
                SUM(CASE WHEN order_created = 1 THEN 1 ELSE 0 END) orders_created
            FROM trade_decisions
            WHERE created_at >= ?
        """, (since,))
        totals = dict(cur.fetchone() or {})
        cur.execute("""
            SELECT COALESCE(rejection_code, 'NONE') rejection_code,
                   COUNT(*) count
            FROM trade_decisions
            WHERE created_at >= ?
            GROUP BY COALESCE(rejection_code, 'NONE')
            ORDER BY count DESC
        """, (since,))
        breakdown = [dict(row) for row in cur.fetchall()]
        processed = _int(totals.get("processed"))
        opened = _int(totals.get("opened"))
        return {
            "phase": PHASE,
            "mode": MODE,
            "window_seconds": window_seconds,
            "processed": processed,
            "opened": opened,
            "skipped": _int(totals.get("skipped")),
            "duplicates": _int(totals.get("duplicates")),
            "rejected": _int(totals.get("rejected")),
            "errors": _int(totals.get("errors")),
            "orders_created": _int(totals.get("orders_created")),
            "execution_rate_pct": round(
                (opened / processed) * 100, 2
            ) if processed else 0.0,
            "rejection_breakdown": breakdown,
        }
    finally:
        conn.close()


def decision_inspector_health() -> dict:
    ensure_decision_inspector_tables()
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) count FROM trade_decisions")
        decisions = _int(cur.fetchone()["count"])
        cur.execute("SELECT COUNT(*) count FROM trade_decision_gates")
        gates = _int(cur.fetchone()["count"])
        return {
            "status": "ok",
            "phase": PHASE,
            "mode": MODE,
            "decision_count": decisions,
            "gate_count": gates,
        }
    finally:
        conn.close()