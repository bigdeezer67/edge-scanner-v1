from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from typing import Any

from app.services.paper_strategy_settings import get_paper_strategy_settings
from app.services.portfolio_optimizer import _evaluate, _f, _metrics, _validation_result
from core.database import get_connection, get_paper_account

REGIME_LABELS = {
    "STRONG_CONSENSUS": "Strong Consensus",
    "TRENDING": "Trending",
    "HIGH_VOLATILITY": "High Volatility",
    "SIDEWAYS": "Sideways / Mixed",
    "LOW_CONVICTION": "Low Conviction",
}


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def classify_regime(features: dict[str, Any]) -> dict[str, Any]:
    """Classify a trade using only entry-time features.

    The project currently stores wallet quality, convergence, pressure,
    decision score, entry value and price at entry. Those are the only inputs
    used here, preventing outcome or future-price leakage.
    """
    decision = _clamp(_f(features.get("decision_score")))
    wallet = _clamp(_f(features.get("wallet_quality")))
    convergence = _clamp(_f(features.get("convergence_score")))
    pressure = _clamp(_f(features.get("pressure_score")))
    entry_value = _clamp(_f(features.get("entry_value")))
    entry_price = _f(features.get("entry_price"), 0.5)

    consensus = (wallet * 0.30) + (convergence * 0.40) + (pressure * 0.30)
    dispersion = max(wallet, convergence, pressure) - min(wallet, convergence, pressure)
    directional_strength = (decision * 0.45) + (consensus * 0.55)
    late_entry_risk = _clamp((entry_price - 0.55) / 0.37 * 100.0)
    volatility_proxy = _clamp(dispersion * 1.35 + late_entry_risk * 0.35)

    if consensus >= 68 and directional_strength >= 68 and dispersion <= 24:
        key = "STRONG_CONSENSUS"
    elif directional_strength >= 63 and convergence >= 55 and pressure >= 52:
        key = "TRENDING"
    elif volatility_proxy >= 58 or dispersion >= 35:
        key = "HIGH_VOLATILITY"
    elif directional_strength < 53 or consensus < 48:
        key = "LOW_CONVICTION"
    else:
        key = "SIDEWAYS"

    distances = {
        "STRONG_CONSENSUS": abs(consensus - 74) + abs(directional_strength - 74) + dispersion * 0.35,
        "TRENDING": abs(directional_strength - 66) + abs(convergence - 61) + abs(pressure - 59),
        "HIGH_VOLATILITY": abs(volatility_proxy - 68) + abs(dispersion - 42),
        "LOW_CONVICTION": abs(directional_strength - 44) + abs(consensus - 42),
        "SIDEWAYS": abs(directional_strength - 56) + abs(consensus - 55) + abs(dispersion - 22),
    }
    sorted_distances = sorted(distances.values())
    margin = sorted_distances[1] - sorted_distances[0] if len(sorted_distances) > 1 else 0.0
    confidence = round(_clamp(52.0 + margin * 1.4), 1)

    reasons = [
        f"Consensus {consensus:.1f}",
        f"Directional strength {directional_strength:.1f}",
        f"Feature dispersion {dispersion:.1f}",
        f"Entry-risk proxy {late_entry_risk:.1f}",
    ]
    return {
        "key": key,
        "label": REGIME_LABELS[key],
        "confidence": confidence,
        "consensus_score": round(consensus, 2),
        "directional_strength": round(directional_strength, 2),
        "volatility_proxy": round(volatility_proxy, 2),
        "dispersion": round(dispersion, 2),
        "entry_risk": round(late_entry_risk, 2),
        "reasons": reasons,
        "classified_at": int(time.time()),
        "method": "entry_features_v1",
    }


