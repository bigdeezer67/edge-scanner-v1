"""
Nexora Research Confidence Engine
=================================

Pre-Phase-4 statistical safeguard layer.

This module evaluates whether a historical edge is trustworthy enough to be
considered by the future optimization engine. It is strictly read-only.

Confidence dimensions:
- Sample size
- Wilson win-rate interval
- Expectancy confidence interval
- First-half versus second-half stability
- Recent versus full-history consistency
- Realized drawdown
- Profit-factor quality

Nothing in this module changes execution thresholds or trading behavior.
"""

from __future__ import annotations

import math
import statistics
import time
from typing import Any, Callable, Iterable

from analysis.analytics_engine import (
    DEFAULT_ACCOUNT_NAME,
    build_equity_curve,
    load_closed_trades,
)
from core.database import get_paper_account


MINIMUM_OPTIMIZER_SAMPLE = 20
STRONG_SAMPLE_SIZE = 50
HIGH_CONFIDENCE_SAMPLE_SIZE = 100
DEFAULT_RECENCY_HALF_LIFE_DAYS = 30.0
Z_95 = 1.959963984540054


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _round(value: Any, digits: int = 2) -> float:
    return round(_safe_float(value), digits)


def _mean(values: Iterable[float]) -> float:
    cleaned = [_safe_float(value) for value in values]
    return statistics.fmean(cleaned) if cleaned else 0.0


def _sample_stddev(values: Iterable[float]) -> float:
    cleaned = [_safe_float(value) for value in values]
    return statistics.stdev(cleaned) if len(cleaned) >= 2 else 0.0


def _clamp(value: float, minimum: float = 0.0, maximum: float = 100.0) -> float:
    return max(minimum, min(maximum, value))


def _profit_factor(trades: list[dict]) -> float | None:
    gross_profit = sum(
        max(0.0, _safe_float(trade.get("realized_pnl")))
        for trade in trades
    )
    gross_loss = abs(sum(
        min(0.0, _safe_float(trade.get("realized_pnl")))
        for trade in trades
    ))

    if gross_loss > 0:
        return gross_profit / gross_loss
    if gross_profit > 0:
        return None
    return 0.0


def _win_rate(trades: list[dict]) -> float:
    if not trades:
        return 0.0
    wins = sum(
        1
        for trade in trades
        if str(trade.get("result") or "").upper() == "WIN"
    )
    return (wins / len(trades)) * 100.0


def _expectancy(trades: list[dict]) -> float:
    return _mean(
        _safe_float(trade.get("realized_pnl"))
        for trade in trades
    )


def wilson_interval(
    wins: int,
    total: int,
    *,
    z_score: float = Z_95,
) -> dict:
    """
    Return the Wilson score interval for a binary win rate.

    Values are returned as percentages.
    """
    if total <= 0:
        return {
            "low_pct": 0.0,
            "high_pct": 0.0,
            "width_pct": 0.0,
            "confidence_level_pct": 95.0,
        }

    p_hat = wins / total
    z_squared = z_score ** 2
    denominator = 1.0 + z_squared / total
    center = (
        p_hat + z_squared / (2.0 * total)
    ) / denominator
    margin = (
        z_score
        * math.sqrt(
            (p_hat * (1.0 - p_hat) / total)
            + (z_squared / (4.0 * total ** 2))
        )
        / denominator
    )

    low = max(0.0, center - margin) * 100.0
    high = min(1.0, center + margin) * 100.0

    return {
        "low_pct": _round(low, 2),
        "high_pct": _round(high, 2),
        "width_pct": _round(high - low, 2),
        "confidence_level_pct": 95.0,
    }


def expectancy_interval(
    trades: list[dict],
    *,
    z_score: float = Z_95,
) -> dict:
    """
    Approximate a 95% confidence interval around dollar expectancy.

    This uses the normal approximation. It is intentionally conservative
    elsewhere in the confidence score when the sample is small.
    """
    pnl_values = [
        _safe_float(trade.get("realized_pnl"))
        for trade in trades
    ]
    total = len(pnl_values)
    mean_pnl = _mean(pnl_values)
    stddev = _sample_stddev(pnl_values)

    if total <= 1:
        margin = 0.0
        standard_error = 0.0
    else:
        standard_error = stddev / math.sqrt(total)
        margin = z_score * standard_error

    return {
        "expectancy_dollars": _round(mean_pnl, 4),
        "standard_error": _round(standard_error, 4),
        "low_dollars": _round(mean_pnl - margin, 4),
        "high_dollars": _round(mean_pnl + margin, 4),
        "width_dollars": _round(margin * 2.0, 4),
        "confidence_level_pct": 95.0,
        "positive_lower_bound": (mean_pnl - margin) > 0,
    }


