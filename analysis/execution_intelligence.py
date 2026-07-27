"""
Nexora Phase 6.1 — Execution Intelligence Foundation

Observation-only execution guidance built on top of the deterministic,
adaptive, and outcome-intelligence layers.

This module does not place trades and does not modify the underlying
Decision Engine action. It converts available evidence into:

- execution readiness
- position-size guidance
- risk-budget guidance
- suggested entry posture
- profit-target guidance
- stop-loss guidance
- time-exit guidance
- risk/reward estimates
- explicit safety blocks and explanations

Public API
----------
evaluate_execution_intelligence(
    signal,
    decision,
    outcome_intelligence=None,
    account_balance=None,
)

enrich_decision_with_execution_intelligence(
    signal,
    decision,
    account_balance=None,
)

get_execution_intelligence_health()
"""

from __future__ import annotations

from copy import deepcopy
from math import isfinite
from statistics import median
from typing import Any


PHASE = "6.1-execution-intelligence-foundation"
MODE = "observation_only"

DEFAULT_ACCOUNT_BALANCE = 1000.0

MIN_ACCOUNT_BALANCE = 25.0
MAX_ACCOUNT_RISK_PCT = 1.50
MAX_POSITION_PCT = 8.00
MIN_POSITION_DOLLARS = 1.00

MIN_ACTIONABLE_CONFIDENCE = 55.0
MIN_ACTIONABLE_RELIABILITY = 0.45
MIN_ACTIONABLE_MATCHES = 10
MIN_ACTIONABLE_EV_PCT = 0.0

BASE_STOP_LOSS_PCT = 20.0
MIN_STOP_LOSS_PCT = 8.0
MAX_STOP_LOSS_PCT = 35.0

BASE_TAKE_PROFIT_PCT = 15.0
MIN_TAKE_PROFIT_PCT = 8.0
MAX_TAKE_PROFIT_PCT = 40.0

DEFAULT_TIME_EXIT_MINUTES = 30.0
MIN_TIME_EXIT_MINUTES = 5.0
MAX_TIME_EXIT_MINUTES = 180.0

KELLY_FRACTION = 0.25
MAX_KELLY_RISK_PCT = 1.25


def _safe_float(
    *values: Any,
    default: float = 0.0,
) -> float:
    """
    Return the first argument that can be converted to a finite float.

    Examples:
        _safe_float(a, b, c)
        _safe_float(value, default=1.0)
    """
    if not values:
        return default

    for value in values:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue

        if isfinite(number):
            return number

    return default


def _safe_int(
    value: Any,
    default: int = 0,
) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp(
    value: float,
    lower: float,
    upper: float,
) -> float:
    return max(lower, min(upper, value))


def _normalize_text(value: Any) -> str:
    return str(value or "").strip().upper()


def _first_dict(*values: Any) -> dict:
    for value in values:
        if isinstance(value, dict):
            return value
    return {}


def _extract_outcome_intelligence(
    decision: dict,
    supplied_outcome: dict | None,
) -> dict:
    if isinstance(supplied_outcome, dict):
        return supplied_outcome

    nested = decision.get("outcome_intelligence")

    if isinstance(nested, dict):
        return nested

    adaptive = decision.get("adaptive")

    if isinstance(adaptive, dict):
        nested = adaptive.get("outcome_intelligence")

        if isinstance(nested, dict):
            return nested

    return {}


def _extract_market_category(
    signal: dict,
    outcome: dict,
) -> str:
    source_features = _first_dict(
        outcome.get("source_features")
    )
    explicit = (
        source_features.get("market_category")
        or signal.get("market_category")
        or signal.get("category")
        or signal.get("sport")
        or signal.get("league")
    )

    if explicit:
        return _normalize_text(explicit)

    slug = str(
        signal.get("market_slug")
        or signal.get("slug")
        or signal.get("market")
        or ""
    ).lower()

    rules = (
        ("CRYPTO", ("btc", "bitcoin", "eth", "ethereum", "sol", "xrp")),
        ("MLB", ("mlb-",)),
        ("NBA", ("nba-",)),
        ("WNBA", ("wnba-",)),
        ("NFL", ("nfl-",)),
        ("NHL", ("nhl-",)),
        ("TENNIS", ("atp-", "wta-")),
        ("UFC", ("ufc-",)),
        ("SOCCER", ("epl-", "ucl-", "soccer")),
        ("POLITICS", ("election", "president", "senate", "governor")),
    )

    for category, tokens in rules:
        if any(token in slug for token in tokens):
            return category

    return "OTHER"


