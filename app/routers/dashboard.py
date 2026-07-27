from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from analysis.outcomes import (
    get_decision_performance,
    get_performance_lab,
    get_resolved_markets,
)
from app.services.ai_summary import generate_dashboard_summary
from app.services.market_cache import CACHE, refresh_markets
from app.services.opportunity_feed import (
    _safe_float,
    _safe_int,
    get_qualified_opportunities,
)
from app.services.paper_trading_scheduler import get_paper_trading_scheduler_status
from app.services.paper_trading_analytics import get_paper_trading_analytics
from app.services.strategy_optimizer import optimize_paper_strategy
from app.services.portfolio_optimizer import optimize_portfolio_strategy
from app.services.dna_evolution_engine import evolve_strategy_dna
from app.services.evolution_history import get_evolution_history
from app.services.regime_detection import get_regime_dashboard
from app.services.strategy_replay import build_strategy_replay, get_replay_dates
from app.services.research_scientist import (
    explain_decision,
    generate_research_report,
    get_research_scientist_dashboard,
)
from app.services.paper_strategy_settings import (
    apply_paper_strategy_settings,
    get_paper_strategy_history,
    get_paper_strategy_settings,
    rollback_paper_strategy_settings,
)
from core.database import (
    db_stats,
    get_decision_history_count,
    get_paper_trade_event_count,
    get_recent_decision_history,
    get_recent_paper_trade_events,
    save_decision_snapshots,
)
from core.wallets import (
    get_recent_smart_money_activity,
    get_top_wallets,
    get_wallet_performance,
    get_wallet_profile,
)
from engines.decision_engine import calculate_decision
from analysis.adaptive_decision import (
    enrich_decision_with_adaptive_layer,
)
from analysis.outcome_intelligence import (
    enrich_decision_with_outcome_intelligence,
    evaluate_outcome_intelligence,
    get_outcome_intelligence_health,
)
from analysis.execution_intelligence import (
    evaluate_execution_intelligence,
    get_execution_intelligence_health,
)
from engines.signal_engine import (
    get_live_signals,
    get_recent_signal_events,
    get_signal_history,
    get_signal_wallets,
)

from engines.paper_trading_engine import (
    get_paper_trading_dashboard,
)

from engines.risk_engine import get_risk_dashboard

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def build_failed_decision(
    signal: dict | None = None,
    reason: str = "Decision calculation failed.",
) -> dict:
    """
    Build a safe fallback decision object.

    This prevents malformed or incomplete signal data from crashing
    the dashboard or signal detail page.
    """
    signal = signal or {}

    return {
        "decision_score": 0.0,
        "score": 0.0,
        "market_id": (
            signal.get("market_id")
            or signal.get("condition_id")
            or signal.get("ticker")
            or signal.get("id")
        ),
        "side": str(signal.get("side") or "UNKNOWN").upper(),
        "grade": "F",
        "action": "AVOID",
        "confidence": "VERY LOW",
        "heat": "COLD",
        "components": {},
        "weighted_components": {},
        "reasons": [reason],
        "weights": {},
    }


def calculate_safe_decision(signal: dict) -> dict:
    """
    Calculate the canonical deterministic decision, attach the
    Phase 4 adaptive observation layer, then attach Phase 5 Outcome
    Intelligence.

    Execution Intelligence is intentionally calculated separately and
    stored beside the decision object. This preserves a clean boundary
    between trade selection and trade execution guidance.

    All intelligence layers are display and analysis only. They do not
    replace the original action, grade, confidence, or paper-trading
    behavior.
    """
    try:
        base_decision = calculate_decision(signal)

    except (TypeError, ValueError, KeyError) as exc:
        decision = build_failed_decision(
            signal=signal,
            reason=f"Decision calculation failed: {exc}",
        )
        decision["error"] = str(exc)

        return decision

    try:
        adaptive_decision = enrich_decision_with_adaptive_layer(
            signal=signal,
            decision=base_decision,
        )

    except Exception as exc:
        adaptive_decision = dict(base_decision)

        base_score = _safe_float(
            adaptive_decision.get("decision_score")
            or adaptive_decision.get("score")
        )

        adaptive_decision["adaptive_score"] = round(base_score, 2)
        adaptive_decision["adaptive_adjustment"] = 0.0
        adaptive_decision["adaptive_grade"] = (
            adaptive_decision.get("grade")
        )
        adaptive_decision["adaptive_bias"] = "NEUTRAL"
        adaptive_decision["adaptive_error"] = str(exc)
        adaptive_decision["adaptive"] = {
            "status": "error",
            "mode": "observation_only",
            "phase": "4.2-live-dashboard-integration",
            "decision_score": round(base_score, 2),
            "historical_adjustment": 0.0,
            "pattern_adjustment": 0.0,
            "raw_adaptive_adjustment": 0.0,
            "history_reliability": 0.0,
            "pattern_reliability": 0.0,
            "raw_combined_reliability": 0.0,
            "reliability_multiplier": 0.5,
            "weighted_adaptive_adjustment": 0.0,
            "adaptive_score": round(base_score, 2),
            "adaptive_grade": adaptive_decision.get("grade"),
            "adaptive_bias": "NEUTRAL",
            "original_grade": adaptive_decision.get("grade"),
            "original_action": adaptive_decision.get("action"),
            "original_confidence": adaptive_decision.get(
                "confidence"
            ),
            "adaptive_action": adaptive_decision.get("action"),
            "adaptive_action_changed": False,
            "explanation": [
                (
                    "Adaptive analysis was unavailable, so Nexora "
                    "preserved the deterministic decision unchanged."
                )
            ],
            "error": str(exc),
        }

    try:
        return enrich_decision_with_outcome_intelligence(
            signal=signal,
            decision=adaptive_decision,
        )

    except Exception as exc:
        fallback = dict(adaptive_decision)
        fallback["outcome_error"] = str(exc)
        fallback["estimated_win_rate"] = 0.0
        fallback["expected_roi_pct"] = 0.0
        fallback["expected_value_pct"] = 0.0
        fallback["outcome_confidence_score"] = 0.0
        fallback["outcome_action_changed"] = False
        fallback["outcome_intelligence"] = {
            "status": "error",
            "mode": "observation_only",
            "phase": "5.2-live-dashboard-integration",
            "actionable": False,
            "historical_matches": 0,
            "effective_sample_size": 0.0,
            "estimated_win_rate": 0.0,
            "win_rate_confidence_low": 0.0,
            "win_rate_confidence_high": 0.0,
            "expected_roi_pct": 0.0,
            "expected_value_pct": 0.0,
            "expected_pnl": 0.0,
            "median_hold_minutes": None,
            "average_drawdown_pct": None,
            "confidence_score": 0.0,
            "confidence_level": "INSUFFICIENT",
            "reliability_weight": 0.0,
            "profit_factor": 0.0,
            "average_win_pct": 0.0,
            "average_loss_pct": 0.0,
            "explanation": [
                (
                    "Outcome Intelligence was unavailable, so Nexora "
                    "preserved the deterministic and adaptive decision "
                    "data unchanged."
                )
            ],
            "error": str(exc),
        }

        return fallback