def recency_weighted_performance(
    trades: list[dict],
    *,
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
    now: int | None = None,
) -> dict:
    """
    Calculate exponentially recency-weighted win rate and expectancy.
    """
    if not trades:
        return {
            "half_life_days": half_life_days,
            "effective_sample_size": 0.0,
            "weighted_win_rate": 0.0,
            "weighted_expectancy_dollars": 0.0,
            "oldest_weight": 0.0,
            "newest_weight": 0.0,
        }

    now = now or int(time.time())
    half_life_seconds = max(1.0, half_life_days * 86400.0)
    weighted_wins = 0.0
    weighted_pnl = 0.0
    weight_sum = 0.0
    squared_weight_sum = 0.0
    weights: list[float] = []

    for trade in trades:
        closed_at = _safe_int(trade.get("closed_at"), now)
        age_seconds = max(0, now - closed_at)
        weight = math.exp(
            -math.log(2.0) * age_seconds / half_life_seconds
        )
        result = str(trade.get("result") or "").upper()

        weights.append(weight)
        weight_sum += weight
        squared_weight_sum += weight ** 2
        weighted_wins += weight * (1.0 if result == "WIN" else 0.0)
        weighted_pnl += weight * _safe_float(
            trade.get("realized_pnl")
        )

    effective_sample_size = (
        (weight_sum ** 2) / squared_weight_sum
        if squared_weight_sum > 0
        else 0.0
    )

    return {
        "half_life_days": _round(half_life_days, 2),
        "effective_sample_size": _round(effective_sample_size, 2),
        "weighted_win_rate": _round(
            (weighted_wins / weight_sum) * 100.0
            if weight_sum > 0
            else 0.0,
            2,
        ),
        "weighted_expectancy_dollars": _round(
            weighted_pnl / weight_sum
            if weight_sum > 0
            else 0.0,
            4,
        ),
        "oldest_weight": _round(min(weights), 4),
        "newest_weight": _round(max(weights), 4),
    }


def split_half_stability(trades: list[dict]) -> dict:
    """
    Compare the older and newer halves of the sample.

    A strategy that only worked in one half receives a lower stability score.
    """
    total = len(trades)
    if total < 4:
        return {
            "available": False,
            "reason": "At least four trades are required.",
            "score": 0.0,
            "grade": "INSUFFICIENT",
        }

    split_index = total // 2
    older = trades[:split_index]
    newer = trades[split_index:]

    older_win_rate = _win_rate(older)
    newer_win_rate = _win_rate(newer)
    older_expectancy = _expectancy(older)
    newer_expectancy = _expectancy(newer)

    win_rate_gap = abs(older_win_rate - newer_win_rate)
    expectancy_scale = max(
        abs(older_expectancy),
        abs(newer_expectancy),
        1.0,
    )
    expectancy_gap_pct = (
        abs(older_expectancy - newer_expectancy)
        / expectancy_scale
        * 100.0
    )

    both_profitable = older_expectancy > 0 and newer_expectancy > 0
    direction_penalty = 0.0 if both_profitable else 20.0

    score = 100.0
    score -= min(45.0, win_rate_gap * 0.9)
    score -= min(35.0, expectancy_gap_pct * 0.35)
    score -= direction_penalty
    score = _clamp(score)

    if score >= 80:
        grade = "STRONG"
    elif score >= 65:
        grade = "GOOD"
    elif score >= 45:
        grade = "MIXED"
    else:
        grade = "UNSTABLE"

    return {
        "available": True,
        "score": _round(score, 2),
        "grade": grade,
        "older_half": {
            "trades": len(older),
            "win_rate": _round(older_win_rate, 2),
            "expectancy_dollars": _round(older_expectancy, 4),
        },
        "newer_half": {
            "trades": len(newer),
            "win_rate": _round(newer_win_rate, 2),
            "expectancy_dollars": _round(newer_expectancy, 4),
        },
        "win_rate_gap_pct": _round(win_rate_gap, 2),
        "expectancy_gap_pct": _round(expectancy_gap_pct, 2),
        "profitable_in_both_halves": both_profitable,
    }


