from itertools import combinations
from typing import Any

from analysis.ai_performance_brain import (
    _calculate_metrics,
    _entry_bucket,
    _get_closed_trade_dataset,
    _metric_bucket,
    _reliability_weight,
    _safe_float,
    _score_bucket,
    get_performance_brain,
)


PAIR_MIN_SAMPLE = 10
TRIPLE_MIN_SAMPLE = 8
PATTERN_RELIABILITY_PRIOR = 40
MAX_PATTERN_ADJUSTMENT = 4.0
MAX_TOTAL_PATTERN_ADJUSTMENT = 5.0
MAX_SELECTED_PATTERNS = 2


FACTOR_DEFINITIONS = {
    "decision_score": {
        "row_field": "decision_score",
        "signal_fields": ("decision_score", "score"),
        "bucket_function": _score_bucket,
    },
    "entry_price": {
        "row_field": "entry_price",
        "signal_fields": ("avg_entry", "entry_price"),
        "bucket_function": _entry_bucket,
    },
    "wallet_quality": {
        "row_field": "wallet_quality",
        "signal_fields": ("avg_wallet_score", "wallet_quality"),
        "bucket_function": _metric_bucket,
    },
    "convergence": {
        "row_field": "convergence_score",
        "signal_fields": ("convergence_score", "convergence"),
        "bucket_function": _metric_bucket,
    },
    "pressure": {
        "row_field": "pressure_score",
        "signal_fields": ("pressure_score", "pressure"),
        "bucket_function": _metric_bucket,
    },
}


def _pattern_reliability(sample_size: int) -> float:
    if sample_size <= 0:
        return 0.0

    return sample_size / (
        sample_size + PATTERN_RELIABILITY_PRIOR
    )


def _pattern_confidence(
    sample_size: int,
    pattern_size: int,
) -> str:
    minimum = (
        PAIR_MIN_SAMPLE
        if pattern_size == 2
        else TRIPLE_MIN_SAMPLE
    )

    if sample_size < minimum:
        return "INSUFFICIENT"
    if sample_size >= 75:
        return "VERY HIGH"
    if sample_size >= 40:
        return "HIGH"
    if sample_size >= 20:
        return "MEDIUM"
    return "LOW"


def _signal_value(
    signal: dict,
    possible_fields: tuple[str, ...],
) -> float:
    for field in possible_fields:
        if signal.get(field) is not None:
            return _safe_float(signal.get(field))

    return 0.0


def _row_buckets(row: dict) -> dict[str, str]:
    buckets: dict[str, str] = {}

    for factor, config in FACTOR_DEFINITIONS.items():
        value = _safe_float(row.get(config["row_field"]))
        buckets[factor] = config["bucket_function"](value)

    return buckets


def _signal_buckets(signal: dict) -> dict[str, str]:
    buckets: dict[str, str] = {}

    for factor, config in FACTOR_DEFINITIONS.items():
        value = _signal_value(
            signal,
            config["signal_fields"],
        )
        buckets[factor] = config["bucket_function"](value)

    return buckets


def _pattern_key(
    factors: tuple[str, ...],
    buckets: dict[str, str],
) -> str:
    return " | ".join(
        f"{factor}={buckets[factor]}"
        for factor in factors
    )