def _extract_market_duration(
    signal: dict,
    outcome: dict,
) -> str:
    source_features = _first_dict(
        outcome.get("source_features")
    )
    explicit = (
        source_features.get("market_duration")
        or signal.get("market_duration")
        or signal.get("duration")
        or signal.get("timeframe")
    )

    if explicit:
        return _normalize_text(explicit)

    slug = str(
        signal.get("market_slug")
        or signal.get("slug")
        or signal.get("market")
        or ""
    ).lower()

    if "updown-5m" in slug or "-5m-" in slug:
        return "5M"
    if "updown-15m" in slug or "-15m-" in slug:
        return "15M"
    if "updown-1h" in slug or "-1h-" in slug:
        return "1H"

    return "EVENT"


def _extract_entry_price(
    signal: dict,
    outcome: dict,
) -> float:
    source_features = _first_dict(
        outcome.get("source_features")
    )

    value = _safe_float(
        source_features.get("entry_price"),
        default=-1.0,
    )

    if value < 0:
        for candidate in (
            signal.get("avg_entry"),
            signal.get("entry_price"),
            _first_dict(signal.get("opportunity")).get(
                "entry_price"
            ),
        ):
            value = _safe_float(candidate, default=-1.0)
            if value >= 0:
                break

    if value > 1.0 and value <= 100.0:
        value /= 100.0

    return _clamp(value, 0.0, 1.0)


def _extract_decision_score(decision: dict) -> float:
    return _clamp(
        _safe_float(
            decision.get("decision_score"),
            decision.get("score"),
        ),
        0.0,
        100.0,
    )


def _extract_adaptive_score(decision: dict) -> float:
    adaptive = _first_dict(decision.get("adaptive"))

    return _clamp(
        _safe_float(
            decision.get("adaptive_score"),
            adaptive.get("adaptive_score"),
            _extract_decision_score(decision),
        ),
        0.0,
        100.0,
    )


def _kelly_fraction(
    win_probability: float,
    average_win_pct: float,
    average_loss_pct: float,
) -> float:
    """
    Standard binary Kelly fraction using historical average win/loss
    magnitudes. Returned value is a bankroll fraction before Nexora's
    conservative quarter-Kelly and hard safety caps.
    """
    p = _clamp(win_probability, 0.0, 1.0)
    q = 1.0 - p

    win_multiple = abs(average_win_pct) / 100.0
    loss_multiple = abs(average_loss_pct) / 100.0

    if win_multiple <= 0 or loss_multiple <= 0:
        return 0.0

    b = win_multiple / loss_multiple

    if b <= 0:
        return 0.0

    raw = (b * p - q) / b
    return max(0.0, raw)


def _confidence_multiplier(
    confidence_score: float,
    reliability: float,
    category_reliability: float,
) -> float:
    confidence_component = _clamp(
        confidence_score / 100.0,
        0.0,
        1.0,
    )
    reliability_component = _clamp(
        reliability,
        0.0,
        1.0,
    )
    category_component = _clamp(
        category_reliability,
        0.0,
        1.0,
    )

    return _clamp(
        confidence_component * 0.40
        + reliability_component * 0.35
        + category_component * 0.25,
        0.0,
        1.0,
    )


def _entry_posture(
    entry_price: float,
    expected_value_pct: float,
    confidence_score: float,
    actionable: bool,
) -> str:
    if not actionable:
        return "NO ENTRY"

    if expected_value_pct <= 0:
        return "WAIT"

    if entry_price >= 0.92:
        return "WAIT FOR BETTER PRICE"

    if entry_price >= 0.85:
        return "SMALL ENTRY ONLY"

    if confidence_score >= 75 and entry_price <= 0.70:
        return "ENTER"

    if confidence_score >= 60:
        return "CAUTIOUS ENTRY"

    return "WAIT"


