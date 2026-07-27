from math import sqrt
from typing import Any, Callable

from core.database import get_connection


MIN_ACTIONABLE_SAMPLE = 10
RELIABILITY_PRIOR_TRADES = 30
MAX_FACTOR_ADJUSTMENT = 3.0
MAX_TOTAL_ADJUSTMENT = 8.0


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


def _score_bucket(value: float) -> str:
    if value >= 90:
        return "90-100"
    if value >= 80:
        return "80-89"
    if value >= 70:
        return "70-79"
    if value >= 60:
        return "60-69"
    if value >= 50:
        return "50-59"
    return "Below 50"


def _entry_bucket(value: float) -> str:
    if value <= 0:
        return "Unknown"
    if value < 0.25:
        return "Below 0.25"
    if value < 0.40:
        return "0.25-0.39"
    if value < 0.55:
        return "0.40-0.54"
    if value < 0.70:
        return "0.55-0.69"
    if value < 0.85:
        return "0.70-0.84"
    return "0.85+"


def _metric_bucket(value: float) -> str:
    if value >= 80:
        return "80-100"
    if value >= 65:
        return "65-79"
    if value >= 50:
        return "50-64"
    if value >= 35:
        return "35-49"
    return "Below 35"


def _wilson_interval(
    wins: int,
    sample_size: int,
    z: float = 1.96,
) -> tuple[float, float]:
    if sample_size <= 0:
        return 0.0, 0.0

    proportion = wins / sample_size
    denominator = 1.0 + (z * z / sample_size)

    center = (
        proportion
        + (z * z / (2.0 * sample_size))
    ) / denominator

    margin = (
        z
        * sqrt(
            (
                proportion * (1.0 - proportion)
                + (z * z / (4.0 * sample_size))
            )
            / sample_size
        )
        / denominator
    )

    return (
        max(0.0, center - margin) * 100.0,
        min(1.0, center + margin) * 100.0,
    )


def _reliability_weight(sample_size: int) -> float:
    if sample_size <= 0:
        return 0.0

    return sample_size / (
        sample_size + RELIABILITY_PRIOR_TRADES
    )


def _confidence_label(sample_size: int) -> str:
    if sample_size >= 100:
        return "VERY HIGH"
    if sample_size >= 50:
        return "HIGH"
    if sample_size >= 25:
        return "MEDIUM"
    if sample_size >= MIN_ACTIONABLE_SAMPLE:
        return "LOW"
    return "INSUFFICIENT"


def _calculate_metrics(rows: list[dict]) -> dict:
    sample_size = len(rows)

    wins = sum(
        1
        for row in rows
        if str(row.get("result") or "").upper() == "WIN"
    )
    losses = sum(
        1
        for row in rows
        if str(row.get("result") or "").upper() == "LOSS"
    )
    breakeven = max(0, sample_size - wins - losses)

    pnl_values = [
        _safe_float(row.get("realized_pnl"))
        for row in rows
    ]
    roi_values = [
        _safe_float(row.get("roi_pct"))
        for row in rows
    ]

    winning_pnl = [value for value in pnl_values if value > 0]
    losing_pnl = [value for value in pnl_values if value < 0]

    gross_profit = sum(winning_pnl)
    gross_loss = abs(sum(losing_pnl))

    average_win = (
        sum(winning_pnl) / len(winning_pnl)
        if winning_pnl
        else 0.0
    )
    average_loss = (
        sum(losing_pnl) / len(losing_pnl)
        if losing_pnl
        else 0.0
    )

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = 999.0
    else:
        profit_factor = 0.0

    total_pnl = sum(pnl_values)
    average_pnl = total_pnl / sample_size if sample_size else 0.0
    average_roi = (
        sum(roi_values) / sample_size
        if sample_size
        else 0.0
    )
    win_rate = (
        (wins / sample_size) * 100.0
        if sample_size
        else 0.0
    )

    wilson_low, wilson_high = _wilson_interval(
        wins,
        sample_size,
    )

    return {
        "sample_size": sample_size,
        "actionable": sample_size >= MIN_ACTIONABLE_SAMPLE,
        "reliability_weight": round(
            _reliability_weight(sample_size),
            3,
        ),
        "confidence_level": _confidence_label(sample_size),
        "wins": wins,
        "losses": losses,
        "breakeven": breakeven,
        "win_rate": round(win_rate, 2),
        "win_rate_confidence_low": round(wilson_low, 2),
        "win_rate_confidence_high": round(wilson_high, 2),
        "total_pnl": round(total_pnl, 2),
        "average_pnl": round(average_pnl, 2),
        "average_roi": round(average_roi, 2),
        "average_win": round(average_win, 2),
        "average_loss": round(average_loss, 2),
        "profit_factor": round(profit_factor, 2),
        "expectancy": round(average_pnl, 2),
    }


def _group_rows(
    rows: list[dict],
    bucket_function: Callable[[float], str],
    value_field: str,
) -> dict:
    groups: dict[str, list[dict]] = {}

    for row in rows:
        value = _safe_float(row.get(value_field))
        bucket = bucket_function(value)
        groups.setdefault(bucket, []).append(row)

    return {
        bucket: _calculate_metrics(group_rows)
        for bucket, group_rows in groups.items()
    }


