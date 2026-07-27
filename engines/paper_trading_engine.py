import json
import sqlite3
import time
from typing import Any

from app.services.regime_detection import classify_regime
from core.database import (
    get_connection,
    get_paper_account,
    get_recent_paper_trade_events,
    save_paper_trade_event,
)

from engines.risk_engine import evaluate_position_risk
from app.services.paper_strategy_settings import get_paper_strategy_settings

from engines.decision_inspector import (
    gate,
    record_trade_decision,
)

from engines.trade_orchestrator import (
    OrchestratorConfig,
    PortfolioContext,
    action_authorizes_entry,
    evaluate_trade_orchestration,
)
from engines.order_lifecycle import (
    create_order,
    mark_approved,
    mark_failed,
    mark_filled,
    mark_monitoring,
    mark_submitted,
    mark_validated,
)
from engines.order_repository import (
    ensure_order_lifecycle_tables,
    get_recent_orders,
    order_identity_exists,
    save_order_snapshot,
)


PHASE = "8.3-overnight-paper-calibration"
MODE = "paper_only"
DEFAULT_ACCOUNT_NAME = "Nexora Paper"
DEFAULT_PAPER_CALIBRATION_POSITION_DOLLARS = 10.0

PAPER_TRADABLE_TIERS = {"ELITE", "PRIME", "WATCH"}

def get_paper_orchestrator_config() -> OrchestratorConfig:
    """Build the active paper-only config from persisted strategy settings."""
    settings = get_paper_strategy_settings()
    return OrchestratorConfig(
        paper_only=True,
        live_trading_enabled=False,
        minimum_decision_score=_safe_float(
            settings.get("minimum_decision_score"),
            default=52.0,
        ),
        minimum_adaptive_score=0.0,
        minimum_execution_readiness=_safe_float(
            settings.get("minimum_execution_readiness"),
            default=20.0,
        ),
        minimum_expected_value_pct=-100.0,
        maximum_entry_price=_safe_float(
            settings.get("maximum_entry_price"),
            default=0.92,
        ),
        maximum_open_positions=_safe_int(
            settings.get("maximum_open_positions"),
            default=10,
        ),
        maximum_market_exposure_pct=_safe_float(
            settings.get("maximum_market_exposure_pct"),
            default=15.0,
        ),
        maximum_total_exposure_pct=_safe_float(
            settings.get("maximum_total_exposure_pct"),
            default=40.0,
        ),
    )


def _build_paper_calibration_payload(opportunity_signal: dict) -> dict:
    """
    Create an isolated paper-only execution payload.

    Original Decision and Execution outputs remain preserved inside the
    opportunity metadata. This adapter only authorizes entries that the new
    Opportunity Feed explicitly marked paper_trade_eligible.
    """
    payload = dict(opportunity_signal)

    opportunity = payload.get("opportunity", {})
    decision = payload.get("decision", {})
    execution = payload.get("execution", {})

    opportunity = dict(opportunity) if isinstance(opportunity, dict) else {}
    decision = dict(decision) if isinstance(decision, dict) else {}
    execution = dict(execution) if isinstance(execution, dict) else {}

    side = normalize_outcome(
        opportunity.get("recommended_outcome")
        or decision.get("side")
        or payload.get("outcome")
    )
    tier = str(opportunity.get("tier") or "").upper()
    opportunity_score = _safe_float(
        opportunity.get("opportunity_score")
        or opportunity.get("score")
    )

    paper_action = f"BUY {side}" if side else "BUY"

    opportunity["original_action"] = (
        opportunity.get("original_action")
        or decision.get("action")
    )
    opportunity["paper_action"] = paper_action
    opportunity["calibration_override_applied"] = True

    decision["original_action"] = decision.get("action")
    decision["action"] = paper_action
    decision["adaptive_action"] = paper_action
    decision["decision_score"] = opportunity_score
    decision["adaptive_score"] = max(
        opportunity_score,
        _safe_float(decision.get("adaptive_score")),
    )

    execution["original_actionable"] = execution.get("actionable")
    execution["original_execution_grade"] = execution.get("execution_grade")
    execution["original_entry_posture"] = execution.get("entry_posture")
    execution["status"] = "OK"
    execution["actionable"] = True
    execution["execution_grade"] = (
        execution.get("execution_grade")
        if str(execution.get("execution_grade") or "").upper()
        not in {"", "BLOCKED", "F", "FAIL"}
        else "C"
    )
    execution["entry_posture"] = "ENTER"
    execution["execution_readiness_score"] = max(
        20.0,
        _safe_float(execution.get("execution_readiness_score")),
        {
            "ELITE": 70.0,
            "PRIME": 55.0,
            "WATCH": 40.0,
        }.get(tier, 20.0),
    )
    execution["safety_blocks"] = []
    execution["mode"] = "paper_calibration"

    # The Trade Orchestrator runs before the Risk Engine, but it requires a
    # positive order-plan size. Preserve any upstream size when present;
    # otherwise inject a small provisional paper-only calibration stake.
    provisional_position_size = _safe_float(
        execution.get("recommended_position_dollars")
        or opportunity.get("position_size")
        or opportunity.get("recommended_position_dollars")
        or DEFAULT_PAPER_CALIBRATION_POSITION_DOLLARS
    )

    if provisional_position_size <= 0:
        provisional_position_size = (
            DEFAULT_PAPER_CALIBRATION_POSITION_DOLLARS
        )

    execution["recommended_position_dollars"] = round(
        provisional_position_size,
        2,
    )
    opportunity["position_size"] = round(
        provisional_position_size,
        2,
    )
    opportunity["recommended_position_dollars"] = round(
        provisional_position_size,
        2,
    )
    opportunity["provisional_position_size"] = True

    # Opportunity Feed already applies the live-signal freshness window.
    # Recalculate orchestration age from the database refresh timestamp,
    # rather than carrying a market-start/created-age value downstream.
    now = int(time.time())
    refreshed_at = _safe_int(
        payload.get("updated_at")
        or payload.get("timestamp")
        or now
    )
    refreshed_age = max(0, now - refreshed_at)

    payload["signal_age_seconds"] = refreshed_age
    payload["signal_refreshed_at"] = refreshed_at
    opportunity["signal_age_seconds"] = refreshed_age
    opportunity["freshness_source"] = "signal_updated_at"

    payload["opportunity"] = opportunity
    payload["decision"] = decision
    payload["execution"] = execution
    return payload


def _safe_float(
    value: Any,
    default: float = 0.0,
) -> float:
    try:
        if value is None:
            return default

        return float(value)

    except (TypeError, ValueError):
        return default


def _safe_int(
    value: Any,
    default: int = 0,
) -> int:
    try:
        if value is None:
            return default

        return int(float(value))

    except (TypeError, ValueError):
        return default


def _json_dumps(value: Any) -> str:
    try:
        return json.dumps(value, default=str)

    except (TypeError, ValueError):
        return "{}"


def normalize_outcome(value: Any) -> str:
    if value is None:
        return ""

    return str(value).strip().upper()


def _event_identity(
    opportunity_signal: dict,
) -> dict:
    opportunity = opportunity_signal.get("opportunity", {})

    if not isinstance(opportunity, dict):
        opportunity = {}

    return {
        "signal_uuid": str(
            opportunity_signal.get("signal_uuid") or ""
        ).strip() or None,
        "condition_id": str(
            opportunity_signal.get("condition_id") or ""
        ).strip() or None,
        "market_slug": (
            opportunity_signal.get("market_slug")
            or None
        ),
        "outcome": normalize_outcome(
            opportunity.get("recommended_outcome")
            or opportunity_signal.get("outcome")
        ) or None,
        "position_size": _safe_float(
            opportunity.get("position_size")
        ),
        "entry_price": _safe_float(
            opportunity.get("entry_price")
            or opportunity_signal.get("avg_entry")
        ),
    }