def _suggest_stop_loss(
    category: str,
    duration: str,
    average_loss_pct: float,
    reliability: float,
) -> float:
    stop = BASE_STOP_LOSS_PCT

    if category == "CRYPTO":
        if duration == "5M":
            stop = 16.0
        elif duration == "15M":
            stop = 18.0
        elif duration == "1H":
            stop = 22.0

    elif category in {
        "MLB",
        "NBA",
        "WNBA",
        "NFL",
        "NHL",
        "TENNIS",
        "UFC",
        "SOCCER",
    }:
        stop = 25.0

    historical_loss = abs(average_loss_pct)

    if reliability >= 0.60 and 0 < historical_loss < 100:
        stop = stop * 0.65 + historical_loss * 0.35

    return round(
        _clamp(
            stop,
            MIN_STOP_LOSS_PCT,
            MAX_STOP_LOSS_PCT,
        ),
        2,
    )


def _suggest_take_profit(
    category: str,
    duration: str,
    average_win_pct: float,
    reliability: float,
) -> float:
    target = BASE_TAKE_PROFIT_PCT

    if category == "CRYPTO":
        if duration == "5M":
            target = 15.0
        elif duration == "15M":
            target = 18.0
        elif duration == "1H":
            target = 22.0

    elif category in {
        "MLB",
        "NBA",
        "WNBA",
        "NFL",
        "NHL",
        "TENNIS",
        "UFC",
        "SOCCER",
    }:
        target = 20.0

    historical_win = abs(average_win_pct)

    if reliability >= 0.60 and historical_win > 0:
        target = target * 0.55 + historical_win * 0.45

    return round(
        _clamp(
            target,
            MIN_TAKE_PROFIT_PCT,
            MAX_TAKE_PROFIT_PCT,
        ),
        2,
    )


def _suggest_time_exit(
    duration: str,
    historical_median_hold: float | None,
) -> float:
    duration_defaults = {
        "5M": 12.0,
        "15M": 25.0,
        "1H": 75.0,
        "EVENT": 120.0,
    }

    baseline = duration_defaults.get(
        duration,
        DEFAULT_TIME_EXIT_MINUTES,
    )

    if (
        historical_median_hold is not None
        and historical_median_hold > 0
    ):
        baseline = median(
            [baseline, historical_median_hold]
        )

    return round(
        _clamp(
            baseline,
            MIN_TIME_EXIT_MINUTES,
            MAX_TIME_EXIT_MINUTES,
        ),
        1,
    )


def _execution_grade(
    actionable: bool,
    readiness_score: float,
    expected_value_pct: float,
) -> str:
    if not actionable:
        return "BLOCKED"

    if expected_value_pct <= 0:
        return "AVOID"

    if readiness_score >= 80:
        return "A"
    if readiness_score >= 70:
        return "B"
    if readiness_score >= 60:
        return "C"

    return "D"


def _build_safety_blocks(
    *,
    outcome_status: str,
    outcome_actionable: bool,
    historical_matches: int,
    confidence_score: float,
    reliability: float,
    category_reliability: float,
    expected_value_pct: float,
    entry_price: float,
) -> list[str]:
    blocks: list[str] = []

    if outcome_status != "OK":
        blocks.append(
            "Outcome Intelligence is unavailable."
        )

    if not outcome_actionable:
        blocks.append(
            "Outcome Intelligence does not have actionable historical evidence."
        )

    if historical_matches < MIN_ACTIONABLE_MATCHES:
        blocks.append(
            "Historical match count is below the execution minimum."
        )

    if confidence_score < MIN_ACTIONABLE_CONFIDENCE:
        blocks.append(
            "Outcome confidence is below the execution threshold."
        )

    if reliability < MIN_ACTIONABLE_RELIABILITY:
        blocks.append(
            "Outcome reliability is below the execution threshold."
        )

    if category_reliability < MIN_ACTIONABLE_RELIABILITY:
        blocks.append(
            "Category reliability is below the execution threshold."
        )

    if expected_value_pct <= MIN_ACTIONABLE_EV_PCT:
        blocks.append(
            "Expected value is not positive."
        )

    if entry_price >= 0.97:
        blocks.append(
            "Entry price offers extremely limited remaining upside."
        )

    return blocks