def calculate_safe_execution(
    signal: dict,
    decision: dict,
    account_balance: float | None = None,
) -> dict:
    """
    Calculate Phase 6 Execution Intelligence as a separate sibling
    object beside the canonical decision.

    The execution layer is observation only. It cannot place trades,
    alter the Decision Engine action, or change paper-trading behavior.
    """
    try:
        return evaluate_execution_intelligence(
            signal=signal,
            decision=decision,
            account_balance=account_balance,
        )

    except Exception as exc:
        return {
            "status": "error",
            "mode": "observation_only",
            "phase": "6.2-dashboard-architecture-integration",
            "actionable": False,
            "execution_grade": "BLOCKED",
            "execution_readiness_score": 0.0,
            "entry_posture": "NO ENTRY",
            "account_balance": round(
                _safe_float(account_balance, default=1000.0),
                2,
            ),
            "recommended_risk_pct": 0.0,
            "recommended_risk_dollars": 0.0,
            "recommended_position_pct": 0.0,
            "recommended_position_dollars": 0.0,
            "suggested_stop_loss_pct": 0.0,
            "suggested_take_profit_pct": 0.0,
            "suggested_time_exit_minutes": 0.0,
            "risk_reward_ratio": 0.0,
            "estimated_reward_dollars": 0.0,
            "kelly_raw_fraction": 0.0,
            "quarter_kelly_pct": 0.0,
            "evidence_multiplier": 0.0,
            "safety_blocks": [
                "Execution Intelligence was unavailable."
            ],
            "source_evidence": {},
            "explanation": [
                (
                    "Execution Intelligence failed safely. Nexora "
                    "preserved the deterministic, adaptive, and outcome "
                    "data unchanged."
                )
            ],
            "action_changed": False,
            "error": str(exc),
        }


def enrich_and_rank_signals(
    signals: list[dict],
    account_balance: float | None = None,
) -> list[dict]:
    """
    Attach a canonical Nexora decision and a separate Phase 6
    execution object to every valid signal, then rank signals from
    strongest to weakest.
    """
    signals_with_decisions: list[dict] = []

    for signal in signals:
        if not isinstance(signal, dict):
            continue

        enriched_signal = dict(signal)

        decision = calculate_safe_decision(signal)
        execution = calculate_safe_execution(
            signal=signal,
            decision=decision,
            account_balance=account_balance,
        )

        enriched_signal["decision"] = decision
        enriched_signal["execution"] = execution

        signals_with_decisions.append(enriched_signal)
    
    signals_with_decisions.sort(
        key=lambda item: float(
            item.get("decision", {}).get("decision_score", 0.0)
        ),
        reverse=True,
    )

    save_decision_snapshots(signals_with_decisions)

    return signals_with_decisions


def get_trade_event_summary(
    account_id: int | None = None,
) -> dict:
    """
    Return canonical paper-trading event totals for dashboard cards
    and API consumers.
    """
    event_types = (
        "APPROVED",
        "REJECTED",
        "OPENED",
        "UPDATED",
        "CLOSED",
        "RISK_LOCKED",
    )

    counts = {
        event_type: get_paper_trade_event_count(
            account_id=account_id,
            event_type=event_type,
        )
        for event_type in event_types
    }

    counts["TOTAL"] = get_paper_trade_event_count(
        account_id=account_id
    )

    return counts


