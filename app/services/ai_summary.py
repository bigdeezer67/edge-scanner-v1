from engines.signal_engine import get_live_signals
from engines.decision_engine import calculate_decision


def generate_dashboard_summary():
    result = get_live_signals(limit=10)
    signals = result.get("signals", [])

    if not signals:
        return {
            "headline": "No Active Signals",
            "summary": [
                "No coordinated smart-money activity detected.",
                "Waiting for additional wallet activity.",
            ],
            "market_bias": "NEUTRAL",
            "decision": {
                "decision_score": 0,
                "grade": "D",
                "action": "WAIT",
            },
        }

    ranked = sorted(
        signals,
        key=lambda item: float(
            item.get("confidence")
            or item.get("conviction_score")
            or 0
        ),
        reverse=True,
    )

    top = ranked[0]
    decision = calculate_decision(top)

    confidence = float(
        top.get("confidence")
        or top.get("conviction_score")
        or 0
    )
    wallets = int(top.get("wallet_count") or 0)
    pressure = float(top.get("pressure_score") or 0)
    opposition = float(top.get("opposition_penalty") or 0)
    market_slug = top.get("market_slug") or "Unknown market"
    outcome = top.get("outcome") or "Unknown outcome"

    bullets = [
        f"Recommendation: {decision['action']}",
        f"Decision Score: {decision['decision_score']}",
        f"Signal Grade: {decision['grade']}",
        f"{market_slug} is the strongest live signal at {confidence:.1f}% confidence.",
        f"{wallets} tracked wallets are backing {outcome}.",
        f"Pressure is {pressure:.1f} with an opposition penalty of {opposition:.1f}.",
    ]

    if len(ranked) > 1:
        second = ranked[1]

        second_confidence = float(
            second.get("confidence")
            or second.get("conviction_score")
            or 0
        )
        second_market = second.get("market_slug") or "Another market"

        gap = confidence - second_confidence

        bullets.append(
            f"{market_slug} leads {second_market} by {gap:.1f} confidence points."
        )

    high_conviction_count = sum(
        1
        for signal in ranked
        if float(
            signal.get("confidence")
            or signal.get("conviction_score")
            or 0
        ) >= 70
    )

    if high_conviction_count:
        bullets.append(
            f"{high_conviction_count} live signal(s) are above 70% confidence."
        )
    else:
        bullets.append(
            "No live signals are currently above 70% confidence."
        )

    if confidence >= 75 and opposition <= 5:
        bias = "STRONG"
    elif confidence >= 60:
        bias = "POSITIVE"
    elif confidence >= 45:
        bias = "NEUTRAL"
    else:
        bias = "CAUTION"

    return {
        "headline": "Live Intelligence Brief",
        "summary": bullets,
        "market_bias": bias,
        "decision": decision,
    }