def evaluate_execution_intelligence(
    signal: dict,
    decision: dict,
    outcome_intelligence: dict | None = None,
    account_balance: float | None = None,
) -> dict:
    """
    Produce observation-only execution guidance for one live signal.

    The engine intentionally refuses to recommend real exposure when
    the underlying Outcome Intelligence evidence is weak, negative, or
    unavailable.
    """
    signal = signal if isinstance(signal, dict) else {}
    decision = decision if isinstance(decision, dict) else {}

    outcome = _extract_outcome_intelligence(
        decision,
        outcome_intelligence,
    )

    balance = _safe_float(
        account_balance,
        DEFAULT_ACCOUNT_BALANCE,
    )
    balance = max(balance, 0.0)

    outcome_status = _normalize_text(
        outcome.get("status")
    )
    outcome_actionable = bool(
        outcome.get("actionable")
    )

    historical_matches = _safe_int(
        outcome.get("historical_matches")
    )
    effective_sample_size = _safe_float(
        outcome.get("effective_sample_size")
    )
    estimated_win_rate = _clamp(
        _safe_float(
            outcome.get("estimated_win_rate")
        ),
        0.0,
        100.0,
    )
    expected_roi_pct = _safe_float(
        outcome.get("expected_roi_pct")
    )
    expected_value_pct = _safe_float(
        outcome.get("expected_value_pct")
    )
    confidence_score = _clamp(
        _safe_float(
            outcome.get("confidence_score")
        ),
        0.0,
        100.0,
    )
    reliability = _clamp(
        _safe_float(
            outcome.get("reliability_weight")
        ),
        0.0,
        1.0,
    )
    category_reliability = _clamp(
        _safe_float(
            outcome.get("category_reliability")
        ),
        0.0,
        1.0,
    )
    average_win_pct = _safe_float(
        outcome.get("average_win_pct")
    )
    average_loss_pct = _safe_float(
        outcome.get("average_loss_pct")
    )

    raw_hold = outcome.get("median_hold_minutes")
    historical_median_hold = (
        _safe_float(raw_hold)
        if raw_hold is not None
        else None
    )

    decision_score = _extract_decision_score(
        decision
    )
    adaptive_score = _extract_adaptive_score(
        decision
    )
    entry_price = _extract_entry_price(
        signal,
        outcome,
    )
    category = _extract_market_category(
        signal,
        outcome,
    )
    duration = _extract_market_duration(
        signal,
        outcome,
    )

    safety_blocks = _build_safety_blocks(
        outcome_status=outcome_status,
        outcome_actionable=outcome_actionable,
        historical_matches=historical_matches,
        confidence_score=confidence_score,
        reliability=reliability,
        category_reliability=category_reliability,
        expected_value_pct=expected_value_pct,
        entry_price=entry_price,
    )

    actionable = (
        not safety_blocks
        and balance >= MIN_ACCOUNT_BALANCE
    )

    if balance < MIN_ACCOUNT_BALANCE:
        safety_blocks.append(
            "Account balance is below the sizing minimum."
        )

    evidence_multiplier = _confidence_multiplier(
        confidence_score,
        reliability,
        category_reliability,
    )

    kelly_raw = _kelly_fraction(
        estimated_win_rate / 100.0,
        average_win_pct,
        average_loss_pct,
    )
    quarter_kelly = kelly_raw * KELLY_FRACTION

    kelly_risk_pct = _clamp(
        quarter_kelly * 100.0,
        0.0,
        MAX_KELLY_RISK_PCT,
    )

    edge_risk_pct = _clamp(
        max(expected_value_pct, 0.0) * 0.08,
        0.0,
        MAX_ACCOUNT_RISK_PCT,
    )

    base_risk_pct = min(
        MAX_ACCOUNT_RISK_PCT,
        max(kelly_risk_pct, edge_risk_pct),
    )
    recommended_risk_pct = (
        base_risk_pct * evidence_multiplier
        if actionable
        else 0.0
    )
    recommended_risk_pct = round(
        _clamp(
            recommended_risk_pct,
            0.0,
            MAX_ACCOUNT_RISK_PCT,
        ),
        3,
    )

    stop_loss_pct = _suggest_stop_loss(
        category,
        duration,
        average_loss_pct,
        reliability,
    )
    take_profit_pct = _suggest_take_profit(
        category,
        duration,
        average_win_pct,
        reliability,
    )
    time_exit_minutes = _suggest_time_exit(
        duration,
        historical_median_hold,
    )

    risk_dollars = (
        balance * recommended_risk_pct / 100.0
    )
    position_size = (
        risk_dollars / (stop_loss_pct / 100.0)
        if stop_loss_pct > 0
        else 0.0
    )
    position_cap = balance * MAX_POSITION_PCT / 100.0

    recommended_position_dollars = min(
        position_size,
        position_cap,
    )

    if (
        actionable
        and recommended_position_dollars
        < MIN_POSITION_DOLLARS
    ):
        recommended_position_dollars = 0.0
        actionable = False
        safety_blocks.append(
            "Calculated position size is below the minimum practical size."
        )

    recommended_position_dollars = round(
        max(recommended_position_dollars, 0.0),
        2,
    )
    recommended_position_pct = round(
        (
            recommended_position_dollars / balance * 100.0
            if balance > 0
            else 0.0
        ),
        3,
    )
    risk_dollars = round(
        (
            recommended_position_dollars
            * stop_loss_pct / 100.0
        ),
        2,
    )

    reward_dollars = round(
        recommended_position_dollars
        * take_profit_pct / 100.0,
        2,
    )
    risk_reward_ratio = round(
        (
            take_profit_pct / stop_loss_pct
            if stop_loss_pct > 0
            else 0.0
        ),
        3,
    )

    readiness_score = _clamp(
        adaptive_score * 0.20
        + confidence_score * 0.25
        + reliability * 100.0 * 0.20
        + category_reliability * 100.0 * 0.15
        + evidence_multiplier * 100.0 * 0.20,
        0.0,
        100.0,
    )

    if expected_value_pct <= 0:
        readiness_score *= 0.70

    if safety_blocks:
        readiness_score *= 0.55

    readiness_score = round(
        _clamp(readiness_score, 0.0, 100.0),
        2,
    )

    posture = _entry_posture(
        entry_price,
        expected_value_pct,
        confidence_score,
        actionable,
    )
    grade = _execution_grade(
        actionable,
        readiness_score,
        expected_value_pct,
    )

    explanation = [
        (
            f"Execution readiness is {readiness_score:.1f}/100 "
            f"with grade {grade}."
        ),
        (
            f"Outcome Intelligence estimates a "
            f"{estimated_win_rate:.1f}% win rate, "
            f"{expected_roi_pct:+.1f}% ROI, and "
            f"{expected_value_pct:+.1f}% expected value."
        ),
        (
            f"Evidence uses {historical_matches} matches with "
            f"{reliability * 100:.0f}% outcome reliability and "
            f"{category_reliability * 100:.0f}% category reliability."
        ),
        (
            f"Suggested posture is {posture}; risk budget is "
            f"{recommended_risk_pct:.3f}% of account balance."
        ),
        (
            f"Suggested execution plan uses a "
            f"{stop_loss_pct:.1f}% stop, "
            f"{take_profit_pct:.1f}% target, and "
            f"{time_exit_minutes:.0f}-minute time exit."
        ),
        (
            "Phase 6.1 is observation only and never places, sizes, "
            "or modifies a live trade automatically."
        ),
    ]

    if safety_blocks:
        explanation.append(
            "Execution is blocked because: "
            + " ".join(safety_blocks)
        )

    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "actionable": actionable,
        "execution_grade": grade,
        "execution_readiness_score": readiness_score,
        "entry_posture": posture,
        "account_balance": round(balance, 2),
        "recommended_risk_pct": recommended_risk_pct,
        "recommended_risk_dollars": risk_dollars,
        "recommended_position_pct": recommended_position_pct,
        "recommended_position_dollars": (
            recommended_position_dollars
        ),
        "suggested_stop_loss_pct": stop_loss_pct,
        "suggested_take_profit_pct": take_profit_pct,
        "suggested_time_exit_minutes": time_exit_minutes,
        "risk_reward_ratio": risk_reward_ratio,
        "estimated_reward_dollars": reward_dollars,
        "kelly_raw_fraction": round(kelly_raw, 5),
        "quarter_kelly_pct": round(
            quarter_kelly * 100.0,
            3,
        ),
        "evidence_multiplier": round(
            evidence_multiplier,
            3,
        ),
        "safety_blocks": safety_blocks,
        "source_evidence": {
            "decision_score": decision_score,
            "adaptive_score": adaptive_score,
            "estimated_win_rate": estimated_win_rate,
            "expected_roi_pct": expected_roi_pct,
            "expected_value_pct": expected_value_pct,
            "confidence_score": confidence_score,
            "outcome_reliability": reliability,
            "category_reliability": category_reliability,
            "historical_matches": historical_matches,
            "effective_sample_size": effective_sample_size,
            "average_win_pct": average_win_pct,
            "average_loss_pct": average_loss_pct,
            "entry_price": entry_price,
            "market_category": category,
            "market_duration": duration,
        },
        "explanation": explanation,
        "action_changed": False,
    }