def _fetch_rows(account_id: int, limit: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT t.*, p.opportunity_tier, p.decision_score, p.entry_value,
                   p.wallet_quality, p.convergence_score, p.pressure_score,
                   p.regime_key, p.regime_label, p.regime_confidence,
                   p.regime_json
            FROM paper_trades t
            LEFT JOIN paper_positions p ON p.id = t.position_id
            WHERE t.account_id = ?
            ORDER BY t.closed_at DESC
            LIMIT ?
            """,
            (account_id, limit),
        ).fetchall()
        return sorted((dict(row) for row in rows), key=lambda x: int(x.get("closed_at") or 0))
    finally:
        conn.close()


def _ensure_regime(row: dict[str, Any]) -> dict[str, Any]:
    key = str(row.get("regime_key") or "").strip().upper()
    if key in REGIME_LABELS:
        return {
            "key": key,
            "label": row.get("regime_label") or REGIME_LABELS[key],
            "confidence": round(_f(row.get("regime_confidence")), 1),
        }
    return classify_regime(row)


def backfill_position_regimes(limit: int = 5000) -> dict[str, Any]:
    """Tag existing positions from their stored entry-time feature snapshot."""
    conn = get_connection()
    updated = 0
    try:
        rows = conn.execute(
            """
            SELECT id, decision_score, entry_value, wallet_quality,
                   convergence_score, pressure_score, entry_price
            FROM paper_positions
            WHERE regime_key IS NULL OR regime_key = ''
            ORDER BY opened_at DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 20000)),),
        ).fetchall()
        for raw in rows:
            row = dict(raw)
            regime = classify_regime(row)
            conn.execute(
                """
                UPDATE paper_positions
                SET regime_key = ?, regime_label = ?, regime_confidence = ?,
                    regime_json = ?
                WHERE id = ?
                """,
                (
                    regime["key"], regime["label"], regime["confidence"],
                    json.dumps(regime, separators=(",", ":")), row["id"],
                ),
            )
            updated += 1
        conn.commit()
        return {"status": "ok", "updated": updated}
    except Exception as exc:
        conn.rollback()
        return {"status": "error", "updated": updated, "error": str(exc)}
    finally:
        conn.close()


def _candidate_settings(active: dict[str, Any]) -> list[dict[str, Any]]:
    numeric = {
        "minimum_decision_score": [-4, -2, 0, 2, 4],
        "minimum_wallet_quality": [-10, -5, 0, 5, 10],
        "minimum_convergence": [-10, -5, 0, 5, 10],
        "minimum_pressure": [-10, -5, 0, 5, 10],
        "maximum_entry_price": [-0.06, -0.03, 0, 0.03, 0.06],
    }
    bounds = {
        "minimum_decision_score": (45, 82), "minimum_wallet_quality": (0, 90),
        "minimum_convergence": (0, 90), "minimum_pressure": (0, 90),
        "maximum_entry_price": (0.45, 0.95),
    }
    base = dict(active)
    result = [base]
    for key, deltas in numeric.items():
        for delta in deltas:
            candidate = dict(base)
            low, high = bounds[key]
            digits = 3 if key == "maximum_entry_price" else 1
            candidate[key] = round(max(low, min(high, _f(base.get(key)) + delta)), digits)
            result.append(candidate)
    tiers = ["WATCH", "PRIME", "ELITE"]
    for tier in tiers:
        candidate = dict(base); candidate["minimum_opportunity_tier"] = tier; result.append(candidate)
    # Pairwise targeted changes create useful combinations without an explosive grid.
    for d_score in (-3, 3):
        for d_conv in (-7, 7):
            for d_entry in (-0.04, 0.04):
                candidate = dict(base)
                candidate["minimum_decision_score"] = round(max(45, min(82, _f(base.get("minimum_decision_score")) + d_score)), 1)
                candidate["minimum_convergence"] = round(max(0, min(90, _f(base.get("minimum_convergence")) + d_conv)), 1)
                candidate["maximum_entry_price"] = round(max(0.45, min(0.95, _f(base.get("maximum_entry_price"), .92) + d_entry)), 3)
                result.append(candidate)
    dedup = {}
    for item in result:
        sig = tuple(str(item.get(k)) for k in (
            "minimum_decision_score", "minimum_wallet_quality", "minimum_convergence",
            "minimum_pressure", "maximum_entry_price", "minimum_opportunity_tier"
        ))
        dedup[sig] = item
    return list(dedup.values())


