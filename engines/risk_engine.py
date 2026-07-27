import time
from dataclasses import asdict, dataclass
from typing import Any

from core.database import get_connection, get_paper_account


DEFAULT_ACCOUNT_NAME = "Nexora Paper"

# ---------------------------------------------------------------------
# RISK CONFIGURATION
# ---------------------------------------------------------------------

MAX_OPEN_POSITIONS = 10
MAX_TOTAL_EXPOSURE_PCT = 0.40
MAX_MARKET_EXPOSURE_PCT = 0.15
MAX_POSITIONS_PER_MARKET = 2
MAX_DAILY_REALIZED_LOSS = 250.00

MIN_POSITION_SIZE = 10.00
MAX_POSITION_SIZE = 250.00

BASE_TIER_POSITION_PCT = {
    "ELITE": 0.020,
    "PRIME": 0.010,
    "WATCH": 0.005,
}

MIN_TRADABLE_SCORE = {
    "ELITE": 72.0,
    "PRIME": 68.0,
    "WATCH": 64.0,
}


@dataclass
class RiskDecision:
    approved: bool
    reason: str
    position_size: float
    risk_code: str
    portfolio: dict
    sizing: dict

    def to_dict(self) -> dict:
        return asdict(self)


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


def _normalize_tier(value: Any) -> str:
    return str(value or "").strip().upper()


def _today_start_epoch() -> int:
    now = time.localtime()

    return int(
        time.mktime(
            (
                now.tm_year,
                now.tm_mon,
                now.tm_mday,
                0,
                0,
                0,
                now.tm_wday,
                now.tm_yday,
                now.tm_isdst,
            )
        )
    )


def _extract_metric(
    opportunity_signal: dict,
    *keys: str,
) -> float:
    opportunity = opportunity_signal.get(
        "opportunity",
        {},
    )
    decision = opportunity_signal.get(
        "decision",
        {},
    )

    if not isinstance(opportunity, dict):
        opportunity = {}

    if not isinstance(decision, dict):
        decision = {}

    components = decision.get(
        "components",
        {},
    )

    if not isinstance(components, dict):
        components = {}

    for key in keys:
        for source in (
            opportunity,
            decision,
            components,
            opportunity_signal,
        ):
            if key in source and source.get(key) is not None:
                return _safe_float(source.get(key))

    return 0.0


def get_portfolio_risk_summary(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Return the current portfolio state used by the Risk Engine.

    Exposure is measured using original committed capital from
    paper_positions.position_size.
    """
    account = get_paper_account(account_name)

    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "account_id": 0,
            "open_positions": 0,
            "committed_capital": 0.0,
            "reserved_balance": 0.0,
            "cash_balance": 0.0,
            "total_equity": 0.0,
            "total_exposure_pct": 0.0,
            "daily_realized_pnl": 0.0,
            "daily_loss_limit_hit": False,
            "trading_status": "PAUSED",
        }

    account_id = _safe_int(
        account.get("id")
    )
    cash_balance = _safe_float(
        account.get("cash_balance")
    )
    reserved_balance = _safe_float(
        account.get("reserved_balance")
    )
    total_equity = _safe_float(
        account.get("total_equity")
    )
    today_start = _today_start_epoch()

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                COUNT(*) AS open_positions,
                COALESCE(SUM(position_size), 0)
                    AS committed_capital
            FROM paper_positions
            WHERE account_id = ?
              AND status = 'OPEN'
            """,
            (account_id,),
        )

        open_row = cur.fetchone()

        open_positions = _safe_int(
            open_row["open_positions"]
        )
        committed_capital = _safe_float(
            open_row["committed_capital"]
        )

        cur.execute(
            """
            SELECT
                COALESCE(SUM(realized_pnl), 0)
                    AS daily_realized_pnl
            FROM paper_trades
            WHERE account_id = ?
              AND closed_at >= ?
            """,
            (
                account_id,
                today_start,
            ),
        )

        pnl_row = cur.fetchone()

        daily_realized_pnl = _safe_float(
            pnl_row["daily_realized_pnl"]
        )

        exposure_base = total_equity

        if exposure_base <= 0:
            exposure_base = (
                cash_balance
                + committed_capital
            )

        total_exposure_pct = (
            committed_capital / exposure_base
            if exposure_base > 0
            else 0.0
        )

        daily_loss_limit_hit = (
            daily_realized_pnl
            <= -abs(MAX_DAILY_REALIZED_LOSS)
        )

        trading_status = "ACTIVE"

        if daily_loss_limit_hit:
            trading_status = "PAUSED_DAILY_LOSS"

        elif open_positions >= MAX_OPEN_POSITIONS:
            trading_status = "PAUSED_POSITION_LIMIT"

        elif (
            total_exposure_pct
            >= MAX_TOTAL_EXPOSURE_PCT
        ):
            trading_status = "PAUSED_EXPOSURE_LIMIT"

        return {
            "status": "ok",
            "account_id": account_id,
            "open_positions": open_positions,
            "max_open_positions": MAX_OPEN_POSITIONS,
            "committed_capital": round(
                committed_capital,
                2,
            ),
            "reserved_balance": round(
                reserved_balance,
                2,
            ),
            "cash_balance": round(
                cash_balance,
                2,
            ),
            "total_equity": round(
                total_equity,
                2,
            ),
            "total_exposure_pct": round(
                total_exposure_pct,
                6,
            ),
            "max_total_exposure_pct":
                MAX_TOTAL_EXPOSURE_PCT,
            "daily_realized_pnl": round(
                daily_realized_pnl,
                2,
            ),
            "max_daily_realized_loss":
                MAX_DAILY_REALIZED_LOSS,
            "daily_loss_limit_hit":
                daily_loss_limit_hit,
            "trading_status": trading_status,
        }

    finally:
        conn.close()