def enrich_decision_with_execution_intelligence(
    signal: dict,
    decision: dict,
    account_balance: float | None = None,
) -> dict:
    """
    Return a copy of the decision enriched with execution guidance.

    Existing deterministic, adaptive, and outcome fields are preserved.
    """
    signal = signal if isinstance(signal, dict) else {}
    decision = decision if isinstance(decision, dict) else {}

    enriched = deepcopy(decision)

    try:
        execution = evaluate_execution_intelligence(
            signal=signal,
            decision=enriched,
            account_balance=account_balance,
        )

        enriched["execution_intelligence"] = execution
        enriched["execution_readiness_score"] = execution.get(
            "execution_readiness_score",
            0.0,
        )
        enriched["execution_grade"] = execution.get(
            "execution_grade",
            "BLOCKED",
        )
        enriched["execution_posture"] = execution.get(
            "entry_posture",
            "NO ENTRY",
        )
        enriched["recommended_position_dollars"] = execution.get(
            "recommended_position_dollars",
            0.0,
        )
        enriched["recommended_risk_pct"] = execution.get(
            "recommended_risk_pct",
            0.0,
        )
        enriched["execution_action_changed"] = False

    except Exception as exc:
        enriched["execution_error"] = str(exc)
        enriched["execution_intelligence"] = {
            "status": "error",
            "mode": MODE,
            "phase": PHASE,
            "actionable": False,
            "execution_grade": "BLOCKED",
            "execution_readiness_score": 0.0,
            "entry_posture": "NO ENTRY",
            "recommended_risk_pct": 0.0,
            "recommended_risk_dollars": 0.0,
            "recommended_position_pct": 0.0,
            "recommended_position_dollars": 0.0,
            "suggested_stop_loss_pct": 0.0,
            "suggested_take_profit_pct": 0.0,
            "suggested_time_exit_minutes": 0.0,
            "risk_reward_ratio": 0.0,
            "safety_blocks": [
                "Execution Intelligence was unavailable."
            ],
            "explanation": [
                (
                    "Execution Intelligence failed safely and preserved "
                    "the deterministic, adaptive, and outcome data."
                )
            ],
            "error": str(exc),
            "action_changed": False,
        }
        enriched["execution_readiness_score"] = 0.0
        enriched["execution_grade"] = "BLOCKED"
        enriched["execution_posture"] = "NO ENTRY"
        enriched["recommended_position_dollars"] = 0.0
        enriched["recommended_risk_pct"] = 0.0
        enriched["execution_action_changed"] = False

    return enriched


def get_execution_intelligence_health() -> dict:
    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "default_account_balance": DEFAULT_ACCOUNT_BALANCE,
        "minimum_account_balance": MIN_ACCOUNT_BALANCE,
        "maximum_account_risk_pct": MAX_ACCOUNT_RISK_PCT,
        "maximum_position_pct": MAX_POSITION_PCT,
        "minimum_actionable_confidence": (
            MIN_ACTIONABLE_CONFIDENCE
        ),
        "minimum_actionable_reliability": (
            MIN_ACTIONABLE_RELIABILITY
        ),
        "minimum_actionable_matches": (
            MIN_ACTIONABLE_MATCHES
        ),
        "minimum_actionable_expected_value_pct": (
            MIN_ACTIONABLE_EV_PCT
        ),
        "kelly_fraction": KELLY_FRACTION,
        "maximum_kelly_risk_pct": MAX_KELLY_RISK_PCT,
        "observation_only": True,
        "live_trading_enabled": False,
    }