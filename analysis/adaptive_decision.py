from typing import Any

from analysis.ai_performance_brain import evaluate_signal_history
from analysis.pattern_engine import evaluate_signal_patterns
from engines.decision_engine import calculate_decision

MIN_RELIABILITY_MULTIPLIER = 0.50
MAX_RELIABILITY_MULTIPLIER = 1.00
MAX_ADAPTIVE_ADJUSTMENT = 10.0


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(value, maximum))


def _extract_base_score(decision: dict) -> float:
    for field in ("decision_score", "score", "final_score"):
        if decision.get(field) is not None:
            return _safe_float(decision.get(field))
    return 0.0


def _selected_pattern_reliability(pattern_result: dict) -> float:
    selected_patterns = pattern_result.get("selected_patterns") or []
    if not selected_patterns:
        return 0.0

    reliabilities = [
        _safe_float(pattern.get("reliability_weight"))
        for pattern in selected_patterns
    ]
    return sum(reliabilities) / len(reliabilities) if reliabilities else 0.0


def _combined_reliability(history_result: dict, pattern_result: dict) -> dict:
    history_reliability = _clamp(
        _safe_float(history_result.get("average_reliability")),
        0.0,
        1.0,
    )
    pattern_reliability = _clamp(
        _selected_pattern_reliability(pattern_result),
        0.0,
        1.0,
    )

    available_values: list[float] = []
    if history_result.get("actionable_factors"):
        available_values.append(history_reliability)
    if pattern_result.get("selected_pattern_count"):
        available_values.append(pattern_reliability)

    raw_reliability = (
        sum(available_values) / len(available_values)
        if available_values
        else 0.0
    )

    multiplier = MIN_RELIABILITY_MULTIPLIER + (
        raw_reliability
        * (MAX_RELIABILITY_MULTIPLIER - MIN_RELIABILITY_MULTIPLIER)
    )
    multiplier = _clamp(
        multiplier,
        MIN_RELIABILITY_MULTIPLIER,
        MAX_RELIABILITY_MULTIPLIER,
    )

    return {
        "history_reliability": round(history_reliability, 3),
        "pattern_reliability": round(pattern_reliability, 3),
        "raw_combined_reliability": round(raw_reliability, 3),
        "reliability_multiplier": round(multiplier, 3),
    }


def _adaptive_grade(score: float) -> str:
    if score >= 90:
        return "A+"
    if score >= 82:
        return "A"
    if score >= 75:
        return "A-"
    if score >= 68:
        return "B"
    if score >= 60:
        return "C"
    if score >= 50:
        return "D"
    return "F"


def _adaptive_bias(adjustment: float) -> str:
    if adjustment >= 3.0:
        return "STRONG POSITIVE"
    if adjustment >= 1.0:
        return "POSITIVE"
    if adjustment <= -3.0:
        return "STRONG NEGATIVE"
    if adjustment <= -1.0:
        return "NEGATIVE"
    return "NEUTRAL"


def _build_explanation(
    base_score: float,
    history_result: dict,
    pattern_result: dict,
    reliability: dict,
    raw_adjustment: float,
    weighted_adjustment: float,
    adaptive_score: float,
) -> list[str]:
    historical_adjustment = _safe_float(
        history_result.get("historical_adjustment")
    )
    pattern_adjustment = _safe_float(
        pattern_result.get("pattern_adjustment")
    )

    explanation = [
        f"Deterministic Decision Engine score remains {base_score:.2f}.",
        (
            "Single-factor historical layer contributes "
            f"{historical_adjustment:+.2f} before reliability weighting."
        ),
        (
            "Multi-factor Pattern Engine contributes "
            f"{pattern_adjustment:+.2f} before reliability weighting."
        ),
        (
            f"Combined adaptive adjustment is {raw_adjustment:+.2f}; "
            f"reliability multiplier {reliability['reliability_multiplier']:.3f} "
            f"reduces it to {weighted_adjustment:+.2f}."
        ),
        f"Observation-only adaptive score is {adaptive_score:.2f}.",
    ]

    history_reasons = history_result.get("reasons") or []
    pattern_reasons = pattern_result.get("reasons") or []
    if history_reasons:
        explanation.append(f"Historical evidence: {history_reasons[0]}")
    if pattern_reasons:
        explanation.append(f"Pattern evidence: {pattern_reasons[0]}")

    return explanation


