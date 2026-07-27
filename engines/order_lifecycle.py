"""
Nexora Phase 7.2 — Order Lifecycle Engine

Purpose
-------
Provide a strict, auditable state machine for paper orders and future live
orders.

This module:
- creates canonical order records,
- validates every state transition,
- preserves an append-only transition history,
- prevents skipped states and duplicate terminal actions,
- does not place trades,
- does not write to the database,
- remains paper-only by default.

Canonical lifecycle
-------------------
CREATED
    -> VALIDATED
    -> APPROVED
    -> SUBMITTED
    -> FILLED
    -> MONITORING
    -> CLOSED

Supported terminal branches
---------------------------
CREATED / VALIDATED / APPROVED / SUBMITTED
    -> REJECTED

CREATED / VALIDATED / APPROVED / SUBMITTED
    -> CANCELLED

FILLED / MONITORING
    -> FAILED

Any non-terminal state
    -> BLOCKED

Future-compatible states
------------------------
PARTIALLY_FILLED and PARTIALLY_CLOSED are supported but optional.
"""

from __future__ import annotations

import copy
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any


PHASE = "7.2-order-lifecycle-engine"
MODE = "paper_only"

STATE_CREATED = "CREATED"
STATE_VALIDATED = "VALIDATED"
STATE_APPROVED = "APPROVED"
STATE_SUBMITTED = "SUBMITTED"
STATE_PARTIALLY_FILLED = "PARTIALLY_FILLED"
STATE_FILLED = "FILLED"
STATE_MONITORING = "MONITORING"
STATE_PARTIALLY_CLOSED = "PARTIALLY_CLOSED"
STATE_CLOSED = "CLOSED"
STATE_REJECTED = "REJECTED"
STATE_CANCELLED = "CANCELLED"
STATE_FAILED = "FAILED"
STATE_BLOCKED = "BLOCKED"

ALL_STATES = {
    STATE_CREATED,
    STATE_VALIDATED,
    STATE_APPROVED,
    STATE_SUBMITTED,
    STATE_PARTIALLY_FILLED,
    STATE_FILLED,
    STATE_MONITORING,
    STATE_PARTIALLY_CLOSED,
    STATE_CLOSED,
    STATE_REJECTED,
    STATE_CANCELLED,
    STATE_FAILED,
    STATE_BLOCKED,
}

TERMINAL_STATES = {
    STATE_CLOSED,
    STATE_REJECTED,
    STATE_CANCELLED,
    STATE_FAILED,
    STATE_BLOCKED,
}

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    STATE_CREATED: {
        STATE_VALIDATED,
        STATE_REJECTED,
        STATE_CANCELLED,
        STATE_BLOCKED,
    },
    STATE_VALIDATED: {
        STATE_APPROVED,
        STATE_REJECTED,
        STATE_CANCELLED,
        STATE_BLOCKED,
    },
    STATE_APPROVED: {
        STATE_SUBMITTED,
        STATE_REJECTED,
        STATE_CANCELLED,
        STATE_BLOCKED,
    },
    STATE_SUBMITTED: {
        STATE_PARTIALLY_FILLED,
        STATE_FILLED,
        STATE_REJECTED,
        STATE_CANCELLED,
        STATE_FAILED,
        STATE_BLOCKED,
    },
    STATE_PARTIALLY_FILLED: {
        STATE_FILLED,
        STATE_CANCELLED,
        STATE_FAILED,
        STATE_BLOCKED,
    },
    STATE_FILLED: {
        STATE_MONITORING,
        STATE_FAILED,
        STATE_BLOCKED,
    },
    STATE_MONITORING: {
        STATE_PARTIALLY_CLOSED,
        STATE_CLOSED,
        STATE_FAILED,
        STATE_BLOCKED,
    },
    STATE_PARTIALLY_CLOSED: {
        STATE_CLOSED,
        STATE_FAILED,
        STATE_BLOCKED,
    },
    STATE_CLOSED: set(),
    STATE_REJECTED: set(),
    STATE_CANCELLED: set(),
    STATE_FAILED: set(),
    STATE_BLOCKED: set(),
}


