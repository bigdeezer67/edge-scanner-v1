from __future__ import annotations

import hashlib
import json
import math
import random
import time
import uuid
from typing import Any

from app.services.evolution_history import save_evolution_run
from app.services.paper_strategy_settings import get_paper_strategy_settings
from app.services.portfolio_optimizer import (
    OPTIMIZED_KEYS,
    TIER_RANK,
    TRADABLE_TIERS,
    _evaluate,
    _f,
    _fetch,
    _i,
    _validation_result,
)
from core.database import get_paper_account

NUMERIC_BOUNDS = {
    "minimum_decision_score": (45.0, 82.0),
    "minimum_wallet_quality": (0.0, 90.0),
    "minimum_convergence": (0.0, 90.0),
    "minimum_pressure": (0.0, 90.0),
    "maximum_entry_price": (0.45, 0.95),
}

STEP_SIZES = {
    "minimum_decision_score": (0.8, 1.5, 2.5, 4.0),
    "minimum_wallet_quality": (2.5, 5.0, 8.0, 12.0),
    "minimum_convergence": (2.5, 5.0, 8.0, 12.0),
    "minimum_pressure": (2.5, 5.0, 8.0, 12.0),
    "maximum_entry_price": (0.015, 0.025, 0.04, 0.06),
}


def _canonical(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "minimum_decision_score": round(_f(settings.get("minimum_decision_score")), 2),
        "minimum_wallet_quality": round(_f(settings.get("minimum_wallet_quality")), 2),
        "minimum_convergence": round(_f(settings.get("minimum_convergence")), 2),
        "minimum_pressure": round(_f(settings.get("minimum_pressure")), 2),
        "maximum_entry_price": round(_f(settings.get("maximum_entry_price"), 0.92), 3),
        "minimum_opportunity_tier": str(settings.get("minimum_opportunity_tier") or "WATCH").upper(),
    }


def _signature(settings: dict[str, Any]) -> tuple[Any, ...]:
    c = _canonical(settings)
    return tuple(c[key] for key in OPTIMIZED_KEYS)


def _clamp(key: str, value: float) -> float:
    low, high = NUMERIC_BOUNDS[key]
    digits = 3 if key == "maximum_entry_price" else 1
    return round(max(low, min(high, value)), digits)


def _mutate(parent: dict[str, Any], rng: random.Random, intensity: float) -> dict[str, Any]:
    child = _canonical(parent)
    mutation_count = rng.randint(1, 3)
    keys = rng.sample(list(NUMERIC_BOUNDS), k=mutation_count)
    for key in keys:
        base_step = rng.choice(STEP_SIZES[key]) * intensity
        direction = -1.0 if rng.random() < 0.5 else 1.0
        child[key] = _clamp(key, _f(child[key]) + direction * base_step)

    if rng.random() < 0.16:
        tier = child["minimum_opportunity_tier"]
        index = TRADABLE_TIERS.index(tier) if tier in TRADABLE_TIERS else 0
        index = max(0, min(len(TRADABLE_TIERS) - 1, index + rng.choice((-1, 1))))
        child["minimum_opportunity_tier"] = TRADABLE_TIERS[index]
    return child


