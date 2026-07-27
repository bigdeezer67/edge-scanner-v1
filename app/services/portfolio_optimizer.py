from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from typing import Any

from app.services.paper_strategy_settings import get_paper_strategy_settings
from core.database import get_connection, get_paper_account

TIER_RANK = {"MONITOR": 0, "OBSERVE": 1, "WATCH": 2, "PRIME": 3, "ELITE": 4}
TRADABLE_TIERS = ("WATCH", "PRIME", "ELITE")
OPTIMIZED_KEYS = (
    "minimum_decision_score",
    "minimum_wallet_quality",
    "minimum_convergence",
    "minimum_pressure",
    "maximum_entry_price",
    "minimum_opportunity_tier",
)


def _f(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default




def _canonical_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Return a stable, normalized representation for verification fingerprints."""
    return {
        "minimum_decision_score": round(_f(settings.get("minimum_decision_score")), 4),
        "minimum_wallet_quality": round(_f(settings.get("minimum_wallet_quality")), 4),
        "minimum_convergence": round(_f(settings.get("minimum_convergence")), 4),
        "minimum_pressure": round(_f(settings.get("minimum_pressure")), 4),
        "maximum_entry_price": round(_f(settings.get("maximum_entry_price"), 0.92), 4),
        "minimum_opportunity_tier": str(
            settings.get("minimum_opportunity_tier") or "WATCH"
        ).upper(),
    }


def _sample_signature(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Identify the exact closed-trade sample used for this recommendation."""
    if not rows:
        return {"count": 0, "first": None, "last": None, "ids": []}

    def row_id(row: dict[str, Any]) -> Any:
        return row.get("id") or row.get("trade_id") or row.get("position_id")

    return {
        "count": len(rows),
        "first": [_i(rows[0].get("closed_at")), row_id(rows[0])],
        "last": [_i(rows[-1].get("closed_at")), row_id(rows[-1])],
        # A few edge IDs make collisions extremely unlikely without bloating the payload.
        "ids": [row_id(row) for row in (rows[:3] + rows[-3:])],
    }


def _recommendation_fingerprint(
    *,
    rows: list[dict[str, Any]],
    settings: dict[str, Any],
    limit: int,
    train_pct: int,
    validation_passed: bool,
    apply_allowed: bool,
) -> str:
    payload = {
        "schema": 1,
        "sample": _sample_signature(rows),
        "limit": int(limit),
        "train_pct": int(train_pct),
        "settings": _canonical_settings(settings),
        "validation_passed": bool(validation_passed),
        "apply_allowed": bool(apply_allowed),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _fetch(account_id: int, limit: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT t.*, p.opportunity_tier, p.decision_score, p.entry_value,
                   p.wallet_quality, p.convergence_score, p.pressure_score
            FROM paper_trades t
            LEFT JOIN paper_positions p ON p.id = t.position_id
            WHERE t.account_id = ?
            ORDER BY t.closed_at DESC
            LIMIT ?
            """,
            (account_id, limit),
        ).fetchall()
        # Walk-forward validation must preserve time order: oldest -> newest.
        return sorted((dict(row) for row in rows), key=lambda row: _i(row.get("closed_at")))
    finally:
        conn.close()


def _metrics(trades: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(trades, key=lambda row: _i(row.get("closed_at")))
    pnls = [_f(row.get("realized_pnl")) for row in ordered]
    rois = [_f(row.get("roi_pct")) for row in ordered]
    wins = sum(pnl > 0 for pnl in pnls)
    losses = sum(pnl < 0 for pnl in pnls)
    gross_profit = sum(max(0.0, pnl) for pnl in pnls)
    gross_loss = abs(sum(min(0.0, pnl) for pnl in pnls))

    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)

    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else (999.0 if gross_profit > 0 else 0.0)
    )
    return {
        "trades": len(ordered),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(ordered) * 100.0, 2) if ordered else 0.0,
        "net_pnl": round(sum(pnls), 2),
        "avg_pnl": round(sum(pnls) / len(ordered), 3) if ordered else 0.0,
        "avg_roi_pct": round(sum(rois) / len(ordered), 3) if ordered else 0.0,
        "profit_factor": round(profit_factor, 3),
        "max_drawdown": round(max_drawdown, 2),
    }


def _passes(row: dict[str, Any], settings: dict[str, Any]) -> bool:
    tier = str(row.get("opportunity_tier") or "MONITOR").upper()
    minimum_tier = str(settings.get("minimum_opportunity_tier") or "WATCH").upper()
    return (
        TIER_RANK.get(tier, 0) >= TIER_RANK.get(minimum_tier, 2)
        and _f(row.get("decision_score")) >= _f(settings.get("minimum_decision_score"))
        and _f(row.get("wallet_quality")) >= _f(settings.get("minimum_wallet_quality"))
        and _f(row.get("convergence_score")) >= _f(settings.get("minimum_convergence"))
        and _f(row.get("pressure_score")) >= _f(settings.get("minimum_pressure"))
        and 0 < _f(row.get("entry_price")) <= _f(settings.get("maximum_entry_price"), 0.92)
    )


def _evaluate(
    rows: list[dict[str, Any]],
    settings: dict[str, Any],
    minimum_sample: int,
) -> dict[str, Any]:
    selected = [row for row in rows if _passes(row, settings)]
    metrics = _metrics(selected)
    retention = len(selected) / len(rows) if rows else 0.0

    if len(selected) < minimum_sample:
        objective = -1_000_000.0 + len(selected)
    else:
        capped_pf = min(metrics["profit_factor"], 4.0)
        risk_adjusted = metrics["net_pnl"] / max(1.0, metrics["max_drawdown"])
        objective = (
            metrics["avg_pnl"] * 6.0
            + metrics["avg_roi_pct"] * 0.45
            + capped_pf * 4.0
            + metrics["win_rate"] * 0.035
            + risk_adjusted * 3.0
            + retention * 2.5
        )

    return {
        "settings": dict(settings),
        "metrics": metrics,
        "retention_pct": round(retention * 100.0, 2),
        "objective": round(objective, 6),
    }


def _quantiles(
    rows: list[dict[str, Any]],
    source: str,
    fixed: list[float],
    digits: int = 1,
) -> list[float]:
    values = sorted({_f(row.get(source)) for row in rows if _f(row.get(source)) > 0})
    output = set(fixed)
    for quantile in (0.15, 0.30, 0.45, 0.60, 0.72, 0.82):
        if values:
            index = min(len(values) - 1, int((len(values) - 1) * quantile))
            output.add(values[index])
    return sorted({round(value, digits) for value in output})


def _search_training_strategy(
    training_rows: list[dict[str, Any]],
    current: dict[str, Any],
    minimum_sample: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    candidates = {
        "minimum_decision_score": _quantiles(
            training_rows, "decision_score", [52, 58, 62, 65, 68, 70]
        ),
        "minimum_wallet_quality": _quantiles(
            training_rows, "wallet_quality", [0, 40, 50, 60, 70]
        ),
        "minimum_convergence": _quantiles(
            training_rows, "convergence_score", [0, 40, 50, 60, 70]
        ),
        "minimum_pressure": _quantiles(
            training_rows, "pressure_score", [0, 40, 50, 60, 70]
        ),
        "maximum_entry_price": _quantiles(
            training_rows,
            "entry_price",
            [0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.92],
            3,
        ),
        "minimum_opportunity_tier": list(TRADABLE_TIERS),
    }

    # Beam search keeps the combined search quick enough for a local dashboard.
    beam = [_evaluate(training_rows, current, minimum_sample)]
    keys = list(candidates)
    for key in keys:
        expanded: list[dict[str, Any]] = []
        for item in beam:
            for value in candidates[key]:
                settings = dict(item["settings"])
                settings[key] = value
                expanded.append(_evaluate(training_rows, settings, minimum_sample))

        expanded.sort(key=lambda item: item["objective"], reverse=True)
        unique: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for item in expanded:
            signature = tuple(item["settings"].get(candidate_key) for candidate_key in keys)
            if signature in seen:
                continue
            seen.add(signature)
            unique.append(item)
            if len(unique) >= 50:
                break
        beam = unique

    best = max(beam, key=lambda item: item["objective"])
    return best, beam[:10]


def _validation_result(
    training: dict[str, Any],
    validation: dict[str, Any],
    validation_baseline: dict[str, Any],
    validation_rows: int,
) -> dict[str, Any]:
    """Score unseen performance using hard safety floors plus a balanced 100-point gate.

    The active strategy comparison is evidence, not an all-or-nothing requirement. A DNA
    candidate may therefore pass when it is independently profitable, well generalized,
    sufficiently sampled, and drawdown-controlled even if the active strategy happened to
    earn more dollars in one validation window.
    """
    train_metrics = training["metrics"]
    validation_metrics = validation["metrics"]
    baseline_metrics = validation_baseline["metrics"]
    minimum_validation_trades = max(15, int(validation_rows * 0.15))

    sample_pass = validation_metrics["trades"] >= minimum_validation_trades
    profitability_pass = (
        validation_metrics["net_pnl"] > 0
        and validation_metrics["avg_pnl"] > 0
        and validation_metrics["profit_factor"] > 1.0
    )

    train_pf = max(0.01, min(train_metrics["profit_factor"], 5.0))
    validation_pf = max(0.0, min(validation_metrics["profit_factor"], 5.0))
    pf_carry = min(1.0, validation_pf / train_pf)

    train_avg = abs(train_metrics["avg_pnl"])
    if train_avg > 0:
        pnl_carry = max(0.0, min(1.0, validation_metrics["avg_pnl"] / train_avg))
    else:
        pnl_carry = 1.0 if validation_metrics["avg_pnl"] >= 0 else 0.0

    retention_score = min(
        1.0,
        validation_metrics["trades"] / max(1, minimum_validation_trades * 2),
    )
    generalization_score = round(
        max(
            0.0,
            min(
                100.0,
                (pf_carry * 0.50 + pnl_carry * 0.30 + retention_score * 0.20)
                * 100.0,
            ),
        ),
        1,
    )

    drawdown_limit = max(
        baseline_metrics["max_drawdown"] * 1.25,
        abs(validation_metrics["net_pnl"]) * 2.0,
        100.0,
    )
    drawdown_pass = validation_metrics["max_drawdown"] <= drawdown_limit

    # Balanced validation score (100 points total).
    # 30: out-of-sample profitability quality
    pf_quality = max(0.0, min(1.0, (validation_pf - 1.0) / 0.50))
    profitability_points = 30.0 * pf_quality if profitability_pass else 0.0

    # 20: risk-adjusted profitability (net P/L relative to drawdown)
    risk_adjusted = validation_metrics["net_pnl"] / max(
        1.0, validation_metrics["max_drawdown"]
    )
    risk_points = 20.0 * max(0.0, min(1.0, risk_adjusted / 1.0))

    # 20: drawdown quality versus the active strategy on the same unseen window.
    baseline_drawdown = max(1.0, baseline_metrics["max_drawdown"])
    drawdown_ratio = validation_metrics["max_drawdown"] / baseline_drawdown
    if drawdown_ratio <= 1.0:
        drawdown_points = 20.0
    else:
        drawdown_points = 20.0 * max(0.0, min(1.0, (1.25 - drawdown_ratio) / 0.25))

    # 20: carry-forward quality from training to unseen validation.
    generalization_points = 20.0 * max(
        0.0, min(1.0, generalization_score / 100.0)
    )

    # 10: sufficient unseen evidence, with full credit at twice the minimum.
    sample_points = 10.0 * retention_score

    validation_score = round(
        profitability_points
        + risk_points
        + drawdown_points
        + generalization_points
        + sample_points,
        1,
    )
    score_pass = validation_score >= 75.0

    # The active comparison remains visible, but it no longer blocks a strong candidate.
    active_comparison_pass = (
        validation_metrics["profit_factor"] >= baseline_metrics["profit_factor"]
        or validation_metrics["net_pnl"] >= baseline_metrics["net_pnl"]
        or validation_metrics["max_drawdown"] < baseline_metrics["max_drawdown"]
    )

    passed = bool(
        sample_pass
        and profitability_pass
        and drawdown_pass
        and generalization_score >= 60.0
        and score_pass
    )

    if passed and generalization_score >= 80.0 and validation_score >= 85.0:
        status, label = "validated", "VALIDATED"
    elif passed:
        status, label = "passed", "PASSED"
    elif sample_pass and profitability_pass and validation_score >= 60.0:
        status, label = "partial", "PARTIAL"
    else:
        status, label = "failed", "FAILED"

    checks = [
        {
            "label": "Validation sample",
            "passed": sample_pass,
            "detail": f"{validation_metrics['trades']} trades; minimum {minimum_validation_trades}.",
        },
        {
            "label": "Out-of-sample profitability",
            "passed": profitability_pass,
            "detail": f"PF {validation_metrics['profit_factor']} · Net P/L ${validation_metrics['net_pnl']}.",
        },
        {
            "label": "Balanced validation score",
            "passed": score_pass,
            "detail": f"{validation_score}/100; minimum 75.0.",
        },
        {
            "label": "Active-strategy comparison",
            "passed": active_comparison_pass,
            "informational": True,
            "detail": (
                f"DNA PF {validation_metrics['profit_factor']} · P/L ${validation_metrics['net_pnl']} · "
                f"DD ${validation_metrics['max_drawdown']} vs active PF {baseline_metrics['profit_factor']} · "
                f"P/L ${baseline_metrics['net_pnl']} · DD ${baseline_metrics['max_drawdown']}. "
                "Informational only; not a hard apply gate."
            ),
        },
        {
            "label": "Drawdown control",
            "passed": drawdown_pass,
            "detail": f"Validation max drawdown ${validation_metrics['max_drawdown']}.",
        },
        {
            "label": "Generalization",
            "passed": generalization_score >= 60.0,
            "detail": f"{generalization_score}% carry-forward score.",
        },
    ]

    score_breakdown = {
        "profitability": round(profitability_points, 1),
        "risk_adjusted": round(risk_points, 1),
        "drawdown": round(drawdown_points, 1),
        "generalization": round(generalization_points, 1),
        "sample": round(sample_points, 1),
    }

    return {
        "status": status,
        "label": label,
        "passed": passed,
        "validation_score": validation_score,
        "validation_score_minimum": 75.0,
        "score_breakdown": score_breakdown,
        "generalization_score": generalization_score,
        "minimum_validation_trades": minimum_validation_trades,
        "checks": checks,
    }


def optimize_portfolio_strategy(
    account_name: str = "Nexora Paper",
    limit: int = 750,
    train_pct: int = 70,
) -> dict[str, Any]:
    started = time.perf_counter()
    safe_limit = max(100, min(_i(limit, 750), 1000))
    safe_train_pct = max(60, min(_i(train_pct, 70), 85))
    account = get_paper_account(account_name)
    current = get_paper_strategy_settings()
    run_id = uuid.uuid4().hex[:12]

    if not account:
        return {
            "status": "empty",
            "run_id": run_id,
            "message": "Paper account not found.",
            "current_settings": current,
        }

    rows = _fetch(_i(account.get("id")), safe_limit)
    if len(rows) < 80:
        return {
            "status": "insufficient_data",
            "run_id": run_id,
            "message": "At least 80 closed trades are required for walk-forward validation.",
            "sample": {"analyzed": len(rows)},
            "current_settings": current,
        }

    split_index = max(40, min(len(rows) - 30, int(len(rows) * safe_train_pct / 100.0)))
    training_rows = rows[:split_index]
    validation_rows = rows[split_index:]
    minimum_training_sample = max(30, int(len(training_rows) * 0.20))

    full_baseline = _evaluate(rows, current, 1)
    training_baseline = _evaluate(training_rows, current, 1)
    validation_baseline = _evaluate(validation_rows, current, 1)

    training_best, top_training = _search_training_strategy(
        training_rows,
        current,
        minimum_training_sample,
    )
    best_settings = training_best["settings"]
    validation = _evaluate(validation_rows, best_settings, 1)
    full_simulation = _evaluate(rows, best_settings, 1)
    validation_gate = _validation_result(
        training_best,
        validation,
        validation_baseline,
        len(validation_rows),
    )

    labels = {
        "minimum_decision_score": "Decision score",
        "minimum_wallet_quality": "Wallet quality",
        "minimum_convergence": "Convergence",
        "minimum_pressure": "Pressure",
        "maximum_entry_price": "Maximum entry price",
        "minimum_opportunity_tier": "Minimum tier",
    }
    changes = []
    for key in OPTIMIZED_KEYS:
        old = current.get(key)
        new = best_settings.get(key)
        if str(old) != str(new):
            changes.append(
                {"key": key, "label": labels[key], "current": old, "recommended": new}
            )

    baseline_metrics = full_baseline["metrics"]
    recommended_metrics = full_simulation["metrics"]
    improvement = {
        "net_pnl": round(recommended_metrics["net_pnl"] - baseline_metrics["net_pnl"], 2),
        "profit_factor": round(recommended_metrics["profit_factor"] - baseline_metrics["profit_factor"], 3),
        "win_rate_points": round(recommended_metrics["win_rate"] - baseline_metrics["win_rate"], 2),
        "max_drawdown": round(recommended_metrics["max_drawdown"] - baseline_metrics["max_drawdown"], 2),
    }

    validation_metrics = validation["metrics"]
    confidence = min(
        97.0,
        35.0
        + min(25.0, len(rows) / 24.0)
        + min(20.0, validation_metrics["trades"] / 4.0)
        + validation_gate["generalization_score"] * 0.17,
    )
    if not validation_gate["passed"]:
        confidence = min(confidence, 69.0)

    top_candidates = []
    for index, candidate in enumerate(top_training, start=1):
        candidate_validation = _evaluate(validation_rows, candidate["settings"], 1)
        top_candidates.append(
            {
                "rank": index,
                "settings": candidate["settings"],
                "training_metrics": candidate["metrics"],
                "training_retention_pct": candidate["retention_pct"],
                "validation_metrics": candidate_validation["metrics"],
                "validation_retention_pct": candidate_validation["retention_pct"],
            }
        )

    apply_allowed = bool(
        changes
        and validation_gate["passed"]
        and training_best["metrics"]["trades"] >= minimum_training_sample
        and training_best["metrics"]["profit_factor"] > 1.0
        and validation_metrics["profit_factor"] > 1.0
        and validation_metrics["net_pnl"] > 0
    )

    recommendation_fingerprint = _recommendation_fingerprint(
        rows=rows,
        settings=best_settings,
        limit=safe_limit,
        train_pct=safe_train_pct,
        validation_passed=validation_gate["passed"],
        apply_allowed=apply_allowed,
    )

    return {
        "status": "ok",
        "mode": "paper_only",
        "live_trading_enabled": False,
        "run_id": run_id,
        "recommendation_fingerprint": recommendation_fingerprint,
        "sample": {
            "requested": safe_limit,
            "analyzed": len(rows),
            "train_pct": safe_train_pct,
            "validation_pct": 100 - safe_train_pct,
            "training_trades": len(training_rows),
            "validation_trades": len(validation_rows),
            "minimum_training_candidate": minimum_training_sample,
            "retained": recommended_metrics["trades"],
            "retention_pct": full_simulation["retention_pct"],
        },
        "baseline": baseline_metrics,
        "recommended": recommended_metrics,
        "training": {
            "baseline": training_baseline["metrics"],
            "optimized": training_best["metrics"],
            "retention_pct": training_best["retention_pct"],
        },
        "validation": {
            "baseline": validation_baseline["metrics"],
            "optimized": validation_metrics,
            "retention_pct": validation["retention_pct"],
            **validation_gate,
        },
        "current_settings": current,
        "recommended_settings": best_settings,
        "changes": changes,
        "expected_improvement": improvement,
        "confidence_score": round(confidence, 1),
        "apply_allowed": apply_allowed,
        "strategy_dna": {
            "decision_score": f"{_f(best_settings.get('minimum_decision_score')):.1f}+",
            "wallet_quality": f"{_f(best_settings.get('minimum_wallet_quality')):.1f}+",
            "convergence": f"{_f(best_settings.get('minimum_convergence')):.1f}+",
            "pressure": f"{_f(best_settings.get('minimum_pressure')):.1f}+",
            "entry_price": f"≤ {_f(best_settings.get('maximum_entry_price')):.3f}",
            "tier": f"{best_settings.get('minimum_opportunity_tier', 'WATCH')}+",
        },
        "top_candidates": top_candidates,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
        "notes": [
            "The Strategy DNA is discovered using only the oldest training trades.",
            "The newest trades are held out and used only for out-of-sample validation.",
            "Apply is enabled only when the unseen validation sample passes every safety gate.",
            "All changes affect paper trading only; live trading remains disabled.",
        ],
    }