@router.get("/")
def dashboard(request: Request):
    refresh_markets()

    stats = db_stats()
    live = get_live_signals(limit=10)
    recent_events = get_recent_signal_events(limit=8)
    command_center = generate_dashboard_summary()

    signals_with_decisions = enrich_and_rank_signals(
        live.get("signals", [])
    )

    opportunities = get_qualified_opportunities(
        signals_with_decisions,
        limit=8,
    )

    paper_trading_result = {
    "status": "background_scheduler",
    "message": (
        "Paper trading is managed by the autonomous scheduler."
    ),
}

    paper_portfolio = get_paper_trading_dashboard()
    risk_dashboard = get_risk_dashboard()

    paper_account = paper_portfolio.get("account") or {}
    paper_account_id = _safe_int(
        paper_account.get("id"),
        default=0,
    )

    trade_events = get_recent_paper_trade_events(
        limit=50,
        account_id=paper_account_id or None,
    )
    trade_event_counts = get_trade_event_summary(
        account_id=paper_account_id or None,
    )

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "stats": stats,
            "signals": signals_with_decisions,
            "opportunities": opportunities,
            "opportunity_count": len(opportunities),
            "paper_trading_result": paper_trading_result,
            "paper_portfolio": paper_portfolio,
            "risk_dashboard": risk_dashboard,
            "trade_events": trade_events,
            "trade_event_counts": trade_event_counts,
            "signal_count": live.get(
                "signals_found",
                len(signals_with_decisions),
            ),
            "recent_events": recent_events.get("events", []),
            "command_center": command_center,
            "markets": CACHE.get("markets", []),
            "wallets": get_top_wallets(limit=10),
            "resolved_markets": get_resolved_markets(limit=10),
            "cache": CACHE,
        },
    )


@router.get("/api/dashboard")
def api_dashboard():
    refresh_markets()

    stats = db_stats()
    live = get_live_signals(limit=25)
    recent_events = get_recent_signal_events(limit=10)
    command_center = generate_dashboard_summary()
    smart_money = get_recent_smart_money_activity(limit=25)

    signals_with_decisions = enrich_and_rank_signals(
        live.get("signals", [])
    )

    opportunities = get_qualified_opportunities(
        signals_with_decisions,
        limit=10,
    )

    from app.services.paper_trading_scheduler import (
        get_paper_trading_scheduler_status,
    )

    paper_trading_result = (
        get_paper_trading_scheduler_status()
    )

    paper_portfolio = get_paper_trading_dashboard()
    risk_dashboard = get_risk_dashboard()

    paper_account = paper_portfolio.get("account") or {}
    paper_account_id = _safe_int(
        paper_account.get("id"),
        default=0,
    )

    trade_events = get_recent_paper_trade_events(
        limit=50,
        account_id=paper_account_id or None,
    )
    trade_event_counts = get_trade_event_summary(
        account_id=paper_account_id or None,
    )

    markets = CACHE.get("markets", [])

    return {
        "metrics": {
            "markets": stats.get("markets", 0),
            "trades": stats.get("trades", 0),
            "wallets": stats.get("wallets", 0),
            "signals": live.get(
                "signals_found",
                len(signals_with_decisions),
            ),
        },
        "signals": signals_with_decisions,
        "opportunities": opportunities,
        "opportunity_count": len(opportunities),
        "paper_trading": paper_trading_result,
        "paper_portfolio": paper_portfolio,
        "risk": risk_dashboard,
        "trade_events": trade_events,
        "trade_event_counts": trade_event_counts,
        "wallets": get_top_wallets(limit=10),
        "command_center": command_center,
        "system": {
            "status": "running",
            "markets_loaded": len(markets),
            "last_updated": CACHE.get("last_updated"),
            "cache_error": CACHE.get("error"),
            "execution_intelligence": (
                get_execution_intelligence_health()
            ),
        },
        "activity": recent_events.get("events", []),
        "smart_money_activity": smart_money.get("activity", []),
    }



@router.get("/api/adaptive-test")
def api_adaptive_test():
    """
    Return one live signal with its deterministic and adaptive layers.

    This endpoint is diagnostic only and does not place or modify
    paper trades.
    """
    live = get_live_signals(limit=1)
    signals = live.get("signals", [])

    if not signals:
        return {
            "status": "empty",
            "mode": "observation_only",
            "message": "No live signals are currently available.",
        }

    signal = signals[0]

    if not isinstance(signal, dict):
        return {
            "status": "error",
            "mode": "observation_only",
            "message": "The newest live signal is malformed.",
        }

    decision = calculate_safe_decision(signal)
    adaptive = decision.get("adaptive", {})

    return {
        "status": "ok",
        "mode": (
            adaptive.get("mode")
            if isinstance(adaptive, dict)
            else "observation_only"
        ),
        "signal_id": (
            signal.get("signal_uuid")
            or signal.get("id")
            or signal.get("market_id")
            or signal.get("condition_id")
        ),
        "market": (
            signal.get("market_slug")
            or signal.get("market_title")
            or signal.get("title")
            or signal.get("market")
        ),
        "side": signal.get("side"),
        "decision": decision,
        "verification": {
            "decision_score": decision.get("decision_score"),
            "adaptive_score": decision.get("adaptive_score"),
            "adaptive_adjustment": decision.get(
                "adaptive_adjustment"
            ),
            "adaptive_grade": decision.get("adaptive_grade"),
            "adaptive_bias": decision.get("adaptive_bias"),
            "adaptive_mode": (
                adaptive.get("mode")
                if isinstance(adaptive, dict)
                else None
            ),
            "adaptive_action_changed": (
                adaptive.get("adaptive_action_changed")
                if isinstance(adaptive, dict)
                else None
            ),
        },
    }


