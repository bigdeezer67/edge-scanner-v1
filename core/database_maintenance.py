import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from core.database import (
    _json_dumps,
    _safe_int,
    database_transaction,
    get_connection,
)


DEFAULT_RETENTION_DAYS = 14
MAX_RETENTION_DAYS = 3650
DEFAULT_DELETE_BATCH_SIZE = 25_000
MAX_DELETE_BATCH_SIZE = 100_000


def _utc_iso(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None

    return datetime.fromtimestamp(
        int(timestamp),
        tz=timezone.utc,
    ).isoformat()


def _normalized_retention_days(retention_days: int) -> int:
    return max(
        1,
        min(_safe_int(retention_days, DEFAULT_RETENTION_DAYS), MAX_RETENTION_DAYS),
    )


def _normalized_batch_size(max_rows: int) -> int:
    return max(
        1,
        min(_safe_int(max_rows, DEFAULT_DELETE_BATCH_SIZE), MAX_DELETE_BATCH_SIZE),
    )


def _cutoff_timestamp(retention_days: int) -> int:
    return int(time.time()) - (_normalized_retention_days(retention_days) * 86400)


def ensure_maintenance_schema() -> None:
    """
    Defensive schema setup.

    init_db() creates this table through schema migration 2. This helper keeps
    maintenance commands safe when called from a standalone shell before the
    normal application startup path has run.
    """
    conn = get_connection()

    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS database_maintenance_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operation TEXT NOT NULL,
                status TEXT NOT NULL,
                cutoff_timestamp INTEGER,
                requested_max_rows INTEGER DEFAULT 0,
                affected_rows INTEGER DEFAULT 0,
                duration_ms REAL DEFAULT 0,
                details_json TEXT,
                started_at INTEGER NOT NULL,
                completed_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_database_maintenance_started
            ON database_maintenance_runs(started_at DESC)
            """
        )
        conn.commit()

    finally:
        conn.close()


def preview_market_snapshot_retention(
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> dict[str, Any]:
    """
    Preview the market_snapshots cleanup without deleting anything.

    The preview reports:
    - total snapshot rows
    - rows older than the cutoff
    - retained rows
    - oldest/newest timestamps
    - age-bucket distribution
    """
    normalized_days = _normalized_retention_days(retention_days)
    cutoff = _cutoff_timestamp(normalized_days)
    started_at = time.perf_counter()

    conn = get_connection(read_only=True)

    try:
        summary = conn.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN timestamp < ? THEN 1 ELSE 0 END) AS eligible_rows,
                MIN(timestamp) AS oldest_timestamp,
                MAX(timestamp) AS newest_timestamp
            FROM market_snapshots
            """,
            (cutoff,),
        ).fetchone()

        buckets = conn.execute(
            """
            SELECT
                CASE
                    WHEN timestamp >= ? THEN '0-1 days'
                    WHEN timestamp >= ? THEN '1-7 days'
                    WHEN timestamp >= ? THEN '7-14 days'
                    WHEN timestamp >= ? THEN '14-30 days'
                    WHEN timestamp >= ? THEN '30-90 days'
                    ELSE '90+ days'
                END AS age_bucket,
                COUNT(*) AS row_count
            FROM market_snapshots
            GROUP BY age_bucket
            """,
            (
                int(time.time()) - 86400,
                int(time.time()) - (7 * 86400),
                int(time.time()) - (14 * 86400),
                int(time.time()) - (30 * 86400),
                int(time.time()) - (90 * 86400),
            ),
        ).fetchall()

        total_rows = int(summary["total_rows"] or 0)
        eligible_rows = int(summary["eligible_rows"] or 0)
        retained_rows = max(0, total_rows - eligible_rows)

        return {
            "status": "ok",
            "mode": "dry_run",
            "table": "market_snapshots",
            "retention_days": normalized_days,
            "cutoff_timestamp": cutoff,
            "cutoff_utc": _utc_iso(cutoff),
            "total_rows": total_rows,
            "eligible_rows": eligible_rows,
            "retained_rows": retained_rows,
            "eligible_pct": (
                round((eligible_rows / total_rows) * 100, 2)
                if total_rows
                else 0.0
            ),
            "oldest_timestamp": (
                int(summary["oldest_timestamp"])
                if summary["oldest_timestamp"] is not None
                else None
            ),
            "oldest_utc": _utc_iso(summary["oldest_timestamp"]),
            "newest_timestamp": (
                int(summary["newest_timestamp"])
                if summary["newest_timestamp"] is not None
                else None
            ),
            "newest_utc": _utc_iso(summary["newest_timestamp"]),
            "age_buckets": [
                {
                    "bucket": str(row["age_bucket"]),
                    "row_count": int(row["row_count"] or 0),
                }
                for row in buckets
            ],
            "duration_ms": round(
                (time.perf_counter() - started_at) * 1000,
                2,
            ),
            "warning": (
                "This endpoint performs no deletion. Review eligible_rows "
                "before running a confirmed cleanup batch."
            ),
        }

    finally:
        conn.close()