def get_market_risk_summary(
    *,
    account_id: int,
    condition_id: str,
    total_equity: float,
) -> dict:
    """
    Return open-position count and committed exposure
    for one market.
    """
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                COUNT(*) AS position_count,
                COALESCE(SUM(position_size), 0)
                    AS market_exposure
            FROM paper_positions
            WHERE account_id = ?
              AND condition_id = ?
              AND status = 'OPEN'
            """,
            (
                account_id,
                condition_id,
            ),
        )

        row = cur.fetchone()

        position_count = _safe_int(
            row["position_count"]
        )
        market_exposure = _safe_float(
            row["market_exposure"]
        )

        market_exposure_pct = (
            market_exposure / total_equity
            if total_equity > 0
            else 0.0
        )

        return {
            "condition_id": condition_id,
            "position_count": position_count,
            "max_positions_per_market":
                MAX_POSITIONS_PER_MARKET,
            "market_exposure": round(
                market_exposure,
                2,
            ),
            "market_exposure_pct": round(
                market_exposure_pct,
                6,
            ),
            "max_market_exposure_pct":
                MAX_MARKET_EXPOSURE_PCT,
        }

    finally:
        conn.close()


def _score_multiplier(score: float) -> float:
    if score >= 94:
        return 1.25

    if score >= 88:
        return 1.10

    if score >= 82:
        return 1.00

    if score >= 76:
        return 0.85

    if score >= 70:
        return 0.70

    return 0.55


def _smart_money_multiplier(
    *,
    smart_money_index: float,
    elite_consensus: float,
    institutional_capital: float,
) -> float:
    values = [
        value
        for value in (
            smart_money_index,
            elite_consensus,
            institutional_capital,
        )
        if value > 0
    ]

    if not values:
        return 1.0

    composite = sum(values) / len(values)

    if composite >= 90:
        return 1.15

    if composite >= 80:
        return 1.08

    if composite >= 70:
        return 1.03

    if composite < 50:
        return 0.85

    return 1.0


def calculate_dynamic_position_size(
    *,
    opportunity_signal: dict,
    cash_balance: float,
    total_equity: float,
) -> dict:
    """
    Calculate a dynamic position size using:
    - opportunity tier
    - decision score
    - Smart Money Index
    - Elite Consensus
    - Institutional Capital

    Final sizing always respects available cash and
    hard minimum/maximum position limits.
    """
    opportunity = opportunity_signal.get(
        "opportunity",
        {},
    )

    if not isinstance(opportunity, dict):
        opportunity = {}

    tier = _normalize_tier(
        opportunity.get("tier")
    )

    base_pct = BASE_TIER_POSITION_PCT.get(
        tier,
        0.0,
    )

    score = _extract_metric(
        opportunity_signal,
        "score",
        "decision_score",
    )

    smart_money_index = _extract_metric(
        opportunity_signal,
        "smart_money_index",
    )

    elite_consensus = _extract_metric(
        opportunity_signal,
        "elite_consensus",
    )

    institutional_capital = _extract_metric(
        opportunity_signal,
        "institutional_capital",
    )

    if (
        base_pct <= 0
        or cash_balance <= 0
        or total_equity <= 0
    ):
        return {
            "position_size": 0.0,
            "tier": tier,
            "base_pct": base_pct,
            "final_pct": 0.0,
            "score": score,
            "score_multiplier": 0.0,
            "smart_money_multiplier": 0.0,
        }

    score_mult = _score_multiplier(score)

    smart_money_mult = _smart_money_multiplier(
        smart_money_index=smart_money_index,
        elite_consensus=elite_consensus,
        institutional_capital=
            institutional_capital,
    )

    final_pct = (
        base_pct
        * score_mult
        * smart_money_mult
    )

    tier_ceiling = {
        "ELITE": 0.025,
        "PRIME": 0.015,
        "WATCH": 0.0075,
    }.get(
        tier,
        0.0,
    )

    final_pct = min(
        final_pct,
        tier_ceiling,
    )

    raw_size = total_equity * final_pct

    position_size = min(
        raw_size,
        cash_balance,
        MAX_POSITION_SIZE,
    )

    if position_size < MIN_POSITION_SIZE:
        position_size = 0.0

    return {
        "position_size": round(
            position_size,
            2,
        ),
        "tier": tier,
        "base_pct": round(
            base_pct,
            6,
        ),
        "final_pct": round(
            final_pct,
            6,
        ),
        "score": round(
            score,
            2,
        ),
        "score_multiplier": score_mult,
        "smart_money_multiplier":
            smart_money_mult,
        "smart_money_index": round(
            smart_money_index,
            2,
        ),
        "elite_consensus": round(
            elite_consensus,
            2,
        ),
        "institutional_capital": round(
            institutional_capital,
            2,
        ),
    }


def evaluate_position_risk(
    opportunity_signal: dict,
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Approve or reject a proposed paper position.

    This function does not write to the database.
    It only returns a deterministic risk decision.
    """
    if not isinstance(opportunity_signal, dict):
        return RiskDecision(
            approved=False,
            reason="Opportunity must be a dictionary.",
            position_size=0.0,
            risk_code="INVALID_OPPORTUNITY",
            portfolio={},
            sizing={},
        ).to_dict()

    opportunity = opportunity_signal.get(
        "opportunity",
        {},
    )

    if not isinstance(opportunity, dict):
        opportunity = {}

    condition_id = str(
        opportunity_signal.get(
            "condition_id"
        )
        or ""
    ).strip()

    tier = _normalize_tier(
        opportunity.get("tier")
    )

    score = _extract_metric(
        opportunity_signal,
        "score",
        "decision_score",
    )

    if not condition_id:
        return RiskDecision(
            approved=False,
            reason="Condition ID is missing.",
            position_size=0.0,
            risk_code="MISSING_CONDITION_ID",
            portfolio={},
            sizing={},
        ).to_dict()

    if tier not in BASE_TIER_POSITION_PCT:
        return RiskDecision(
            approved=False,
            reason="Opportunity tier is not tradable.",
            position_size=0.0,
            risk_code="UNTRADABLE_TIER",
            portfolio={},
            sizing={},
        ).to_dict()

    minimum_score = MIN_TRADABLE_SCORE[tier]

    if score < minimum_score:
        return RiskDecision(
            approved=False,
            reason=(
                f"{tier} opportunities require a "
                f"score of {minimum_score:.0f} "
                "or higher."
            ),
            position_size=0.0,
            risk_code=
                "SCORE_BELOW_TIER_MINIMUM",
            portfolio={},
            sizing={
                "tier": tier,
                "score": round(
                    score,
                    2,
                ),
                "minimum_score":
                    minimum_score,
            },
        ).to_dict()

    portfolio = get_portfolio_risk_summary(
        account_name=account_name
    )

    if portfolio.get("status") != "ok":
        return RiskDecision(
            approved=False,
            reason=portfolio.get(
                "reason",
                "Portfolio risk state is unavailable.",
            ),
            position_size=0.0,
            risk_code="PORTFOLIO_UNAVAILABLE",
            portfolio=portfolio,
            sizing={},
        ).to_dict()

    if portfolio["daily_loss_limit_hit"]:
        return RiskDecision(
            approved=False,
            reason=(
                "Daily realized-loss limit "
                "has been reached."
            ),
            position_size=0.0,
            risk_code="DAILY_LOSS_LIMIT",
            portfolio=portfolio,
            sizing={},
        ).to_dict()

    if (
        portfolio["open_positions"]
        >= MAX_OPEN_POSITIONS
    ):
        return RiskDecision(
            approved=False,
            reason=(
                "Maximum open-position limit "
                "has been reached."
            ),
            position_size=0.0,
            risk_code="MAX_OPEN_POSITIONS",
            portfolio=portfolio,
            sizing={},
        ).to_dict()

    total_equity = _safe_float(
        portfolio["total_equity"]
    )
    cash_balance = _safe_float(
        portfolio["cash_balance"]
    )

    sizing = calculate_dynamic_position_size(
        opportunity_signal=opportunity_signal,
        cash_balance=cash_balance,
        total_equity=total_equity,
    )

    position_size = _safe_float(
        sizing.get("position_size")
    )

    if position_size <= 0:
        return RiskDecision(
            approved=False,
            reason=(
                "Calculated position size is "
                "below the minimum."
            ),
            position_size=0.0,
            risk_code="POSITION_TOO_SMALL",
            portfolio=portfolio,
            sizing=sizing,
        ).to_dict()

    projected_committed = (
        _safe_float(
            portfolio["committed_capital"]
        )
        + position_size
    )

    projected_total_exposure_pct = (
        projected_committed / total_equity
        if total_equity > 0
        else 1.0
    )

    if (
        projected_total_exposure_pct
        > MAX_TOTAL_EXPOSURE_PCT
    ):
        return RiskDecision(
            approved=False,
            reason=(
                "Trade would exceed maximum "
                "portfolio exposure."
            ),
            position_size=0.0,
            risk_code="MAX_TOTAL_EXPOSURE",
            portfolio={
                **portfolio,
                "projected_total_exposure_pct":
                    round(
                        projected_total_exposure_pct,
                        6,
                    ),
            },
            sizing=sizing,
        ).to_dict()

    market = get_market_risk_summary(
        account_id=_safe_int(
            portfolio["account_id"]
        ),
        condition_id=condition_id,
        total_equity=total_equity,
    )

    if (
        market["position_count"]
        >= MAX_POSITIONS_PER_MARKET
    ):
        return RiskDecision(
            approved=False,
            reason=(
                "Maximum positions for this "
                "market reached."
            ),
            position_size=0.0,
            risk_code=
                "MAX_POSITIONS_PER_MARKET",
            portfolio={
                **portfolio,
                "market": market,
            },
            sizing=sizing,
        ).to_dict()

    projected_market_exposure = (
        _safe_float(
            market["market_exposure"]
        )
        + position_size
    )

    projected_market_exposure_pct = (
        projected_market_exposure
        / total_equity
        if total_equity > 0
        else 1.0
    )

    if (
        projected_market_exposure_pct
        > MAX_MARKET_EXPOSURE_PCT
    ):
        return RiskDecision(
            approved=False,
            reason=(
                "Trade would exceed maximum "
                "market exposure."
            ),
            position_size=0.0,
            risk_code="MAX_MARKET_EXPOSURE",
            portfolio={
                **portfolio,
                "market": {
                    **market,
                    "projected_market_exposure":
                        round(
                            projected_market_exposure,
                            2,
                        ),
                    "projected_market_exposure_pct":
                        round(
                            projected_market_exposure_pct,
                            6,
                        ),
                },
            },
            sizing=sizing,
        ).to_dict()

    return RiskDecision(
        approved=True,
        reason="Risk checks passed.",
        position_size=round(
            position_size,
            2,
        ),
        risk_code="APPROVED",
        portfolio={
            **portfolio,
            "projected_total_exposure_pct":
                round(
                    projected_total_exposure_pct,
                    6,
                ),
            "market": {
                **market,
                "projected_market_exposure":
                    round(
                        projected_market_exposure,
                        2,
                    ),
                "projected_market_exposure_pct":
                    round(
                        projected_market_exposure_pct,
                        6,
                    ),
            },
        },
        sizing=sizing,
    ).to_dict()


def get_risk_dashboard(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> dict:
    """
    Return dashboard-ready risk state and configured limits.
    """
    portfolio = get_portfolio_risk_summary(
        account_name=account_name
    )

    return {
        "portfolio": portfolio,
        "limits": {
            "max_open_positions":
                MAX_OPEN_POSITIONS,
            "max_total_exposure_pct":
                MAX_TOTAL_EXPOSURE_PCT,
            "max_market_exposure_pct":
                MAX_MARKET_EXPOSURE_PCT,
            "max_positions_per_market":
                MAX_POSITIONS_PER_MARKET,
            "max_daily_realized_loss":
                MAX_DAILY_REALIZED_LOSS,
            "min_position_size":
                MIN_POSITION_SIZE,
            "max_position_size":
                MAX_POSITION_SIZE,
        },
        "tier_position_pct":
            BASE_TIER_POSITION_PCT,
        "minimum_tradable_score":
            MIN_TRADABLE_SCORE,
    }