@router.get("/api/outcome-test")
def api_outcome_test():
    """
    Return one live signal with deterministic, adaptive, and Outcome
    Intelligence layers.

    This endpoint is diagnostic only. It does not place, modify, or
    close paper trades.
    """
    live = get_live_signals(limit=1)
    signals = live.get("signals", [])

    if not signals:
        return {
            "status": "empty",
            "mode": "observation_only",
            "message": "No live signals are currently available.",
            "health": get_outcome_intelligence_health(),
        }

    signal = signals[0]

    if not isinstance(signal, dict):
        return {
            "status": "error",
            "mode": "observation_only",
            "message": "The newest live signal is malformed.",
            "health": get_outcome_intelligence_health(),
        }

    decision = calculate_safe_decision(signal)
    outcome = decision.get("outcome_intelligence", {})

    if not isinstance(outcome, dict):
        outcome = evaluate_outcome_intelligence(
            signal=signal,
            decision=decision,
        )

    return {
        "status": "ok",
        "mode": outcome.get(
            "mode",
            "observation_only",
        ),
        "signal_id": (
            signal.get("signal_uuid")
            or signal.get("id")
            or signal.get("market_id")
            or signal.get("condition_id")
        ),
        "market": (
            signal.get("market_slug")
            or signal.get("market_title")
            or signal.get("title")
            or signal.get("market")
        ),
        "side": (
            signal.get("side")
            or signal.get("outcome")
        ),
        "decision": decision,
        "outcome_intelligence": outcome,
        "verification": {
            "decision_score": decision.get("decision_score"),
            "adaptive_score": decision.get("adaptive_score"),
            "estimated_win_rate": decision.get(
                "estimated_win_rate"
            ),
            "expected_roi_pct": decision.get(
                "expected_roi_pct"
            ),
            "expected_value_pct": decision.get(
                "expected_value_pct"
            ),
            "historical_matches": outcome.get(
                "historical_matches"
            ),
            "confidence_score": outcome.get(
                "confidence_score"
            ),
            "confidence_level": outcome.get(
                "confidence_level"
            ),
            "outcome_action_changed": decision.get(
                "outcome_action_changed"
            ),
        },
        "health": get_outcome_intelligence_health(),
    }


@router.get("/api/execution-test")
def api_execution_test(
    account_balance: float = Query(
        default=1000.0,
        ge=25.0,
        le=100000000.0,
    ),
):
    """
    Return one live signal with deterministic, adaptive, outcome, and
    separately attached Execution Intelligence layers.

    This endpoint is diagnostic only. It never places, modifies, sizes,
    opens, or closes a paper or live trade.
    """
    live = get_live_signals(limit=1)
    signals = live.get("signals", [])

    if not signals:
        return {
            "status": "empty",
            "mode": "observation_only",
            "message": "No live signals are currently available.",
            "health": get_execution_intelligence_health(),
        }

    signal = signals[0]

    if not isinstance(signal, dict):
        return {
            "status": "error",
            "mode": "observation_only",
            "message": "The newest live signal is malformed.",
            "health": get_execution_intelligence_health(),
        }

    decision = calculate_safe_decision(signal)
    execution = calculate_safe_execution(
        signal=signal,
        decision=decision,
        account_balance=account_balance,
    )

    return {
        "status": "ok",
        "mode": execution.get(
            "mode",
            "observation_only",
        ),
        "signal_id": (
            signal.get("signal_uuid")
            or signal.get("id")
            or signal.get("market_id")
            or signal.get("condition_id")
        ),
        "market": (
            signal.get("market_slug")
            or signal.get("market_title")
            or signal.get("title")
            or signal.get("market")
        ),
        "side": (
            signal.get("side")
            or signal.get("outcome")
        ),
        "decision": decision,
        "execution": execution,
        "verification": {
            "decision_score": decision.get("decision_score"),
            "adaptive_score": decision.get("adaptive_score"),
            "estimated_win_rate": decision.get(
                "estimated_win_rate"
            ),
            "expected_value_pct": decision.get(
                "expected_value_pct"
            ),
            "execution_grade": execution.get(
                "execution_grade"
            ),
            "execution_readiness_score": execution.get(
                "execution_readiness_score"
            ),
            "entry_posture": execution.get(
                "entry_posture"
            ),
            "execution_actionable": execution.get(
                "actionable"
            ),
            "recommended_risk_pct": execution.get(
                "recommended_risk_pct"
            ),
            "recommended_position_dollars": execution.get(
                "recommended_position_dollars"
            ),
            "suggested_stop_loss_pct": execution.get(
                "suggested_stop_loss_pct"
            ),
            "suggested_take_profit_pct": execution.get(
                "suggested_take_profit_pct"
            ),
            "suggested_time_exit_minutes": execution.get(
                "suggested_time_exit_minutes"
            ),
            "execution_action_changed": execution.get(
                "action_changed"
            ),
        },
        "health": get_execution_intelligence_health(),
    }