def _record_started_run(
    *,
    operation: str,
    cutoff_timestamp: int | None,
    requested_max_rows: int,
    details: dict[str, Any],
) -> int:
    ensure_maintenance_schema()
    now = int(time.time())

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO database_maintenance_runs (
                operation,
                status,
                cutoff_timestamp,
                requested_max_rows,
                affected_rows,
                duration_ms,
                details_json,
                started_at,
                completed_at
            )
            VALUES (?, 'RUNNING', ?, ?, 0, 0, ?, ?, NULL)
            """,
            (
                operation,
                cutoff_timestamp,
                requested_max_rows,
                _json_dumps(details),
                now,
            ),
        )
        run_id = int(cur.lastrowid)
        conn.commit()
        return run_id

    finally:
        conn.close()


def _finish_run(
    *,
    run_id: int,
    status: str,
    affected_rows: int,
    duration_ms: float,
    details: dict[str, Any],
) -> None:
    conn = get_connection()

    try:
        conn.execute(
            """
            UPDATE database_maintenance_runs
            SET
                status = ?,
                affected_rows = ?,
                duration_ms = ?,
                details_json = ?,
                completed_at = ?
            WHERE id = ?
            """,
            (
                status,
                affected_rows,
                duration_ms,
                _json_dumps(details),
                int(time.time()),
                run_id,
            ),
        )
        conn.commit()

    finally:
        conn.close()


def delete_market_snapshot_batch(
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_rows: int = DEFAULT_DELETE_BATCH_SIZE,
    confirmed: bool = False,
) -> dict[str, Any]:
    """
    Delete one bounded batch of old market snapshots.

    Safety properties:
    - market_snapshots is the only table touched
    - confirmed=True is mandatory
    - one call deletes at most MAX_DELETE_BATCH_SIZE rows
    - rows are selected by timestamp and id
    - the transaction rolls back on failure
    - every attempt is recorded in database_maintenance_runs
    """
    normalized_days = _normalized_retention_days(retention_days)
    normalized_max_rows = _normalized_batch_size(max_rows)
    cutoff = _cutoff_timestamp(normalized_days)

    if not confirmed:
        preview = preview_market_snapshot_retention(
            retention_days=normalized_days,
        )
        return {
            "status": "confirmation_required",
            "deleted_rows": 0,
            "requested_max_rows": normalized_max_rows,
            "preview": preview,
            "message": (
                "No rows were deleted. Repeat with confirmed=true after "
                "reviewing the dry-run preview."
            ),
        }

    run_id = _record_started_run(
        operation="DELETE_MARKET_SNAPSHOT_BATCH",
        cutoff_timestamp=cutoff,
        requested_max_rows=normalized_max_rows,
        details={
            "retention_days": normalized_days,
            "table": "market_snapshots",
        },
    )

    started_at = time.perf_counter()
    deleted_rows = 0

    try:
        with database_transaction(immediate=True) as conn:
            cur = conn.execute(
                """
                DELETE FROM market_snapshots
                WHERE id IN (
                    SELECT id
                    FROM market_snapshots
                    WHERE timestamp < ?
                    ORDER BY timestamp ASC, id ASC
                    LIMIT ?
                )
                """,
                (cutoff, normalized_max_rows),
            )
            deleted_rows = max(0, int(cur.rowcount or 0))

        duration_ms = round(
            (time.perf_counter() - started_at) * 1000,
            2,
        )

        remaining = get_connection(read_only=True)

        try:
            row = remaining.execute(
                """
                SELECT COUNT(*) AS count
                FROM market_snapshots
                WHERE timestamp < ?
                """,
                (cutoff,),
            ).fetchone()
            remaining_eligible_rows = int(row["count"] or 0)

        finally:
            remaining.close()

        details = {
            "retention_days": normalized_days,
            "cutoff_timestamp": cutoff,
            "cutoff_utc": _utc_iso(cutoff),
            "requested_max_rows": normalized_max_rows,
            "deleted_rows": deleted_rows,
            "remaining_eligible_rows": remaining_eligible_rows,
        }

        _finish_run(
            run_id=run_id,
            status="COMPLETED",
            affected_rows=deleted_rows,
            duration_ms=duration_ms,
            details=details,
        )

        return {
            "status": "ok",
            "run_id": run_id,
            **details,
            "duration_ms": duration_ms,
            "more_batches_available": remaining_eligible_rows > 0,
        }

    except Exception as exc:
        duration_ms = round(
            (time.perf_counter() - started_at) * 1000,
            2,
        )

        _finish_run(
            run_id=run_id,
            status="FAILED",
            affected_rows=deleted_rows,
            duration_ms=duration_ms,
            details={
                "retention_days": normalized_days,
                "cutoff_timestamp": cutoff,
                "error": str(exc),
            },
        )
        raise


def run_database_analyze() -> dict[str, Any]:
    """
    Refresh SQLite query-planner statistics.

    ANALYZE is intentionally separate from cleanup and must be invoked
    explicitly.
    """
    run_id = _record_started_run(
        operation="ANALYZE",
        cutoff_timestamp=None,
        requested_max_rows=0,
        details={},
    )
    started_at = time.perf_counter()

    try:
        conn = get_connection()

        try:
            conn.execute("ANALYZE")
            conn.commit()

        finally:
            conn.close()

        duration_ms = round(
            (time.perf_counter() - started_at) * 1000,
            2,
        )

        _finish_run(
            run_id=run_id,
            status="COMPLETED",
            affected_rows=0,
            duration_ms=duration_ms,
            details={"operation": "ANALYZE"},
        )

        return {
            "status": "ok",
            "run_id": run_id,
            "operation": "ANALYZE",
            "duration_ms": duration_ms,
        }

    except Exception as exc:
        duration_ms = round(
            (time.perf_counter() - started_at) * 1000,
            2,
        )
        _finish_run(
            run_id=run_id,
            status="FAILED",
            affected_rows=0,
            duration_ms=duration_ms,
            details={"error": str(exc)},
        )
        raise


def get_recent_maintenance_runs(
    *,
    limit: int = 25,
) -> list[dict[str, Any]]:
    ensure_maintenance_schema()
    safe_limit = max(1, min(_safe_int(limit, 25), 200))

    conn = get_connection(read_only=True)

    try:
        rows = conn.execute(
            """
            SELECT *
            FROM database_maintenance_runs
            ORDER BY started_at DESC, id DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()

        results: list[dict[str, Any]] = []

        for row in rows:
            item = dict(row)

            try:
                item["details"] = json.loads(
                    item.get("details_json") or "{}"
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                item["details"] = {}

            results.append(item)

        return results

    finally:
        conn.close()
