from typing import Any


DECISION_WEIGHTS = {
    "confidence": 0.18,
    "pressure": 0.14,
    "convergence": 0.14,
    "wallet_quality": 0.12,
    "elite_consensus": 0.16,
    "institutional_capital": 0.14,
    "entry_value": 0.07,
    "opposition": 0.05,
}

CLASSIC_DECISION_WEIGHTS = {
    "confidence": 0.25,
    "pressure": 0.20,
    "convergence": 0.20,
    "wallet_quality": 0.20,
    "elite_consensus": 0.00,
    "institutional_capital": 0.00,
    "entry_value": 0.10,
    "opposition": 0.05,
}


def _get_decision_mode_and_weights(
    *,
    elite_wallet_count: int,
    pro_wallet_count: int,
    institutional_capital: float,
    elite_consensus: float,
) -> tuple[str, dict[str, float]]:
    """Choose ELITE scoring when tier evidence is meaningful; otherwise CLASSIC."""
    has_meaningful_tier_evidence = (
        elite_wallet_count >= 1
        or pro_wallet_count >= 2
        or institutional_capital >= 25
        or elite_consensus >= 35
    )

    if has_meaningful_tier_evidence:
        return "ELITE", DECISION_WEIGHTS.copy()

    return "CLASSIC", CLASSIC_DECISION_WEIGHTS.copy()


def _safe_float(value: Any, default: float = 0.0) -> float:
    """
    Convert a value to float without allowing malformed signal data
    to crash the dashboard.
    """
    if value is None:
        return default

    try:
        return float(value)

    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    """
    Convert a value to int safely.
    """
    if value is None:
        return default

    try:
        return int(float(value))

    except (TypeError, ValueError):
        return default


def _normalize_score(value: Any) -> float:
    """
    Normalize incoming scores to a 0-100 scale.

    Supports:
    - Decimal scores such as 0.82
    - Percentage scores such as 82
    - Out-of-range values, which are clamped safely
    """
    score = _safe_float(value)

    if 0 < score <= 1:
        score *= 100

    return max(0.0, min(score, 100.0))


def _normalize_side(value: Any) -> str:
    """
    Normalize the signal side into a canonical outcome label.
    """
    if value is None:
        return "UNKNOWN"

    side = str(value).strip().upper()

    yes_values = {
        "YES",
        "Y",
        "BUY YES",
        "LONG",
        "FOR",
        "UP",
        "1",
        "TRUE",
    }

    no_values = {
        "NO",
        "N",
        "BUY NO",
        "SHORT",
        "AGAINST",
        "DOWN",
        "0",
        "FALSE",
    }

    if side in yes_values:
        return "YES"

    if side in no_values:
        return "NO"

    return side or "UNKNOWN"


def _get_signal_side(signal: dict) -> str:
    """
    Determine the prediction-market outcome being recommended.

    In Nexora signal data:
    - side often represents the transaction operation, such as BUY
    - outcome represents the actual market selection, such as Up or Down

    Prefer outcome when side contains only an operation.
    """
    raw_side = str(signal.get("side") or "").strip().upper()
    raw_outcome = str(signal.get("outcome") or "").strip()

    operation_values = {
        "BUY",
        "SELL",
        "ENTER",
        "EXIT",
    }

    if raw_side in operation_values and raw_outcome:
        return raw_outcome.upper()

    possible_side_fields = (
        "recommended_side",
        "signal_side",
        "direction",
        "position",
        "outcome",
        "side",
    )

    for field in possible_side_fields:
        value = signal.get(field)

        if value is not None and str(value).strip():
            return _normalize_side(value)

    return "UNKNOWN"


def _get_opposition_strength(signal: dict) -> float:
    """
    Return a 0-100 safety score where:
    - 100 means little or no meaningful opposition
    - 0 means extremely strong opposing smart-money activity
    """
    raw_opposition = (
        signal.get("opposition_penalty")
        if signal.get("opposition_penalty") is not None
        else signal.get("opposition_score")
    )

    opposition_penalty = _normalize_score(raw_opposition)

    return max(0.0, 100.0 - opposition_penalty)


def _get_wallet_participation_score(wallet_count: int) -> float:
    """
    Legacy participation fallback for old signals that do not yet have
    wallet-tier metrics.
    """
    return max(0.0, min(wallet_count * 10.0, 100.0))