def calculate_adaptive_decision(
    signal: dict,
    base_decision: dict | None = None,
) -> dict:
    """
    Merge the deterministic Decision Engine, historical Performance Brain,
    and multi-factor Pattern Engine.

    Phase 4.1 remains observation-only. Original grade and action are preserved.
    """
    if not isinstance(signal, dict):
        raise TypeError("signal must be a dictionary")

    if base_decision is None:
        base_decision = calculate_decision(signal)

    if not isinstance(base_decision, dict):
        raise TypeError("calculate_decision must return a dictionary")

    enriched_input = {**signal, **base_decision}
    history_result = evaluate_signal_history(enriched_input)
    pattern_result = evaluate_signal_patterns(enriched_input)

    base_score = _extract_base_score(base_decision)
    historical_adjustment = _safe_float(
        history_result.get("historical_adjustment")
    )
    pattern_adjustment = _safe_float(
        pattern_result.get("pattern_adjustment")
    )

    raw_adaptive_adjustment = _clamp(
        historical_adjustment + pattern_adjustment,
        -MAX_ADAPTIVE_ADJUSTMENT,
        MAX_ADAPTIVE_ADJUSTMENT,
    )

    reliability = _combined_reliability(history_result, pattern_result)
    weighted_adaptive_adjustment = (
        raw_adaptive_adjustment * reliability["reliability_multiplier"]
    )
    adaptive_score = _clamp(
        base_score + weighted_adaptive_adjustment,
        0.0,
        100.0,
    )

    original_grade = (
        base_decision.get("grade")
        or base_decision.get("decision_grade")
    )
    original_action = (
        base_decision.get("action")
        or base_decision.get("recommendation")
    )
    original_confidence = (
        base_decision.get("confidence")
        or base_decision.get("confidence_label")
    )

    explanation = _build_explanation(
        base_score,
        history_result,
        pattern_result,
        reliability,
        raw_adaptive_adjustment,
        weighted_adaptive_adjustment,
        adaptive_score,
    )

    return {
        "status": "ok",
        "mode": "observation_only",
        "phase": "4.1-adaptive-decision-layer",
        "base_decision": base_decision,
        "decision_score": round(base_score, 2),
        "historical_adjustment": round(historical_adjustment, 2),
        "pattern_adjustment": round(pattern_adjustment, 2),
        "raw_adaptive_adjustment": round(raw_adaptive_adjustment, 2),
        **reliability,
        "weighted_adaptive_adjustment": round(
            weighted_adaptive_adjustment,
            2,
        ),
        "adaptive_score": round(adaptive_score, 2),
        "adaptive_grade": _adaptive_grade(adaptive_score),
        "adaptive_bias": _adaptive_bias(weighted_adaptive_adjustment),
        "original_grade": original_grade,
        "original_action": original_action,
        "original_confidence": original_confidence,
        "adaptive_action": original_action,
        "adaptive_action_changed": False,
        "explanation": explanation,
        "history": history_result,
        "patterns": pattern_result,
    }


def enrich_decision_with_adaptive_layer(signal: dict, decision: dict) -> dict:
    """Convenience helper for Phase 4.2 route integration."""
    adaptive = calculate_adaptive_decision(
        signal=signal,
        base_decision=decision,
    )

    return {
        **decision,
        "adaptive": adaptive,
        "adaptive_score": adaptive["adaptive_score"],
        "adaptive_adjustment": adaptive["weighted_adaptive_adjustment"],
        "adaptive_grade": adaptive["adaptive_grade"],
        "adaptive_bias": adaptive["adaptive_bias"],
    }