@dataclass(frozen=True)
class LifecycleConfig:
    paper_only: bool = True
    live_trading_enabled: bool = False
    require_orchestrator_approval: bool = True
    require_monotonic_timestamps: bool = True
    allow_partial_fills: bool = True
    allow_partial_closes: bool = True


def _normalize_state(value: Any) -> str:
    return str(value or "").strip().upper()


def _normalize_text(value: Any) -> str:
    return str(value or "").strip()


def _safe_float(
    value: Any,
    default: float = 0.0,
) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(
    value: Any,
    default: int = 0,
) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _copy_order(order: dict) -> dict:
    return copy.deepcopy(order)


def _event(
    *,
    from_state: str | None,
    to_state: str,
    timestamp: int,
    reason: str,
    actor: str,
    metadata: dict | None = None,
) -> dict:
    return {
        "event_uuid": str(uuid.uuid4()),
        "from_state": from_state,
        "to_state": to_state,
        "timestamp": timestamp,
        "reason": reason,
        "actor": actor,
        "metadata": copy.deepcopy(metadata or {}),
    }


def _get_history(order: dict) -> list[dict]:
    history = order.get("history", [])
    return history if isinstance(history, list) else []


def _last_transition_timestamp(order: dict) -> int:
    history = _get_history(order)

    if not history:
        return _safe_int(order.get("created_at"), 0)

    return _safe_int(history[-1].get("timestamp"), 0)


def _validate_mode(config: LifecycleConfig) -> list[str]:
    errors: list[str] = []

    if not config.paper_only:
        errors.append(
            "Phase 7.2 requires paper-only lifecycle mode."
        )

    if config.live_trading_enabled:
        errors.append(
            "Live trading must remain disabled during Phase 7.2."
        )

    return errors


def create_order(
    signal: dict,
    orchestration: dict,
    *,
    config: LifecycleConfig | None = None,
    now: int | None = None,
    actor: str = "trade_orchestrator",
) -> dict:
    """
    Create a new lifecycle order in CREATED state.

    The order is created even when orchestrator approval is absent, but the
    validation result will clearly indicate whether it may advance.
    """
    config = config or LifecycleConfig()
    now = now or int(time.time())

    signal = signal if isinstance(signal, dict) else {}
    orchestration = (
        orchestration if isinstance(orchestration, dict) else {}
    )

    identity = orchestration.get("signal_identity", {})
    order_plan = orchestration.get("order_plan", {})

    signal_uuid = _normalize_text(
        identity.get("signal_uuid")
        or signal.get("signal_uuid")
        or signal.get("id")
    )
    condition_id = _normalize_text(
        identity.get("condition_id")
        or signal.get("condition_id")
    )
    market_slug = _normalize_text(
        identity.get("market_slug")
        or signal.get("market_slug")
        or signal.get("market")
    )
    outcome = _normalize_state(
        identity.get("recommended_outcome")
        or signal.get("outcome")
        or signal.get("side")
    )

    entry_price = _safe_float(
        order_plan.get("entry_price"),
        0.0,
    )
    position_size = _safe_float(
        order_plan.get("position_size_dollars"),
        0.0,
    )

    mode_errors = _validate_mode(config)

    orchestrator_approved = bool(
        orchestration.get("approved")
    )
    orchestration_action = _normalize_state(
        orchestration.get("orchestration_action")
    )

    creation_warnings: list[str] = []

    if not signal_uuid:
        creation_warnings.append("Signal UUID is missing.")

    if not condition_id:
        creation_warnings.append("Condition ID is missing.")

    if not market_slug:
        creation_warnings.append("Market slug is missing.")

    if not outcome:
        creation_warnings.append(
            "Recommended outcome is missing."
        )

    if entry_price <= 0 or entry_price >= 1:
        creation_warnings.append(
            "Entry price is outside the valid range."
        )

    if position_size <= 0:
        creation_warnings.append(
            "Position size is not positive."
        )

    if config.require_orchestrator_approval:
        if not orchestrator_approved:
            creation_warnings.append(
                "Trade Orchestrator did not approve this order."
            )
        if orchestration_action != "APPROVE":
            creation_warnings.append(
                "Trade Orchestrator action is not APPROVE."
            )

    order_uuid = str(uuid.uuid4())

    initial_event = _event(
        from_state=None,
        to_state=STATE_CREATED,
        timestamp=now,
        reason="Lifecycle order created.",
        actor=actor,
        metadata={
            "orchestrator_approved": orchestrator_approved,
            "orchestration_action": orchestration_action,
        },
    )

    order = {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "order_uuid": order_uuid,
        "signal_uuid": signal_uuid or None,
        "condition_id": condition_id or None,
        "market_slug": market_slug or None,
        "outcome": outcome or None,
        "state": STATE_CREATED,
        "terminal": False,
        "created_at": now,
        "updated_at": now,
        "submitted_at": None,
        "filled_at": None,
        "monitoring_started_at": None,
        "closed_at": None,
        "entry_price": round(entry_price, 6),
        "position_size_dollars": round(position_size, 2),
        "filled_price": None,
        "filled_size_dollars": 0.0,
        "filled_quantity": 0.0,
        "remaining_quantity": 0.0,
        "exit_price": None,
        "realized_pnl": 0.0,
        "roi_pct": 0.0,
        "orchestration": copy.deepcopy(orchestration),
        "history": [initial_event],
        "transition_count": 1,
        "creation_warnings": creation_warnings,
        "mode_errors": mode_errors,
        "config": asdict(config),
        "live_order_submitted": False,
        "paper_order_submitted": False,
    }

    return order