def _sample_score(total: int) -> float:
    if total <= 0:
        return 0.0
    return _clamp(
        100.0
        * math.log1p(total)
        / math.log1p(HIGH_CONFIDENCE_SAMPLE_SIZE)
    )


def _interval_score(interval_width_pct: float) -> float:
    return _clamp(100.0 - interval_width_pct * 2.25)


def _expectancy_score(expectancy_data: dict) -> float:
    low = _safe_float(expectancy_data.get("low_dollars"))
    mean = _safe_float(
        expectancy_data.get("expectancy_dollars")
    )
    high = _safe_float(expectancy_data.get("high_dollars"))

    if low > 0:
        return 100.0
    if mean <= 0:
        return 10.0 if high > 0 else 0.0

    width = max(0.0001, high - low)
    position = (mean - low) / width
    return _clamp(35.0 + position * 35.0)


def _drawdown_score(maximum_drawdown_pct: float) -> float:
    return _clamp(100.0 - maximum_drawdown_pct * 3.0)


def _profit_factor_score(profit_factor: float | None) -> float:
    if profit_factor is None:
        return 100.0
    if profit_factor <= 0:
        return 0.0
    return _clamp((profit_factor / 2.0) * 100.0)


def confidence_grade(score: float) -> str:
    if score >= 85:
        return "A"
    if score >= 75:
        return "B"
    if score >= 60:
        return "C"
    if score >= 45:
        return "D"
    return "F"