def _log_entry_rejection(
    opportunity_signal: dict,
    *,
    reason: str,
    risk_code: str,
    account_id: int | None = None,
    details: dict | None = None,
) -> None:
    identity = _event_identity(opportunity_signal)
    signal_identity = (
        identity["signal_uuid"]
        or identity["condition_id"]
        or identity["market_slug"]
        or "unknown"
    )

    save_paper_trade_event(
        event_type="REJECTED",
        event_key=(
            f"REJECTED:{signal_identity}:"
            f"{str(risk_code or 'ENTRY_REJECTED').upper()}"
        ),
        account_id=account_id,
        signal_uuid=identity["signal_uuid"],
        condition_id=identity["condition_id"],
        market_slug=identity["market_slug"],
        outcome=identity["outcome"],
        risk_code=risk_code,
        reason=reason,
        position_size=identity["position_size"],
        entry_price=identity["entry_price"],
        details=details or {},
    )


def _record_inspector_decision(
    opportunity_signal: dict,
    *,
    final_status: str,
    final_reason: str,
    rejection_code: str | None = None,
    gates: list[dict] | None = None,
    account_id: int | None = None,
    orchestration: dict | None = None,
    risk: dict | None = None,
    order: dict | None = None,
    position_id: int | None = None,
    order_created: bool = False,
    metadata: dict | None = None,
) -> dict:
    """
    Persist one complete trade-decision audit trail.

    Inspector failures are intentionally isolated from execution so a
    diagnostics-table issue can never open, block, or corrupt a trade.
    """
    try:
        return record_trade_decision(
            opportunity_signal=opportunity_signal,
            final_status=final_status,
            final_reason=final_reason,
            rejection_code=rejection_code,
            gates=gates or [],
            account_id=account_id,
            orchestration=orchestration,
            risk=risk,
            order=order,
            position_id=position_id,
            order_created=order_created,
            metadata=metadata or {},
        )
    except Exception as exc:
        return {
            "status": "error",
            "reason": str(exc),
        }


def should_open_position(
    opportunity_signal: dict,
) -> tuple[bool, str]:
    """
    Final feed-level safety check before orchestration.

    Opportunity Feed V2 owns ranking and paper eligibility. The downstream
    orchestrator and risk engine still enforce portfolio and lifecycle safety.
    """
    if not isinstance(opportunity_signal, dict):
        return False, "Opportunity must be a dictionary."

    opportunity = opportunity_signal.get("opportunity", {})
    if not isinstance(opportunity, dict):
        return False, "Opportunity metadata is missing."

    signal_uuid = str(opportunity_signal.get("signal_uuid") or "").strip()
    condition_id = str(opportunity_signal.get("condition_id") or "").strip()
    recommended_outcome = normalize_outcome(
        opportunity.get("recommended_outcome")
        or opportunity_signal.get("outcome")
    )
    opportunity_tier = str(opportunity.get("tier") or "").upper()
    entry_price = _safe_float(
        opportunity.get("entry_price")
        or opportunity_signal.get("avg_entry")
    )
    opportunity_score = _safe_float(
        opportunity.get("opportunity_score")
        or opportunity.get("score")
    )
    paper_trade_eligible = bool(
        opportunity.get("paper_trade_eligible")
    )

    if not signal_uuid:
        return False, "Signal UUID is missing."
    if not condition_id:
        return False, "Condition ID is missing."
    if not recommended_outcome:
        return False, "Recommended outcome is missing."
    if opportunity_tier not in PAPER_TRADABLE_TIERS:
        return False, f"{opportunity_tier or 'UNKNOWN'} is tracking-only."
    if not paper_trade_eligible:
        return False, str(
            opportunity.get("paper_trade_reason")
            or "Opportunity Feed marked the signal tracking-only."
        )
    if entry_price <= 0 or entry_price >= 1:
        return False, "Entry price must be between 0 and 1."
    if entry_price >= 0.92:
        return False, "Entry price is too late."

    minimum_score = {
        "ELITE": 78.0,
        "PRIME": 68.0,
        "WATCH": 58.0,
    }[opportunity_tier]
    if opportunity_score < minimum_score:
        return False, (
            f"{opportunity_tier} opportunity score is below "
            f"{minimum_score:.0f}."
        )

    return True, "Opportunity qualifies for paper-trading calibration."


def paper_position_exists(
    *,
    account_id: int,
    signal_uuid: str,
) -> bool:
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT 1
            FROM paper_positions
            WHERE account_id = ?
              AND signal_uuid = ?
            LIMIT 1
            """,
            (
                account_id,
                signal_uuid,
            ),
        )

        return cur.fetchone() is not None

    finally:
        conn.close()



def _get_orchestration_portfolio_context(
    *,
    account_id: int,
    condition_id: str,
    signal_uuid: str,
    account_balance: float,
) -> PortfolioContext:
    """
    Build the database-backed portfolio context consumed by Phase 7.1.
    """
    ensure_order_lifecycle_tables()
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                COUNT(*) AS open_position_count,
                COALESCE(SUM(position_size), 0) AS total_exposure
            FROM paper_positions
            WHERE account_id = ?
              AND status = 'OPEN'
            """,
            (account_id,),
        )
        totals = cur.fetchone()

        cur.execute(
            """
            SELECT
                COALESCE(SUM(position_size), 0) AS market_exposure
            FROM paper_positions
            WHERE account_id = ?
              AND condition_id = ?
              AND status = 'OPEN'
            """,
            (account_id, condition_id),
        )
        market_totals = cur.fetchone()

        identity = order_identity_exists(
            account_id=account_id,
            signal_uuid=signal_uuid,
            condition_id=condition_id,
        )

        return PortfolioContext(
            account_balance=max(0.0, account_balance),
            open_position_count=_safe_int(
                totals["open_position_count"]
            ),
            total_open_exposure_dollars=_safe_float(
                totals["total_exposure"]
            ),
            market_open_exposure_dollars=_safe_float(
                market_totals["market_exposure"]
            ),
            duplicate_signal_exists=bool(
                identity.get("duplicate_signal_exists")
            ),
            market_position_exists=bool(
                identity.get("market_order_exists")
            ),
        )

    finally:
        conn.close()


def _persist_lifecycle(
    order: dict,
    *,
    account_id: int,
    position_id: int | None = None,
) -> None:
    result = save_order_snapshot(
        order,
        account_id=account_id,
        position_id=position_id,
    )

    if result.get("status") != "ok":
        raise sqlite3.DatabaseError(
            result.get(
                "reason",
                "Unable to persist order lifecycle.",
            )
        )


def _transition_and_persist(
    transition_result: dict,
    *,
    account_id: int,
    position_id: int | None = None,
) -> dict:
    if transition_result.get("status") != "ok":
        return transition_result

    order = transition_result["order"]
    _persist_lifecycle(
        order,
        account_id=account_id,
        position_id=position_id,
    )
    return transition_result


