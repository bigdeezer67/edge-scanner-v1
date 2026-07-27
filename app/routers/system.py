from fastapi import APIRouter, Query

from core.database import (
    db_stats,
    get_database_report,
)
from core.database_maintenance import (
    delete_market_snapshot_batch,
    get_recent_maintenance_runs,
    preview_market_snapshot_retention,
    run_database_analyze,
)
from app.services.signal_scheduler import get_signal_engine_status
from app.services.paper_trading_scheduler import (
    get_paper_trading_scheduler_status,
)
from app.services.runtime_manager import runtime_manager

from engines.decision_inspector import (
    decision_inspector_health,
    get_decision_inspector_summary,
    get_recent_trade_decisions,
    get_trade_decision,
)


router = APIRouter()


@router.get("/api/db")
def api_db():
    """Legacy compact database row-count endpoint."""
    return db_stats()


@router.get("/api/system/database")
def api_database_health(
    deep: bool = Query(
        default=False,
        description=(
            "Include exact row counts for every table. This can be slow "
            "on a multi-gigabyte database."
        ),
    ),
    integrity: bool = Query(
        default=False,
        description=(
            "Run SQLite PRAGMA integrity_check. Use only during a "
            "maintenance window on a large database."
        ),
    ),
):
    """
    Return Nexora's database health, capacity, table inventory, indexes,
    fragmentation estimate, and recommended maintenance actions.
    """
    return get_database_report(
        include_table_rows=deep,
        include_integrity_check=integrity,
    )


@router.get("/api/system/database/retention/preview")
def api_database_retention_preview(
    retention_days: int = Query(
        default=14,
        ge=1,
        le=3650,
        description="Keep snapshots newer than this many days.",
    ),
):
    """Dry-run preview. This endpoint never deletes rows."""
    return preview_market_snapshot_retention(
        retention_days=retention_days,
    )


@router.post("/api/system/database/retention/cleanup")
def api_database_retention_cleanup(
    retention_days: int = Query(
        default=14,
        ge=1,
        le=3650,
    ),
    max_rows: int = Query(
        default=25000,
        ge=1,
        le=100000,
        description="Maximum rows deleted in this single bounded batch.",
    ),
    confirmed: bool = Query(
        default=False,
        description="Must be true before any rows are deleted.",
    ),
):
    """Delete one explicitly confirmed, bounded batch of old snapshots."""
    return delete_market_snapshot_batch(
        retention_days=retention_days,
        max_rows=max_rows,
        confirmed=confirmed,
    )


@router.post("/api/system/database/analyze")
def api_database_analyze():
    """Refresh SQLite query-planner statistics."""
    return run_database_analyze()


@router.get("/api/system/database/maintenance-runs")
def api_database_maintenance_runs(
    limit: int = Query(default=25, ge=1, le=200),
):
    return {
        "status": "ok",
        "runs": get_recent_maintenance_runs(limit=limit),
    }


@router.get("/api/system/runtime")
def api_runtime_status():
    return runtime_manager.get_runtime_status()


@router.get("/api/system/runtime/jobs")
def api_runtime_jobs():
    jobs = runtime_manager.get_jobs()
    return {
        "status": "ok",
        "count": len(jobs),
        "jobs": jobs,
    }


@router.get("/api/system/runtime/jobs/{job_name}")
def api_runtime_job(job_name: str):
    job = runtime_manager.get_job(job_name)
    if job is None:
        return {
            "status": "not_found",
            "job_name": job_name,
        }
    return {"status": "ok", "job": job}


@router.get("/api/system/paper-trading")
def api_paper_trading_status():
    return get_paper_trading_scheduler_status()


@router.get("/api/system/signal-engine")
def api_signal_engine_status():
    return get_signal_engine_status()


@router.get("/api/decision-inspector/health")
def api_decision_inspector_health():
    return decision_inspector_health()


@router.get("/api/decision-inspector/summary")
def api_decision_inspector_summary(
    window_seconds: int = Query(
        default=86400,
        ge=60,
        le=2592000,
    ),
):
    return get_decision_inspector_summary(
        window_seconds=window_seconds
    )


@router.get("/api/decision-inspector/recent")
def api_recent_trade_decisions(
    limit: int = Query(
        default=50,
        ge=1,
        le=500,
    ),
    final_status: str | None = Query(default=None),
):
    normalized_status = (
        final_status.strip().upper()
        if final_status
        else None
    )

    decisions = get_recent_trade_decisions(
        limit=limit,
        final_status=normalized_status,
    )

    return {
        "status": "ok",
        "count": len(decisions),
        "filters": {
            "limit": limit,
            "final_status": normalized_status,
        },
        "decisions": decisions,
    }


@router.get("/api/decision-inspector/{decision_id}")
def api_trade_decision(decision_id: int):
    return get_trade_decision(decision_id)