def validate_transition(
    order: dict,
    target_state: str,
    *,
    config: LifecycleConfig | None = None,
    timestamp: int | None = None,
) -> dict:
    """
    Validate one proposed state transition without mutating the order.
    """
    config = config or LifecycleConfig()
    timestamp = timestamp or int(time.time())

    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(order, dict):
        return {
            "valid": False,
            "errors": ["Order must be a dictionary."],
            "warnings": [],
        }

    current_state = _normalize_state(order.get("state"))
    target_state = _normalize_state(target_state)

    errors.extend(_validate_mode(config))

    if current_state not in ALL_STATES:
        errors.append(
            f"Current state {current_state or 'UNKNOWN'} is invalid."
        )

    if target_state not in ALL_STATES:
        errors.append(
            f"Target state {target_state or 'UNKNOWN'} is invalid."
        )

    if current_state in TERMINAL_STATES:
        errors.append(
            f"Order is terminal in state {current_state}."
        )

    if current_state == target_state:
        errors.append(
            "Duplicate transition to the current state is not allowed."
        )

    allowed_targets = ALLOWED_TRANSITIONS.get(
        current_state,
        set(),
    )

    if target_state not in allowed_targets:
        errors.append(
            f"Transition {current_state} -> {target_state} is not allowed."
        )

    if (
        target_state == STATE_PARTIALLY_FILLED
        and not config.allow_partial_fills
    ):
        errors.append("Partial fills are disabled.")

    if (
        target_state == STATE_PARTIALLY_CLOSED
        and not config.allow_partial_closes
    ):
        errors.append("Partial closes are disabled.")

    if config.require_monotonic_timestamps:
        last_timestamp = _last_transition_timestamp(order)

        if timestamp < last_timestamp:
            errors.append(
                "Transition timestamp precedes the prior lifecycle event."
            )

    history = _get_history(order)

    if any(
        _normalize_state(event.get("to_state"))
        == target_state
        for event in history
        if target_state in {
            STATE_SUBMITTED,
            STATE_FILLED,
            STATE_CLOSED,
        }
    ):
        errors.append(
            f"State {target_state} has already been recorded."
        )

    if target_state == STATE_APPROVED:
        orchestration = order.get("orchestration", {})

        if config.require_orchestrator_approval:
            if not bool(orchestration.get("approved")):
                errors.append(
                    "Order cannot be approved without orchestrator approval."
                )

            if _normalize_state(
                orchestration.get("orchestration_action")
            ) != "APPROVE":
                errors.append(
                    "Orchestrator action must be APPROVE."
                )

    if target_state == STATE_SUBMITTED:
        if _safe_float(
            order.get("position_size_dollars"),
            0.0,
        ) <= 0:
            errors.append(
                "Order position size must be positive before submission."
            )

        entry_price = _safe_float(
            order.get("entry_price"),
            0.0,
        )

        if entry_price <= 0 or entry_price >= 1:
            errors.append(
                "Order entry price must be between 0 and 1."
            )

    if not order.get("order_uuid"):
        warnings.append("Order UUID is missing.")

    return {
        "valid": not errors,
        "current_state": current_state,
        "target_state": target_state,
        "errors": errors,
        "warnings": warnings,
    }


