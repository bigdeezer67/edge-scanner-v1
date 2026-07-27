from __future__ import annotations

from time import time
from typing import Any

from app.services.paper_strategy_settings import get_paper_strategy_settings


# ---------------------------------------------------------------------
# NEXORA OPPORTUNITY FEED V2
#
# The feed now ranks valid signals instead of requiring every signal to
# clear a second decision-engine-style gate.
#
# Tradable tiers:
#   ELITE, PRIME, WATCH
#
# Research / tracking tiers:
#   OBSERVE, MONITOR
# ---------------------------------------------------------------------

TRADABLE_TIERS = {"ELITE", "PRIME", "WATCH"}
TRACKING_TIERS = {"OBSERVE", "MONITOR"}

TIER_PRIORITY = {
    "ELITE": 5,
    "PRIME": 4,
    "WATCH": 3,
    "OBSERVE": 2,
    "MONITOR": 1,
}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _clamp(value: float, minimum: float = 0.0, maximum: float = 100.0) -> float:
    return max(minimum, min(maximum, value))


def _get_signal_age_seconds(signal: dict) -> int:
    now = int(time())
    timestamp = _safe_int(
        signal.get("updated_at") or signal.get("created_at"),
        default=now,
    )
    return max(0, now - timestamp)


def _get_max_signal_age(signal: dict) -> int:
    market_slug = str(signal.get("market_slug") or "").lower()

    if "updown-5m" in market_slug:
        return 10 * 60
    if "updown-15m" in market_slug:
        return 30 * 60
    if "updown-1h" in market_slug:
        return 2 * 60 * 60

    return 24 * 60 * 60


def _calculate_remaining_upside(entry_price: float) -> float:
    if entry_price <= 0 or entry_price >= 1:
        return 0.0
    return round(((1.0 - entry_price) / entry_price) * 100, 2)


def _freshness_score(signal_age: int, max_age: int) -> float:
    if max_age <= 0:
        return 0.0
    age_ratio = signal_age / max_age
    return round(_clamp(100.0 * (1.0 - age_ratio)), 2)


def _entry_safety_score(entry_price: float) -> float:
    """
    Price-aware safety score.

    This is intentionally separate from the Decision Engine's entry_value
    so very late entries cannot be rescued by other strong components.
    """
    if entry_price <= 0 or entry_price >= 1:
        return 0.0
    if entry_price >= 0.92:
        return 0.0
    if entry_price >= 0.85:
        return 35.0
    if entry_price >= 0.78:
        return 55.0
    if entry_price >= 0.70:
        return 72.0
    if entry_price >= 0.60:
        return 86.0
    return 100.0


def _calculate_opportunity_score(
    *,
    decision_score: float,
    confidence: float,
    wallet_quality: float,
    convergence: float,
    pressure: float,
    entry_value: float,
    opposition: float,
    freshness: float,
    execution_readiness: float,
    entry_safety: float,
) -> float:
    """
    Rank how attractive the signal is right now.

    Decision quality still carries the largest weight, but a signal can
    remain visible even when the Decision Engine labels it AVOID.
    """
    score = (
        _clamp(decision_score) * 0.30
        + _clamp(confidence) * 0.12
        + _clamp(wallet_quality) * 0.11
        + _clamp(convergence) * 0.12
        + _clamp(pressure) * 0.10
        + _clamp(entry_value) * 0.08
        + _clamp(opposition) * 0.05
        + _clamp(freshness) * 0.05
        + _clamp(execution_readiness) * 0.03
        + _clamp(entry_safety) * 0.04
    )
    return round(_clamp(score), 2)


def _get_opportunity_tier(score: float) -> str:
    # Calibrated to create a usable paper-trading sample without allowing
    # weak signals to receive large paper allocations.
    if score >= 78:
        return "ELITE"
    if score >= 68:
        return "PRIME"
    if score >= 58:
        return "WATCH"
    if score >= 48:
        return "OBSERVE"
    return "MONITOR"


