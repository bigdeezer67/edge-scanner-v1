from engines.signal_engine import (
    run_signal_engine,
    expire_old_signals,
    resolve_finished_markets,
)
from app.services.runtime_manager import runtime_manager


SIGNAL_ENGINE_STATUS = {
    "enabled": True,
    "started": False,
    "running": False,
    "last_run": None,
    "last_duration_ms": None,
    "processed": 0,
    "created": 0,
    "updated": 0,
    "expired": 0,
    "resolved": 0,
    "errors": 0,
    "last_error": None,
}


def _signal_engine_job():
    SIGNAL_ENGINE_STATUS["running"] = True
    try:
        result = run_signal_engine(
            window_seconds=900,
            min_wallets=2,
            min_avg_score=10,
            limit=25,
        )
        processed_signals = result.get("signals", [])
        created = sum(
            1 for signal in processed_signals
            if signal.get("action") == "created"
        )
        updated = sum(
            1 for signal in processed_signals
            if signal.get("action") == "updated"
        )
        expired = expire_old_signals()
        resolved = resolve_finished_markets()

        SIGNAL_ENGINE_STATUS.update({
            "processed": result.get("processed_signals", 0),
            "created": created,
            "updated": updated,
            "expired": expired,
            "resolved": resolved,
            "last_error": None,
        })
        print(
            "signal engine tick: "
            f"processed={SIGNAL_ENGINE_STATUS['processed']} "
            f"created={created} updated={updated} "
            f"expired={expired} resolved={resolved}"
        )
        return dict(SIGNAL_ENGINE_STATUS)
    except Exception as exc:
        SIGNAL_ENGINE_STATUS["errors"] += 1
        SIGNAL_ENGINE_STATUS["last_error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        SIGNAL_ENGINE_STATUS["running"] = False


def register_signal_scheduler() -> None:
    SIGNAL_ENGINE_STATUS["started"] = True
    SIGNAL_ENGINE_STATUS["enabled"] = True
    runtime_manager.register_job(
        name="signal_engine",
        callable=_signal_engine_job,
        interval_seconds=60,
        initial_delay_seconds=45,
        run_in_thread=True,
        metadata={"category": "signals"},
    )


def get_signal_engine_status() -> dict:
    job = runtime_manager.get_job("signal_engine") or {}
    status = dict(SIGNAL_ENGINE_STATUS)
    status.update({
        "running": job.get("status") == "RUNNING",
        "last_run": job.get("last_finished_at"),
        "last_duration_ms": job.get("last_duration_ms"),
        "errors": job.get("errors", status["errors"]),
        "last_error": job.get("last_error") or status["last_error"],
        "runtime": job,
    })
    return status