def transition_order(
    order: dict,
    target_state: str,
    *,
    reason: str,
    actor: str = "order_lifecycle",
    metadata: dict | None = None,
    config: LifecycleConfig | None = None,
    timestamp: int | None = None,
) -> dict:
    """
    Return a new order object with an appended lifecycle transition.

    The input order is never mutated.
    """
    config = config or LifecycleConfig()
    timestamp = timestamp or int(time.time())

    validation = validate_transition(
        order,
        target_state,
        config=config,
        timestamp=timestamp,
    )

    if not validation["valid"]:
        return {
            "status": "error",
            "mode": MODE,
            "phase": PHASE,
            "reason": validation["errors"][0],
            "validation": validation,
            "order": _copy_order(order),
        }

    updated = _copy_order(order)
    current_state = _normalize_state(updated.get("state"))
    target_state = _normalize_state(target_state)

    event = _event(
        from_state=current_state,
        to_state=target_state,
        timestamp=timestamp,
        reason=_normalize_text(reason)
        or f"Order transitioned to {target_state}.",
        actor=_normalize_text(actor) or "order_lifecycle",
        metadata=metadata,
    )

    history = _get_history(updated)
    history.append(event)

    updated["history"] = history
    updated["state"] = target_state
    updated["terminal"] = target_state in TERMINAL_STATES
    updated["updated_at"] = timestamp
    updated["transition_count"] = len(history)

    if target_state == STATE_SUBMITTED:
        updated["submitted_at"] = timestamp
        updated["paper_order_submitted"] = True

    elif target_state == STATE_FILLED:
        updated["filled_at"] = timestamp

    elif target_state == STATE_MONITORING:
        updated["monitoring_started_at"] = timestamp

    elif target_state in TERMINAL_STATES:
        updated["closed_at"] = timestamp

    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "transition": {
            "from_state": current_state,
            "to_state": target_state,
            "timestamp": timestamp,
        },
        "validation": validation,
        "order": updated,
    }


