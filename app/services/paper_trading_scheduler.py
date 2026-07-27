from typing import Any


PAPER_TRADING_SCHEDULER_STATUS = {
    "enabled": True,
    "started": False,
    "running": False,
    "last_run": None,
    "last_duration_ms": None,
    "cycles": 0,
    "live_signals": 0,
    "qualified_opportunities": 0,
    "approved": 0,
    "rejected": 0,
    "opened": 0,
    "updated": 0,
    "closed": 0,
    "duplicates": 0,
    "risk_locked": 0,
    "errors": 0,
    "last_error": None,
    "last_result": None,
}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _find_count(
    data: Any,
    possible_keys: tuple[str, ...],
    default: int = 0,
) -> int:
    if isinstance(data, dict):
        for key in possible_keys:
            if key in data:
                value = data.get(key)
                if isinstance(value, (int, float, str)):
                    return _safe_int(value, default)
                if isinstance(value, list):
                    return len(value)

        for value in data.values():
            result = _find_count(value, possible_keys, default=-1)
            if result >= 0:
                return result

    elif isinstance(data, list):
        for item in data:
            result = _find_count(item, possible_keys, default=-1)
            if result >= 0:
                return result

    return default


def _extract_pipeline_counts(result: dict | None) -> dict:
    result = result if isinstance(result, dict) else {}

    return {
        "approved": _find_count(
            result,
            ("approved", "approved_count", "opportunities_approved"),
        ),
        "rejected": _find_count(
            result,
            ("rejected", "rejected_count", "opportunities_rejected"),
        ),
        "opened": _find_count(
            result,
            ("opened", "opened_count", "positions_opened", "trades_opened"),
        ),
        "updated": _find_count(
            result,
            ("updated", "updated_count", "positions_updated", "trades_updated"),
        ),
        "closed": _find_count(
            result,
            ("closed", "closed_count", "positions_closed", "trades_closed"),
        ),
        "duplicates": _find_count(
            result,
            ("duplicates", "duplicate_count", "skipped_duplicates", "duplicate_trades"),
        ),
        "risk_locked": _find_count(
            result,
            ("risk_locked", "risk_locked_count", "locked", "account_locked"),
        ),
    }


def _print_pipeline_report(
    *,
    live_signal_count: int,
    qualified_count: int,
    result: dict,
    duration_ms: int,
) -> None:
    counts = _extract_pipeline_counts(result)

    print("")
    print("=" * 58)
    print("NEXORA AUTONOMOUS PAPER-TRADING PIPELINE")
    print("=" * 58)
    print(f"Live signals................. {live_signal_count}")
    print(f"Qualified opportunities..... {qualified_count}")
    print(f"Approved..................... {counts['approved']}")
    print(f"Rejected..................... {counts['rejected']}")
    print(f"Opened....................... {counts['opened']}")
    print(f"Updated...................... {counts['updated']}")
    print(f"Closed....................... {counts['closed']}")
    print(f"Duplicates................... {counts['duplicates']}")
    print(f"Risk locked.................. {counts['risk_locked']}")
    print(f"Cycle duration............... {duration_ms} ms")
    print("=" * 58)

    if qualified_count == 0:
        print(
            "PIPELINE BOTTLENECK: No signals passed the "
            "Opportunity Feed qualification rules."
        )
    elif counts["opened"] == 0:
        print(
            "PIPELINE BOTTLENECK: Opportunities qualified, but no "
            "new paper position was opened."
        )
    else:
        print("PIPELINE STATUS: At least one new paper position opened.")

    print("=" * 58)
    print("")


def _run_sync_paper_trading_cycle() -> dict:
    """Run one complete synchronous paper-trading pipeline cycle."""
    from app.routers.dashboard import enrich_and_rank_signals
    from app.services.opportunity_feed import get_qualified_opportunities
    from engines.paper_trading_engine import run_paper_trading_cycle
    from engines.signal_engine import get_live_signals

    live_result = get_live_signals(limit=100)
    if not isinstance(live_result, dict):
        live_result = {}

    raw_signals = live_result.get("signals", [])
    if not isinstance(raw_signals, list):
        raw_signals = []

    signals_with_decisions = enrich_and_rank_signals(raw_signals)

    opportunities = get_qualified_opportunities(
        signals_with_decisions,
        limit=50,
        print_diagnostics=True,
    )

    paper_result = run_paper_trading_cycle(opportunities)
    if not isinstance(paper_result, dict):
        paper_result = {
            "status": "unknown",
            "raw_result": paper_result,
        }

    return {
        "live_signal_count": len(raw_signals),
        "qualified_count": len(opportunities),
        "paper_result": paper_result,
    }


from app.services.runtime_manager import runtime_manager


def _paper_trading_job() -> dict:
    import time

    started_at = time.time()
    PAPER_TRADING_SCHEDULER_STATUS["running"] = True
    try:
        cycle = _run_sync_paper_trading_cycle()
        live_signal_count = _safe_int(cycle.get("live_signal_count"))
        qualified_count = _safe_int(cycle.get("qualified_count"))
        paper_result = cycle.get("paper_result")
        if not isinstance(paper_result, dict):
            paper_result = {}

        duration_ms = int((time.time() - started_at) * 1000)
        counts = _extract_pipeline_counts(paper_result)
        PAPER_TRADING_SCHEDULER_STATUS["cycles"] += 1
        PAPER_TRADING_SCHEDULER_STATUS["live_signals"] = live_signal_count
        PAPER_TRADING_SCHEDULER_STATUS["qualified_opportunities"] = qualified_count
        for key, value in counts.items():
            PAPER_TRADING_SCHEDULER_STATUS[key] = value
        PAPER_TRADING_SCHEDULER_STATUS["last_result"] = paper_result
        PAPER_TRADING_SCHEDULER_STATUS["last_error"] = None
        _print_pipeline_report(
            live_signal_count=live_signal_count,
            qualified_count=qualified_count,
            result=paper_result,
            duration_ms=duration_ms,
        )
        return {
            "live_signal_count": live_signal_count,
            "qualified_count": qualified_count,
            "paper_result": paper_result,
        }
    except Exception as exc:
        PAPER_TRADING_SCHEDULER_STATUS["errors"] += 1
        PAPER_TRADING_SCHEDULER_STATUS["last_error"] = (
            f"{type(exc).__name__}: {exc}"
        )
        raise
    finally:
        PAPER_TRADING_SCHEDULER_STATUS["running"] = False


def register_paper_trading_scheduler() -> None:
    from app.services.runtime_manager import runtime_manager

    PAPER_TRADING_SCHEDULER_STATUS["enabled"] = True
    PAPER_TRADING_SCHEDULER_STATUS["started"] = True
    runtime_manager.register_job(
        name="paper_trading",
        callable=_paper_trading_job,
        interval_seconds=60,
        initial_delay_seconds=75,
        run_in_thread=True,
        metadata={"category": "paper_trading"},
    )


def get_paper_trading_scheduler_status() -> dict:
    from app.services.runtime_manager import runtime_manager

    job = runtime_manager.get_job("paper_trading") or {}
    status = dict(PAPER_TRADING_SCHEDULER_STATUS)
    status.update({
        "running": job.get("status") == "RUNNING",
        "last_run": job.get("last_finished_at"),
        "last_duration_ms": job.get("last_duration_ms"),
        "errors": job.get("errors", status["errors"]),
        "last_error": job.get("last_error") or status["last_error"],
        "runtime": job,
    })
    return status