def _build_pattern_groups(
    rows: list[dict],
    pattern_size: int,
) -> dict[str, dict]:
    groups: dict[str, dict] = {}
    factor_names = tuple(FACTOR_DEFINITIONS.keys())

    for row in rows:
        buckets = _row_buckets(row)

        for factors in combinations(
            factor_names,
            pattern_size,
        ):
            key = _pattern_key(factors, buckets)

            if key not in groups:
                groups[key] = {
                    "factors": factors,
                    "buckets": {
                        factor: buckets[factor]
                        for factor in factors
                    },
                    "rows": [],
                }

            groups[key]["rows"].append(row)

    output: dict[str, dict] = {}

    for key, pattern in groups.items():
        metrics = _calculate_metrics(pattern["rows"])
        sample_size = int(metrics.get("sample_size") or 0)
        minimum = (
            PAIR_MIN_SAMPLE
            if pattern_size == 2
            else TRIPLE_MIN_SAMPLE
        )

        metrics["actionable"] = sample_size >= minimum
        metrics["pattern_reliability"] = round(
            _pattern_reliability(sample_size),
            3,
        )
        metrics["pattern_confidence"] = (
            _pattern_confidence(
                sample_size,
                pattern_size,
            )
        )

        output[key] = {
            "pattern_size": pattern_size,
            "factors": list(pattern["factors"]),
            "buckets": pattern["buckets"],
            "metrics": metrics,
        }

    return output


def _classify_pattern(metrics: dict) -> str:
    expectancy = _safe_float(metrics.get("expectancy"))
    average_roi = _safe_float(metrics.get("average_roi"))
    profit_factor = _safe_float(
        metrics.get("profit_factor")
    )

    if (
        expectancy > 0
        and average_roi > 0
        and profit_factor > 1.0
    ):
        return "PROFITABLE"

    if (
        expectancy < 0
        or average_roi < 0
        or profit_factor < 1.0
    ):
        return "UNPROFITABLE"

    return "NEUTRAL"


def _score_pattern(
    metrics: dict,
    overall: dict,
    pattern_size: int,
) -> dict:
    sample_size = int(metrics.get("sample_size") or 0)
    minimum = (
        PAIR_MIN_SAMPLE
        if pattern_size == 2
        else TRIPLE_MIN_SAMPLE
    )

    reliability = _pattern_reliability(sample_size)
    confidence = _pattern_confidence(
        sample_size,
        pattern_size,
    )

    if sample_size < minimum:
        return {
            "classification": "INSUFFICIENT",
            "raw_adjustment": 0.0,
            "adjustment": 0.0,
            "reliability_weight": round(
                reliability,
                3,
            ),
            "confidence_level": confidence,
        }

    classification = _classify_pattern(metrics)

    expectancy = _safe_float(metrics.get("expectancy"))
    roi = _safe_float(metrics.get("average_roi"))
    profit_factor = _safe_float(
        metrics.get("profit_factor")
    )
    win_rate = _safe_float(metrics.get("win_rate"))

    overall_expectancy = _safe_float(
        overall.get("expectancy")
    )
    overall_roi = _safe_float(
        overall.get("average_roi")
    )
    overall_profit_factor = _safe_float(
        overall.get("profit_factor")
    )
    overall_win_rate = _safe_float(
        overall.get("win_rate")
    )

    edges = {
        "expectancy": expectancy - overall_expectancy,
        "average_roi": roi - overall_roi,
        "profit_factor": (
            profit_factor - overall_profit_factor
        ),
        "win_rate": win_rate - overall_win_rate,
    }

    if classification == "PROFITABLE":
        raw_adjustment = (
            max(
                0.0,
                min(edges["expectancy"] / 7.0, 1.50),
            )
            + max(
                0.0,
                min(edges["average_roi"] / 18.0, 0.90),
            )
            + max(
                0.0,
                min(edges["profit_factor"] * 1.6, 0.80),
            )
            + max(
                -0.20,
                min(edges["win_rate"] / 12.0, 0.50),
            )
        )

    elif classification == "UNPROFITABLE":
        expectancy_penalty = min(
            abs(min(expectancy, 0.0)) / 7.0,
            1.50,
        )
        roi_penalty = min(
            abs(min(roi, 0.0)) / 18.0,
            0.90,
        )
        profit_factor_penalty = min(
            max(1.0 - profit_factor, 0.0) * 1.6,
            0.80,
        )
        win_rate_penalty = min(
            max(50.0 - win_rate, 0.0) / 12.0,
            0.50,
        )

        raw_adjustment = -(
            expectancy_penalty
            + roi_penalty
            + profit_factor_penalty
            + win_rate_penalty
        )

    else:
        raw_adjustment = 0.0

    if pattern_size == 3:
        raw_adjustment *= 1.10

    raw_adjustment = max(
        -MAX_PATTERN_ADJUSTMENT,
        min(raw_adjustment, MAX_PATTERN_ADJUSTMENT),
    )

    adjustment = raw_adjustment * reliability

    return {
        "classification": classification,
        "raw_adjustment": round(raw_adjustment, 2),
        "adjustment": round(adjustment, 2),
        "reliability_weight": round(reliability, 3),
        "confidence_level": confidence,
        "edges_vs_overall": {
            key: round(value, 2)
            for key, value in edges.items()
        },
    }


