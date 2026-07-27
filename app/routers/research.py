"""
Nexora Research API
===================

Phase 2 of the Nexora Research Lab.

This router exposes the read-only analytics engine through stable FastAPI
endpoints for the future Research Lab dashboard, trade replay, optimization
engine, and adaptive-intelligence layer.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from analysis.analytics_engine import (
    DEFAULT_ACCOUNT_NAME,
    build_equity_curve,
    build_grouped_analysis,
    build_threshold_analysis,
    calculate_streaks,
    get_research_report,
    get_research_summary,
    load_closed_trades,
)
from analysis.confidence_engine import build_confidence_report
from analysis.optimization_engine import (
    clear_optimizer_cache,
    optimizer_cache_status,
    run_optimizer,
)
from core.database import get_paper_account


router = APIRouter(
    prefix="/api/research",
    tags=["Research Lab"],
)


def _account_or_404(account_name: str) -> dict:
    account = get_paper_account(account_name)

    if not account:
        raise HTTPException(
            status_code=404,
            detail=f'Paper account "{account_name}" was not found.',
        )

    return account


def _report_or_500(
    *,
    account_name: str,
    include_trades: bool = False,
    include_thresholds: bool = True,
) -> dict:
    try:
        report = get_research_report(
            account_name=account_name,
            include_trades=include_trades,
            include_thresholds=include_thresholds,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Research report generation failed: {exc}",
        ) from exc

    if report.get("status") != "ok":
        raise HTTPException(
            status_code=404,
            detail=report.get(
                "reason",
                "Research report could not be generated.",
            ),
        )

    return report


@router.get("")
def research_index(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    """
    Lightweight API discovery endpoint.
    """
    _account_or_404(account_name)

    return {
        "status": "ok",
        "phase": "research-lab-phase-2",
        "account_name": account_name,
        "read_only": True,
        "endpoints": {
            "summary": "/api/research/summary",
            "report": "/api/research/report",
            "equity": "/api/research/equity",
            "streaks": "/api/research/streaks",
            "by_score": "/api/research/by-score",
            "by_tier": "/api/research/by-tier",
            "by_entry_price": "/api/research/by-entry-price",
            "by_wallet_quality": "/api/research/by-wallet-quality",
            "by_convergence": "/api/research/by-convergence",
            "by_pressure": "/api/research/by-pressure",
            "by_market_category": "/api/research/by-market-category",
            "thresholds": "/api/research/thresholds",
            "trades": "/api/research/trades",
            "trade_replay": "/api/research/trades/{trade_id}",
            "confidence": "/api/research/confidence",
            "optimization": "/api/research/optimization",
            "optimization_cache": "/api/research/optimization/cache",
        },
    }


@router.get("/summary")
def research_summary(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    """
    Return account state and core performance metrics.
    """
    try:
        result = get_research_summary(account_name)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Research summary generation failed: {exc}",
        ) from exc

    if result.get("status") != "ok":
        raise HTTPException(
            status_code=404,
            detail=result.get(
                "reason",
                "Research summary could not be generated.",
            ),
        )

    return result


@router.get("/report")
def research_report(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
    include_trades: bool = Query(False),
    include_thresholds: bool = Query(True),
) -> dict:
    """
    Return the complete Phase 1 analytics report.
    """
    return _report_or_500(
        account_name=account_name,
        include_trades=include_trades,
        include_thresholds=include_thresholds,
    )


@router.get("/equity")
def research_equity(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    """
    Return the realized equity curve and drawdown history.
    """
    account = _account_or_404(account_name)

    try:
        trades = load_closed_trades(account_name)
        return {
            "status": "ok",
            "account_name": account_name,
            "equity_curve": build_equity_curve(
                trades,
                starting_bankroll=float(
                    account.get("starting_bankroll") or 0
                ),
            ),
        }
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Equity analysis failed: {exc}",
        ) from exc


@router.get("/streaks")
def research_streaks(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    """
    Return current and historical win/loss streaks.
    """
    _account_or_404(account_name)

    try:
        trades = load_closed_trades(account_name)
        return {
            "status": "ok",
            "account_name": account_name,
            "streaks": calculate_streaks(trades),
        }
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Streak analysis failed: {exc}",
        ) from exc


def _group_response(
    *,
    account_name: str,
    group_key: str,
) -> dict:
    _account_or_404(account_name)

    try:
        trades = load_closed_trades(account_name)
        grouped = build_grouped_analysis(trades)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Grouped research analysis failed: {exc}",
        ) from exc

    if group_key not in grouped:
        raise HTTPException(
            status_code=500,
            detail=f'Analytics group "{group_key}" is unavailable.',
        )

    return {
        "status": "ok",
        "account_name": account_name,
        "group": group_key,
        "rows": grouped[group_key],
    }


@router.get("/by-score")
def research_by_score(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_decision_score",
    )


@router.get("/by-tier")
def research_by_tier(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_opportunity_tier",
    )


@router.get("/by-entry-price")
def research_by_entry_price(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_entry_price",
    )


@router.get("/by-wallet-quality")
def research_by_wallet_quality(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_wallet_quality",
    )


@router.get("/by-convergence")
def research_by_convergence(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_convergence",
    )


@router.get("/by-pressure")
def research_by_pressure(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_pressure",
    )


@router.get("/by-market-category")
def research_by_market_category(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    return _group_response(
        account_name=account_name,
        group_key="by_market_category",
    )


@router.get("/thresholds")
def research_thresholds(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    """
    Return historical threshold sweeps.

    These are research results only. This endpoint never changes execution
    settings or production thresholds.
    """
    _account_or_404(account_name)

    try:
        trades = load_closed_trades(account_name)
        thresholds = build_threshold_analysis(trades)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Threshold analysis failed: {exc}",
        ) from exc

    return {
        "status": "ok",
        "account_name": account_name,
        "read_only": True,
        "thresholds": thresholds,
    }


@router.get("/confidence")
def research_confidence(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
    half_life_days: float = Query(30.0, ge=1.0, le=365.0),
) -> dict:
    """
    Return the pre-Phase-4 statistical confidence and overfitting safeguards.
    """
    _account_or_404(account_name)

    try:
        result = build_confidence_report(
            account_name=account_name,
            half_life_days=half_life_days,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Confidence analysis failed: {exc}",
        ) from exc

    if result.get("status") != "ok":
        raise HTTPException(
            status_code=404,
            detail=result.get(
                "reason",
                "Confidence analysis could not be generated.",
            ),
        )

    return result


@router.get("/optimization")
def research_optimization(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
    max_filters: int = Query(3, ge=1, le=3),
    result_limit: int = Query(25, ge=1, le=100),
    train_fraction: float = Query(0.70, ge=0.55, le=0.85),
    half_life_days: float = Query(30.0, ge=1.0, le=365.0),
    beam_width: int = Query(24, ge=5, le=100),
    finalist_limit: int = Query(80, ge=20, le=250),
    cache_seconds: int = Query(300, ge=0, le=3600),
    force_refresh: bool = Query(False),
) -> dict:
    """
    Run the fast Phase 4 read-only edge discovery engine.

    Beam search and cached rule masks replace exhaustive brute force.
    Results are cached and automatically invalidated when the paper-trade
    dataset changes.
    """
    _account_or_404(account_name)

    try:
        result = run_optimizer(
            account_name=account_name,
            max_filters=max_filters,
            result_limit=result_limit,
            train_fraction=train_fraction,
            half_life_days=half_life_days,
            beam_width=beam_width,
            finalist_limit=finalist_limit,
            cache_seconds=cache_seconds,
            force_refresh=force_refresh,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Optimization analysis failed: {exc}",
        ) from exc

    if result.get("status") != "ok":
        raise HTTPException(
            status_code=400,
            detail=result.get(
                "reason",
                "Optimization analysis could not be generated.",
            ),
        )

    return result


@router.get("/optimization/cache")
def research_optimization_cache() -> dict:
    """
    Return lightweight in-process optimizer cache status.
    """
    return optimizer_cache_status()


@router.post("/optimization/cache/clear")
def research_optimization_cache_clear() -> dict:
    """
    Clear cached optimizer reports.
    """
    return clear_optimizer_cache()


@router.get("/trades")
def research_trades(
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
    limit: int = Query(100, ge=1, le=5000),
    result: str | None = Query(None),
    tier: str | None = Query(None),
    market_category: str | None = Query(None),
) -> dict:
    """
    Return enriched closed trades for table views and research exports.
    """
    _account_or_404(account_name)

    try:
        trades = load_closed_trades(
            account_name=account_name,
            limit=limit,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Trade history loading failed: {exc}",
        ) from exc

    if result:
        normalized_result = result.strip().upper()
        trades = [
            trade
            for trade in trades
            if str(trade.get("result") or "").upper()
            == normalized_result
        ]

    if tier:
        normalized_tier = tier.strip().upper()
        trades = [
            trade
            for trade in trades
            if str(trade.get("opportunity_tier") or "").upper()
            == normalized_tier
        ]

    if market_category:
        normalized_category = market_category.strip().upper()
        trades = [
            trade
            for trade in trades
            if str(trade.get("market_category") or "").upper()
            == normalized_category
        ]

    return {
        "status": "ok",
        "account_name": account_name,
        "filters": {
            "limit": limit,
            "result": result,
            "tier": tier,
            "market_category": market_category,
        },
        "count": len(trades),
        "trades": trades,
    }


@router.get("/trades/{trade_id}")
def research_trade_replay(
    trade_id: int,
    account_name: str = Query(DEFAULT_ACCOUNT_NAME),
) -> dict:
    """
    Return one enriched finalized trade for the future Trade Replay panel.
    """
    _account_or_404(account_name)

    try:
        trades = load_closed_trades(account_name)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Trade replay loading failed: {exc}",
        ) from exc

    trade = next(
        (
            item
            for item in trades
            if int(item.get("id") or 0) == trade_id
        ),
        None,
    )

    if not trade:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Trade {trade_id} was not found for "
                f'account "{account_name}".'
            ),
        )

    return {
        "status": "ok",
        "account_name": account_name,
        "trade": trade,
        "explanation": {
            "signal": {
                "decision_score": trade.get("decision_score"),
                "opportunity_tier": trade.get("opportunity_tier"),
                "entry_value": trade.get("entry_value"),
                "wallet_quality": trade.get("wallet_quality"),
                "convergence_score": trade.get("convergence_score"),
                "pressure_score": trade.get("pressure_score"),
            },
            "execution": {
                "outcome": trade.get("outcome"),
                "entry_price": trade.get("entry_price"),
                "exit_price": trade.get("exit_price"),
                "position_size": trade.get("position_size"),
                "shares": trade.get("shares"),
                "hold_minutes": trade.get("hold_minutes"),
            },
            "result": {
                "result": trade.get("result"),
                "realized_pnl": trade.get("realized_pnl"),
                "roi_pct": trade.get("roi_pct"),
                "winning_outcome": trade.get("winning_outcome"),
                "close_reason": trade.get("close_reason"),
            },
        },
    }