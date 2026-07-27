"""
Nexora Phase 7.3.5 — Trade Orchestrator Calibration & Throughput

Purpose
-------
Centralize the final decision that determines whether an analyzed signal may
proceed to a paper-order or future live-order adapter.

Phase 7.3.5 changes:
- widens the paper-calibration signal window to 420 seconds;
- introduces FRESH / AGING / LATE / EXPIRED freshness tiers;
- lowers the temporary adaptive-score floor to 58.0;
- accepts valid named market outcomes in addition to YES/NO/UP/DOWN;
- centralizes entry-action authorization;
- keeps WAIT/WATCH/HOLD decisions non-actionable;
- preserves paper-only and live-trading-disabled safety.

This module does not place trades, mutate positions, or write to the database.
It is intentionally execution-target agnostic and observation/paper safe.

Expected signal shape
---------------------
signal = {
    ...,
    "decision": {...},
    "execution": {...},
    "opportunity": {...},
}

The orchestrator returns one canonical result:

    APPROVE
    WAIT
    REJECT
    BLOCK

Downstream engines should only execute an order when:

    result["approved"] is True
    result["orchestration_action"] == "APPROVE"
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from math import isfinite
from typing import Any, Iterable


PHASE = "8.2-paper-wait-override"
MODE = "paper_only"

DEFAULT_MINIMUM_DECISION_SCORE = 62.0
DEFAULT_MINIMUM_ADAPTIVE_SCORE = 58.0
DEFAULT_MINIMUM_EXECUTION_READINESS = 60.0
DEFAULT_MINIMUM_EXPECTED_VALUE_PCT = 0.0
DEFAULT_MAXIMUM_ENTRY_PRICE = 0.92

DEFAULT_FRESH_SIGNAL_AGE_SECONDS = 120
DEFAULT_AGING_SIGNAL_AGE_SECONDS = 300
DEFAULT_MAXIMUM_SIGNAL_AGE_SECONDS = 420

DEFAULT_MAXIMUM_OPEN_POSITIONS = 5
DEFAULT_MAXIMUM_MARKET_EXPOSURE_PCT = 15.0
DEFAULT_MAXIMUM_TOTAL_EXPOSURE_PCT = 40.0

MAXIMUM_OUTCOME_LENGTH = 150

ALLOWED_ACTION_PREFIXES = (
    "BUY",
    "STRONG BUY",
    "ENTER",
    "APPROVE",
)

WAIT_ACTION_PREFIXES = (
    "WAIT",
    "WATCH",
    "HOLD",
)

BLOCKED_ACTION_PREFIXES = (
    "AVOID",
    "BLOCK",
    "REJECT",
)

CANONICAL_OUTCOMES = {
    "YES",
    "NO",
    "UP",
    "DOWN",
}


@dataclass(frozen=True)
class OrchestratorConfig:
    paper_only: bool = True
    live_trading_enabled: bool = False
    kill_switch_enabled: bool = False

    minimum_decision_score: float = DEFAULT_MINIMUM_DECISION_SCORE
    minimum_adaptive_score: float = DEFAULT_MINIMUM_ADAPTIVE_SCORE
    minimum_execution_readiness: float = (
        DEFAULT_MINIMUM_EXECUTION_READINESS
    )
    minimum_expected_value_pct: float = (
        DEFAULT_MINIMUM_EXPECTED_VALUE_PCT
    )

    maximum_entry_price: float = DEFAULT_MAXIMUM_ENTRY_PRICE

    fresh_signal_age_seconds: int = (
        DEFAULT_FRESH_SIGNAL_AGE_SECONDS
    )
    aging_signal_age_seconds: int = (
        DEFAULT_AGING_SIGNAL_AGE_SECONDS
    )
    maximum_signal_age_seconds: int = (
        DEFAULT_MAXIMUM_SIGNAL_AGE_SECONDS
    )

    maximum_open_positions: int = DEFAULT_MAXIMUM_OPEN_POSITIONS
    maximum_market_exposure_pct: float = (
        DEFAULT_MAXIMUM_MARKET_EXPOSURE_PCT
    )
    maximum_total_exposure_pct: float = (
        DEFAULT_MAXIMUM_TOTAL_EXPOSURE_PCT
    )


@dataclass(frozen=True)
class PortfolioContext:
    account_balance: float = 0.0
    open_position_count: int = 0
    total_open_exposure_dollars: float = 0.0
    market_open_exposure_dollars: float = 0.0

    duplicate_signal_exists: bool = False
    market_position_exists: bool = False


def _safe_float(
    *values: Any,
    default: float = 0.0,
) -> float:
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
    *values: Any,
    default: int = 0,
) -> int:
    for value in values:
        if value is None:
            continue

        try:
            return int(float(value))
        except (TypeError, ValueError):
            continue

    return default


def _safe_bool(
    value: Any,
    default: bool = False,
) -> bool:
    if isinstance(value, bool):
        return value

    if value is None:
        return default

    normalized = str(value).strip().lower()

    if normalized in {"1", "true", "yes", "y", "on"}:
        return True

    if normalized in {"0", "false", "no", "n", "off"}:
        return False

    return default


def _normalize_text(value: Any) -> str:
    if value is None:
        return ""

    return str(value).strip().upper()


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _normalize_reasons(values: Any) -> list[str]:
    if not isinstance(values, Iterable) or isinstance(
        values,
        (str, bytes, dict),
    ):
        return []

    reasons: list[str] = []

    for value in values:
        text = str(value or "").strip()

        if text and text not in reasons:
            reasons.append(text)

    return reasons


def _extract_signal_timestamp(signal: dict) -> int | None:
    candidates = (
        signal.get("signal_created_at"),
        signal.get("created_at"),
        signal.get("timestamp"),
        signal.get("detected_at"),
        signal.get("event_time"),
    )

    for value in candidates:
        timestamp = _safe_int(value, default=0)

        if timestamp <= 0:
            continue

        if timestamp > 10_000_000_000:
            timestamp = int(timestamp / 1000)

        return timestamp

    return None


def _extract_signal_age_seconds(
    signal: dict,
    *,
    now: int,
) -> float | None:
    direct_age = _safe_float(
        signal.get("signal_age_seconds"),
        _as_dict(signal.get("opportunity")).get(
            "signal_age_seconds"
        ),
        default=-1.0,
    )

    if direct_age >= 0:
        return direct_age

    timestamp = _extract_signal_timestamp(signal)

    if timestamp is None:
        return None

    return max(0.0, float(now - timestamp))


def _classify_signal_freshness(
    signal_age_seconds: float | None,
    *,
    config: OrchestratorConfig,
) -> str:
    if signal_age_seconds is None:
        return "UNKNOWN"

    if signal_age_seconds <= config.fresh_signal_age_seconds:
        return "FRESH"

    if signal_age_seconds <= config.aging_signal_age_seconds:
        return "AGING"

    if signal_age_seconds <= config.maximum_signal_age_seconds:
        return "LATE"

    return "EXPIRED"


def _extract_recommended_outcome(signal: dict) -> str:
    opportunity = _as_dict(signal.get("opportunity"))
    decision = _as_dict(signal.get("decision"))

    return _normalize_text(
        opportunity.get("recommended_outcome")
        or signal.get("outcome")
        or decision.get("side")
        or signal.get("side")
    )


def is_supported_outcome(outcome: Any) -> bool:
    """
    Accept canonical binary/directional outcomes and named market outcomes.

    The market adapter remains responsible for verifying that the named outcome
    actually exists in the target market. The orchestrator only validates that
    the value is present, reasonably sized, and safe to carry downstream.
    """
    normalized = str(outcome or "").strip()

    if not normalized:
        return False

    if len(normalized) > MAXIMUM_OUTCOME_LENGTH:
        return False

    return True


def _extract_entry_price(signal: dict) -> float:
    opportunity = _as_dict(signal.get("opportunity"))
    execution = _as_dict(signal.get("execution"))
    decision = _as_dict(signal.get("decision"))
    outcome_intelligence = _as_dict(
        decision.get("outcome_intelligence")
    )
    source_features = _as_dict(
        outcome_intelligence.get("source_features")
    )

    return _safe_float(
        opportunity.get("entry_price"),
        signal.get("avg_entry"),
        signal.get("entry_price"),
        execution.get("entry_price"),
        source_features.get("entry_price"),
        default=0.0,
    )


def _extract_position_size(signal: dict) -> float:
    opportunity = _as_dict(signal.get("opportunity"))
    execution = _as_dict(signal.get("execution"))

    return _safe_float(
        execution.get("recommended_position_dollars"),
        opportunity.get("position_size"),
        opportunity.get("recommended_position_dollars"),
        default=0.0,
    )


def _extract_decision_action(decision: dict) -> str:
    adaptive = _as_dict(decision.get("adaptive"))

    return _normalize_text(
        adaptive.get("adaptive_action")
        or decision.get("adaptive_action")
        or decision.get("action")
    )


def action_authorizes_entry(action: Any) -> bool:
    normalized = _normalize_text(action)

    if not normalized:
        return False

    if normalized.startswith(
        WAIT_ACTION_PREFIXES + BLOCKED_ACTION_PREFIXES
    ):
        return False

    return normalized.startswith(ALLOWED_ACTION_PREFIXES)


def classify_decision_action(action: Any) -> str:
    normalized = _normalize_text(action)

    if not normalized:
        return "UNKNOWN"

    if normalized.startswith(BLOCKED_ACTION_PREFIXES):
        return "BLOCKED"

    if normalized.startswith(WAIT_ACTION_PREFIXES):
        return "WAIT"

    if action_authorizes_entry(normalized):
        return "AUTHORIZED"

    return "UNKNOWN"


def _determine_policy_action(
    *,
    hard_blocks: list[str],
    rejections: list[str],
    waits: list[str],
) -> tuple[str, bool]:
    if hard_blocks:
        return "BLOCK", False

    if rejections:
        return "REJECT", False

    if waits:
        return "WAIT", False

    return "APPROVE", True



def _print_orchestration_diagnostics(result: dict) -> None:
    """
    Print a compact per-signal explanation whenever orchestration does not
    approve a paper-calibration candidate.
    """
    if not isinstance(result, dict):
        return

    if result.get("approved") is True:
        return

    identity = _as_dict(result.get("signal_identity"))
    order_plan = _as_dict(result.get("order_plan"))
    scores = _as_dict(result.get("scores"))
    freshness = _as_dict(result.get("freshness"))
    portfolio = _as_dict(result.get("portfolio"))
    gates = _as_dict(result.get("gates"))

    hard_blocks = list(gates.get("hard_blocks") or [])
    rejections = list(gates.get("rejections") or [])
    waits = list(gates.get("wait_conditions") or [])
    warnings = list(gates.get("warnings") or [])

    print("")
    print("-" * 68)
    print("NEXORA ORCHESTRATOR REJECTION")
    print("-" * 68)
    print(
        f"Market....................... "
        f"{identity.get('market_slug') or 'UNKNOWN'}"
    )
    print(
        f"Signal UUID.................. "
        f"{identity.get('signal_uuid') or 'UNKNOWN'}"
    )
    print(
        f"Outcome...................... "
        f"{identity.get('recommended_outcome') or 'UNKNOWN'}"
    )
    print(
        f"Action....................... "
        f"{result.get('orchestration_action') or 'UNKNOWN'}"
    )
    print(
        f"Primary reason............... "
        f"{result.get('reason') or 'UNKNOWN'}"
    )
    print(
        f"Decision action.............. "
        f"{order_plan.get('decision_action') or 'UNKNOWN'}"
    )
    if order_plan.get("paper_wait_override_applied"):
        print(
            f"Original decision action..... "
            f"{order_plan.get('original_decision_action') or 'UNKNOWN'}"
        )
        print(
            "Paper WAIT override........... APPLIED"
        )
    print(
        f"Decision action class........ "
        f"{order_plan.get('decision_action_class') or 'UNKNOWN'}"
    )
    print(
        f"Entry price.................. "
        f"{order_plan.get('entry_price')}"
    )
    print(
        f"Position size................ "
        f"${_safe_float(order_plan.get('position_size_dollars')):.2f}"
    )
    print(
        "Scores........................ "
        f"decision={_safe_float(scores.get('decision_score')):.2f} | "
        f"adaptive={_safe_float(scores.get('adaptive_score')):.2f} | "
        f"readiness={_safe_float(scores.get('execution_readiness_score')):.2f} | "
        f"EV={_safe_float(scores.get('expected_value_pct')):.2f}%"
    )
    print(
        "Freshness..................... "
        f"{freshness.get('tier') or 'UNKNOWN'} | "
        f"age={freshness.get('signal_age_seconds')}"
    )
    print(
        "Portfolio..................... "
        f"open={portfolio.get('open_position_count', 0)} | "
        f"projected total={_safe_float(portfolio.get('projected_total_exposure_pct')):.2f}% | "
        f"projected market={_safe_float(portfolio.get('projected_market_exposure_pct')):.2f}%"
    )

    if hard_blocks:
        print("Hard blocks:")
        for reason in hard_blocks:
            print(f"  - {reason}")

    if rejections:
        print("Rejections:")
        for reason in rejections:
            print(f"  - {reason}")

    if waits:
        print("Wait conditions:")
        for reason in waits:
            print(f"  - {reason}")

    if warnings:
        print("Warnings:")
        for reason in warnings:
            print(f"  - {reason}")

    print("-" * 68)

def evaluate_trade_orchestration(
    signal: dict,
    *,
    config: OrchestratorConfig | None = None,
    portfolio: PortfolioContext | None = None,
    now: int | None = None,
) -> dict:
    """
    Evaluate whether one analyzed signal may proceed to an order adapter.

    This function is pure and does not write to the database. Portfolio and
    duplicate information should be supplied by the caller through
    PortfolioContext.
    """
    config = config or OrchestratorConfig()
    portfolio = portfolio or PortfolioContext()
    now = now or int(time.time())

    hard_blocks: list[str] = []
    rejections: list[str] = []
    waits: list[str] = []
    warnings: list[str] = []

    if not isinstance(signal, dict):
        hard_blocks.append("Signal payload must be a dictionary.")
        signal = {}

    decision = _as_dict(signal.get("decision"))
    execution = _as_dict(signal.get("execution"))
    opportunity = _as_dict(signal.get("opportunity"))
    outcome_intelligence = _as_dict(
        decision.get("outcome_intelligence")
    )
    execution_source_evidence = _as_dict(
        execution.get("source_evidence")
    )

    signal_uuid = str(
        signal.get("signal_uuid")
        or signal.get("id")
        or ""
    ).strip()

    condition_id = str(
        signal.get("condition_id")
        or decision.get("market_id")
        or ""
    ).strip()

    market_slug = str(
        signal.get("market_slug")
        or signal.get("market")
        or ""
    ).strip()

    recommended_outcome = _extract_recommended_outcome(signal)
    entry_price = _extract_entry_price(signal)
    position_size = _extract_position_size(signal)

    decision_score = _safe_float(
        decision.get("decision_score"),
        decision.get("score"),
        opportunity.get("score"),
        default=0.0,
    )

    adaptive_score = _safe_float(
        decision.get("adaptive_score"),
        _as_dict(decision.get("adaptive")).get(
            "adaptive_score"
        ),
        decision_score,
        default=0.0,
    )

    decision_action = _extract_decision_action(decision)
    original_decision_action = decision_action
    decision_action_class = classify_decision_action(
        decision_action
    )

    paper_calibration_mode = (
        _normalize_text(execution.get("mode")) == "PAPER_CALIBRATION"
        and _safe_bool(
            opportunity.get("paper_trade_eligible"),
            default=False,
        )
    )

    paper_wait_override_applied = False

    # Paper calibration may execute ranked WAIT signals so Nexora can collect
    # outcome data. AVOID/BLOCK/REJECT actions remain prohibited.
    if (
        paper_calibration_mode
        and decision_action_class == "WAIT"
    ):
        override_outcome = recommended_outcome or "OUTCOME"
        decision_action = f"BUY {override_outcome}"
        decision_action_class = "AUTHORIZED"
        paper_wait_override_applied = True
        warnings.append(
            "Paper calibration converted a WAIT action into an "
            "authorized paper-only entry."
        )

    execution_status = _normalize_text(
        execution.get("status")
    )

    execution_actionable = _safe_bool(
        execution.get("actionable"),
        default=False,
    )

    execution_grade = _normalize_text(
        execution.get("execution_grade")
    )

    execution_readiness = _safe_float(
        execution.get("execution_readiness_score"),
        default=0.0,
    )

    entry_posture = _normalize_text(
        execution.get("entry_posture")
    )

    execution_safety_blocks = _normalize_reasons(
        execution.get("safety_blocks")
    )

    expected_value_pct = _safe_float(
        decision.get("expected_value_pct"),
        outcome_intelligence.get("expected_value_pct"),
        execution_source_evidence.get("expected_value_pct"),
        default=0.0,
    )

    outcome_reliability = _safe_float(
        outcome_intelligence.get("reliability_weight"),
        execution_source_evidence.get("outcome_reliability"),
        default=0.0,
    )

    signal_age_seconds = _extract_signal_age_seconds(
        signal,
        now=now,
    )
    freshness_tier = _classify_signal_freshness(
        signal_age_seconds,
        config=config,
    )

    account_balance = max(
        0.0,
        _safe_float(
            portfolio.account_balance,
            execution.get("account_balance"),
            default=0.0,
        ),
    )

    open_position_count = max(
        0,
        _safe_int(portfolio.open_position_count),
    )

    total_open_exposure_dollars = max(
        0.0,
        _safe_float(
            portfolio.total_open_exposure_dollars
        ),
    )

    market_open_exposure_dollars = max(
        0.0,
        _safe_float(
            portfolio.market_open_exposure_dollars
        ),
    )

    total_exposure_pct = (
        (total_open_exposure_dollars / account_balance) * 100
        if account_balance > 0
        else 0.0
    )

    market_exposure_pct = (
        (market_open_exposure_dollars / account_balance) * 100
        if account_balance > 0
        else 0.0
    )

    projected_total_exposure_pct = (
        (
            total_open_exposure_dollars + position_size
        ) / account_balance * 100
        if account_balance > 0
        else 0.0
    )

    projected_market_exposure_pct = (
        (
            market_open_exposure_dollars + position_size
        ) / account_balance * 100
        if account_balance > 0
        else 0.0
    )

    # ------------------------------------------------------------------
    # Global and mode gates
    # ------------------------------------------------------------------

    if config.kill_switch_enabled:
        hard_blocks.append(
            "Global trading kill switch is enabled."
        )

    if not config.paper_only:
        hard_blocks.append(
            "Phase 7.3.5 only permits paper-mode orchestration."
        )

    if config.live_trading_enabled:
        hard_blocks.append(
            "Live trading must remain disabled during Phase 7.3.5."
        )

    # ------------------------------------------------------------------
    # Identity and payload integrity
    # ------------------------------------------------------------------

    if not signal_uuid:
        rejections.append("Signal UUID is missing.")

    if not condition_id:
        rejections.append("Condition ID is missing.")

    if not market_slug:
        warnings.append("Market slug is missing.")

    if not is_supported_outcome(recommended_outcome):
        rejections.append(
            "Recommended outcome is missing or unsupported."
        )
    elif recommended_outcome not in CANONICAL_OUTCOMES:
        warnings.append(
            "Named market outcome accepted for paper calibration."
        )

    if not decision:
        hard_blocks.append(
            "Decision Intelligence output is missing."
        )

    if not execution:
        hard_blocks.append(
            "Execution Intelligence output is missing."
        )

    if execution_status and execution_status != "OK":
        hard_blocks.append(
            "Execution Intelligence did not return status OK."
        )

    # ------------------------------------------------------------------
    # Decision gates
    # ------------------------------------------------------------------

    if decision_action_class == "BLOCKED":
        rejections.append(
            f"Decision action is {decision_action}."
        )
    elif decision_action_class == "WAIT":
        waits.append(
            f"Decision action is {decision_action}."
        )
    elif decision_action_class != "AUTHORIZED":
        waits.append(
            "Decision action does not explicitly authorize entry."
        )

    if decision_score < config.minimum_decision_score:
        rejections.append(
            "Decision score is below the orchestration minimum."
        )

    if adaptive_score < config.minimum_adaptive_score:
        rejections.append(
            "Adaptive score is below the orchestration minimum."
        )

    # ------------------------------------------------------------------
    # Outcome and execution gates
    # ------------------------------------------------------------------

    if expected_value_pct <= config.minimum_expected_value_pct:
        rejections.append(
            "Expected value does not exceed the minimum."
        )

    if not execution_actionable:
        rejections.append(
            "Execution Intelligence marked the trade non-actionable."
        )

    if execution_grade in {"BLOCKED", "F", "FAIL"}:
        rejections.append(
            f"Execution grade is {execution_grade or 'BLOCKED'}."
        )

    if entry_posture in {
        "NO ENTRY",
        "BLOCK",
        "BLOCKED",
        "AVOID",
    }:
        rejections.append(
            f"Execution posture is {entry_posture}."
        )

    if execution_readiness < (
        config.minimum_execution_readiness
    ):
        rejections.append(
            "Execution readiness is below the minimum."
        )

    for safety_block in execution_safety_blocks:
        rejections.append(
            f"Execution safety block: {safety_block}"
        )

    if outcome_reliability <= 0:
        warnings.append(
            "Outcome reliability was unavailable."
        )

    # ------------------------------------------------------------------
    # Entry and order integrity
    # ------------------------------------------------------------------

    if entry_price <= 0 or entry_price >= 1:
        rejections.append(
            "Entry price must be strictly between 0 and 1."
        )
    elif entry_price >= config.maximum_entry_price:
        rejections.append(
            "Entry price exceeds the orchestration maximum."
        )

    if position_size <= 0:
        rejections.append(
            "Recommended position size must be positive."
        )

    if account_balance <= 0:
        rejections.append(
            "Account balance is unavailable or invalid."
        )
    elif position_size > account_balance:
        rejections.append(
            "Recommended position size exceeds account balance."
        )

    # ------------------------------------------------------------------
    # Freshness and duplicate protection
    # ------------------------------------------------------------------

    if freshness_tier == "UNKNOWN":
        warnings.append(
            "Signal age could not be verified."
        )
    elif freshness_tier == "AGING":
        warnings.append(
            "Signal is aging but remains within the calibration window."
        )
    elif freshness_tier == "LATE":
        warnings.append(
            "Signal is late but remains permitted for paper calibration."
        )
    elif freshness_tier == "EXPIRED":
        rejections.append(
            "Signal is stale and exceeds the maximum age."
        )

    if portfolio.duplicate_signal_exists:
        hard_blocks.append(
            "A position or order already exists for this signal."
        )

    if portfolio.market_position_exists:
        hard_blocks.append(
            "An open position already exists for this market."
        )

    # ------------------------------------------------------------------
    # Portfolio gates
    # ------------------------------------------------------------------

    if open_position_count >= config.maximum_open_positions:
        waits.append(
            "Maximum open-position count has been reached."
        )

    if projected_total_exposure_pct > (
        config.maximum_total_exposure_pct
    ):
        rejections.append(
            "Projected total portfolio exposure exceeds the limit."
        )

    if projected_market_exposure_pct > (
        config.maximum_market_exposure_pct
    ):
        rejections.append(
            "Projected market exposure exceeds the limit."
        )

    orchestration_action, approved = _determine_policy_action(
        hard_blocks=hard_blocks,
        rejections=rejections,
        waits=waits,
    )

    primary_reason = (
        hard_blocks[0]
        if hard_blocks
        else rejections[0]
        if rejections
        else waits[0]
        if waits
        else "All Phase 7.3.5 orchestration gates passed."
    )

    result = {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "approved": approved,
        "orchestration_action": orchestration_action,
        "reason": primary_reason,
        "signal_identity": {
            "signal_uuid": signal_uuid or None,
            "condition_id": condition_id or None,
            "market_slug": market_slug or None,
            "recommended_outcome": (
                recommended_outcome or None
            ),
        },
        "order_plan": {
            "entry_price": round(entry_price, 6),
            "position_size_dollars": round(position_size, 2),
            "decision_action": decision_action or None,
            "original_decision_action": (
                original_decision_action or None
            ),
            "decision_action_class": decision_action_class,
            "entry_authorized": action_authorizes_entry(
                decision_action
            ),
            "paper_wait_override_applied": (
                paper_wait_override_applied
            ),
            "entry_posture": entry_posture or None,
            "execution_grade": execution_grade or None,
        },
        "scores": {
            "decision_score": round(decision_score, 2),
            "adaptive_score": round(adaptive_score, 2),
            "execution_readiness_score": round(
                execution_readiness,
                2,
            ),
            "expected_value_pct": round(
                expected_value_pct,
                2,
            ),
            "outcome_reliability": round(
                outcome_reliability,
                3,
            ),
        },
        "freshness": {
            "tier": freshness_tier,
            "signal_age_seconds": (
                round(signal_age_seconds, 2)
                if signal_age_seconds is not None
                else None
            ),
            "fresh_signal_age_seconds": (
                config.fresh_signal_age_seconds
            ),
            "aging_signal_age_seconds": (
                config.aging_signal_age_seconds
            ),
            "maximum_signal_age_seconds": (
                config.maximum_signal_age_seconds
            ),
        },
        "portfolio": {
            "account_balance": round(account_balance, 2),
            "open_position_count": open_position_count,
            "total_open_exposure_dollars": round(
                total_open_exposure_dollars,
                2,
            ),
            "market_open_exposure_dollars": round(
                market_open_exposure_dollars,
                2,
            ),
            "current_total_exposure_pct": round(
                total_exposure_pct,
                2,
            ),
            "current_market_exposure_pct": round(
                market_exposure_pct,
                2,
            ),
            "projected_total_exposure_pct": round(
                projected_total_exposure_pct,
                2,
            ),
            "projected_market_exposure_pct": round(
                projected_market_exposure_pct,
                2,
            ),
        },
        "gates": {
            "hard_blocks": hard_blocks,
            "rejections": rejections,
            "wait_conditions": waits,
            "warnings": warnings,
        },
        "execution_safety_blocks": execution_safety_blocks,
        "config": asdict(config),
        "action_changed": paper_wait_override_applied,
        "live_order_submitted": False,
        "paper_order_submitted": False,
    }

    _print_orchestration_diagnostics(result)
    return result


def orchestrate_trade(
    signal: dict,
    *,
    config: OrchestratorConfig | None = None,
    portfolio: PortfolioContext | None = None,
    now: int | None = None,
) -> dict:
    """
    Public alias used by downstream order adapters.
    """
    return evaluate_trade_orchestration(
        signal,
        config=config,
        portfolio=portfolio,
        now=now,
    )


def get_trade_orchestrator_health() -> dict:
    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "paper_only": True,
        "live_trading_enabled": False,
        "supported_actions": [
            "APPROVE",
            "WAIT",
            "REJECT",
            "BLOCK",
        ],
        "supports_named_outcomes": True,
        "maximum_outcome_length": MAXIMUM_OUTCOME_LENGTH,
        "default_minimum_decision_score": (
            DEFAULT_MINIMUM_DECISION_SCORE
        ),
        "default_minimum_adaptive_score": (
            DEFAULT_MINIMUM_ADAPTIVE_SCORE
        ),
        "default_minimum_execution_readiness": (
            DEFAULT_MINIMUM_EXECUTION_READINESS
        ),
        "default_minimum_expected_value_pct": (
            DEFAULT_MINIMUM_EXPECTED_VALUE_PCT
        ),
        "default_maximum_entry_price": (
            DEFAULT_MAXIMUM_ENTRY_PRICE
        ),
        "default_fresh_signal_age_seconds": (
            DEFAULT_FRESH_SIGNAL_AGE_SECONDS
        ),
        "default_aging_signal_age_seconds": (
            DEFAULT_AGING_SIGNAL_AGE_SECONDS
        ),
        "default_maximum_signal_age_seconds": (
            DEFAULT_MAXIMUM_SIGNAL_AGE_SECONDS
        ),
        "default_maximum_open_positions": (
            DEFAULT_MAXIMUM_OPEN_POSITIONS
        ),
        "default_maximum_market_exposure_pct": (
            DEFAULT_MAXIMUM_MARKET_EXPOSURE_PCT
        ),
        "default_maximum_total_exposure_pct": (
            DEFAULT_MAXIMUM_TOTAL_EXPOSURE_PCT
        ),
    }