def analyze_trade_sample(
    trades: list[dict],
    *,
    starting_bankroll: float = 0.0,
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
) -> dict:
    """
    Evaluate one complete or filtered trade sample.
    """
    total = len(trades)
    wins = sum(
        1
        for trade in trades
        if str(trade.get("result") or "").upper() == "WIN"
    )
    losses = sum(
        1
        for trade in trades
        if str(trade.get("result") or "").upper() == "LOSS"
    )

    observed_win_rate = (
        wins / total * 100.0
        if total
        else 0.0
    )
    interval = wilson_interval(wins, total)
    expectancy_data = expectancy_interval(trades)
    stability = split_half_stability(trades)
    recency = recency_weighted_performance(
        trades,
        half_life_days=half_life_days,
    )
    equity = build_equity_curve(
        trades,
        starting_bankroll=starting_bankroll,
    )
    profit_factor = _profit_factor(trades)

    recent_win_gap = abs(
        recency["weighted_win_rate"] - observed_win_rate
    )
    recent_expectancy_gap = abs(
        recency["weighted_expectancy_dollars"]
        - expectancy_data["expectancy_dollars"]
    )
    expectancy_scale = max(
        abs(expectancy_data["expectancy_dollars"]),
        1.0,
    )
    recency_expectancy_gap_pct = (
        recent_expectancy_gap / expectancy_scale * 100.0
    )
    recency_consistency_score = _clamp(
        100.0
        - min(50.0, recent_win_gap * 1.4)
        - min(50.0, recency_expectancy_gap_pct * 0.45)
    )

    components = {
        "sample_size": _round(_sample_score(total), 2),
        "win_rate_interval": _round(
            _interval_score(interval["width_pct"]),
            2,
        ),
        "expectancy_certainty": _round(
            _expectancy_score(expectancy_data),
            2,
        ),
        "split_half_stability": _round(
            stability.get("score"),
            2,
        ),
        "recency_consistency": _round(
            recency_consistency_score,
            2,
        ),
        "drawdown_control": _round(
            _drawdown_score(
                equity.get("maximum_drawdown_pct", 0.0)
            ),
            2,
        ),
        "profit_factor_quality": _round(
            _profit_factor_score(profit_factor),
            2,
        ),
    }

    weights = {
        "sample_size": 0.20,
        "win_rate_interval": 0.15,
        "expectancy_certainty": 0.20,
        "split_half_stability": 0.15,
        "recency_consistency": 0.10,
        "drawdown_control": 0.10,
        "profit_factor_quality": 0.10,
    }

    confidence_score = sum(
        components[name] * weight
        for name, weight in weights.items()
    )

    eligibility_reasons: list[str] = []
    warnings: list[str] = []

    if total < MINIMUM_OPTIMIZER_SAMPLE:
        eligibility_reasons.append(
            f"Needs at least {MINIMUM_OPTIMIZER_SAMPLE} trades."
        )
    if expectancy_data["low_dollars"] <= 0:
        warnings.append(
            "The 95% expectancy interval still includes zero or a loss."
        )
    if interval["width_pct"] > 25:
        warnings.append(
            "The win-rate confidence interval remains wide."
        )
    if stability.get("available") and not stability.get(
        "profitable_in_both_halves"
    ):
        warnings.append(
            "The edge was not profitable in both halves of the sample."
        )
    if recency["weighted_expectancy_dollars"] <= 0:
        warnings.append(
            "Recent recency-weighted expectancy is not positive."
        )

    optimizer_eligible = (
        total >= MINIMUM_OPTIMIZER_SAMPLE
        and confidence_score >= 60.0
        and expectancy_data["expectancy_dollars"] > 0
        and recency["weighted_expectancy_dollars"] > 0
    )

    if not optimizer_eligible and not eligibility_reasons:
        eligibility_reasons.append(
            "Confidence or profitability safeguards were not met."
        )

    return {
        "total_trades": total,
        "wins": wins,
        "losses": losses,
        "observed_win_rate": _round(observed_win_rate, 2),
        "profit_factor": (
            None
            if profit_factor is None
            else _round(profit_factor, 4)
        ),
        "maximum_drawdown_pct": _round(
            equity.get("maximum_drawdown_pct"),
            2,
        ),
        "win_rate_interval": interval,
        "expectancy_interval": expectancy_data,
        "stability": stability,
        "recency": {
            **recency,
            "win_rate_gap_from_full_sample": _round(
                recent_win_gap,
                2,
            ),
            "expectancy_gap_from_full_sample": _round(
                recent_expectancy_gap,
                4,
            ),
            "consistency_score": _round(
                recency_consistency_score,
                2,
            ),
        },
        "confidence": {
            "score": _round(confidence_score, 2),
            "grade": confidence_grade(confidence_score),
            "components": components,
            "weights": weights,
        },
        "optimizer_eligible": optimizer_eligible,
        "minimum_optimizer_sample": MINIMUM_OPTIMIZER_SAMPLE,
        "eligibility_reasons": eligibility_reasons,
        "warnings": warnings,
    }


def analyze_grouped_confidence(
    trades: list[dict],
    *,
    key_name: str,
    key_function: Callable[[dict], str],
    starting_bankroll: float = 0.0,
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
) -> list[dict]:
    groups: dict[str, list[dict]] = {}

    for trade in trades:
        key = str(key_function(trade) or "UNKNOWN")
        groups.setdefault(key, []).append(trade)

    rows = []
    for key, group in groups.items():
        analysis = analyze_trade_sample(
            group,
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        )
        rows.append({
            key_name: key,
            **analysis,
        })

    rows.sort(
        key=lambda row: (
            not bool(row.get("optimizer_eligible")),
            -_safe_float(
                row.get("confidence", {}).get("score")
            ),
            -_safe_float(
                row.get("expectancy_interval", {}).get(
                    "expectancy_dollars"
                )
            ),
            -_safe_int(row.get("total_trades")),
        )
    )
    return rows