@router.get("/api/risk")
def api_risk_dashboard():
    return get_risk_dashboard()

@router.get("/api/paper-trading-scheduler")
def api_paper_trading_scheduler():
    from app.services.paper_trading_scheduler import (
        get_paper_trading_scheduler_status,
    )

    return get_paper_trading_scheduler_status()

@router.get("/api/paper-trade-events")
def api_paper_trade_events(
    limit: int = Query(
        default=50,
        ge=1,
        le=500,
    ),
    event_type: str | None = Query(
        default=None,
        min_length=1,
        max_length=50,
    ),
    account_id: int | None = Query(
        default=None,
        ge=1,
    ),
):
    """
    Return the newest paper-trading and risk events.

    Optional filters:
    - event_type: APPROVED, REJECTED, OPENED, UPDATED, CLOSED,
      RISK_LOCKED, or any future event type.
    - account_id: scope results to one paper account.
    - limit: 1 through 500.
    """
    normalized_event_type = (
        str(event_type).strip().upper()
        if event_type
        else None
    )

    events = get_recent_paper_trade_events(
        limit=limit,
        account_id=account_id,
        event_type=normalized_event_type,
    )

    return {
        "status": "ok",
        "count": len(events),
        "total": get_paper_trade_event_count(
            account_id=account_id,
            event_type=normalized_event_type,
        ),
        "filters": {
            "limit": limit,
            "event_type": normalized_event_type,
            "account_id": account_id,
        },
        "event_counts": get_trade_event_summary(
            account_id=account_id,
        ),
        "events": events,
    }


@router.get("/signals/{signal_uuid}")
def signal_detail(request: Request, signal_uuid: str):
    history = get_signal_history(signal_uuid)
    wallets_result = get_signal_wallets(signal_uuid, limit=12)

    if history.get("status") != "ok":
        default_decision = build_failed_decision(
            reason="Signal data was not found."
        )

        missing_signal = {
            "market_slug": "Signal Not Found",
            "outcome": "Unknown",
            "status": "NOT_FOUND",
            "confidence": 0,
            "pressure_score": 0,
            "conviction_score": 0,
            "wallet_count": 0,
            "side": "N/A",
            "avg_entry": 0,
            "total_size": 0,
            "condition_id": "",
            "decision": default_decision,
        }

        return templates.TemplateResponse(
            "signal_detail.html",
            {
                "request": request,
                "signal": missing_signal,
                "decision": default_decision,
                "execution": calculate_safe_execution(
                    signal=missing_signal,
                    decision=default_decision,
                ),
                "events": [],
                "signal_wallets": [],
            },
        )

    raw_signal = history.get("signal", {})

    if not isinstance(raw_signal, dict):
        raw_signal = {}

    signal_data = dict(raw_signal)
    signal_data["decision"] = calculate_safe_decision(signal_data)
    signal_data["execution"] = calculate_safe_execution(
        signal=signal_data,
        decision=signal_data["decision"],
    )

    return templates.TemplateResponse(
        "signal_detail.html",
        {
            "request": request,
            "signal": signal_data,
            "decision": signal_data["decision"],
            "execution": signal_data["execution"],
            "events": history.get("events", []),
            "signal_wallets": wallets_result.get("wallets", []),
        },
    )


@router.get("/wallets/{wallet_address}")
def wallet_detail(request: Request, wallet_address: str):
    profile = get_wallet_profile(wallet_address)
    performance = get_wallet_performance(wallet_address, limit=50)

    if not profile:
        wallet = {
            "wallet_address": wallet_address,
            "score": 0,
            "win_rate": 0,
            "roi": 0,
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "first_seen": "-",
            "last_seen": "-",
            "avg_price": 0,
            "avg_size": 0,
            "total_size": 0,
            "unique_markets": 0,
        }

        return templates.TemplateResponse(
            "wallet_detail.html",
            {
                "request": request,
                "wallet": wallet,
                "recent_trades": [],
                "favorite_markets": [],
                "signals": [],
                "performance": performance,
            },
        )

    return templates.TemplateResponse(
        "wallet_detail.html",
        {
            "request": request,
            "wallet": profile.get("wallet", {}),
            "recent_trades": profile.get("recent_trades", []),
            "favorite_markets": profile.get("favorite_markets", []),
            "signals": [],
            "performance": performance,
        },
    )


@router.get("/wallet-rankings")
def wallet_rankings(request: Request):
    wallets = get_top_wallets(limit=100)

    return templates.TemplateResponse(
        "wallet_rankings.html",
        {
            "request": request,
            "wallets": wallets,
        },
    )


