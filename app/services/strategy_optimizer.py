from __future__ import annotations

import math
import time
import uuid
from typing import Any

from core.database import get_connection, get_paper_account
from app.services.paper_strategy_settings import get_paper_strategy_settings

TIER_RANK = {"MONITOR": 0, "OBSERVE": 1, "WATCH": 2, "PRIME": 3, "ELITE": 4}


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


def _fetch_closed_trades(account_id: int, limit: int) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                t.*,
                p.opportunity_tier,
                p.decision_score,
                p.entry_value,
                p.wallet_quality,
                p.convergence_score,
                p.pressure_score
            FROM paper_trades AS t
            LEFT JOIN paper_positions AS p ON p.id = t.position_id
            WHERE t.account_id = ?
            ORDER BY t.closed_at DESC
            LIMIT ?
            """,
            (account_id, limit),
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def _max_drawdown(trades: list[dict[str, Any]]) -> float:
    equity = peak = max_drawdown = 0.0
    for trade in sorted(trades, key=lambda row: _i(row.get("closed_at"))):
        equity += _f(trade.get("realized_pnl"))
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    return round(max_drawdown, 2)


def _metrics(trades: list[dict[str, Any]]) -> dict[str, Any]:
    pnls = [_f(row.get("realized_pnl")) for row in trades]
    rois = [_f(row.get("roi_pct")) for row in trades]
    wins = sum(1 for pnl in pnls if pnl > 0)
    losses = sum(1 for pnl in pnls if pnl < 0)
    gross_profit = sum(max(0.0, pnl) for pnl in pnls)
    gross_loss = abs(sum(min(0.0, pnl) for pnl in pnls))
    profit_factor = (
        round(gross_profit / gross_loss, 3)
        if gross_loss > 0
        else (999.0 if gross_profit > 0 else 0.0)
    )
    return {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate": round((wins / len(trades)) * 100.0, 2) if trades else 0.0,
        "net_pnl": round(sum(pnls), 2),
        "avg_pnl": round(sum(pnls) / len(trades), 3) if trades else 0.0,
        "avg_roi_pct": round(sum(rois) / len(trades), 3) if trades else 0.0,
        "profit_factor": profit_factor,
        "max_drawdown": _max_drawdown(trades),
    }


def _passes(trade: dict[str, Any], settings: dict[str, Any]) -> bool:
    return (
        _f(trade.get("decision_score")) >= _f(settings.get("minimum_decision_score"))
        and _f(trade.get("wallet_quality")) >= _f(settings.get("minimum_wallet_quality"))
        and _f(trade.get("convergence_score")) >= _f(settings.get("minimum_convergence"))
        and _f(trade.get("pressure_score")) >= _f(settings.get("minimum_pressure"))
        and 0 < _f(trade.get("entry_price")) <= _f(settings.get("maximum_entry_price"), 0.92)
    )


def _evaluate(
    trades: list[dict[str, Any]],
    settings: dict[str, Any],
    baseline_count: int,
    minimum_sample: int,
) -> dict[str, Any]:
    selected = [trade for trade in trades if _passes(trade, settings)]
    metrics = _metrics(selected)
    retention = metrics["trades"] / baseline_count if baseline_count else 0.0
    if metrics["trades"] < minimum_sample:
        objective = -1_000_000.0 + metrics["trades"]
    else:
        capped_pf = min(metrics["profit_factor"], 5.0)
        drawdown_penalty = metrics["max_drawdown"] / max(1.0, abs(metrics["net_pnl"]) + 1.0)
        objective = (
            metrics["avg_pnl"] * 8.0
            + metrics["avg_roi_pct"] * 0.75
            + capped_pf * 2.5
            + metrics["win_rate"] * 0.06
            + retention * 4.0
            - drawdown_penalty * 5.0
        )
    return {
        "settings": dict(settings),
        "metrics": metrics,
        "retention_pct": round(retention * 100.0, 2),
        "objective": round(objective, 6),
    }


def _candidate_values(trades: list[dict[str, Any]], key: str, current: float) -> list[float]:
    source_key = {
        "minimum_decision_score": "decision_score",
        "minimum_wallet_quality": "wallet_quality",
        "minimum_convergence": "convergence_score",
        "minimum_pressure": "pressure_score",
        "maximum_entry_price": "entry_price",
    }[key]
    values = sorted({_f(row.get(source_key)) for row in trades if _f(row.get(source_key)) > 0})
    if not values:
        return [current]

    quantiles = [0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80]
    candidates = {float(current)}
    for q in quantiles:
        index = min(len(values) - 1, max(0, int((len(values) - 1) * q)))
        candidates.add(values[index])

    if key == "maximum_entry_price":
        candidates.update({0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.92})
        return sorted(round(max(0.30, min(0.99, value)), 3) for value in candidates)

    candidates.add(0.0)
    return sorted(round(max(0.0, min(100.0, value)), 1) for value in candidates)


def optimize_paper_strategy(
    account_name: str = "Nexora Paper",
    limit: int = 500,
) -> dict[str, Any]:
    started = time.perf_counter()
    safe_limit = max(100, min(_i(limit, 500), 1000))
    account = get_paper_account(account_name)
    current = get_paper_strategy_settings()
    run_id = uuid.uuid4().hex[:12]

    if not account:
        return {
            "status": "empty",
            "run_id": run_id,
            "message": "Paper account not found.",
            "current_settings": current,
            "recommended_settings": current,
            "sample": {"requested": safe_limit, "analyzed": 0},
        }

    trades = _fetch_closed_trades(_i(account.get("id")), safe_limit)
    baseline_count = len(trades)
    minimum_sample = max(25, min(100, int(baseline_count * 0.20)))

    if baseline_count < 25:
        return {
            "status": "insufficient_data",
            "run_id": run_id,
            "message": "At least 25 closed paper trades are required.",
            "current_settings": current,
            "recommended_settings": current,
            "sample": {"requested": safe_limit, "analyzed": baseline_count},
        }

    baseline = _evaluate(trades, current, baseline_count, 1)
    best_settings = dict(current)
    best = _evaluate(trades, best_settings, baseline_count, minimum_sample)
    parameters = [
        "minimum_decision_score",
        "minimum_wallet_quality",
        "minimum_convergence",
        "minimum_pressure",
        "maximum_entry_price",
    ]

    # Two coordinate-descent passes are deterministic, quick, and resistant
    # to exploding candidate combinations on a local SQLite deployment.
    for _ in range(2):
        improved = False
        for key in parameters:
            local_best = best
            for value in _candidate_values(trades, key, _f(best_settings.get(key))):
                candidate = dict(best_settings)
                candidate[key] = value
                evaluated = _evaluate(trades, candidate, baseline_count, minimum_sample)
                if evaluated["objective"] > local_best["objective"]:
                    local_best = evaluated
            if local_best["objective"] > best["objective"]:
                best = local_best
                best_settings = dict(local_best["settings"])
                improved = True
        if not improved:
            break

    recommendations = []
    labels = {
        "minimum_decision_score": "Minimum decision score",
        "minimum_wallet_quality": "Minimum wallet quality",
        "minimum_convergence": "Minimum convergence",
        "minimum_pressure": "Minimum pressure",
        "maximum_entry_price": "Maximum entry price",
    }
    for key in parameters:
        old = _f(current.get(key))
        new = _f(best_settings.get(key))
        if abs(old - new) < 0.0001:
            continue
        direction = "raise" if new > old else "lower"
        direction_verb = "raising" if new > old else "lowering"
        recommendations.append(
            {
                "key": key,
                "label": labels[key],
                "current": old,
                "recommended": new,
                "direction": direction,
                "reason": (
                    f"Historical simulation favored {direction_verb} this setting "
                    f"while retaining {best['retention_pct']:.1f}% of the sample."
                ),
            }
        )

    base_metrics = baseline["metrics"]
    best_metrics = best["metrics"]
    confidence = min(
        95.0,
        35.0
        + min(35.0, baseline_count / 20.0)
        + min(25.0, best_metrics["trades"] / 10.0),
    )
    if best["objective"] <= baseline["objective"] + 0.05:
        confidence = min(confidence, 55.0)

    return {
        "status": "ok",
        "mode": "paper_only",
        "live_trading_enabled": False,
        "run_id": run_id,
        "sample": {
            "requested": safe_limit,
            "analyzed": baseline_count,
            "minimum_required_for_candidate": minimum_sample,
            "recommended_retained": best_metrics["trades"],
            "retention_pct": best["retention_pct"],
        },
        "current_settings": current,
        "recommended_settings": best_settings,
        "baseline": base_metrics,
        "recommended": best_metrics,
        "expected_improvement": {
            "net_pnl": round(best_metrics["net_pnl"] - base_metrics["net_pnl"], 2),
            "avg_pnl": round(best_metrics["avg_pnl"] - base_metrics["avg_pnl"], 3),
            "avg_roi_pct": round(best_metrics["avg_roi_pct"] - base_metrics["avg_roi_pct"], 3),
            "win_rate_points": round(best_metrics["win_rate"] - base_metrics["win_rate"], 2),
            "profit_factor": round(best_metrics["profit_factor"] - base_metrics["profit_factor"], 3),
            "max_drawdown": round(best_metrics["max_drawdown"] - base_metrics["max_drawdown"], 2),
        },
        "confidence_score": round(confidence, 1),
        "recommendations": recommendations,
        "apply_allowed": bool(
            recommendations
            and best_metrics["trades"] >= minimum_sample
            and best["objective"] > baseline["objective"] + 0.05
            and best_metrics["avg_pnl"] > 0
            and best_metrics["profit_factor"] > 1.0
        ),
        "generated_at": int(time.time()),
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
        "notes": [
            "Recommendations are generated from closed paper trades only.",
            "The optimizer changes entry filters, not historical trade outcomes.",
            "Expected improvement is an in-sample estimate and should be validated with new paper trades.",
            "Applying settings cannot enable live trading.",
        ],
    }