def _matching_patterns(
    pattern_groups: dict[str, dict],
    signal_buckets: dict[str, str],
    overall: dict,
) -> list[dict]:
    matches: list[dict] = []

    for key, pattern in pattern_groups.items():
        factors = pattern["factors"]
        buckets = pattern["buckets"]

        if not all(
            signal_buckets.get(factor) == buckets.get(factor)
            for factor in factors
        ):
            continue

        scoring = _score_pattern(
            pattern["metrics"],
            overall,
            pattern["pattern_size"],
        )

        matches.append(
            {
                "key": key,
                "pattern_size": pattern["pattern_size"],
                "factors": factors,
                "buckets": buckets,
                **scoring,
                "metrics": pattern["metrics"],
            }
        )

    matches.sort(
        key=lambda item: (
            item["classification"] != "INSUFFICIENT",
            abs(_safe_float(item.get("adjustment"))),
            int(
                item.get("metrics", {}).get(
                    "sample_size",
                    0,
                )
            ),
        ),
        reverse=True,
    )

    return matches


def _select_patterns(
    matches: list[dict],
) -> list[dict]:
    """
    Select a small set of the strongest patterns while limiting
    double-counting between highly overlapping combinations.
    """
    actionable = [
        item
        for item in matches
        if item.get("classification")
        not in {"INSUFFICIENT", "NEUTRAL"}
        and abs(
            _safe_float(item.get("adjustment"))
        ) > 0
    ]

    selected: list[dict] = []

    for candidate in actionable:
        adjusted_candidate = dict(candidate)
        overlap_multiplier = 1.0

        for chosen in selected:
            overlap = len(
                set(candidate["factors"])
                & set(chosen["factors"])
            )

            if overlap >= 2:
                overlap_multiplier = min(
                    overlap_multiplier,
                    0.35,
                )
            elif overlap == 1:
                overlap_multiplier = min(
                    overlap_multiplier,
                    0.70,
                )

        adjusted_candidate["overlap_multiplier"] = (
            overlap_multiplier
        )
        adjusted_candidate["selected_adjustment"] = round(
            _safe_float(candidate.get("adjustment"))
            * overlap_multiplier,
            2,
        )

        selected.append(adjusted_candidate)

        if len(selected) >= MAX_SELECTED_PATTERNS:
            break

    return selected