@router.get("/decision-history")
def decision_history_page(request: Request):
    decisions = get_recent_decision_history(limit=100)
    total_decisions = get_decision_history_count()
    performance = get_decision_performance()

    return templates.TemplateResponse(
        "decision_history.html",
        {
            "request": request,
            "decisions": decisions,
            "total_decisions": total_decisions,
            "performance": performance,
        },
    )


@router.get("/api/decisions/performance")
def api_decision_performance():
    return get_decision_performance()


@router.get("/api/decisions/history")
def api_decision_history(limit: int = 100):
    safe_limit = max(1, min(limit, 500))
    decisions = get_recent_decision_history(limit=safe_limit)

    return {
        "count": len(decisions),
        "total": get_decision_history_count(),
        "decisions": decisions,
    }


@router.get("/api/opportunities")
def api_opportunities(limit: int = 10):
    safe_limit = max(1, min(limit, 50))

    live = get_live_signals(limit=100)

    signals_with_decisions = enrich_and_rank_signals(
        live.get("signals", [])
    )

    opportunities = get_qualified_opportunities(
        signals_with_decisions,
        limit=safe_limit,
    )

    from app.services.paper_trading_scheduler import (
        get_paper_trading_scheduler_status,
    )

    paper_trading_result = (
        get_paper_trading_scheduler_status()
    )

    paper_portfolio = get_paper_trading_dashboard()

    return {
        "count": len(opportunities),
        "paper_trading": paper_trading_result,
        "paper_portfolio": paper_portfolio,
        "qualification_rules": {
            "tiers": ["ELITE", "PRIME", "WATCH"],
            "maximum_entry_price": 0.92,
            "freshness_adjusted_by_market_duration": True,
        },
        "opportunities": opportunities,
    }


@router.get("/paper-portfolio")
def paper_portfolio_page(request: Request):
    from app.services.paper_trading_scheduler import (
    get_paper_trading_scheduler_status,
)

    cycle = get_paper_trading_scheduler_status()
    paper_portfolio = get_paper_trading_dashboard()

    paper_account = paper_portfolio.get("account") or {}
    paper_account_id = _safe_int(
        paper_account.get("id"),
        default=0,
    )

    trade_events = get_recent_paper_trade_events(
        limit=100,
        account_id=paper_account_id or None,
    )

    return templates.TemplateResponse(
        "paper_portfolio.html",
        {
            "request": request,
            "cycle": cycle,
            "paper_portfolio": paper_portfolio,
            "trade_events": trade_events,
            "trade_event_counts": get_trade_event_summary(
                account_id=paper_account_id or None,
            ),
        },
    )


@router.get("/api/paper-portfolio")
def api_paper_portfolio():
    from app.services.paper_trading_scheduler import (
        get_paper_trading_scheduler_status,
    )

    cycle = get_paper_trading_scheduler_status() 
    portfolio = get_paper_trading_dashboard()

    paper_account = portfolio.get("account") or {}
    paper_account_id = _safe_int(
        paper_account.get("id"),
        default=0,
    )

    return {
        "cycle": cycle,
        "portfolio": portfolio,
        "trade_events": get_recent_paper_trade_events(
            limit=100,
            account_id=paper_account_id or None,
        ),
        "trade_event_counts": get_trade_event_summary(
            account_id=paper_account_id or None,
        ),
    }


@router.get("/paper-analytics")
def paper_analytics_page(
    request: Request,
    limit: int = Query(default=500, ge=25, le=5000),
):
    analytics = get_paper_trading_analytics(limit=limit)
    return templates.TemplateResponse(
        "paper_analytics.html",
        {
            "request": request,
            "analytics": analytics,
            "limit": limit,
        },
    )


@router.get("/api/paper-analytics")
def api_paper_analytics(
    limit: int = Query(default=500, ge=25, le=5000),
):
    return get_paper_trading_analytics(limit=limit)




@router.get("/dna-evolution")
def dna_evolution_page(
    request: Request,
    limit: int = Query(default=750, ge=100, le=1000),
    train_pct: int = Query(default=70, ge=60, le=85),
    generations: int = Query(default=6, ge=2, le=12),
    population: int = Query(default=120, ge=40, le=300),
):
    evolution = evolve_strategy_dna(
        limit=limit,
        train_pct=train_pct,
        generations=generations,
        population=population,
    )
    return templates.TemplateResponse(
        "dna_evolution.html",
        {
            "request": request,
            "evolution": evolution,
            "history": get_evolution_history(limit=8),
            "limit": limit,
            "train_pct": train_pct,
            "generations": generations,
            "population": population,
        },
    )


@router.get("/api/dna-evolution")
def api_dna_evolution(
    limit: int = Query(default=750, ge=100, le=1000),
    train_pct: int = Query(default=70, ge=60, le=85),
    generations: int = Query(default=6, ge=2, le=12),
    population: int = Query(default=120, ge=40, le=300),
):
    return evolve_strategy_dna(
        limit=limit,
        train_pct=train_pct,
        generations=generations,
        population=population,
    )