def mark_validated(
    order: dict,
    *,
    reason: str = "Order payload validated.",
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_VALIDATED,
        reason=reason,
        actor="order_validator",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_approved(
    order: dict,
    *,
    reason: str = "Trade Orchestrator approved the order.",
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_APPROVED,
        reason=reason,
        actor="trade_orchestrator",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_submitted(
    order: dict,
    *,
    reason: str = "Paper order submitted.",
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_SUBMITTED,
        reason=reason,
        actor="paper_order_adapter",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_partially_filled(
    order: dict,
    *,
    filled_price: float,
    filled_size_dollars: float,
    filled_quantity: float,
    reason: str = "Paper order partially filled.",
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    result = transition_order(
        order,
        STATE_PARTIALLY_FILLED,
        reason=reason,
        actor="paper_order_adapter",
        metadata=metadata,
        timestamp=timestamp,
    )

    if result["status"] != "ok":
        return result

    updated = result["order"]
    updated["filled_price"] = round(
        _safe_float(filled_price),
        6,
    )
    updated["filled_size_dollars"] = round(
        _safe_float(filled_size_dollars),
        2,
    )
    updated["filled_quantity"] = round(
        _safe_float(filled_quantity),
        8,
    )

    return result


def mark_filled(
    order: dict,
    *,
    filled_price: float,
    filled_size_dollars: float,
    filled_quantity: float,
    reason: str = "Paper order filled.",
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    result = transition_order(
        order,
        STATE_FILLED,
        reason=reason,
        actor="paper_order_adapter",
        metadata=metadata,
        timestamp=timestamp,
    )

    if result["status"] != "ok":
        return result

    updated = result["order"]
    updated["filled_price"] = round(
        _safe_float(filled_price),
        6,
    )
    updated["filled_size_dollars"] = round(
        _safe_float(filled_size_dollars),
        2,
    )
    updated["filled_quantity"] = round(
        _safe_float(filled_quantity),
        8,
    )
    updated["remaining_quantity"] = 0.0

    return result


def mark_monitoring(
    order: dict,
    *,
    reason: str = "Filled order entered position monitoring.",
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_MONITORING,
        reason=reason,
        actor="position_monitor",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_closed(
    order: dict,
    *,
    exit_price: float,
    realized_pnl: float,
    roi_pct: float,
    reason: str,
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    result = transition_order(
        order,
        STATE_CLOSED,
        reason=reason,
        actor="position_monitor",
        metadata=metadata,
        timestamp=timestamp,
    )

    if result["status"] != "ok":
        return result

    updated = result["order"]
    updated["exit_price"] = round(
        _safe_float(exit_price),
        6,
    )
    updated["realized_pnl"] = round(
        _safe_float(realized_pnl),
        2,
    )
    updated["roi_pct"] = round(
        _safe_float(roi_pct),
        2,
    )

    return result


def mark_rejected(
    order: dict,
    *,
    reason: str,
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_REJECTED,
        reason=reason,
        actor="order_validator",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_cancelled(
    order: dict,
    *,
    reason: str,
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_CANCELLED,
        reason=reason,
        actor="order_controller",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_failed(
    order: dict,
    *,
    reason: str,
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_FAILED,
        reason=reason,
        actor="order_adapter",
        metadata=metadata,
        timestamp=timestamp,
    )


def mark_blocked(
    order: dict,
    *,
    reason: str,
    metadata: dict | None = None,
    timestamp: int | None = None,
) -> dict:
    return transition_order(
        order,
        STATE_BLOCKED,
        reason=reason,
        actor="risk_gate",
        metadata=metadata,
        timestamp=timestamp,
    )


def advance_approved_paper_order(
    order: dict,
    *,
    filled_price: float,
    filled_size_dollars: float,
    filled_quantity: float,
    now: int | None = None,
) -> dict:
    """
    Convenience helper for the synchronous paper-trading path.

    It advances:
        CREATED -> VALIDATED -> APPROVED -> SUBMITTED -> FILLED -> MONITORING

    Any failed transition stops the sequence and returns the failing result.
    """
    now = now or int(time.time())
    current = _copy_order(order)

    steps = [
        lambda value: mark_validated(
            value,
            timestamp=now,
        ),
        lambda value: mark_approved(
            value,
            timestamp=now,
        ),
        lambda value: mark_submitted(
            value,
            timestamp=now,
        ),
        lambda value: mark_filled(
            value,
            filled_price=filled_price,
            filled_size_dollars=filled_size_dollars,
            filled_quantity=filled_quantity,
            timestamp=now,
        ),
        lambda value: mark_monitoring(
            value,
            timestamp=now,
        ),
    ]

    completed_steps: list[str] = []

    for step in steps:
        result = step(current)

        if result["status"] != "ok":
            return {
                "status": "error",
                "mode": MODE,
                "phase": PHASE,
                "reason": result.get(
                    "reason",
                    "Lifecycle advancement failed.",
                ),
                "completed_steps": completed_steps,
                "failure": result,
                "order": current,
            }

        current = result["order"]
        completed_steps.append(current["state"])

    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "completed_steps": completed_steps,
        "order": current,
    }


def get_order_lifecycle_health() -> dict:
    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "paper_only": True,
        "live_trading_enabled": False,
        "all_states": sorted(ALL_STATES),
        "terminal_states": sorted(TERMINAL_STATES),
        "canonical_path": [
            STATE_CREATED,
            STATE_VALIDATED,
            STATE_APPROVED,
            STATE_SUBMITTED,
            STATE_FILLED,
            STATE_MONITORING,
            STATE_CLOSED,
        ],
        "supports_partial_fills": True,
        "supports_partial_closes": True,
        "database_persistence_enabled": False,
        "order_submission_enabled": False,
    }