def open_paper_position(
    opportunity_signal: dict,
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Phase 7.3.5 entry path.

    Evaluation happens before lifecycle creation:

        duplicate guard
        -> orchestration
        -> risk
        -> order-plan validation
        -> CREATED
        -> VALIDATED
        -> APPROVED
        -> SUBMITTED
        -> FILLED
        -> MONITORING

    Signals that are duplicates, rejected, blocked, waiting, stale, invalid, or
    otherwise non-actionable do not create lifecycle rows.
    """
    if not isinstance(opportunity_signal, dict):
        invalid_signal: dict = {}
        reason = "Opportunity must be a dictionary."
        inspector = _record_inspector_decision(
            invalid_signal,
            final_status="REJECTED",
            final_reason=reason,
            rejection_code="INVALID_OPPORTUNITY_PAYLOAD",
            gates=[
                gate(
                    "payload_validation",
                    "FAIL",
                    reason,
                )
            ],
            order_created=False,
        )
        return {
            "status": "skipped",
            "reason": reason,
            "risk_code": "INVALID_OPPORTUNITY_PAYLOAD",
            "order_created": False,
            "inspector": inspector,
        }

    account = get_paper_account(account_name)

    if not account:
        reason = "Paper account was not found."
        _log_entry_rejection(
            opportunity_signal,
            reason=reason,
            risk_code="PAPER_ACCOUNT_NOT_FOUND",
        )
        inspector = _record_inspector_decision(
            opportunity_signal,
            final_status="ERROR",
            final_reason=reason,
            rejection_code="PAPER_ACCOUNT_NOT_FOUND",
            gates=[
                gate("payload_validation", "PASS"),
                gate("paper_account", "FAIL", reason),
            ],
            order_created=False,
        )
        return {
            "status": "error",
            "reason": reason,
            "risk_code": "PAPER_ACCOUNT_NOT_FOUND",
            "order_created": False,
            "inspector": inspector,
        }

    account_id = _safe_int(account.get("id"))

    should_open, eligibility_reason = should_open_position(
        opportunity_signal
    )
    if not should_open:
        opportunity = opportunity_signal.get("opportunity", {})
        opportunity = opportunity if isinstance(opportunity, dict) else {}
        tier = str(opportunity.get("tier") or "UNKNOWN").upper()
        tracking_only = tier in {"OBSERVE", "MONITOR"}

        inspector = _record_inspector_decision(
            opportunity_signal,
            final_status="TRACKED" if tracking_only else "REJECTED",
            final_reason=eligibility_reason,
            rejection_code=(
                "TRACKING_ONLY"
                if tracking_only
                else "FEED_NOT_ELIGIBLE"
            ),
            account_id=account_id,
            gates=[
                gate("payload_validation", "PASS"),
                gate("paper_account", "PASS"),
                gate(
                    "opportunity_feed_v2",
                    "FAIL",
                    eligibility_reason,
                    actual_value={
                        "tier": tier,
                        "score": opportunity.get("score"),
                        "paper_trade_eligible": opportunity.get(
                            "paper_trade_eligible"
                        ),
                    },
                    threshold_value="tradable tier and eligible",
                ),
            ],
            order_created=False,
        )

        return {
            "status": "tracked" if tracking_only else "skipped",
            "reason": eligibility_reason,
            "risk_code": (
                "TRACKING_ONLY"
                if tracking_only
                else "FEED_NOT_ELIGIBLE"
            ),
            "order_created": False,
            "inspector": inspector,
        }

    opportunity_signal = _build_paper_calibration_payload(
        opportunity_signal
    )

    signal_uuid = str(
        opportunity_signal.get("signal_uuid") or ""
    ).strip()
    condition_id = str(
        opportunity_signal.get("condition_id") or ""
    ).strip()

    # --------------------------------------------------------------
    # Phase 7.3.5 pre-lifecycle duplicate guard
    # --------------------------------------------------------------

    identity = order_identity_exists(
        account_id=account_id,
        signal_uuid=signal_uuid or None,
        condition_id=condition_id or None,
    )

    duplicate_signal_exists = bool(
        identity.get("duplicate_signal_exists")
    )
    market_order_exists = bool(
        identity.get("market_order_exists")
    )
    duplicate_position_exists = bool(
        signal_uuid
        and paper_position_exists(
            account_id=account_id,
            signal_uuid=signal_uuid,
        )
    )

    if (
        duplicate_signal_exists
        or duplicate_position_exists
        or market_order_exists
    ):
        if duplicate_signal_exists or duplicate_position_exists:
            reason = (
                "A paper position or lifecycle order already exists "
                "for this signal."
            )
            risk_code = "DUPLICATE_SIGNAL_SKIPPED"
        else:
            reason = (
                "An active paper position or lifecycle order already exists "
                "for this market."
            )
            risk_code = "DUPLICATE_MARKET_SKIPPED"

        _log_entry_rejection(
            opportunity_signal,
            reason=reason,
            risk_code=risk_code,
            account_id=account_id,
            details={
                "duplicate_signal_exists": duplicate_signal_exists,
                "duplicate_position_exists": duplicate_position_exists,
                "market_order_exists": market_order_exists,
                "pre_lifecycle_skip": True,
            },
        )

        inspector = _record_inspector_decision(
            opportunity_signal,
            final_status="DUPLICATE",
            final_reason=reason,
            rejection_code=risk_code,
            account_id=account_id,
            gates=[
                gate("payload_validation", "PASS"),
                gate("paper_account", "PASS"),
                gate(
                    "duplicate_guard",
                    "FAIL",
                    reason,
                    actual_value={
                        "duplicate_signal_exists": duplicate_signal_exists,
                        "duplicate_position_exists": duplicate_position_exists,
                        "market_order_exists": market_order_exists,
                    },
                    threshold_value="no existing signal or market exposure",
                ),
            ],
            order_created=False,
            metadata={
                "duplicate_signal_exists": duplicate_signal_exists,
                "duplicate_position_exists": duplicate_position_exists,
                "market_order_exists": market_order_exists,
            },
        )

        return {
            "status": "duplicate",
            "reason": reason,
            "risk_code": risk_code,
            "signal_uuid": signal_uuid,
            "condition_id": condition_id,
            "order_created": False,
            "duplicate_guard": {
                "duplicate_signal_exists": duplicate_signal_exists,
                "duplicate_position_exists": duplicate_position_exists,
                "market_order_exists": market_order_exists,
            },
            "inspector": inspector,
        }

    portfolio = _get_orchestration_portfolio_context(
        account_id=account_id,
        condition_id=condition_id,
        signal_uuid=signal_uuid,
        account_balance=_safe_float(
            account.get("total_equity")
            or account.get("cash_balance")
        ),
    )

    orchestration = evaluate_trade_orchestration(
        opportunity_signal,
        portfolio=portfolio,
        config=get_paper_orchestrator_config(),
    )

    orchestration_action = str(
        orchestration.get("orchestration_action")
        or "REJECT"
    ).upper()

    order_plan = (
        orchestration.get("order_plan")
        if isinstance(orchestration.get("order_plan"), dict)
        else {}
    )
    decision_action = order_plan.get("decision_action")

    entry_authorized = bool(
        order_plan.get("entry_authorized")
    ) and action_authorizes_entry(decision_action)

    if (
        not orchestration.get("approved")
        or orchestration_action != "APPROVE"
        or not entry_authorized
    ):
        reason = orchestration.get(
            "reason",
            "Trade Orchestrator did not approve the order.",
        )

        if not entry_authorized and orchestration.get("approved"):
            reason = (
                "Decision action does not explicitly authorize entry."
            )
            orchestration_action = "WAIT"

        risk_code = f"ORCHESTRATOR_{orchestration_action}"

        _log_entry_rejection(
            opportunity_signal,
            reason=reason,
            risk_code=risk_code,
            account_id=account_id,
            details={
                "orchestration": orchestration,
                "pre_lifecycle_skip": True,
                "order_created": False,
            },
        )

        inspector = _record_inspector_decision(
            opportunity_signal,
            final_status="REJECTED",
            final_reason=reason,
            rejection_code=risk_code,
            account_id=account_id,
            orchestration=orchestration,
            gates=[
                gate("payload_validation", "PASS"),
                gate("paper_account", "PASS"),
                gate("duplicate_guard", "PASS"),
                gate(
                    "orchestration",
                    "FAIL",
                    reason,
                    actual_value=orchestration_action,
                    threshold_value="APPROVE",
                    metadata={
                        "approved": bool(
                            orchestration.get("approved")
                        ),
                    },
                ),
                gate(
                    "entry_authorization",
                    "PASS" if entry_authorized else "FAIL",
                    (
                        "Decision action explicitly authorizes entry."
                        if entry_authorized
                        else "Decision action does not authorize entry."
                    ),
                    actual_value=decision_action,
                    threshold_value="authorized BUY action",
                ),
            ],
            order_created=False,
        )

        return {
            "status": "skipped",
            "reason": reason,
            "risk_code": risk_code,
            "orchestration": orchestration,
            "order": None,
            "order_created": False,
            "signal_uuid": signal_uuid,
            "inspector": inspector,
        }

    opportunity = opportunity_signal.get("opportunity", {})
    decision = opportunity_signal.get("decision", {})

    if not isinstance(opportunity, dict):
        opportunity = {}

    if not isinstance(decision, dict):
        decision = {}

    market_slug = opportunity_signal.get("market_slug")
    recommended_outcome = normalize_outcome(
        opportunity.get("recommended_outcome")
        or opportunity_signal.get("outcome")
    )
    opportunity_tier = str(
        opportunity.get("tier") or ""
    ).upper()

    # --------------------------------------------------------------
    # Risk evaluation before lifecycle creation
    # --------------------------------------------------------------

    risk_decision = evaluate_position_risk(
        opportunity_signal,
        account_name=account_name,
    )

    if not risk_decision.get("approved"):
        original_risk_decision = dict(risk_decision)
        original_reason = risk_decision.get(
            "reason",
            "Risk Engine rejected the position.",
        )
        original_risk_code = risk_decision.get(
            "risk_code",
            "RISK_REJECTED",
        )

        # Overnight calibration fallback:
        # Opportunity Feed, duplicate protection, orchestration, account,
        # position-count, exposure, entry-price, and live-trading blocks have
        # already passed. For paper-only calibration, use the fixed $10 stake
        # instead of discarding the sample because the production Risk Engine
        # has not yet been calibrated to Opportunity Feed V2.
        calibration_size = _safe_float(
            opportunity.get("position_size")
            or opportunity.get("recommended_position_dollars")
            or DEFAULT_PAPER_CALIBRATION_POSITION_DOLLARS
        )
        available_cash = _safe_float(
            account.get("cash_balance")
            or account.get("total_equity")
        )

        if calibration_size <= 0:
            calibration_size = DEFAULT_PAPER_CALIBRATION_POSITION_DOLLARS

        calibration_size = min(
            calibration_size,
            DEFAULT_PAPER_CALIBRATION_POSITION_DOLLARS,
            available_cash,
        )

        if calibration_size <= 0:
            reason = "Paper account has no available calibration balance."
            risk_code = "PAPER_CALIBRATION_NO_BALANCE"

            _log_entry_rejection(
                opportunity_signal,
                reason=reason,
                risk_code=risk_code,
                account_id=account_id,
                details={
                    "risk": original_risk_decision,
                    "orchestration": orchestration,
                    "pre_lifecycle_skip": True,
                    "order_created": False,
                },
            )

            return {
                "status": "skipped",
                "reason": reason,
                "risk_code": risk_code,
                "risk": original_risk_decision,
                "orchestration": orchestration,
                "order": None,
                "order_created": False,
                "signal_uuid": signal_uuid,
            }

        risk_decision = {
            "approved": True,
            "risk_code": "PAPER_CALIBRATION_OVERRIDE",
            "reason": (
                "Paper-only fixed-stake calibration override applied after "
                f"Risk Engine rejection: {original_reason}"
            ),
            "position_size": round(calibration_size, 2),
            "paper_calibration_override": True,
            "original_risk_code": original_risk_code,
            "original_risk_reason": original_reason,
            "original_risk_decision": original_risk_decision,
        }

        print("")
        print("-" * 68)
        print("NEXORA PAPER RISK CALIBRATION OVERRIDE")
        print("-" * 68)
        print(f"Market....................... {market_slug or 'UNKNOWN'}")
        print(f"Original risk code........... {original_risk_code}")
        print(f"Original reason.............. {original_reason}")
        print(f"Calibration position......... ${calibration_size:.2f}")
        print("Live trading................. DISABLED")
        print("-" * 68)

    position_size = _safe_float(
        risk_decision.get("position_size")
    )
    entry_price = _safe_float(
        opportunity.get("entry_price")
        or order_plan.get("entry_price")
    )

    if position_size <= 0 or entry_price <= 0 or entry_price >= 1:
        reason = "Risk or entry data is invalid."

        _log_entry_rejection(
            opportunity_signal,
            reason=reason,
            risk_code="INVALID_ORDER_PLAN",
            account_id=account_id,
            details={
                "risk": risk_decision,
                "orchestration": orchestration,
                "pre_lifecycle_skip": True,
                "order_created": False,
            },
        )

        inspector = _record_inspector_decision(
            opportunity_signal,
            final_status="REJECTED",
            final_reason=reason,
            rejection_code="INVALID_ORDER_PLAN",
            account_id=account_id,
            orchestration=orchestration,
            risk=risk_decision,
            gates=[
                gate("payload_validation", "PASS"),
                gate("paper_account", "PASS"),
                gate("duplicate_guard", "PASS"),
                gate("orchestration", "PASS"),
                gate("entry_authorization", "PASS"),
                gate("risk_engine", "PASS"),
                gate(
                    "order_plan_validation",
                    "FAIL",
                    reason,
                    actual_value={
                        "position_size": position_size,
                        "entry_price": entry_price,
                    },
                    threshold_value=(
                        "position_size > 0 and 0 < entry_price < 1"
                    ),
                ),
            ],
            order_created=False,
        )

        return {
            "status": "skipped",
            "reason": reason,
            "risk_code": "INVALID_ORDER_PLAN",
            "risk": risk_decision,
            "orchestration": orchestration,
            "order": None,
            "order_created": False,
            "inspector": inspector,
        }

    # --------------------------------------------------------------
    # All pre-order gates passed. Lifecycle creation begins here.
    # --------------------------------------------------------------

    order = create_order(
        opportunity_signal,
        orchestration,
    )
    _persist_lifecycle(
        order,
        account_id=account_id,
    )

    shares = round(position_size / entry_price, 8)
    now = int(time.time())

    transition = mark_validated(
        order,
        reason="Paper order payload validated.",
        timestamp=now,
    )
    if transition.get("status") != "ok":
        return {
            "status": "error",
            "reason": transition.get("reason"),
            "order": order,
            "order_created": True,
            "orchestration": orchestration,
        }

    order = transition["order"]
    _persist_lifecycle(order, account_id=account_id)

    transition = mark_approved(
        order,
        reason="Trade Orchestrator and Risk Engine approved entry.",
        metadata={
            "orchestration": orchestration,
            "risk": risk_decision,
        },
        timestamp=now,
    )
    if transition.get("status") != "ok":
        return {
            "status": "error",
            "reason": transition.get("reason"),
            "order": order,
            "order_created": True,
        }

    order = transition["order"]
    _persist_lifecycle(order, account_id=account_id)

    transition = mark_submitted(
        order,
        reason="Paper order submitted to local execution adapter.",
        metadata={
            "position_size": position_size,
            "entry_price": entry_price,
            "shares": shares,
        },
        timestamp=now,
    )
    if transition.get("status") != "ok":
        return {
            "status": "error",
            "reason": transition.get("reason"),
            "order": order,
            "order_created": True,
        }

    order = transition["order"]
    _persist_lifecycle(order, account_id=account_id)

    decision_score = _safe_float(opportunity.get("score"))
    entry_value = _safe_float(opportunity.get("entry_value"))
    wallet_quality = _safe_float(opportunity.get("wallet_quality"))
    convergence_score = _safe_float(opportunity.get("convergence"))
    pressure_score = _safe_float(opportunity.get("pressure"))
    approval_risk_code = (
        risk_decision.get("risk_code") or "APPROVED"
    )

    save_paper_trade_event(
        event_type="APPROVED",
        event_key=f"APPROVED:{signal_uuid}:{approval_risk_code}",
        account_id=account_id,
        signal_uuid=signal_uuid,
        condition_id=condition_id,
        market_slug=market_slug,
        outcome=recommended_outcome,
        risk_code=approval_risk_code,
        reason=risk_decision.get(
            "reason",
            "Risk Engine approved the position.",
        ),
        position_size=position_size,
        entry_price=entry_price,
        details={
            "risk": risk_decision,
            "orchestration": orchestration,
            "order_uuid": order.get("order_uuid"),
            "opportunity_tier": opportunity_tier,
            "decision_score": decision_score,
            "entry_value": entry_value,
        },
    )

    regime = classify_regime({
        "decision_score": decision_score,
        "entry_value": entry_value,
        "wallet_quality": wallet_quality,
        "convergence_score": convergence_score,
        "pressure_score": pressure_score,
        "entry_price": entry_price,
    })

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        # Recheck duplicates inside the entry transaction. This closes the
        # race window between the pre-lifecycle guard and position insertion.
        cur.execute(
            """
            SELECT 1
            FROM paper_positions
            WHERE account_id = ?
              AND (
                    signal_uuid = ?
                    OR (
                        condition_id = ?
                        AND status = 'OPEN'
                    )
                  )
            LIMIT 1
            """,
            (
                account_id,
                signal_uuid,
                condition_id,
            ),
        )

        if cur.fetchone() is not None:
            raise sqlite3.IntegrityError(
                "A position was created for this signal or market "
                "during entry processing."
            )

        cur.execute(
            """
            SELECT cash_balance
            FROM paper_accounts
            WHERE id = ?
            """,
            (account_id,),
        )
        current_account = cur.fetchone()

        if not current_account:
            raise sqlite3.DatabaseError(
                "Paper account disappeared during entry."
            )

        current_cash = _safe_float(
            current_account["cash_balance"]
        )

        if current_cash < position_size:
            raise sqlite3.DatabaseError(
                "Insufficient paper cash balance."
            )

        cur.execute(
            """
            INSERT INTO paper_positions (
                account_id,
                signal_uuid,
                condition_id,
                market_slug,
                outcome,
                opportunity_tier,
                status,
                decision_score,
                entry_value,
                wallet_quality,
                convergence_score,
                pressure_score,
                entry_price,
                current_price,
                position_size,
                shares,
                unrealized_pnl,
                realized_pnl,
                roi_pct,
                opened_at,
                updated_at,
                opportunity_json,
                decision_json,
                regime_key,
                regime_label,
                regime_confidence,
                regime_json
            )
            VALUES (
                ?, ?, ?, ?,
                ?, ?, 'OPEN',
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                0, 0, 0,
                ?, ?,
                ?, ?,
                ?, ?, ?, ?
            )
            """,
            (
                account_id,
                signal_uuid,
                condition_id,
                market_slug,
                recommended_outcome,
                opportunity_tier,
                decision_score,
                entry_value,
                wallet_quality,
                convergence_score,
                pressure_score,
                entry_price,
                entry_price,
                position_size,
                shares,
                now,
                now,
                _json_dumps(opportunity),
                _json_dumps(decision),
                regime["key"],
                regime["label"],
                regime["confidence"],
                _json_dumps(regime),
            ),
        )

        position_id = cur.lastrowid

        cur.execute(
            """
            UPDATE paper_accounts
            SET
                cash_balance = cash_balance - ?,
                reserved_balance = reserved_balance + ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                position_size,
                position_size,
                now,
                account_id,
            ),
        )

        conn.commit()

    except (sqlite3.Error, ValueError) as exc:
        conn.rollback()

        failed = mark_failed(
            order,
            reason=str(exc),
            metadata={"risk": risk_decision},
        )
        if failed.get("status") == "ok":
            order = failed["order"]
            _persist_lifecycle(
                order,
                account_id=account_id,
            )

        _log_entry_rejection(
            opportunity_signal,
            reason=str(exc),
            risk_code="DATABASE_ENTRY_ERROR",
            account_id=account_id,
            details={
                "risk": risk_decision,
                "orchestration": orchestration,
                "order_uuid": order.get("order_uuid"),
                "order_created": True,
            },
        )

        inspector = _record_inspector_decision(
            opportunity_signal,
            final_status="ERROR",
            final_reason=str(exc),
            rejection_code="DATABASE_ENTRY_ERROR",
            account_id=account_id,
            orchestration=orchestration,
            risk=risk_decision,
            order=order,
            order_created=True,
            gates=[
                gate("payload_validation", "PASS"),
                gate("paper_account", "PASS"),
                gate("duplicate_guard", "PASS"),
                gate("orchestration", "PASS"),
                gate("entry_authorization", "PASS"),
                gate("risk_engine", "PASS"),
                gate("order_plan_validation", "PASS"),
                gate(
                    "position_commit",
                    "FAIL",
                    str(exc),
                ),
            ],
        )

        return {
            "status": "error",
            "reason": str(exc),
            "risk_code": "DATABASE_ENTRY_ERROR",
            "signal_uuid": signal_uuid,
            "orchestration": orchestration,
            "order": order,
            "order_created": True,
            "inspector": inspector,
        }

    finally:
        conn.close()

    filled = mark_filled(
        order,
        filled_price=entry_price,
        filled_size_dollars=position_size,
        filled_quantity=shares,
        reason="Paper position committed and filled.",
        metadata={"position_id": position_id},
        timestamp=now,
    )
    if filled.get("status") != "ok":
        return {
            "status": "error",
            "reason": filled.get("reason"),
            "position_id": position_id,
            "order": order,
            "order_created": True,
        }

    order = filled["order"]
    _persist_lifecycle(
        order,
        account_id=account_id,
        position_id=position_id,
    )

    monitoring = mark_monitoring(
        order,
        reason="Paper position entered active monitoring.",
        metadata={"position_id": position_id},
        timestamp=now,
    )
    if monitoring.get("status") != "ok":
        return {
            "status": "error",
            "reason": monitoring.get("reason"),
            "position_id": position_id,
            "order": order,
            "order_created": True,
        }

    order = monitoring["order"]
    _persist_lifecycle(
        order,
        account_id=account_id,
        position_id=position_id,
    )

    save_paper_trade_event(
        event_type="OPENED",
        event_key=f"OPENED:{position_id}",
        account_id=account_id,
        position_id=position_id,
        signal_uuid=signal_uuid,
        condition_id=condition_id,
        market_slug=market_slug,
        outcome=recommended_outcome,
        risk_code=approval_risk_code,
        reason="Paper position opened successfully.",
        position_size=position_size,
        entry_price=entry_price,
        details={
            "order_uuid": order.get("order_uuid"),
            "order_state": order.get("state"),
            "shares": shares,
            "opportunity_tier": opportunity_tier,
            "decision_score": decision_score,
            "entry_value": entry_value,
            "wallet_quality": wallet_quality,
            "convergence_score": convergence_score,
            "pressure_score": pressure_score,
            "risk": risk_decision,
            "orchestration": orchestration,
        },
        created_at=now,
    )

    inspector = _record_inspector_decision(
        opportunity_signal,
        final_status="OPENED",
        final_reason="Paper position opened successfully.",
        rejection_code=None,
        account_id=account_id,
        orchestration=orchestration,
        risk=risk_decision,
        order=order,
        position_id=position_id,
        order_created=True,
        gates=[
            gate("payload_validation", "PASS"),
            gate("paper_account", "PASS"),
            gate("duplicate_guard", "PASS"),
            gate("orchestration", "PASS"),
            gate(
                "entry_authorization",
                "PASS",
                actual_value=decision_action,
            ),
            gate(
                "risk_engine",
                "PASS",
                actual_value=approval_risk_code,
            ),
            gate(
                "order_plan_validation",
                "PASS",
                actual_value={
                    "position_size": position_size,
                    "entry_price": entry_price,
                },
            ),
            gate(
                "position_commit",
                "PASS",
                actual_value=position_id,
            ),
            gate(
                "order_lifecycle",
                "PASS",
                actual_value=order.get("state"),
                threshold_value="MONITORING",
            ),
        ],
        metadata={
            "shares": shares,
            "opportunity_tier": opportunity_tier,
            "decision_score": decision_score,
        },
    )

    return {
        "status": "opened",
        "position_id": position_id,
        "account_id": account_id,
        "signal_uuid": signal_uuid,
        "condition_id": condition_id,
        "market_slug": market_slug,
        "outcome": recommended_outcome,
        "opportunity_tier": opportunity_tier,
        "entry_price": entry_price,
        "position_size": position_size,
        "shares": shares,
        "decision_score": decision_score,
        "risk_code": approval_risk_code,
        "risk": risk_decision,
        "orchestration": orchestration,
        "order": order,
        "order_created": True,
        "opened_at": now,
        "inspector": inspector,
    }