def _get_entry_value_score(signal: dict) -> float:
    """
    Score the quality of the entry price.

    Prediction-market shares near 1.00 offer little remaining upside
    and significant downside. Mid-range entries generally provide a
    better reward-to-risk profile.
    """
    entry_price = _safe_float(
        signal.get("avg_entry")
        if signal.get("avg_entry") is not None
        else signal.get("entry_price")
    )

    if entry_price <= 0:
        return 0.0

    if entry_price > 1:
        entry_price /= 100

    entry_price = max(0.0, min(entry_price, 1.0))

    if 0.35 <= entry_price <= 0.65:
        return 100.0

    if 0.25 <= entry_price < 0.35:
        return 85.0

    if 0.65 < entry_price <= 0.75:
        return 80.0

    if 0.15 <= entry_price < 0.25:
        return 65.0

    if 0.75 < entry_price <= 0.85:
        return 55.0

    if 0.08 <= entry_price < 0.15:
        return 40.0

    if 0.85 < entry_price <= 0.92:
        return 30.0

    if 0.92 < entry_price <= 0.97:
        return 15.0

    if entry_price > 0.97:
        return 5.0

    return 20.0


def _get_elite_consensus_score(
    signal: dict,
    wallet_count: int,
) -> float:
    """
    Prefer the tier-aware elite consensus metric.

    For older signals that do not yet contain tier data, fall back to
    legacy wallet participation so the existing dashboard still works.
    """
    raw_value = signal.get("elite_consensus_score")

    if raw_value is not None:
        return _normalize_score(raw_value)

    return _get_wallet_participation_score(wallet_count)


def _get_institutional_capital_score(signal: dict) -> float:
    """
    Measure how much of the signal's capital came from ELITE and PRO
    wallets.

    Prefer institutional_capital_pct. If unavailable, use elite capital
    percentage as a conservative fallback.
    """
    raw_value = signal.get("institutional_capital_pct")

    if raw_value is None:
        raw_value = signal.get("elite_capital_pct")

    return _normalize_score(raw_value)


def _get_smart_money_index(
    *,
    elite_consensus: float,
    institutional_capital: float,
    wallet_quality: float,
    convergence: float,
    pressure: float,
    opposition_strength: float,
) -> float:
    """
    A focused wallet-intelligence score separate from the full decision
    score.

    This explains the quality of the smart-money participation itself,
    while the canonical decision score still includes confidence and
    entry value.
    """
    value = (
        elite_consensus * 0.28
        + institutional_capital * 0.24
        + wallet_quality * 0.18
        + convergence * 0.12
        + pressure * 0.10
        + opposition_strength * 0.08
    )

    return round(max(0.0, min(value, 100.0)), 1)


def _get_grade(score: float) -> str:
    if score >= 90:
        return "A+"

    if score >= 80:
        return "A"

    if score >= 70:
        return "B"

    if score >= 55:
        return "C"

    if score >= 40:
        return "D"

    return "F"


def _get_confidence_label(score: float) -> str:
    if score >= 80:
        return "HIGH"

    if score >= 65:
        return "MEDIUM"

    if score >= 50:
        return "LOW"

    return "VERY LOW"


def _get_heat(score: float) -> str:
    if score >= 90:
        return "ELITE"

    if score >= 80:
        return "HOT"

    if score >= 65:
        return "ACTIVE"

    if score >= 50:
        return "WATCH"

    return "COLD"


def _get_action(score: float, side: str) -> str:
    """
    Generate a recommended action and include the selected outcome.
    """
    if score >= 90:
        prefix = "STRONG BUY"
    elif score >= 80:
        prefix = "BUY"
    elif score >= 68:
        prefix = "WATCH"
    elif score >= 55:
        prefix = "WAIT"
    else:
        return "AVOID"

    if side and side != "UNKNOWN":
        return f"{prefix} {side}"

    return prefix