def get_pattern_brain() -> dict:
    rows = _get_closed_trade_dataset()
    performance = get_performance_brain()
    overall = performance["analysis"]["overall"]

    pair_patterns = _build_pattern_groups(rows, 2)
    triple_patterns = _build_pattern_groups(rows, 3)

    all_patterns = [
        *pair_patterns.values(),
        *triple_patterns.values(),
    ]

    actionable = [
        pattern
        for pattern in all_patterns
        if pattern["metrics"].get("actionable")
    ]
    profitable = [
        pattern
        for pattern in actionable
        if _classify_pattern(
            pattern["metrics"]
        ) == "PROFITABLE"
    ]
    unprofitable = [
        pattern
        for pattern in actionable
        if _classify_pattern(
            pattern["metrics"]
        ) == "UNPROFITABLE"
    ]

    return {
        "status": "ok",
        "mode": "observation_only",
        "phase": "3-multi-factor-pattern-engine",
        "configuration": {
            "pair_min_sample": PAIR_MIN_SAMPLE,
            "triple_min_sample": TRIPLE_MIN_SAMPLE,
            "pattern_reliability_prior": (
                PATTERN_RELIABILITY_PRIOR
            ),
            "max_pattern_adjustment": (
                MAX_PATTERN_ADJUSTMENT
            ),
            "max_total_pattern_adjustment": (
                MAX_TOTAL_PATTERN_ADJUSTMENT
            ),
        },
        "summary": {
            "closed_trades": len(rows),
            "pair_patterns_found": len(pair_patterns),
            "triple_patterns_found": len(
                triple_patterns
            ),
            "actionable_patterns": len(actionable),
            "profitable_patterns": len(profitable),
            "unprofitable_patterns": len(
                unprofitable
            ),
        },
        "overall": overall,
        "pair_patterns": pair_patterns,
        "triple_patterns": triple_patterns,
    }


def evaluate_signal_patterns(signal: dict) -> dict:
    """
    Evaluate a live signal against historical two-factor and
    three-factor trade combinations.

    Phase 3 remains observation-only. It does not modify the
    deterministic Decision Engine or place trades.
    """
    if not isinstance(signal, dict):
        raise TypeError("signal must be a dictionary")

    rows = _get_closed_trade_dataset()
    performance = get_performance_brain()
    overall = performance["analysis"]["overall"]

    signal_buckets = _signal_buckets(signal)

    pair_groups = _build_pattern_groups(rows, 2)
    triple_groups = _build_pattern_groups(rows, 3)

    pair_matches = _matching_patterns(
        pair_groups,
        signal_buckets,
        overall,
    )
    triple_matches = _matching_patterns(
        triple_groups,
        signal_buckets,
        overall,
    )

    all_matches = sorted(
        [*pair_matches, *triple_matches],
        key=lambda item: (
            item["classification"] != "INSUFFICIENT",
            abs(_safe_float(item.get("adjustment"))),
            item["pattern_size"],
            int(
                item.get("metrics", {}).get(
                    "sample_size",
                    0,
                )
            ),
        ),
        reverse=True,
    )

    selected = _select_patterns(all_matches)

    total_adjustment = sum(
        _safe_float(
            item.get("selected_adjustment")
        )
        for item in selected
    )
    total_adjustment = max(
        -MAX_TOTAL_PATTERN_ADJUSTMENT,
        min(
            total_adjustment,
            MAX_TOTAL_PATTERN_ADJUSTMENT,
        ),
    )

    reasons: list[str] = []

    for item in selected:
        pattern_text = " + ".join(
            f"{factor.replace('_', ' ').title()} "
            f"{item['buckets'][factor]}"
            for factor in item["factors"]
        )

        reasons.append(
            f"{pattern_text}: "
            f"{item['classification'].lower()} across "
            f"{item['metrics']['sample_size']} trades, "
            f"expectancy {item['metrics']['expectancy']:+.2f}, "
            f"profit factor "
            f"{item['metrics']['profit_factor']:.2f}, "
            f"selected adjustment "
            f"{item['selected_adjustment']:+.2f}."
        )

    if not selected:
        reasons.append(
            "No matching multi-factor pattern currently has enough "
            "reliable history to influence the observation score."
        )

    actionable_matches = [
        item
        for item in all_matches
        if item.get("classification")
        != "INSUFFICIENT"
    ]

    return {
        "status": "ok",
        "mode": "observation_only",
        "phase": "3-multi-factor-pattern-engine",
        "pattern_adjustment": round(
            total_adjustment,
            2,
        ),
        "signal_buckets": signal_buckets,
        "actionable_matches": len(
            actionable_matches
        ),
        "selected_pattern_count": len(selected),
        "selected_patterns": selected,
        "top_pair_matches": pair_matches[:5],
        "top_triple_matches": triple_matches[:5],
        "reasons": reasons,
        "overall": overall,
    }