def build_confidence_report(
    account_name: str = DEFAULT_ACCOUNT_NAME,
    *,
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
) -> dict:
    account = get_paper_account(account_name)

    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "account_name": account_name,
        }

    trades = load_closed_trades(account_name)
    starting_bankroll = _safe_float(
        account.get("starting_bankroll")
    )

    grouped = {
        "by_decision_score": analyze_grouped_confidence(
            trades,
            key_name="decision_score_bucket",
            key_function=lambda trade: str(
                trade.get("decision_score_bucket")
                or "UNKNOWN"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "by_opportunity_tier": analyze_grouped_confidence(
            trades,
            key_name="opportunity_tier",
            key_function=lambda trade: str(
                trade.get("opportunity_tier")
                or "UNKNOWN"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "by_entry_price": analyze_grouped_confidence(
            trades,
            key_name="entry_price_bucket",
            key_function=lambda trade: str(
                trade.get("entry_price_bucket")
                or "UNKNOWN"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "by_wallet_quality": analyze_grouped_confidence(
            trades,
            key_name="wallet_quality_bucket",
            key_function=lambda trade: str(
                trade.get("wallet_quality_bucket")
                or "UNKNOWN"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "by_convergence": analyze_grouped_confidence(
            trades,
            key_name="convergence_bucket",
            key_function=lambda trade: str(
                trade.get("convergence_bucket")
                or "UNKNOWN"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "by_pressure": analyze_grouped_confidence(
            trades,
            key_name="pressure_bucket",
            key_function=lambda trade: str(
                trade.get("pressure_bucket")
                or "UNKNOWN"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "by_market_category": analyze_grouped_confidence(
            trades,
            key_name="market_category",
            key_function=lambda trade: str(
                trade.get("market_category")
                or "OTHER"
            ),
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
    }

    return {
        "status": "ok",
        "phase": "pre-phase-4-confidence-layer",
        "read_only": True,
        "account_name": account_name,
        "total_closed_trades": len(trades),
        "configuration": {
            "minimum_optimizer_sample": MINIMUM_OPTIMIZER_SAMPLE,
            "strong_sample_size": STRONG_SAMPLE_SIZE,
            "high_confidence_sample_size": (
                HIGH_CONFIDENCE_SAMPLE_SIZE
            ),
            "recency_half_life_days": _round(
                half_life_days,
                2,
            ),
            "confidence_level_pct": 95.0,
        },
        "overall": analyze_trade_sample(
            trades,
            starting_bankroll=starting_bankroll,
            half_life_days=half_life_days,
        ),
        "grouped": grouped,
        "methodology": {
            "win_rate_interval": "Wilson score interval",
            "expectancy_interval": (
                "Normal-approximation mean P/L interval"
            ),
            "stability_test": (
                "Older-half versus newer-half comparison"
            ),
            "recency_weighting": (
                "Exponential decay using configured half-life"
            ),
            "confidence_score_range": "0-100",
            "optimizer_eligibility": (
                "Minimum sample, confidence >= 60, positive full "
                "and recency-weighted expectancy"
            ),
        },
    }


def print_confidence_snapshot(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> None:
    report = build_confidence_report(account_name)
    if report.get("status") != "ok":
        print(f"Confidence error: {report.get('reason')}")
        return

    overall = report.get("overall", {})
    confidence = overall.get("confidence", {})
    win_interval = overall.get("win_rate_interval", {})
    expectancy = overall.get("expectancy_interval", {})

    print("")
    print("=" * 72)
    print("NEXORA RESEARCH CONFIDENCE LAYER")
    print("=" * 72)
    print(
        f"Closed trades..................... "
        f"{overall.get('total_trades', 0)}"
    )
    print(
        f"Observed win rate................. "
        f"{overall.get('observed_win_rate', 0):.2f}%"
    )
    print(
        f"95% win-rate interval............. "
        f"{win_interval.get('low_pct', 0):.2f}% - "
        f"{win_interval.get('high_pct', 0):.2f}%"
    )
    print(
        f"Expectancy........................ "
        f"${expectancy.get('expectancy_dollars', 0):.4f}"
    )
    print(
        f"95% expectancy interval........... "
        f"${expectancy.get('low_dollars', 0):.4f} - "
        f"${expectancy.get('high_dollars', 0):.4f}"
    )
    print(
        f"Confidence score / grade.......... "
        f"{confidence.get('score', 0):.2f} / "
        f"{confidence.get('grade', 'F')}"
    )
    print(
        f"Optimizer eligible................ "
        f"{overall.get('optimizer_eligible', False)}"
    )
    print("=" * 72)


if __name__ == "__main__":
    print_confidence_snapshot()