def _paper_trade_eligibility(
    *,
    tier: str,
    opportunity_score: float,
    decision_score: float,
    wallet_quality: float,
    convergence: float,
    pressure: float,
    entry_price: float,
    signal_age: int,
    max_age: int,
    wallet_count: int,
    execution_readiness: float,
) -> tuple[bool, str]:
    settings = get_paper_strategy_settings()
    if tier not in TRADABLE_TIERS:
        return False, f"{tier} is tracking-only."

    minimum_tier = str(settings.get("minimum_opportunity_tier") or "WATCH").upper()
    tier_rank = {"WATCH": 1, "PRIME": 2, "ELITE": 3}
    if tier_rank.get(tier, 0) < tier_rank.get(minimum_tier, 1):
        return False, f"{tier} is below the active paper minimum tier of {minimum_tier}."

    maximum_entry_price = _safe_float(
        settings.get("maximum_entry_price"),
        default=0.92,
    )
    if entry_price <= 0 or entry_price > maximum_entry_price:
        return False, (
            "Entry price exceeds the active paper maximum "
            f"of {maximum_entry_price:.3f}."
        )

    threshold_checks = (
        (decision_score, settings.get("minimum_decision_score"), "decision score"),
        (wallet_quality, settings.get("minimum_wallet_quality"), "wallet quality"),
        (convergence, settings.get("minimum_convergence"), "convergence"),
        (pressure, settings.get("minimum_pressure"), "pressure"),
    )
    for actual, required, label in threshold_checks:
        required_value = _safe_float(required)
        if actual < required_value:
            return False, (
                f"{label.title()} {actual:.1f} is below the active "
                f"paper minimum of {required_value:.1f}."
            )

    if signal_age > max_age:
        return False, "Signal is outside its freshness window."

    minimum_wallets = {
        "ELITE": 3,
        "PRIME": 2,
        "WATCH": 1,
    }[tier]
    if wallet_count < minimum_wallets:
        return False, f"{tier} requires at least {minimum_wallets} participating wallet(s)."

    minimum_score = {
        "ELITE": 78.0,
        "PRIME": 68.0,
        "WATCH": 58.0,
    }[tier]
    if opportunity_score < minimum_score:
        return False, f"{tier} opportunity score is below {minimum_score:.0f}."

    # Execution readiness is used as a warning-level guard rather than the
    # old universal 60-point wall.
    tier_readiness = {
        "ELITE": 40.0,
        "PRIME": 30.0,
        "WATCH": 20.0,
    }[tier]
    minimum_readiness = max(
        tier_readiness,
        _safe_float(settings.get("minimum_execution_readiness")),
    )
    if execution_readiness < minimum_readiness:
        return False, (
            f"{tier} execution readiness is below "
            f"{minimum_readiness:.0f}."
        )

    return True, "Eligible for paper-trading calibration."


def _new_diagnostics() -> dict[str, int]:
    return {
        "signals_received": 0,
        "malformed_signal": 0,
        "malformed_decision": 0,
        "inactive": 0,
        "missing_entry": 0,
        "late_entry": 0,
        "stale": 0,
        "ranked": 0,
        "tradable": 0,
        "track_only": 0,
        "decision_avoid_ranked": 0,
        "elite": 0,
        "prime": 0,
        "watch": 0,
        "observe": 0,
        "monitor": 0,
    }


def _print_diagnostics(diagnostics: dict[str, int]) -> None:
    print("")
    print("=" * 62)
    print("NEXORA OPPORTUNITY FEED V2 DIAGNOSTICS")
    print("=" * 62)
    print(f"Signals received.............. {diagnostics['signals_received']}")
    print(f"Malformed signals............. {diagnostics['malformed_signal']}")
    print(f"Malformed decisions........... {diagnostics['malformed_decision']}")
    print(f"Inactive/resolved............. {diagnostics['inactive']}")
    print(f"Missing entry price........... {diagnostics['missing_entry']}")
    print(f"Entry price too late.......... {diagnostics['late_entry']}")
    print(f"Outside freshness window...... {diagnostics['stale']}")
    print(f"Decision AVOID but ranked..... {diagnostics['decision_avoid_ranked']}")
    print(f"Ranked total.................. {diagnostics['ranked']}")
    print(f"Paper-tradable................ {diagnostics['tradable']}")
    print(f"Tracking only................. {diagnostics['track_only']}")
    print(
        "ELITE / PRIME / WATCH........ "
        f"{diagnostics['elite']} / {diagnostics['prime']} / {diagnostics['watch']}"
    )
    print(
        "OBSERVE / MONITOR............. "
        f"{diagnostics['observe']} / {diagnostics['monitor']}"
    )
    print("=" * 62)