@router.get("/regime-detection")
def regime_detection_page(
    request: Request,
    limit: int = Query(default=1000, ge=100, le=5000),
):
    regime = get_regime_dashboard(limit=limit)
    return templates.TemplateResponse(
        "regime_detection.html",
        {"request": request, "regime": regime, "limit": limit},
    )


@router.get("/api/regime-detection")
def api_regime_detection(
    limit: int = Query(default=1000, ge=100, le=5000),
):
    return get_regime_dashboard(limit=limit)


@router.get("/research-scientist")
def research_scientist_page(
    request: Request,
    limit: int = Query(default=1500, ge=100, le=10000),
):
    scientist = get_research_scientist_dashboard(limit=limit)
    return templates.TemplateResponse(
        "research_scientist.html",
        {"request": request, "scientist": scientist, "limit": limit},
    )


@router.get("/api/research-scientist")
def api_research_scientist(
    limit: int = Query(default=1500, ge=100, le=10000),
):
    return generate_research_report(limit=limit, save=True)


@router.get("/api/research-scientist/explain")
def api_research_scientist_explain(
    decision_score: float = Query(...),
    wallet_quality: float = Query(default=0),
    convergence_score: float = Query(default=0),
    pressure_score: float = Query(default=0),
    entry_price: float = Query(default=0.5),
    limit: int = Query(default=1000, ge=100, le=5000),
):
    return explain_decision(
        {
            "decision_score": decision_score,
            "wallet_quality": wallet_quality,
            "convergence_score": convergence_score,
            "pressure_score": pressure_score,
            "entry_price": entry_price,
        },
        limit=limit,
    )


@router.get("/strategy-replay")
def strategy_replay_page(
    request: Request,
    date: str | None = Query(default=None),
):
    replay = build_strategy_replay(date)
    return templates.TemplateResponse(
        "strategy_replay.html",
        {"request": request, "replay": replay},
    )


@router.get("/api/strategy-replay")
def api_strategy_replay(
    date: str | None = Query(default=None),
):
    return build_strategy_replay(date)


@router.get("/api/strategy-replay/dates")
def api_strategy_replay_dates(
    limit: int = Query(default=120, ge=1, le=366),
):
    return {"status": "ok", "timezone": "UTC", "dates": get_replay_dates(limit)}


@router.get("/portfolio-optimizer")
def portfolio_optimizer_page(
    request: Request,
    limit: int = Query(default=750, ge=100, le=1000),
    train_pct: int = Query(default=70, ge=60, le=85),
    message: str | None = Query(default=None),
):
    optimizer = optimize_portfolio_strategy(limit=limit, train_pct=train_pct)
    return templates.TemplateResponse(
        "portfolio_optimizer.html",
        {
            "request": request,
            "optimizer": optimizer,
            "limit": limit,
            "train_pct": train_pct,
            "message": message,
        },
    )


@router.get("/api/portfolio-optimizer")
def api_portfolio_optimizer(
    limit: int = Query(default=750, ge=100, le=1000),
    train_pct: int = Query(default=70, ge=60, le=85),
):
    return optimize_portfolio_strategy(limit=limit, train_pct=train_pct)


@router.post("/portfolio-optimizer/apply")
def portfolio_optimizer_apply(
    limit: int = Form(default=750),
    train_pct: int = Form(default=70),
    run_id: str = Form(default="manual"),
    recommendation_fingerprint: str = Form(default=""),
    minimum_decision_score: float = Form(...),
    minimum_wallet_quality: float = Form(...),
    minimum_convergence: float = Form(...),
    minimum_pressure: float = Form(...),
    maximum_entry_price: float = Form(...),
    minimum_opportunity_tier: str = Form(default="WATCH"),
    minimum_execution_readiness: float = Form(...),
    maximum_open_positions: int = Form(...),
    maximum_market_exposure_pct: float = Form(...),
    maximum_total_exposure_pct: float = Form(...),
):
    safe_limit = max(100, min(int(limit), 1000))
    safe_train_pct = max(60, min(int(train_pct), 85))

    # Re-run the walk-forward test server-side. Hidden form values cannot bypass
    # the out-of-sample gate, and stale recommendations cannot be applied.
    verified = optimize_portfolio_strategy(
        limit=safe_limit,
        train_pct=safe_train_pct,
    )
    submitted = {
        "minimum_decision_score": minimum_decision_score,
        "minimum_wallet_quality": minimum_wallet_quality,
        "minimum_convergence": minimum_convergence,
        "minimum_pressure": minimum_pressure,
        "maximum_entry_price": maximum_entry_price,
        "minimum_opportunity_tier": minimum_opportunity_tier,
    }
    recommended = verified.get("recommended_settings") or {}

    numeric_keys = {
        "minimum_decision_score",
        "minimum_wallet_quality",
        "minimum_convergence",
        "minimum_pressure",
        "maximum_entry_price",
    }
    settings_match = True
    for key, submitted_value in submitted.items():
        recommended_value = recommended.get(key)
        if key in numeric_keys:
            try:
                if abs(float(submitted_value) - float(recommended_value)) > 1e-6:
                    settings_match = False
                    break
            except (TypeError, ValueError):
                settings_match = False
                break
        elif str(submitted_value).upper() != str(recommended_value).upper():
            settings_match = False
            break

    current_fingerprint = str(verified.get("recommendation_fingerprint") or "")
    fingerprint_match = bool(
        recommendation_fingerprint
        and current_fingerprint
        and recommendation_fingerprint == current_fingerprint
    )

    if (
        not verified.get("apply_allowed")
        or not settings_match
        or not fingerprint_match
    ):
        return RedirectResponse(
            url=(
                f"/portfolio-optimizer?limit={safe_limit}&train_pct={safe_train_pct}"
                "&message=Apply%20blocked:%20walk-forward%20validation%20must%20pass%20and%20the%20recommendation%20must%20be%20current."
            ),
            status_code=303,
        )

    apply_paper_strategy_settings(
        {
            **submitted,
            "minimum_execution_readiness": minimum_execution_readiness,
            "maximum_open_positions": maximum_open_positions,
            "maximum_market_exposure_pct": maximum_market_exposure_pct,
            "maximum_total_exposure_pct": maximum_total_exposure_pct,
        },
        updated_by="walk_forward_portfolio_optimizer_ui",
        optimizer_run_id=verified.get("run_id") or run_id,
    )
    return RedirectResponse(
        url=(
            f"/portfolio-optimizer?limit={safe_limit}&train_pct={safe_train_pct}"
            "&message=Validated%20Strategy%20DNA%20applied%20to%20paper%20trading."
        ),
        status_code=303,
    )