def _group_text(
    rows: list[dict],
    field: str,
    default: str = "Unknown",
) -> dict:
    groups: dict[str, list[dict]] = {}

    for row in rows:
        bucket = str(row.get(field) or default).strip()
        groups.setdefault(bucket or default, []).append(row)

    return {
        bucket: _calculate_metrics(group_rows)
        for bucket, group_rows in groups.items()
    }


def _get_closed_trade_dataset() -> list[dict]:
    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                pt.id AS trade_id,
                pt.position_id,
                pt.signal_uuid,
                pt.condition_id,
                pt.market_slug,
                pt.outcome,
                pt.entry_price,
                pt.exit_price,
                pt.position_size,
                pt.realized_pnl,
                pt.roi_pct,
                pt.result,
                pt.close_reason,
                pt.opened_at,
                pt.closed_at,

                pp.opportunity_tier,
                pp.decision_score,
                pp.entry_value,
                pp.wallet_quality,
                pp.convergence_score,
                pp.pressure_score

            FROM paper_trades AS pt
            LEFT JOIN paper_positions AS pp
                ON pp.id = pt.position_id
            ORDER BY pt.closed_at ASC, pt.id ASC
            """
        )

        return [dict(row) for row in cur.fetchall()]

    finally:
        conn.close()


def _bucket_adjustment(
    metrics: dict | None,
    overall: dict,
) -> dict:
    if not metrics:
        return {
            "adjustment": 0.0,
            "raw_adjustment": 0.0,
            "reliability_weight": 0.0,
            "confidence_level": "INSUFFICIENT",
            "classification": "INSUFFICIENT",
        }

    sample_size = int(metrics.get("sample_size") or 0)
    reliability = _reliability_weight(sample_size)
    confidence = _confidence_label(sample_size)

    if sample_size < MIN_ACTIONABLE_SAMPLE:
        return {
            "adjustment": 0.0,
            "raw_adjustment": 0.0,
            "reliability_weight": round(reliability, 3),
            "confidence_level": confidence,
            "classification": "INSUFFICIENT",
        }

    bucket_expectancy = _safe_float(metrics.get("expectancy"))
    bucket_roi = _safe_float(metrics.get("average_roi"))
    bucket_profit_factor = _safe_float(metrics.get("profit_factor"))
    bucket_win_rate = _safe_float(metrics.get("win_rate"))

    overall_expectancy = _safe_float(overall.get("expectancy"))
    overall_roi = _safe_float(overall.get("average_roi"))
    overall_profit_factor = _safe_float(overall.get("profit_factor"))
    overall_win_rate = _safe_float(overall.get("win_rate"))

    expectancy_edge = bucket_expectancy - overall_expectancy
    roi_edge = bucket_roi - overall_roi
    profit_factor_edge = (
        bucket_profit_factor - overall_profit_factor
    )
    win_rate_edge = bucket_win_rate - overall_win_rate

    absolutely_profitable = (
        bucket_expectancy > 0
        and bucket_roi > 0
        and bucket_profit_factor > 1.0
    )

    absolutely_unprofitable = (
        bucket_expectancy < 0
        or bucket_roi < 0
        or bucket_profit_factor < 1.0
    )

    if absolutely_profitable:
        classification = "PROFITABLE"

        raw_adjustment = (
            max(0.0, min(expectancy_edge / 8.0, 1.25))
            + max(0.0, min(roi_edge / 20.0, 0.75))
            + max(
                0.0,
                min(profit_factor_edge * 1.5, 0.60),
            )
            + max(
                -0.20,
                min(win_rate_edge / 15.0, 0.40),
            )
        )

    elif absolutely_unprofitable:
        classification = "UNPROFITABLE"

        expectancy_penalty = min(
            abs(min(bucket_expectancy, 0.0)) / 8.0,
            1.25,
        )
        roi_penalty = min(
            abs(min(bucket_roi, 0.0)) / 20.0,
            0.75,
        )
        profit_factor_penalty = min(
            max(1.0 - bucket_profit_factor, 0.0) * 1.5,
            0.60,
        )
        win_rate_penalty = min(
            max(50.0 - bucket_win_rate, 0.0) / 15.0,
            0.40,
        )

        raw_adjustment = -(
            expectancy_penalty
            + roi_penalty
            + profit_factor_penalty
            + win_rate_penalty
        )

    else:
        classification = "NEUTRAL"
        raw_adjustment = 0.0

    raw_adjustment = max(
        -MAX_FACTOR_ADJUSTMENT,
        min(raw_adjustment, MAX_FACTOR_ADJUSTMENT),
    )

    adjustment = raw_adjustment * reliability

    return {
        "adjustment": round(adjustment, 2),
        "raw_adjustment": round(raw_adjustment, 2),
        "reliability_weight": round(reliability, 3),
        "confidence_level": confidence,
        "classification": classification,
        "edges_vs_overall": {
            "expectancy": round(expectancy_edge, 2),
            "average_roi": round(roi_edge, 2),
            "profit_factor": round(profit_factor_edge, 2),
            "win_rate": round(win_rate_edge, 2),
        },
    }


def get_performance_brain() -> dict:
    rows = _get_closed_trade_dataset()

    analysis = {
        "overall": _calculate_metrics(rows),
        "by_decision_score": _group_rows(
            rows,
            _score_bucket,
            "decision_score",
        ),
        "by_entry_price": _group_rows(
            rows,
            _entry_bucket,
            "entry_price",
        ),
        "by_wallet_quality": _group_rows(
            rows,
            _metric_bucket,
            "wallet_quality",
        ),
        "by_convergence": _group_rows(
            rows,
            _metric_bucket,
            "convergence_score",
        ),
        "by_pressure": _group_rows(
            rows,
            _metric_bucket,
            "pressure_score",
        ),
        "by_opportunity_tier": _group_text(
            rows,
            "opportunity_tier",
        ),
    }

    return {
        "status": "ok",
        "minimum_actionable_sample": MIN_ACTIONABLE_SAMPLE,
        "reliability_prior_trades": RELIABILITY_PRIOR_TRADES,
        "analysis": analysis,
    }


def evaluate_signal_history(signal: dict) -> dict:
    if not isinstance(signal, dict):
        raise TypeError("signal must be a dictionary")

    brain = get_performance_brain()
    analysis = brain["analysis"]
    overall = analysis["overall"]

    decision_score = _safe_float(
        signal.get("decision_score")
        if signal.get("decision_score") is not None
        else signal.get("score")
    )
    entry_price = _safe_float(
        signal.get("avg_entry")
        if signal.get("avg_entry") is not None
        else signal.get("entry_price")
    )
    wallet_quality = _safe_float(
        signal.get("avg_wallet_score")
        if signal.get("avg_wallet_score") is not None
        else signal.get("wallet_quality")
    )
    convergence = _safe_float(
        signal.get("convergence_score")
        if signal.get("convergence_score") is not None
        else signal.get("convergence")
    )
    pressure = _safe_float(
        signal.get("pressure_score")
        if signal.get("pressure_score") is not None
        else signal.get("pressure")
    )

    bucket_map = {
        "decision_score": (
            _score_bucket(decision_score),
            analysis["by_decision_score"],
        ),
        "entry_price": (
            _entry_bucket(entry_price),
            analysis["by_entry_price"],
        ),
        "wallet_quality": (
            _metric_bucket(wallet_quality),
            analysis["by_wallet_quality"],
        ),
        "convergence": (
            _metric_bucket(convergence),
            analysis["by_convergence"],
        ),
        "pressure": (
            _metric_bucket(pressure),
            analysis["by_pressure"],
        ),
    }

    evidence: dict[str, dict] = {}
    total_adjustment = 0.0
    reasons: list[str] = []

    for factor, (bucket_name, group) in bucket_map.items():
        metrics = group.get(bucket_name)
        weighting = _bucket_adjustment(metrics, overall)
        adjustment = _safe_float(weighting.get("adjustment"))

        evidence[factor] = {
            "bucket": bucket_name,
            **weighting,
            "metrics": metrics,
        }

        total_adjustment += adjustment

        factor_name = factor.replace("_", " ").title()

        if not metrics or not metrics.get("actionable"):
            reasons.append(
                f"{factor_name} bucket {bucket_name} lacks enough history."
            )
            continue

        sample_size = int(metrics.get("sample_size") or 0)
        confidence = weighting["confidence_level"]
        reliability = weighting["reliability_weight"]
        classification = weighting["classification"]

        if adjustment > 0:
            reasons.append(
                f"{factor_name} bucket {bucket_name} adds "
                f"{adjustment:+.2f} with {confidence.lower()} confidence "
                f"from {sample_size} trades "
                f"(reliability {reliability:.2f}, {classification.lower()})."
            )
        elif adjustment < 0:
            reasons.append(
                f"{factor_name} bucket {bucket_name} subtracts "
                f"{adjustment:.2f} with {confidence.lower()} confidence "
                f"from {sample_size} trades "
                f"(reliability {reliability:.2f}, {classification.lower()})."
            )
        else:
            reasons.append(
                f"{factor_name} bucket {bucket_name} is historically neutral."
            )

    total_adjustment = max(
        -MAX_TOTAL_ADJUSTMENT,
        min(total_adjustment, MAX_TOTAL_ADJUSTMENT),
    )

    actionable_factors = sum(
        1
        for item in evidence.values()
        if item.get("metrics")
        and item["metrics"].get("actionable")
    )

    average_reliability = (
        sum(
            _safe_float(item.get("reliability_weight"))
            for item in evidence.values()
        )
        / len(evidence)
        if evidence
        else 0.0
    )

    return {
        "status": "ok",
        "mode": "observation_only",
        "phase": "2.5-confidence-weighted",
        "historical_adjustment": round(total_adjustment, 2),
        "actionable_factors": actionable_factors,
        "average_reliability": round(average_reliability, 3),
        "evidence": evidence,
        "reasons": reasons[:6],
        "overall": overall,
    }