def _build_reasons(
    *,
    confidence: float,
    pressure: float,
    convergence: float,
    wallet_quality: float,
    wallet_count: int,
    opposition_strength: float,
    entry_value: float,
    entry_price: float,
    side: str,
    elite_wallet_count: int,
    pro_wallet_count: int,
    elite_consensus: float,
    elite_capital_pct: float,
    institutional_capital_pct: float,
) -> list[str]:
    """
    Build deterministic explanations directly from signal data.
    """
    reasons: list[str] = []

    side_text = (
        side
        if side and side != "UNKNOWN"
        else "the signaled outcome"
    )

    if elite_wallet_count >= 3:
        reasons.append(
            f"{elite_wallet_count} elite wallets independently support {side_text}."
        )
    elif elite_wallet_count >= 1:
        reasons.append(
            f"{elite_wallet_count} elite wallet is participating in {side_text}."
        )
    elif pro_wallet_count >= 3:
        reasons.append(
            f"{pro_wallet_count} professional-tier wallets support {side_text}."
        )

    if institutional_capital_pct >= 75:
        reasons.append(
            f"{institutional_capital_pct:.0f}% of tracked capital comes from elite and professional wallets."
        )
    elif elite_capital_pct >= 50:
        reasons.append(
            f"Elite wallets control {elite_capital_pct:.0f}% of the signal's tracked capital."
        )
    elif institutional_capital_pct < 25 and wallet_count >= 3:
        reasons.append(
            "Most tracked capital comes from lower-tier wallets."
        )

    if elite_consensus >= 80:
        reasons.append(
            "Elite-wallet consensus is exceptionally strong."
        )
    elif elite_consensus >= 60:
        reasons.append(
            "Elite-wallet consensus is meaningfully supportive."
        )
    elif elite_consensus < 30 and wallet_count >= 3:
        reasons.append(
            "The signal has limited elite-wallet confirmation."
        )

    if wallet_quality >= 80:
        reasons.append(
            f"High-quality wallets are backing {side_text}."
        )
    elif wallet_quality >= 65:
        reasons.append(
            f"Above-average wallets are supporting {side_text}."
        )
    elif wallet_quality < 45:
        reasons.append(
            "The participating wallets have weak historical scores."
        )

    if convergence >= 80:
        reasons.append(
            f"Smart-money convergence strongly favors {side_text}."
        )
    elif convergence >= 65:
        reasons.append(
            f"Wallet convergence is building toward {side_text}."
        )
    elif convergence < 40:
        reasons.append(
            "Smart-money wallets are not strongly converging yet."
        )

    if pressure >= 80:
        reasons.append(
            f"Market pressure strongly favors {side_text}."
        )
    elif pressure >= 65:
        reasons.append(
            f"Market pressure is leaning toward {side_text}."
        )
    elif pressure < 40:
        reasons.append(
            "Market pressure does not currently confirm the signal."
        )

    if opposition_strength >= 80:
        reasons.append(
            "Opposing smart-money activity remains limited."
        )
    elif opposition_strength < 40:
        reasons.append(
            "Strong opposing activity reduces confidence in the signal."
        )

    if confidence >= 80:
        reasons.append(
            "The underlying signal confidence is high."
        )
    elif confidence < 45:
        reasons.append(
            "The underlying signal confidence remains weak."
        )

    if entry_price >= 0.97:
        reasons.append(
            f"The {entry_price:.2f} entry is extremely late and offers very limited upside."
        )
    elif entry_price >= 0.92:
        reasons.append(
            f"The {entry_price:.2f} entry price significantly reduces reward-to-risk."
        )
    elif entry_price >= 0.85:
        reasons.append(
            f"The {entry_price:.2f} entry is relatively expensive."
        )
    elif entry_value >= 80:
        reasons.append(
            f"The {entry_price:.2f} entry provides a favorable reward-to-risk range."
        )

    if not reasons:
        reasons.append(
            "The available indicators are mixed and do not show a decisive edge."
        )

    return reasons[:6]