def process_new_opportunities(
    opportunities: list[dict],
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Process ranked opportunities and expose every pipeline disposition.
    """
    results: list[dict] = []

    opened = 0
    duplicates = 0
    skipped = 0
    tracked = 0
    errors = 0
    sent_to_execution = 0
    orchestrator_rejected = 0
    risk_rejected = 0

    tier_counts = {
        "ELITE": 0,
        "PRIME": 0,
        "WATCH": 0,
        "OBSERVE": 0,
        "MONITOR": 0,
    }

    for opportunity_signal in opportunities:
        opportunity = (
            opportunity_signal.get("opportunity", {})
            if isinstance(opportunity_signal, dict)
            else {}
        )
        opportunity = opportunity if isinstance(opportunity, dict) else {}
        tier = str(opportunity.get("tier") or "").upper()
        if tier in tier_counts:
            tier_counts[tier] += 1

        if bool(opportunity.get("paper_trade_eligible")):
            sent_to_execution += 1

        result = open_paper_position(
            opportunity_signal,
            account_name=account_name,
        )
        results.append(result)

        status = result.get("status")
        risk_code = str(result.get("risk_code") or "")

        if status == "opened":
            opened += 1
        elif status == "duplicate":
            duplicates += 1
        elif status == "tracked":
            tracked += 1
        elif status == "skipped":
            skipped += 1
            if risk_code.startswith("ORCHESTRATOR_"):
                orchestrator_rejected += 1
            elif risk_code not in {
                "FEED_NOT_ELIGIBLE",
                "TRACKING_ONLY",
            }:
                risk_rejected += 1
        else:
            errors += 1

    rejected_results = [
        result
        for result in results
        if result.get("status") == "skipped"
        and str(result.get("risk_code") or "") not in {
            "FEED_NOT_ELIGIBLE",
            "TRACKING_ONLY",
        }
    ]

    for result in rejected_results:
        print("")
        print("-" * 68)
        print("NEXORA PAPER ENTRY REJECTION")
        print("-" * 68)
        print(
            f"Signal....................... "
            f"{result.get('signal_uuid') or 'UNKNOWN'}"
        )
        print(
            f"Risk code.................... "
            f"{result.get('risk_code') or 'UNKNOWN'}"
        )
        print(
            f"Reason....................... "
            f"{result.get('reason') or 'UNKNOWN'}"
        )
        print("-" * 68)

    print("")
    print("=" * 64)
    print("NEXORA PAPER-TRADING V2 PIPELINE")
    print("=" * 64)
    print(f"Ranked opportunities.......... {len(opportunities)}")
    print(
        "ELITE / PRIME / WATCH........ "
        f"{tier_counts['ELITE']} / {tier_counts['PRIME']} / "
        f"{tier_counts['WATCH']}"
    )
    print(
        "OBSERVE / MONITOR............. "
        f"{tier_counts['OBSERVE']} / {tier_counts['MONITOR']}"
    )
    print(f"Sent to execution............. {sent_to_execution}")
    print(f"Tracking only................. {tracked}")
    print(f"Orchestrator rejected......... {orchestrator_rejected}")
    print(f"Risk/other rejected........... {risk_rejected}")
    print(f"Duplicates.................... {duplicates}")
    print(f"Opened........................ {opened}")
    print(f"Errors........................ {errors}")
    print("=" * 64)

    return {
        "phase": PHASE,
        "mode": MODE,
        "processed": len(opportunities),
        "ranked": len(opportunities),
        "tier_counts": tier_counts,
        "sent_to_execution": sent_to_execution,
        "tracked": tracked,
        "opened": opened,
        "duplicates": duplicates,
        "duplicate_skips": duplicates,
        "skipped": skipped,
        "orchestrator_rejected": orchestrator_rejected,
        "risk_rejected": risk_rejected,
        "pre_lifecycle_skips": sum(
            1
            for result in results
            if result.get("order_created") is False
        ),
        "orders_created": sum(
            1
            for result in results
            if result.get("order_created") is True
        ),
        "errors": errors,
        "inspector_records": sum(
            1
            for result in results
            if isinstance(result.get("inspector"), dict)
            and result["inspector"].get("status") == "ok"
        ),
        "inspector_errors": sum(
            1
            for result in results
            if isinstance(result.get("inspector"), dict)
            and result["inspector"].get("status") == "error"
        ),
        "results": results,
    }


def _parse_json_list(value: Any) -> list:
    if value is None:
        return []

    if isinstance(value, list):
        return value

    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    return []


def _extract_outcome_price(
    market_row: dict,
    target_outcome: str,
) -> float | None:
    """
    Extract the current price for one outcome from a stored market row.

    This first checks raw_json because Gamma market payloads usually
    contain outcomes and outcomePrices arrays there.
    """
    raw_json = market_row.get("raw_json")
    market_data: dict = {}

    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                market_data = parsed
        except (TypeError, ValueError, json.JSONDecodeError):
            market_data = {}

    outcomes = _parse_json_list(
        market_data.get("outcomes")
        or market_row.get("outcomes")
    )
    prices = _parse_json_list(
        market_data.get("outcomePrices")
        or market_data.get("outcome_prices")
        or market_row.get("outcomePrices")
    )

    if not outcomes or not prices or len(outcomes) != len(prices):
        return None

    normalized_target = normalize_outcome(target_outcome)

    for index, outcome in enumerate(outcomes):
        if normalize_outcome(outcome) != normalized_target:
            continue

        price = _safe_float(prices[index], default=-1.0)

        if 0.0 <= price <= 1.0:
            return price

    return None


def get_latest_market_price(
    condition_id: str,
    outcome: str,
) -> float | None:
    """
    Return the newest locally stored price for an outcome.

    This deliberately uses the local markets table so the paper engine
    stays independent of the web UI and external API calls.
    """
    if not condition_id or not outcome:
        return None

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT *
            FROM markets
            WHERE condition_id = ?
            LIMIT 1
            """,
            (condition_id,),
        )

        row = cur.fetchone()

        if not row:
            return None

        return _extract_outcome_price(
            dict(row),
            outcome,
        )

    finally:
        conn.close()