def _cross(a: dict[str, Any], b: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    ca, cb = _canonical(a), _canonical(b)
    child = {}
    for key in OPTIMIZED_KEYS:
        child[key] = ca[key] if rng.random() < 0.5 else cb[key]
    return _canonical(child)


def _profile_score(profile: str, train: dict[str, Any], validation: dict[str, Any], gate: dict[str, Any]) -> float:
    tm, vm = train["metrics"], validation["metrics"]
    if vm["trades"] <= 0:
        return -1_000_000.0
    pf = min(vm["profit_factor"], 4.0)
    risk = vm["net_pnl"] / max(1.0, vm["max_drawdown"])
    frequency = math.log1p(vm["trades"])
    generalization = gate["generalization_score"] / 100.0
    gate_bonus = 15.0 if gate["passed"] else -25.0

    if profile == "profit":
        score = vm["net_pnl"] * 0.055 + pf * 8.0 + risk * 5.0 + generalization * 5.0
    elif profile == "low_drawdown":
        score = pf * 7.0 + risk * 12.0 - vm["max_drawdown"] * 0.025 + generalization * 7.0
    elif profile == "high_frequency":
        score = frequency * 5.0 + pf * 6.0 + vm["avg_pnl"] * 1.7 + generalization * 5.0
    elif profile == "high_confidence":
        score = gate["validation_score"] * 0.28 + generalization * 12.0 + pf * 5.0 + frequency * 1.5
    else:  # balanced
        score = (
            gate["validation_score"] * 0.22
            + pf * 6.5
            + risk * 7.0
            + frequency * 2.0
            + tm["profit_factor"] * 2.0
        )
    return round(score + gate_bonus, 6)


def _evaluate_candidate(
    settings: dict[str, Any],
    training_rows: list[dict[str, Any]],
    validation_rows: list[dict[str, Any]],
    validation_baseline: dict[str, Any],
    minimum_training_sample: int,
) -> dict[str, Any]:
    training = _evaluate(training_rows, settings, minimum_training_sample)
    validation = _evaluate(validation_rows, settings, 1)
    gate = _validation_result(training, validation, validation_baseline, len(validation_rows))
    return {
        "settings": _canonical(settings),
        "training": training,
        "validation": validation,
        "gate": gate,
        "scores": {
            profile: _profile_score(profile, training, validation, gate)
            for profile in ("balanced", "profit", "low_drawdown", "high_frequency", "high_confidence")
        },
    }


def _seed_value(rows: list[dict[str, Any]], current: dict[str, Any], generations: int, population: int) -> int:
    payload = {
        "count": len(rows),
        "first": _i(rows[0].get("closed_at")) if rows else 0,
        "last": _i(rows[-1].get("closed_at")) if rows else 0,
        "current": _canonical(current),
        "generations": generations,
        "population": population,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return int(digest[:16], 16)


def evolve_strategy_dna(
    account_name: str = "Nexora Paper",
    limit: int = 750,
    train_pct: int = 70,
    generations: int = 6,
    population: int = 120,
    persist: bool = True,
) -> dict[str, Any]:
    started = time.perf_counter()
    safe_limit = max(100, min(_i(limit, 750), 1000))
    safe_train_pct = max(60, min(_i(train_pct, 70), 85))
    safe_generations = max(2, min(_i(generations, 6), 12))
    safe_population = max(40, min(_i(population, 120), 300))
    run_id = uuid.uuid4().hex[:12]
    account = get_paper_account(account_name)
    current = get_paper_strategy_settings()

    if not account:
        return {"status": "empty", "run_id": run_id, "message": "Paper account not found."}

    rows = _fetch(_i(account.get("id")), safe_limit)
    if len(rows) < 120:
        return {
            "status": "insufficient_data",
            "run_id": run_id,
            "message": "At least 120 closed trades are required for DNA evolution.",
            "sample": {"analyzed": len(rows)},
        }

    split_index = max(60, min(len(rows) - 40, int(len(rows) * safe_train_pct / 100.0)))
    training_rows, validation_rows = rows[:split_index], rows[split_index:]
    minimum_training_sample = max(30, int(len(training_rows) * 0.15))
    validation_baseline = _evaluate(validation_rows, current, 1)
    full_baseline = _evaluate(rows, current, 1)

    rng = random.Random(_seed_value(rows, current, safe_generations, safe_population))
    evaluated: dict[tuple[Any, ...], dict[str, Any]] = {}

    def evaluate_once(settings: dict[str, Any]) -> dict[str, Any]:
        sig = _signature(settings)
        if sig not in evaluated:
            evaluated[sig] = _evaluate_candidate(
                settings, training_rows, validation_rows, validation_baseline, minimum_training_sample
            )
        return evaluated[sig]

    seed = _canonical(current)
    survivors = [evaluate_once(seed)]
    generation_summaries = []

    for generation in range(1, safe_generations + 1):
        intensity = max(0.35, 1.15 - generation * 0.11)
        candidate_settings: list[dict[str, Any]] = [item["settings"] for item in survivors]
        parent_pool = survivors[: max(4, min(18, len(survivors)))]

        while len(candidate_settings) < safe_population:
            if len(parent_pool) > 1 and rng.random() < 0.28:
                base = _cross(rng.choice(parent_pool)["settings"], rng.choice(parent_pool)["settings"], rng)
            else:
                base = rng.choice(parent_pool)["settings"]
            candidate_settings.append(_mutate(base, rng, intensity))

        generation_items = [evaluate_once(item) for item in candidate_settings]
        generation_items.sort(key=lambda item: item["scores"]["balanced"], reverse=True)

        # Preserve diversity: top candidates by every objective, then fill by balanced score.
        selected: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        for profile in ("balanced", "profit", "low_drawdown", "high_frequency", "high_confidence"):
            for item in sorted(generation_items, key=lambda x: x["scores"][profile], reverse=True)[:8]:
                sig = _signature(item["settings"])
                if sig not in seen:
                    selected.append(item); seen.add(sig)
        for item in generation_items:
            sig = _signature(item["settings"])
            if sig not in seen:
                selected.append(item); seen.add(sig)
            if len(selected) >= 24:
                break
        survivors = selected[:24]

        best = survivors[0]
        generation_summaries.append({
            "generation": generation,
            "candidates_tested": len(generation_items),
            "unique_total": len(evaluated),
            "validated": sum(1 for item in generation_items if item["gate"]["passed"]),
            "best_validation_score": best["gate"]["validation_score"],
            "best_validation_pf": best["validation"]["metrics"]["profit_factor"],
            "best_validation_pnl": best["validation"]["metrics"]["net_pnl"],
            "best_generalization": best["gate"]["generalization_score"],
        })

    all_items = list(evaluated.values())
    profile_labels = {
        "balanced": "Balanced",
        "profit": "Maximum Profit",
        "low_drawdown": "Low Drawdown",
        "high_frequency": "Higher Frequency",
        "high_confidence": "Highest Confidence",
    }
    profiles = []
    used: set[tuple[Any, ...]] = set()
    for profile in ("balanced", "profit", "low_drawdown", "high_frequency", "high_confidence"):
        ranked = sorted(all_items, key=lambda x: x["scores"][profile], reverse=True)
        chosen = next((item for item in ranked if _signature(item["settings"]) not in used and item["gate"]["passed"]), None)
        if chosen is None:
            chosen = next((item for item in ranked if _signature(item["settings"]) not in used), ranked[0])
        used.add(_signature(chosen["settings"]))
        full = _evaluate(rows, chosen["settings"], 1)
        profiles.append({
            "key": profile,
            "label": profile_labels[profile],
            "settings": chosen["settings"],
            "training_metrics": chosen["training"]["metrics"],
            "validation_metrics": chosen["validation"]["metrics"],
            "validation": chosen["gate"],
            "full_metrics": full["metrics"],
            "full_retention_pct": full["retention_pct"],
            "score": chosen["scores"][profile],
            "is_active": _signature(chosen["settings"]) == _signature(current),
        })

    leaderboard = []
    ranked_validated = sorted(
        all_items,
        key=lambda x: (x["gate"]["passed"], x["scores"]["balanced"]),
        reverse=True,
    )[:20]
    for rank, item in enumerate(ranked_validated, 1):
        leaderboard.append({
            "rank": rank,
            "settings": item["settings"],
            "training_metrics": item["training"]["metrics"],
            "validation_metrics": item["validation"]["metrics"],
            "validation": item["gate"],
            "balanced_score": item["scores"]["balanced"],
        })

    result = {
        "status": "ok",
        "mode": "paper_only_research",
        "live_trading_enabled": False,
        "run_id": run_id,
        "sample": {
            "requested": safe_limit,
            "analyzed": len(rows),
            "training_trades": len(training_rows),
            "validation_trades": len(validation_rows),
            "train_pct": safe_train_pct,
        },
        "search": {
            "generations": safe_generations,
            "population": safe_population,
            "unique_candidates": len(evaluated),
            "validated_candidates": sum(1 for item in all_items if item["gate"]["passed"]),
        },
        "active_settings": _canonical(current),
        "active_full_metrics": full_baseline["metrics"],
        "active_validation_metrics": validation_baseline["metrics"],
        "profiles": profiles,
        "leaderboard": leaderboard,
        "generations": generation_summaries,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
        "notes": [
            "Every challenger is discovered on older training trades and tested unchanged on newer validation trades.",
            "Evolution never applies settings automatically; the active paper DNA remains unchanged.",
            "Profiles optimize different goals so profit, drawdown, frequency, and confidence can be compared honestly.",
            "Live trading remains disabled throughout Sprint 1.",
        ],
    }
    if persist:
        save_evolution_run(result)
    return result