def get_qualified_opportunities(
    signals: list[dict],
    limit: int = 50,
    *,
    print_diagnostics: bool = False,
) -> list[dict]:
    """
    Rank every valid active signal.

    The function name is preserved for compatibility with the scheduler and
    dashboard. The returned list now includes tradable and tracking-only
    opportunities. Downstream execution must honor paper_trade_eligible.
    """
    opportunities: list[dict] = []
    diagnostics = _new_diagnostics()
    diagnostics["signals_received"] = len(signals)

    for signal in signals:
        if not isinstance(signal, dict):
            diagnostics["malformed_signal"] += 1
            continue

        decision = signal.get("decision", {})
        execution = signal.get("execution", {})

        if not isinstance(decision, dict):
            diagnostics["malformed_decision"] += 1
            continue
        if not isinstance(execution, dict):
            execution = {}

        components = decision.get("components", {})
        if not isinstance(components, dict):
            components = {}

        score = _safe_float(decision.get("decision_score") or decision.get("score"))
        confidence = _safe_float(components.get("confidence"))
        wallet_quality = _safe_float(components.get("wallet_quality"))
        convergence = _safe_float(components.get("convergence"))
        pressure = _safe_float(components.get("pressure"))
        opposition = _safe_float(components.get("opposition"), default=100.0)
        entry_value = _safe_float(components.get("entry_value"))
        wallet_count = _safe_int(signal.get("wallet_count"))
        entry_price = _safe_float(signal.get("avg_entry"))
        status = str(signal.get("status") or "").upper()
        original_action = str(decision.get("action") or "").upper()
        signal_age = _get_signal_age_seconds(signal)
        max_age = _get_max_signal_age(signal)
        execution_readiness = _safe_float(
            execution.get("execution_readiness_score")
        )

        if status in {"RESOLVED", "CLOSED", "EXPIRED", "WON", "LOST"}:
            diagnostics["inactive"] += 1
            continue
        if entry_price <= 0:
            diagnostics["missing_entry"] += 1
            continue
        active_settings = get_paper_strategy_settings()
        if entry_price > _safe_float(
            active_settings.get("maximum_entry_price"),
            default=0.92,
        ):
            diagnostics["late_entry"] += 1
            continue
        if signal_age > max_age:
            diagnostics["stale"] += 1
            continue

        freshness = _freshness_score(signal_age, max_age)
        entry_safety = _entry_safety_score(entry_price)
        opportunity_score = _calculate_opportunity_score(
            decision_score=score,
            confidence=confidence,
            wallet_quality=wallet_quality,
            convergence=convergence,
            pressure=pressure,
            entry_value=entry_value,
            opposition=opposition,
            freshness=freshness,
            execution_readiness=execution_readiness,
            entry_safety=entry_safety,
        )
        tier = _get_opportunity_tier(opportunity_score)

        paper_trade_eligible, eligibility_reason = _paper_trade_eligibility(
            tier=tier,
            opportunity_score=opportunity_score,
            decision_score=score,
            wallet_quality=wallet_quality,
            convergence=convergence,
            pressure=pressure,
            entry_price=entry_price,
            signal_age=signal_age,
            max_age=max_age,
            wallet_count=wallet_count,
            execution_readiness=execution_readiness,
        )

        adaptive = decision.get("adaptive", {})
        outcome_intelligence = decision.get("outcome_intelligence", {})
        if not isinstance(adaptive, dict):
            adaptive = {}
        if not isinstance(outcome_intelligence, dict):
            outcome_intelligence = {}

        opportunity = dict(signal)
        opportunity["opportunity"] = {
            "tier": tier,
            "score": opportunity_score,
            "opportunity_score": opportunity_score,
            "decision_score": round(score, 1),
            "recommended_outcome": decision.get("side"),
            "original_action": decision.get("action"),
            "action": decision.get("action"),
            "confidence_label": decision.get("confidence"),
            "entry_price": round(entry_price, 4),
            "entry_value": round(entry_value, 1),
            "remaining_upside_pct": _calculate_remaining_upside(entry_price),
            "wallet_count": wallet_count,
            "wallet_quality": round(wallet_quality, 1),
            "convergence": round(convergence, 1),
            "pressure": round(pressure, 1),
            "opposition_safety": round(opposition, 1),
            "freshness_score": freshness,
            "entry_safety_score": entry_safety,
            "age_seconds": signal_age,
            "freshness_limit_seconds": max_age,
            "paper_trade_eligible": paper_trade_eligible,
            "paper_trade_reason": eligibility_reason,
            "tracking_only": not paper_trade_eligible,
            "calibration_mode": True,
            "reasons": decision.get("reasons", []),
            "adaptive_score": round(
                _safe_float(decision.get("adaptive_score"), default=score),
                2,
            ),
            "adaptive_adjustment": round(
                _safe_float(decision.get("adaptive_adjustment")),
                2,
            ),
            "adaptive_grade": decision.get("adaptive_grade") or decision.get("grade"),
            "adaptive_bias": decision.get("adaptive_bias") or "NEUTRAL",
            "adaptive_reliability": round(
                _safe_float(adaptive.get("reliability_multiplier")),
                3,
            ),
            "adaptive_mode": adaptive.get("mode", "unavailable"),
            "estimated_win_rate": round(
                _safe_float(decision.get("estimated_win_rate")),
                2,
            ),
            "expected_roi_pct": round(
                _safe_float(decision.get("expected_roi_pct")),
                2,
            ),
            "expected_value_pct": round(
                _safe_float(decision.get("expected_value_pct")),
                2,
            ),
            "outcome_confidence_score": round(
                _safe_float(decision.get("outcome_confidence_score")),
                1,
            ),
            "outcome_confidence_level": outcome_intelligence.get(
                "confidence_level",
                "INSUFFICIENT",
            ),
            "historical_matches": _safe_int(
                outcome_intelligence.get("historical_matches")
            ),
            "win_rate_confidence_low": round(
                _safe_float(outcome_intelligence.get("win_rate_confidence_low")),
                2,
            ),
            "win_rate_confidence_high": round(
                _safe_float(outcome_intelligence.get("win_rate_confidence_high")),
                2,
            ),
            "median_hold_minutes": outcome_intelligence.get("median_hold_minutes"),
            "profit_factor": round(
                _safe_float(outcome_intelligence.get("profit_factor")),
                2,
            ),
            "outcome_mode": outcome_intelligence.get("mode", "unavailable"),
            "execution_grade": execution.get("execution_grade", "BLOCKED"),
            "execution_readiness_score": round(execution_readiness, 2),
            "execution_posture": execution.get("entry_posture", "NO ENTRY"),
            "execution_actionable": bool(execution.get("actionable")),
            "recommended_risk_pct": round(
                _safe_float(execution.get("recommended_risk_pct")),
                3,
            ),
            "recommended_risk_dollars": round(
                _safe_float(execution.get("recommended_risk_dollars")),
                2,
            ),
            "recommended_position_pct": round(
                _safe_float(execution.get("recommended_position_pct")),
                3,
            ),
            "recommended_position_dollars": round(
                _safe_float(execution.get("recommended_position_dollars")),
                2,
            ),
            "suggested_stop_loss_pct": round(
                _safe_float(execution.get("suggested_stop_loss_pct")),
                2,
            ),
            "suggested_take_profit_pct": round(
                _safe_float(execution.get("suggested_take_profit_pct")),
                2,
            ),
            "suggested_time_exit_minutes": round(
                _safe_float(execution.get("suggested_time_exit_minutes")),
                1,
            ),
            "risk_reward_ratio": round(
                _safe_float(execution.get("risk_reward_ratio")),
                3,
            ),
            "execution_safety_blocks": execution.get("safety_blocks", []),
            "execution_mode": execution.get("mode", "unavailable"),
        }

        opportunities.append(opportunity)
        diagnostics["ranked"] += 1
        diagnostics[tier.lower()] += 1

        if original_action == "AVOID":
            diagnostics["decision_avoid_ranked"] += 1

        if paper_trade_eligible:
            diagnostics["tradable"] += 1
        else:
            diagnostics["track_only"] += 1

    opportunities.sort(
        key=lambda item: (
            bool(item["opportunity"].get("paper_trade_eligible")),
            TIER_PRIORITY.get(item["opportunity"]["tier"], 0),
            item["opportunity"]["score"],
            item["opportunity"]["entry_value"],
        ),
        reverse=True,
    )

    safe_limit = max(1, min(int(limit), 250))
    if print_diagnostics:
        _print_diagnostics(diagnostics)

    return opportunities[:safe_limit]