def _optimize_regime(rows: list[dict[str, Any]], active: dict[str, Any]) -> dict[str, Any]:
    if len(rows) < 30:
        return {"status": "insufficient_data", "trades": len(rows), "minimum_required": 30}
    split = max(20, min(len(rows) - 10, int(len(rows) * 0.70)))
    train, validation = rows[:split], rows[split:]
    baseline = _evaluate(validation, active, 1)
    minimum_training = max(12, int(len(train) * 0.18))
    ranked = []
    for settings in _candidate_settings(active):
        training_result = _evaluate(train, settings, minimum_training)
        validation_result = _evaluate(validation, settings, 1)
        gate = _validation_result(training_result, validation_result, baseline, len(validation))
        vm = validation_result["metrics"]
        score = gate["validation_score"] + min(vm["profit_factor"], 3) * 7 + vm["net_pnl"] / max(10, vm["max_drawdown"] + 10)
        ranked.append((score, settings, training_result, validation_result, gate))
    ranked.sort(key=lambda x: (x[4]["passed"], x[0]), reverse=True)
    _, settings, training_result, validation_result, gate = ranked[0]
    return {
        "status": "ok",
        "settings": settings,
        "training_metrics": training_result["metrics"],
        "validation_metrics": validation_result["metrics"],
        "validation": gate,
        "sample": {"total": len(rows), "training": len(train), "validation": len(validation)},
        "research_only": True,
    }


def get_regime_dashboard(limit: int = 1000) -> dict[str, Any]:
    account = get_paper_account("Nexora Paper")
    if not account:
        return {"status": "empty", "message": "Paper account not found."}

    backfill = backfill_position_regimes(limit=max(limit, 5000))
    rows = _fetch_rows(int(account["id"]), max(100, min(int(limit), 5000)))
    if not rows:
        return {"status": "empty", "message": "No closed paper trades are available.", "backfill": backfill}

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    confidences: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        regime = _ensure_regime(row)
        row["regime_key"] = regime["key"]
        row["regime_label"] = regime["label"]
        groups[regime["key"]].append(row)
        confidences[regime["key"]].append(_f(regime.get("confidence")))

    recent_window = rows[-min(40, len(rows)):]
    recent_regimes = [_ensure_regime(row) for row in recent_window]
    weighted = Counter()
    for index, regime in enumerate(recent_regimes, start=1):
        recency = 0.5 + index / max(1, len(recent_regimes))
        weighted[regime["key"]] += recency * max(0.35, _f(regime.get("confidence"), 50) / 100)
    current_key = weighted.most_common(1)[0][0]
    current_share = weighted[current_key] / max(0.0001, sum(weighted.values()))

    active = get_paper_strategy_settings()
    performance = []
    dna = {}
    for key in REGIME_LABELS:
        regime_rows = groups.get(key, [])
        metrics = _metrics(regime_rows)
        performance.append({
            "key": key,
            "label": REGIME_LABELS[key],
            "metrics": metrics,
            "share_pct": round(len(regime_rows) / len(rows) * 100, 1),
            "average_confidence": round(sum(confidences[key]) / len(confidences[key]), 1) if confidences[key] else 0.0,
        })
        dna[key] = _optimize_regime(regime_rows, active)

    performance.sort(key=lambda x: x["metrics"]["trades"], reverse=True)
    timeline = []
    for row in rows[-100:]:
        regime = _ensure_regime(row)
        timeline.append({
            "closed_at": int(row.get("closed_at") or 0),
            "market_slug": row.get("market_slug"),
            "regime_key": regime["key"],
            "regime_label": regime["label"],
            "result": row.get("result"),
            "realized_pnl": round(_f(row.get("realized_pnl")), 2),
        })

    return {
        "status": "ok",
        "method": "entry_features_v1",
        "lookahead_safe": True,
        "sample": {"analyzed": len(rows), "recent_window": len(recent_window)},
        "current_regime": {
            "key": current_key,
            "label": REGIME_LABELS[current_key],
            "confidence": round(current_share * 100, 1),
            "evidence_trades": sum(1 for x in recent_regimes if x["key"] == current_key),
            "window": len(recent_regimes),
        },
        "performance": performance,
        "regime_dna": dna,
        "timeline": timeline,
        "active_settings": active,
        "backfill": backfill,
        "notes": [
            "Regimes are frozen from features stored when each paper position opened.",
            "No resolved outcome, future price, or post-entry feature is used to classify a trade.",
            "Regime DNA is research-only and is not automatically applied or switched at runtime.",
            "The volatility label is a proxy based on entry-feature disagreement and entry-price risk because historical tick volatility is not stored for every paper trade.",
        ],
    }