@router.get("/strategy-optimizer")
def strategy_optimizer_page(
    request: Request,
    limit: int = Query(default=500, ge=100, le=1000),
    message: str | None = Query(default=None),
):
    optimizer = optimize_paper_strategy(limit=limit)
    return templates.TemplateResponse(
        "strategy_optimizer.html",
        {
            "request": request,
            "optimizer": optimizer,
            "limit": limit,
            "message": message,
            "active_settings": get_paper_strategy_settings(),
            "settings_history": get_paper_strategy_history(limit=10),
        },
    )


@router.get("/api/strategy-optimizer")
def api_strategy_optimizer(
    limit: int = Query(default=500, ge=100, le=1000),
):
    return optimize_paper_strategy(limit=limit)


@router.post("/strategy-optimizer/apply")
def strategy_optimizer_apply(
    limit: int = Form(default=500),
    run_id: str = Form(default="manual"),
    recommendation_fingerprint: str = Form(default=""),
    minimum_decision_score: float = Form(...),
    minimum_wallet_quality: float = Form(...),
    minimum_convergence: float = Form(...),
    minimum_pressure: float = Form(...),
    maximum_entry_price: float = Form(...),
    minimum_execution_readiness: float = Form(...),
    maximum_open_positions: int = Form(...),
    maximum_market_exposure_pct: float = Form(...),
    maximum_total_exposure_pct: float = Form(...),
):
    apply_paper_strategy_settings(
        {
            "minimum_decision_score": minimum_decision_score,
            "minimum_wallet_quality": minimum_wallet_quality,
            "minimum_convergence": minimum_convergence,
            "minimum_pressure": minimum_pressure,
            "maximum_entry_price": maximum_entry_price,
            "minimum_execution_readiness": minimum_execution_readiness,
            "maximum_open_positions": maximum_open_positions,
            "maximum_market_exposure_pct": maximum_market_exposure_pct,
            "maximum_total_exposure_pct": maximum_total_exposure_pct,
        },
        updated_by="optimizer_ui",
        optimizer_run_id=run_id,
    )
    safe_limit = max(100, min(int(limit), 1000))
    return RedirectResponse(
        url=(
            f"/strategy-optimizer?limit={safe_limit}"
            "&message=Paper%20strategy%20settings%20applied."
        ),
        status_code=303,
    )


@router.post("/strategy-optimizer/rollback")
def strategy_optimizer_rollback(limit: int = Form(default=500)):
    rollback_paper_strategy_settings()
    safe_limit = max(100, min(int(limit), 1000))
    return RedirectResponse(
        url=(
            f"/strategy-optimizer?limit={safe_limit}"
            "&message=Previous%20paper%20settings%20restored."
        ),
        status_code=303,
    )


@router.get("/api/paper-strategy-settings")
def api_paper_strategy_settings():
    return {
        "mode": "paper_only",
        "live_trading_enabled": False,
        "current": get_paper_strategy_settings(),
        "history": get_paper_strategy_history(limit=20),
    }


@router.get("/performance-lab")
def performance_lab_page(
    request: Request,
    minimum_group_size: int = 1,
):
    safe_minimum = max(1, min(int(minimum_group_size), 100))
    performance_lab = get_performance_lab(
        minimum_group_size=safe_minimum
    )

    return templates.TemplateResponse(
        "performance_lab.html",
        {
            "request": request,
            "performance_lab": performance_lab,
            "minimum_group_size": safe_minimum,
        },
    )


@router.get("/api/performance-lab")
def api_performance_lab(minimum_group_size: int = 1):
    safe_minimum = max(1, min(int(minimum_group_size), 100))

    return get_performance_lab(
        minimum_group_size=safe_minimum
    )


@router.get("/api/smart-money/activity")
def api_smart_money_activity():
    return get_recent_smart_money_activity(limit=25)