def _calculate_position_metrics(
    *,
    entry_price: float,
    current_price: float,
    shares: float,
    position_size: float,
) -> dict:
    current_value = max(0.0, shares * current_price)
    unrealized_pnl = current_value - position_size
    roi_pct = (
        (unrealized_pnl / position_size) * 100
        if position_size > 0
        else 0.0
    )

    return {
        "current_value": round(current_value, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "roi_pct": round(roi_pct, 2),
    }


def _recalculate_account_equity(
    cur,
    *,
    account_id: int,
    now: int,
    create_snapshot: bool = True,
) -> dict:
    """
    Reconcile one paper account from database truth.

    Total equity equals cash plus the current market value of all open
    positions. Reserved balance tracks original capital committed.
    """
    cur.execute(
        """
        SELECT
            cash_balance,
            realized_pnl
        FROM paper_accounts
        WHERE id = ?
        """,
        (account_id,),
    )

    account = cur.fetchone()

    if not account:
        raise ValueError("Paper account was not found.")

    cur.execute(
        """
        SELECT
            COALESCE(SUM(position_size), 0) AS reserved_balance,
            COALESCE(
                SUM(shares * COALESCE(current_price, entry_price)),
                0
            ) AS open_position_value,
            COALESCE(SUM(unrealized_pnl), 0) AS unrealized_pnl
        FROM paper_positions
        WHERE account_id = ?
          AND status = 'OPEN'
        """,
        (account_id,),
    )

    open_totals = cur.fetchone()

    cash_balance = _safe_float(account["cash_balance"])
    realized_pnl = _safe_float(account["realized_pnl"])
    reserved_balance = _safe_float(
        open_totals["reserved_balance"]
    )
    open_position_value = _safe_float(
        open_totals["open_position_value"]
    )
    unrealized_pnl = _safe_float(
        open_totals["unrealized_pnl"]
    )
    total_equity = cash_balance + open_position_value

    cur.execute(
        """
        UPDATE paper_accounts
        SET
            reserved_balance = ?,
            total_equity = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            round(reserved_balance, 2),
            round(total_equity, 2),
            now,
            account_id,
        ),
    )

    if create_snapshot:
        cur.execute(
            """
            INSERT INTO paper_equity_snapshots (
                account_id,
                cash_balance,
                reserved_balance,
                open_position_value,
                realized_pnl,
                unrealized_pnl,
                total_equity,
                snapshot_created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                round(cash_balance, 2),
                round(reserved_balance, 2),
                round(open_position_value, 2),
                round(realized_pnl, 2),
                round(unrealized_pnl, 2),
                round(total_equity, 2),
                now,
            ),
        )

    return {
        "cash_balance": round(cash_balance, 2),
        "reserved_balance": round(reserved_balance, 2),
        "open_position_value": round(open_position_value, 2),
        "realized_pnl": round(realized_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "total_equity": round(total_equity, 2),
    }


def update_open_positions(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Mark all open positions to the newest locally stored market prices.
    """
    account = get_paper_account(account_name)

    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "updated": 0,
            "missing_prices": 0,
        }

    account_id = _safe_int(account.get("id"))
    now = int(time.time())
    updated = 0
    missing_prices = 0
    results: list[dict] = []

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            """
            SELECT *
            FROM paper_positions
            WHERE account_id = ?
              AND status = 'OPEN'
            ORDER BY opened_at ASC
            """,
            (account_id,),
        )

        positions = [dict(row) for row in cur.fetchall()]

        for position in positions:
            current_price = get_latest_market_price(
                str(position.get("condition_id") or ""),
                str(position.get("outcome") or ""),
            )

            if current_price is None:
                missing_prices += 1
                results.append(
                    {
                        "position_id": position["id"],
                        "status": "missing_price",
                    }
                )
                continue

            metrics = _calculate_position_metrics(
                entry_price=_safe_float(position.get("entry_price")),
                current_price=current_price,
                shares=_safe_float(position.get("shares")),
                position_size=_safe_float(position.get("position_size")),
            )

            cur.execute(
                """
                UPDATE paper_positions
                SET
                    current_price = ?,
                    unrealized_pnl = ?,
                    roi_pct = ?,
                    updated_at = ?
                WHERE id = ?
                  AND status = 'OPEN'
                """,
                (
                    current_price,
                    metrics["unrealized_pnl"],
                    metrics["roi_pct"],
                    now,
                    position["id"],
                ),
            )

            updated += cur.rowcount
            results.append(
                {
                    "position_id": position["id"],
                    "status": "updated",
                    "current_price": current_price,
                    **metrics,
                }
            )

        account_summary = _recalculate_account_equity(
            cur,
            account_id=account_id,
            now=now,
            create_snapshot=True,
        )

        conn.commit()

        return {
            "status": "ok",
            "positions_checked": len(positions),
            "updated": updated,
            "missing_prices": missing_prices,
            "account": account_summary,
            "results": results,
        }

    except (sqlite3.Error, ValueError) as exc:
        conn.rollback()

        return {
            "status": "error",
            "reason": str(exc),
            "updated": updated,
            "missing_prices": missing_prices,
        }

    finally:
        conn.close()


def _settle_one_position(
    cur,
    *,
    position: dict,
    winning_outcome: str,
    resolved_at: int,
) -> dict:
    """
    Close one position at binary settlement value: 1 for a win, 0 for
    a loss.
    """
    predicted_outcome = normalize_outcome(position.get("outcome"))
    normalized_winner = normalize_outcome(winning_outcome)
    won = predicted_outcome == normalized_winner
    exit_price = 1.0 if won else 0.0

    position_size = _safe_float(position.get("position_size"))
    shares = _safe_float(position.get("shares"))
    payout = shares * exit_price
    realized_pnl = payout - position_size
    roi_pct = (
        (realized_pnl / position_size) * 100
        if position_size > 0
        else 0.0
    )
    result = "WIN" if won else "LOSS"
    close_reason = "MARKET_RESOLVED"

    cur.execute(
        """
        UPDATE paper_positions
        SET
            status = 'CLOSED',
            current_price = ?,
            exit_price = ?,
            unrealized_pnl = 0,
            realized_pnl = ?,
            roi_pct = ?,
            winning_outcome = ?,
            close_reason = ?,
            updated_at = ?,
            closed_at = ?
        WHERE id = ?
          AND status = 'OPEN'
        """,
        (
            exit_price,
            exit_price,
            round(realized_pnl, 2),
            round(roi_pct, 2),
            winning_outcome,
            close_reason,
            resolved_at,
            resolved_at,
            position["id"],
        ),
    )

    cur.execute(
        """
        INSERT INTO paper_trades (
            account_id,
            position_id,
            signal_uuid,
            condition_id,
            market_slug,
            outcome,
            entry_price,
            exit_price,
            position_size,
            shares,
            realized_pnl,
            roi_pct,
            result,
            close_reason,
            opened_at,
            closed_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            position["account_id"],
            position["id"],
            position.get("signal_uuid"),
            position.get("condition_id"),
            position.get("market_slug"),
            position.get("outcome"),
            _safe_float(position.get("entry_price")),
            exit_price,
            position_size,
            shares,
            round(realized_pnl, 2),
            round(roi_pct, 2),
            result,
            close_reason,
            position.get("opened_at"),
            resolved_at,
        ),
    )

    cur.execute(
        """
        UPDATE paper_accounts
        SET
            cash_balance = cash_balance + ?,
            realized_pnl = realized_pnl + ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            round(payout, 2),
            round(realized_pnl, 2),
            resolved_at,
            position["account_id"],
        ),
    )

    return {
        "position_id": position["id"],
        "account_id": position["account_id"],
        "signal_uuid": position.get("signal_uuid"),
        "condition_id": position.get("condition_id"),
        "market_slug": position.get("market_slug"),
        "outcome": position.get("outcome"),
        "entry_price": _safe_float(position.get("entry_price")),
        "position_size": round(position_size, 2),
        "result": result,
        "winning_outcome": winning_outcome,
        "close_reason": close_reason,
        "exit_price": exit_price,
        "payout": round(payout, 2),
        "realized_pnl": round(realized_pnl, 2),
        "roi_pct": round(roi_pct, 2),
        "closed_at": resolved_at,
    }


def settle_resolved_positions(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Close all open positions whose markets have resolved locally.
    """
    account = get_paper_account(account_name)

    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "closed": 0,
        }

    account_id = _safe_int(account.get("id"))
    now = int(time.time())
    results: list[dict] = []

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            """
            SELECT
                p.*,
                m.winning_outcome AS market_winning_outcome,
                m.resolved_at AS market_resolved_at
            FROM paper_positions AS p
            INNER JOIN markets AS m
                ON m.condition_id = p.condition_id
            WHERE p.account_id = ?
              AND p.status = 'OPEN'
              AND m.resolved = 1
              AND m.winning_outcome IS NOT NULL
              AND TRIM(m.winning_outcome) != ''
            ORDER BY p.opened_at ASC
            """,
            (account_id,),
        )

        positions = [dict(row) for row in cur.fetchall()]

        for position in positions:
            results.append(
                _settle_one_position(
                    cur,
                    position=position,
                    winning_outcome=position["market_winning_outcome"],
                    resolved_at=_safe_int(
                        position.get("market_resolved_at"),
                        default=now,
                    ),
                )
            )

        account_summary = _recalculate_account_equity(
            cur,
            account_id=account_id,
            now=now,
            create_snapshot=True,
        )

        conn.commit()

        for result in results:
            save_paper_trade_event(
                event_type="CLOSED",
                event_key=f"CLOSED:{result['position_id']}",
                account_id=result.get("account_id"),
                position_id=result.get("position_id"),
                signal_uuid=result.get("signal_uuid"),
                condition_id=result.get("condition_id"),
                market_slug=result.get("market_slug"),
                outcome=result.get("outcome"),
                risk_code=result.get("close_reason"),
                reason=(
                    f"Position closed as {result.get('result')} "
                    f"after market resolution."
                ),
                position_size=result.get("position_size", 0),
                entry_price=result.get("entry_price", 0),
                exit_price=result.get("exit_price", 0),
                realized_pnl=result.get("realized_pnl", 0),
                roi_pct=result.get("roi_pct", 0),
                details={
                    "result": result.get("result"),
                    "winning_outcome": result.get(
                        "winning_outcome"
                    ),
                    "payout": result.get("payout"),
                },
                created_at=result.get("closed_at"),
            )

        return {
            "status": "ok",
            "checked": len(positions),
            "closed": len(results),
            "wins": sum(
                1 for result in results
                if result["result"] == "WIN"
            ),
            "losses": sum(
                1 for result in results
                if result["result"] == "LOSS"
            ),
            "account": account_summary,
            "results": results,
        }

    except (sqlite3.Error, ValueError) as exc:
        conn.rollback()

        return {
            "status": "error",
            "reason": str(exc),
            "closed": 0,
        }

    finally:
        conn.close()


def run_paper_trading_cycle(
    opportunities: list[dict] | None = None,
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Run one complete paper-trading cycle.

    Order matters:
    1. Settle markets that already resolved.
    2. Mark remaining positions to market.
    3. Open newly qualified opportunities.
    4. Recalculate account equity again.
    """
    opportunities = opportunities or []

    settlement = settle_resolved_positions(
        account_name=account_name
    )
    mark_to_market = update_open_positions(
        account_name=account_name
    )
    entries = process_new_opportunities(
        opportunities,
        account_name=account_name,
    )

    account = get_paper_account(account_name)

    if account:
        conn = get_connection()

        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            final_account = _recalculate_account_equity(
                cur,
                account_id=_safe_int(account.get("id")),
                now=int(time.time()),
                create_snapshot=True,
            )
            conn.commit()

        except (sqlite3.Error, ValueError) as exc:
            conn.rollback()
            final_account = {
                "status": "error",
                "reason": str(exc),
            }

        finally:
            conn.close()
    else:
        final_account = None

    return {
        "settlement": settlement,
        "mark_to_market": mark_to_market,
        "entries": entries,
        "account": final_account,
    }


def get_paper_equity_history(
    account_name: str = DEFAULT_ACCOUNT_NAME,
    limit: int = 500,
) -> list[dict]:
    account = get_paper_account(account_name)

    if not account:
        return []

    safe_limit = max(1, min(int(limit), 5000))
    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT *
            FROM paper_equity_snapshots
            WHERE account_id = ?
            ORDER BY snapshot_created_at DESC, id DESC
            LIMIT ?
            """,
            (
                account["id"],
                safe_limit,
            ),
        )

        rows = [dict(row) for row in cur.fetchall()]
        rows.reverse()
        return rows

    finally:
        conn.close()


def get_paper_trading_dashboard(
    account_name: str = DEFAULT_ACCOUNT_NAME,
    open_limit: int = 100,
    closed_limit: int = 100,
) -> dict:
    """
    Return all data needed by a future Portfolio page.
    """
    account = get_paper_account(account_name)

    if not account:
        return {
            "account": None,
            "summary": {},
            "open_positions": [],
            "closed_trades": [],
            "trade_events": [],
            "equity_history": [],
        }

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM paper_positions
            WHERE account_id = ?
              AND status = 'OPEN'
            ORDER BY opened_at DESC
            LIMIT ?
            """,
            (
                account["id"],
                max(1, min(int(open_limit), 500)),
            ),
        )
        open_positions = [
            dict(row)
            for row in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT *
            FROM paper_trades
            WHERE account_id = ?
            ORDER BY closed_at DESC
            LIMIT ?
            """,
            (
                account["id"],
                max(1, min(int(closed_limit), 500)),
            ),
        )
        closed_trades = [
            dict(row)
            for row in cur.fetchall()
        ]

        wins = sum(
            1 for trade in closed_trades
            if trade.get("result") == "WIN"
        )
        losses = sum(
            1 for trade in closed_trades
            if trade.get("result") == "LOSS"
        )
        total_closed = wins + losses
        win_rate = (
            round((wins / total_closed) * 100, 2)
            if total_closed
            else 0.0
        )

        unrealized_pnl = round(
            sum(
                _safe_float(position.get("unrealized_pnl"))
                for position in open_positions
            ),
            2,
        )

        return {
            "account": account,
            "summary": {
                "open_positions": len(open_positions),
                "closed_trades": total_closed,
                "wins": wins,
                "losses": losses,
                "win_rate": win_rate,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl": round(
                    _safe_float(account.get("realized_pnl")),
                    2,
                ),
                "cash_balance": round(
                    _safe_float(account.get("cash_balance")),
                    2,
                ),
                "reserved_balance": round(
                    _safe_float(account.get("reserved_balance")),
                    2,
                ),
                "total_equity": round(
                    _safe_float(account.get("total_equity")),
                    2,
                ),
            },
            "open_positions": open_positions,
            "closed_trades": closed_trades,
            "trade_events": get_recent_paper_trade_events(
                limit=100,
                account_id=_safe_int(account.get("id")),
            ),
            "orders": get_recent_orders(
                account_id=_safe_int(account.get("id")),
                limit=100,
            ),
            "equity_history": get_paper_equity_history(
                account_name=account_name,
                limit=500,
            ),
        }

    finally:
        conn.close()