def calculate_decision(signal: dict) -> dict:
    """
    Calculate Nexora's canonical tier-aware market decision.

    All dashboards, APIs, alerts, paper trades, and future live-trading
    systems should consume this object instead of independently
    recalculating decision logic.
    """
    if not isinstance(signal, dict):
        raise TypeError("signal must be a dictionary")

    confidence = _normalize_score(
        signal.get("confidence")
        if signal.get("confidence") is not None
        else signal.get("conviction_score")
    )

    pressure = _normalize_score(
        signal.get("pressure_score")
        if signal.get("pressure_score") is not None
        else signal.get("pressure")
    )

    convergence = _normalize_score(
        signal.get("convergence_score")
        if signal.get("convergence_score") is not None
        else signal.get("convergence")
    )

    wallet_quality = _normalize_score(
        signal.get("avg_wallet_score")
        if signal.get("avg_wallet_score") is not None
        else signal.get("wallet_score")
    )

    wallet_count = _safe_int(
        signal.get("wallet_count")
        if signal.get("wallet_count") is not None
        else signal.get("participating_wallets")
    )

    elite_wallet_count = _safe_int(
        signal.get("elite_wallet_count")
    )
    pro_wallet_count = _safe_int(
        signal.get("pro_wallet_count")
    )
    strong_wallet_count = _safe_int(
        signal.get("strong_wallet_count")
    )
    average_wallet_count = _safe_int(
        signal.get("average_wallet_count")
    )

    elite_capital_pct = _normalize_score(
        signal.get("elite_capital_pct")
    )
    institutional_capital = _get_institutional_capital_score(
        signal
    )
    elite_consensus = _get_elite_consensus_score(
        signal,
        wallet_count,
    )

    side = _get_signal_side(signal)
    opposition_strength = _get_opposition_strength(signal)
    entry_value = _get_entry_value_score(signal)

    components = {
        "confidence": round(confidence, 1),
        "pressure": round(pressure, 1),
        "convergence": round(convergence, 1),
        "wallet_quality": round(wallet_quality, 1),
        "elite_consensus": round(elite_consensus, 1),
        "institutional_capital": round(
            institutional_capital,
            1,
        ),
        "entry_value": round(entry_value, 1),
        "opposition": round(opposition_strength, 1),
    }

    decision_mode, active_weights = _get_decision_mode_and_weights(
        elite_wallet_count=elite_wallet_count,
        pro_wallet_count=pro_wallet_count,
        institutional_capital=institutional_capital,
        elite_consensus=elite_consensus,
    )

    weighted_components = {
        component: components[component] * weight
        for component, weight in active_weights.items()
    }

    score = sum(weighted_components.values())
    score = max(0.0, min(score, 100.0))
    score = round(score, 1)

    entry_price = _safe_float(
        signal.get("avg_entry")
        if signal.get("avg_entry") is not None
        else signal.get("entry_price")
    )

    if entry_price > 1:
        entry_price /= 100

    # Hard caps prevent an otherwise strong signal from receiving an
    # aggressive action at an objectively poor entry.
    if entry_price >= 0.97:
        score = min(score, 54.9)
    elif entry_price >= 0.92:
        score = min(score, 64.9)
    elif entry_price >= 0.85:
        score = min(score, 74.9)

    # A signal without meaningful high-tier participation should not
    # reach the strongest recommendation levels solely through volume.
    if (
        decision_mode == "ELITE"
        and elite_wallet_count == 0
        and pro_wallet_count == 0
        and institutional_capital < 25
    ):
        score = min(score, 79.9)

    score = round(score, 1)

    smart_money_index = _get_smart_money_index(
        elite_consensus=elite_consensus,
        institutional_capital=institutional_capital,
        wallet_quality=wallet_quality,
        convergence=convergence,
        pressure=pressure,
        opposition_strength=opposition_strength,
    )

    grade = _get_grade(score)
    action = _get_action(score, side)
    confidence_label = _get_confidence_label(score)
    heat = _get_heat(score)

    reasons = _build_reasons(
        confidence=confidence,
        pressure=pressure,
        convergence=convergence,
        wallet_quality=wallet_quality,
        wallet_count=wallet_count,
        opposition_strength=opposition_strength,
        entry_value=entry_value,
        entry_price=entry_price,
        side=side,
        elite_wallet_count=elite_wallet_count,
        pro_wallet_count=pro_wallet_count,
        elite_consensus=elite_consensus,
        elite_capital_pct=elite_capital_pct,
        institutional_capital_pct=institutional_capital,
    )

    market_id = (
        signal.get("market_id")
        or signal.get("ticker")
        or signal.get("condition_id")
        or signal.get("id")
    )

    return {
        "decision_score": score,
        "score": score,
        "smart_money_index": smart_money_index,
        "market_id": market_id,
        "side": side,
        "grade": grade,
        "action": action,
        "confidence": confidence_label,
        "heat": heat,
        "components": components,
        "weighted_components": {
            key: round(value, 2)
            for key, value in weighted_components.items()
        },
        "wallet_tiers": {
            "elite_wallet_count": elite_wallet_count,
            "pro_wallet_count": pro_wallet_count,
            "strong_wallet_count": strong_wallet_count,
            "average_wallet_count": average_wallet_count,
            "elite_capital_pct": round(
                elite_capital_pct,
                1,
            ),
            "institutional_capital_pct": round(
                institutional_capital,
                1,
            ),
        },
        "reasons": reasons,
        "decision_mode": decision_mode,
        "weights": active_weights.copy(),
    }