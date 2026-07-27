"""
Nexora Fast Edge Discovery Engine
=================================

Phase 4 performance refactor.

This read-only optimizer replaces exhaustive brute-force search with:
- Cached rule masks
- Fast screening metrics
- Beam search
- Full statistical analysis only for finalists
- In-process result caching keyed to the closed-trade dataset
- Compact API output

It never changes paper-trading or live-trading settings.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from dataclasses import dataclass
from typing import Any

from analysis.analytics_engine import (
    DEFAULT_ACCOUNT_NAME,
    load_closed_trades,
)
from analysis.confidence_engine import (
    DEFAULT_RECENCY_HALF_LIFE_DAYS,
    MINIMUM_OPTIMIZER_SAMPLE,
    analyze_trade_sample,
)
from core.database import get_paper_account


DEFAULT_TRAIN_FRACTION = 0.70
DEFAULT_MAX_FILTERS = 3
DEFAULT_RESULT_LIMIT = 25
DEFAULT_BEAM_WIDTH = 24
DEFAULT_FINALIST_LIMIT = 80
DEFAULT_CACHE_SECONDS = 300
MINIMUM_VALIDATION_TRADES = 6
MINIMUM_DISCOVERY_TRADES = 10


NUMERIC_RULES: dict[str, dict[str, Any]] = {
    "decision_score": {
        "label": "Decision score",
        "minimums": [50, 55, 60, 65, 70, 75, 80],
        "maximums": [60, 65, 70, 75, 80],
    },
    "entry_price": {
        "label": "Entry price",
        "minimums": [0.25, 0.40, 0.55],
        "maximums": [0.39, 0.54, 0.69, 0.79, 0.91],
    },
    "wallet_quality": {
        "label": "Wallet quality",
        "minimums": [40, 50, 60, 70, 80],
        "maximums": [50, 60, 70, 80],
    },
    "convergence_score": {
        "label": "Convergence",
        "minimums": [30, 40, 50, 60, 70, 80],
        "maximums": [50, 60, 70, 80],
    },
    "pressure_score": {
        "label": "Pressure",
        "minimums": [30, 40, 50, 60, 70, 80],
        "maximums": [50, 60, 70, 80],
    },
}

CATEGORICAL_FIELDS = {
    "opportunity_tier": "Opportunity tier",
    "market_category": "Market category",
    "outcome": "Outcome",
}


_CACHE_LOCK = threading.Lock()
_RESULT_CACHE: dict[str, dict[str, Any]] = {}


@dataclass(frozen=True)
class Rule:
    field: str
    operator: str
    value: Any
    label: str

    @property
    def key(self) -> str:
        return f"{self.field}:{self.operator}:{self.value}"

    def matches(self, trade: dict) -> bool:
        actual = trade.get(self.field)

        if self.operator == ">=":
            return _safe_float(actual) >= _safe_float(self.value)
        if self.operator == "<=":
            return _safe_float(actual) <= _safe_float(self.value)
        if self.operator == "==":
            return str(actual or "").upper() == str(self.value).upper()

        return False

    def as_dict(self) -> dict:
        return {
            "field": self.field,
            "operator": self.operator,
            "value": self.value,
            "label": self.label,
        }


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


def _trade_sort_key(trade: dict) -> tuple[int, int]:
    return (
        _safe_int(trade.get("closed_at")),
        _safe_int(trade.get("id")),
    )


def _candidate_id(rules: tuple[Rule, ...]) -> str:
    return "|".join(sorted(rule.key for rule in rules))


def _rules_description(rules: tuple[Rule, ...]) -> str:
    return " AND ".join(rule.label for rule in rules)


def _available_category_values(
    trades: list[dict],
    field: str,
) -> list[str]:
    values = {
        str(trade.get(field) or "").strip().upper()
        for trade in trades
    }
    return sorted(
        value
        for value in values
        if value and value not in {"UNKNOWN", "NONE"}
    )


def build_rule_library(trades: list[dict]) -> list[Rule]:
    rules: list[Rule] = []

    for field, config in NUMERIC_RULES.items():
        label = str(config["label"])

        for value in config.get("minimums", []):
            rules.append(
                Rule(
                    field=field,
                    operator=">=",
                    value=value,
                    label=f"{label} ≥ {value}",
                )
            )

        for value in config.get("maximums", []):
            rules.append(
                Rule(
                    field=field,
                    operator="<=",
                    value=value,
                    label=f"{label} ≤ {value}",
                )
            )

    for field, label in CATEGORICAL_FIELDS.items():
        for value in _available_category_values(trades, field):
            rules.append(
                Rule(
                    field=field,
                    operator="==",
                    value=value,
                    label=f"{label} = {value}",
                )
            )

    return rules


def _contradictory_rules(rules: tuple[Rule, ...]) -> bool:
    grouped: dict[str, list[Rule]] = {}

    for rule in rules:
        grouped.setdefault(rule.field, []).append(rule)

    for field_rules in grouped.values():
        equal_values = {
            str(rule.value).upper()
            for rule in field_rules
            if rule.operator == "=="
        }
        if len(equal_values) > 1:
            return True

        minimums = [
            _safe_float(rule.value)
            for rule in field_rules
            if rule.operator == ">="
        ]
        maximums = [
            _safe_float(rule.value)
            for rule in field_rules
            if rule.operator == "<="
        ]

        if minimums and maximums and max(minimums) > min(maximums):
            return True

        if len(minimums) > 1 or len(maximums) > 1:
            return True

    return False


def _build_rule_masks(
    trades: list[dict],
    rules: list[Rule],
) -> dict[str, frozenset[int]]:
    masks: dict[str, frozenset[int]] = {}

    for rule in rules:
        masks[rule.key] = frozenset(
            index
            for index, trade in enumerate(trades)
            if rule.matches(trade)
        )

    return masks


def _candidate_mask(
    rules: tuple[Rule, ...],
    masks: dict[str, frozenset[int]],
    all_indices: frozenset[int],
) -> frozenset[int]:
    matched = all_indices

    for rule in rules:
        matched = matched & masks[rule.key]
        if len(matched) < MINIMUM_DISCOVERY_TRADES:
            break

    return matched


def _fast_metrics(
    trades: list[dict],
    indices: frozenset[int],
    train_fraction: float,
) -> dict:
    ordered_indices = sorted(indices)
    total = len(ordered_indices)

    if total == 0:
        return {
            "total": 0,
            "expectancy": 0.0,
            "win_rate": 0.0,
            "validation_total": 0,
            "validation_expectancy": 0.0,
            "validation_win_rate": 0.0,
            "screening_score": 0.0,
        }

    pnl = [
        _safe_float(trades[index].get("realized_pnl"))
        for index in ordered_indices
    ]
    wins = [
        1
        if str(trades[index].get("result") or "").upper() == "WIN"
        else 0
        for index in ordered_indices
    ]

    split = max(1, min(total - 1, int(total * train_fraction)))
    if total == 1:
        split = 1

    validation_pnl = pnl[split:]
    validation_wins = wins[split:]

    expectancy = sum(pnl) / total
    win_rate = sum(wins) / total * 100.0
    validation_total = len(validation_pnl)
    validation_expectancy = (
        sum(validation_pnl) / validation_total
        if validation_total
        else 0.0
    )
    validation_win_rate = (
        sum(validation_wins) / validation_total * 100.0
        if validation_total
        else 0.0
    )

    gross_profit = sum(value for value in pnl if value > 0)
    gross_loss = abs(sum(value for value in pnl if value < 0))
    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else 5.0
        if gross_profit > 0
        else 0.0
    )

    training_pnl = pnl[:split]
    training_expectancy = (
        sum(training_pnl) / len(training_pnl)
        if training_pnl
        else 0.0
    )

    scale = max(
        abs(training_expectancy),
        abs(validation_expectancy),
        1.0,
    )
    stability = max(
        0.0,
        100.0
        - abs(training_expectancy - validation_expectancy)
        / scale
        * 100.0,
    )

    screening_score = 0.0
    screening_score += min(100.0, max(0.0, expectancy) * 4.0) * 0.22
    screening_score += (
        min(100.0, max(0.0, validation_expectancy) * 5.0)
        * 0.30
    )
    screening_score += win_rate * 0.10
    screening_score += validation_win_rate * 0.15
    screening_score += stability * 0.10
    screening_score += min(100.0, total / 50.0 * 100.0) * 0.08
    screening_score += (
        min(100.0, min(5.0, profit_factor) / 3.0 * 100.0)
        * 0.05
    )

    if validation_total < MINIMUM_VALIDATION_TRADES:
        screening_score -= 20.0
    if expectancy <= 0:
        screening_score -= 15.0
    if validation_expectancy <= 0:
        screening_score -= 25.0

    return {
        "total": total,
        "expectancy": expectancy,
        "win_rate": win_rate,
        "training_expectancy": training_expectancy,
        "validation_total": validation_total,
        "validation_expectancy": validation_expectancy,
        "validation_win_rate": validation_win_rate,
        "profit_factor": profit_factor,
        "stability": stability,
        "screening_score": max(0.0, screening_score),
    }


def _beam_search(
    trades: list[dict],
    library: list[Rule],
    masks: dict[str, frozenset[int]],
    *,
    max_filters: int,
    beam_width: int,
    finalist_limit: int,
    train_fraction: float,
) -> tuple[list[tuple[Rule, ...]], dict]:
    all_indices = frozenset(range(len(trades)))
    seen: set[str] = set()
    finalists: dict[str, tuple[tuple[Rule, ...], float]] = {}
    beam: list[tuple[Rule, ...]] = [tuple()]
    counts_by_depth: dict[str, int] = {}

    for depth in range(1, max_filters + 1):
        expanded: list[
            tuple[float, tuple[Rule, ...], frozenset[int]]
        ] = []

        for base in beam:
            used_keys = {rule.key for rule in base}

            for rule in library:
                if rule.key in used_keys:
                    continue

                candidate = tuple(
                    sorted(base + (rule,), key=lambda item: item.key)
                )
                candidate_id = _candidate_id(candidate)

                if candidate_id in seen:
                    continue
                seen.add(candidate_id)

                if _contradictory_rules(candidate):
                    continue

                matched = _candidate_mask(
                    candidate,
                    masks,
                    all_indices,
                )

                if len(matched) < MINIMUM_DISCOVERY_TRADES:
                    continue

                metrics = _fast_metrics(
                    trades,
                    matched,
                    train_fraction,
                )
                score = metrics["screening_score"]
                expanded.append((score, candidate, matched))
                finalists[candidate_id] = (candidate, score)

        expanded.sort(
            key=lambda item: (
                -item[0],
                -len(item[2]),
                _candidate_id(item[1]),
            )
        )

        counts_by_depth[str(depth)] = len(expanded)
        beam = [
            item[1]
            for item in expanded[:beam_width]
        ]

        if not beam:
            break

    ranked = sorted(
        finalists.values(),
        key=lambda item: -item[1],
    )
    selected = [
        candidate
        for candidate, _ in ranked[:finalist_limit]
    ]

    return selected, {
        "unique_candidates_screened": len(seen),
        "valid_candidates_by_depth": counts_by_depth,
        "beam_width": beam_width,
        "finalists_selected": len(selected),
    }


def _chronological_split(
    trades: list[dict],
    train_fraction: float,
) -> tuple[list[dict], list[dict]]:
    ordered = sorted(trades, key=_trade_sort_key)
    total = len(ordered)

    if total <= 1:
        return ordered, []

    split = max(1, min(total - 1, int(total * train_fraction)))
    return ordered[:split], ordered[split:]


def _profit_factor_value(value: Any) -> float:
    if value is None:
        return 5.0
    return max(0.0, min(5.0, _safe_float(value)))


def _validation_score(
    train: dict,
    validation: dict,
    full: dict,
) -> float:
    train_exp = _safe_float(
        train.get("expectancy_interval", {}).get(
            "expectancy_dollars"
        )
    )
    validation_exp = _safe_float(
        validation.get("expectancy_interval", {}).get(
            "expectancy_dollars"
        )
    )
    full_exp = _safe_float(
        full.get("expectancy_interval", {}).get(
            "expectancy_dollars"
        )
    )
    validation_low = _safe_float(
        validation.get("expectancy_interval", {}).get(
            "low_dollars"
        )
    )
    validation_win_low = _safe_float(
        validation.get("win_rate_interval", {}).get("low_pct")
    )
    confidence = _safe_float(
        full.get("confidence", {}).get("score")
    )
    validation_confidence = _safe_float(
        validation.get("confidence", {}).get("score")
    )
    sample = _safe_int(full.get("total_trades"))
    drawdown = _safe_float(full.get("maximum_drawdown_pct"))
    profit_factor = _profit_factor_value(full.get("profit_factor"))
    recency_exp = _safe_float(
        full.get("recency", {}).get(
            "weighted_expectancy_dollars"
        )
    )

    expectancy_scale = max(
        abs(train_exp),
        abs(validation_exp),
        1.0,
    )
    expectancy_gap = (
        abs(train_exp - validation_exp)
        / expectancy_scale
        * 100.0
    )
    stability = max(0.0, 100.0 - expectancy_gap)

    score = 0.0
    score += min(100.0, max(0.0, validation_exp) * 4.0) * 0.20
    score += min(100.0, max(0.0, full_exp) * 3.0) * 0.10
    score += min(100.0, max(0.0, validation_low) * 5.0) * 0.10
    score += validation_win_low * 0.10
    score += confidence * 0.12
    score += validation_confidence * 0.10
    score += stability * 0.10
    score += min(100.0, sample / 60.0 * 100.0) * 0.08
    score += min(100.0, profit_factor / 3.0 * 100.0) * 0.05
    score += min(100.0, max(0.0, recency_exp) * 4.0) * 0.05
    score -= min(30.0, drawdown * 0.7)

    if validation_exp <= 0:
        score -= 25.0
    if train_exp <= 0:
        score -= 15.0
    if validation.get("total_trades", 0) < MINIMUM_VALIDATION_TRADES:
        score -= 15.0
    if full.get("total_trades", 0) < MINIMUM_OPTIMIZER_SAMPLE:
        score -= 15.0

    return max(0.0, min(100.0, score))


def _candidate_status(
    full: dict,
    train: dict,
    validation: dict,
    score: float,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    full_trades = _safe_int(full.get("total_trades"))
    validation_trades = _safe_int(validation.get("total_trades"))
    train_exp = _safe_float(
        train.get("expectancy_interval", {}).get(
            "expectancy_dollars"
        )
    )
    validation_exp = _safe_float(
        validation.get("expectancy_interval", {}).get(
            "expectancy_dollars"
        )
    )
    recency_exp = _safe_float(
        full.get("recency", {}).get(
            "weighted_expectancy_dollars"
        )
    )
    confidence = _safe_float(
        full.get("confidence", {}).get("score")
    )

    if full_trades < MINIMUM_OPTIMIZER_SAMPLE:
        reasons.append(
            f"Only {full_trades} trades; needs "
            f"{MINIMUM_OPTIMIZER_SAMPLE}."
        )
    if validation_trades < MINIMUM_VALIDATION_TRADES:
        reasons.append(
            f"Only {validation_trades} holdout trades."
        )
    if train_exp <= 0:
        reasons.append("Training expectancy is not positive.")
    if validation_exp <= 0:
        reasons.append("Holdout expectancy is not positive.")
    if recency_exp <= 0:
        reasons.append(
            "Recency-weighted expectancy is not positive."
        )
    if confidence < 60:
        reasons.append("Confidence score is below 60.")

    if not reasons and score >= 70:
        return "CREDIBLE", []
    if (
        validation_exp > 0
        and train_exp > 0
        and full_trades >= MINIMUM_DISCOVERY_TRADES
    ):
        return "PROMISING", reasons
    return "REJECTED", reasons


def _compact_analysis(analysis: dict) -> dict:
    return {
        "total_trades": analysis.get("total_trades", 0),
        "wins": analysis.get("wins", 0),
        "losses": analysis.get("losses", 0),
        "observed_win_rate": analysis.get(
            "observed_win_rate", 0
        ),
        "profit_factor": analysis.get("profit_factor"),
        "maximum_drawdown_pct": analysis.get(
            "maximum_drawdown_pct", 0
        ),
        "win_rate_interval": analysis.get(
            "win_rate_interval", {}
        ),
        "expectancy_interval": analysis.get(
            "expectancy_interval", {}
        ),
        "stability": analysis.get("stability", {}),
        "recency": analysis.get("recency", {}),
        "confidence": analysis.get("confidence", {}),
        "optimizer_eligible": analysis.get(
            "optimizer_eligible", False
        ),
        "warnings": analysis.get("warnings", []),
    }


def evaluate_candidate(
    all_trades: list[dict],
    rules: tuple[Rule, ...],
    masks: dict[str, frozenset[int]],
    *,
    starting_bankroll: float,
    train_fraction: float,
    half_life_days: float,
) -> dict | None:
    matched_indices = _candidate_mask(
        rules,
        masks,
        frozenset(range(len(all_trades))),
    )

    if len(matched_indices) < MINIMUM_DISCOVERY_TRADES:
        return None

    matched = [
        all_trades[index]
        for index in sorted(matched_indices)
    ]
    train_trades, validation_trades = _chronological_split(
        matched,
        train_fraction,
    )

    full = analyze_trade_sample(
        matched,
        starting_bankroll=starting_bankroll,
        half_life_days=half_life_days,
    )
    train = analyze_trade_sample(
        train_trades,
        starting_bankroll=starting_bankroll,
        half_life_days=half_life_days,
    )
    validation = analyze_trade_sample(
        validation_trades,
        starting_bankroll=starting_bankroll,
        half_life_days=half_life_days,
    )

    score = _validation_score(train, validation, full)
    status, reasons = _candidate_status(
        full,
        train,
        validation,
        score,
    )

    return {
        "candidate_id": _candidate_id(rules),
        "description": _rules_description(rules),
        "filter_count": len(rules),
        "rules": [rule.as_dict() for rule in rules],
        "status": status,
        "optimization_score": _round(score, 2),
        "status_reasons": reasons,
        "coverage_pct": _round(
            len(matched) / len(all_trades) * 100.0
            if all_trades
            else 0.0,
            2,
        ),
        "full_sample": _compact_analysis(full),
        "training_sample": _compact_analysis(train),
        "validation_sample": _compact_analysis(validation),
    }


def _remove_near_duplicates(
    candidates: list[dict],
    *,
    maximum_results: int,
) -> list[dict]:
    selected: list[dict] = []

    for candidate in candidates:
        signature = {
            f"{rule.get('field')}:{rule.get('operator')}:{rule.get('value')}"
            for rule in candidate.get("rules", [])
        }
        duplicate = False

        for existing in selected:
            existing_signature = {
                f"{rule.get('field')}:{rule.get('operator')}:{rule.get('value')}"
                for rule in existing.get("rules", [])
            }
            union = len(signature | existing_signature)
            similarity = (
                len(signature & existing_signature) / union
                if union
                else 1.0
            )

            if (
                similarity >= 0.67
                and abs(
                    _safe_float(candidate.get("coverage_pct"))
                    - _safe_float(existing.get("coverage_pct"))
                ) <= 2.0
            ):
                duplicate = True
                break

        if not duplicate:
            selected.append(candidate)

        if len(selected) >= maximum_results:
            break

    return selected


def _dataset_signature(
    account_name: str,
    trades: list[dict],
    parameters: tuple[Any, ...],
) -> str:
    latest_id = max(
        (_safe_int(trade.get("id")) for trade in trades),
        default=0,
    )
    latest_closed = max(
        (_safe_int(trade.get("closed_at")) for trade in trades),
        default=0,
    )
    pnl_total = _round(
        sum(_safe_float(trade.get("realized_pnl")) for trade in trades),
        4,
    )
    raw = repr(
        (
            account_name,
            len(trades),
            latest_id,
            latest_closed,
            pnl_total,
            parameters,
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def clear_optimizer_cache() -> dict:
    with _CACHE_LOCK:
        cleared = len(_RESULT_CACHE)
        _RESULT_CACHE.clear()

    return {
        "status": "ok",
        "cache_entries_cleared": cleared,
    }


def optimizer_cache_status() -> dict:
    now = time.time()

    with _CACHE_LOCK:
        entries = [
            {
                "cache_key": key[:12],
                "age_seconds": _round(
                    now - _safe_float(value.get("created_at")),
                    2,
                ),
                "trade_count": value.get("trade_count", 0),
            }
            for key, value in _RESULT_CACHE.items()
        ]

    return {
        "status": "ok",
        "cache_entries": len(entries),
        "entries": entries,
    }


def run_optimizer(
    account_name: str = DEFAULT_ACCOUNT_NAME,
    *,
    max_filters: int = DEFAULT_MAX_FILTERS,
    result_limit: int = DEFAULT_RESULT_LIMIT,
    train_fraction: float = DEFAULT_TRAIN_FRACTION,
    half_life_days: float = DEFAULT_RECENCY_HALF_LIFE_DAYS,
    beam_width: int = DEFAULT_BEAM_WIDTH,
    finalist_limit: int = DEFAULT_FINALIST_LIMIT,
    cache_seconds: int = DEFAULT_CACHE_SECONDS,
    force_refresh: bool = False,
) -> dict:
    started = time.perf_counter()
    account = get_paper_account(account_name)

    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "account_name": account_name,
        }

    trades = sorted(
        load_closed_trades(account_name),
        key=_trade_sort_key,
    )

    if len(trades) < MINIMUM_DISCOVERY_TRADES:
        return {
            "status": "error",
            "reason": (
                f"At least {MINIMUM_DISCOVERY_TRADES} closed trades "
                "are required."
            ),
            "account_name": account_name,
        }

    max_filters = max(1, min(3, max_filters))
    result_limit = max(1, min(100, result_limit))
    train_fraction = max(0.55, min(0.85, train_fraction))
    half_life_days = max(1.0, half_life_days)
    beam_width = max(5, min(100, beam_width))
    finalist_limit = max(
        result_limit,
        min(250, finalist_limit),
    )
    cache_seconds = max(0, cache_seconds)

    parameters = (
        max_filters,
        result_limit,
        train_fraction,
        half_life_days,
        beam_width,
        finalist_limit,
    )
    cache_key = _dataset_signature(
        account_name,
        trades,
        parameters,
    )

    if not force_refresh and cache_seconds > 0:
        with _CACHE_LOCK:
            cached = _RESULT_CACHE.get(cache_key)

        if cached:
            age = time.time() - _safe_float(cached.get("created_at"))
            if age <= cache_seconds:
                result = dict(cached["result"])
                result["cache"] = {
                    "hit": True,
                    "age_seconds": _round(age, 2),
                    "ttl_seconds": cache_seconds,
                }
                result["runtime_ms"] = _round(
                    (time.perf_counter() - started) * 1000.0,
                    2,
                )
                return result

    starting_bankroll = _safe_float(
        account.get("starting_bankroll")
    )
    library = build_rule_library(trades)
    masks = _build_rule_masks(trades, library)

    finalists, search_stats = _beam_search(
        trades,
        library,
        masks,
        max_filters=max_filters,
        beam_width=beam_width,
        finalist_limit=finalist_limit,
        train_fraction=train_fraction,
    )

    evaluated: list[dict] = []

    for rules in finalists:
        result = evaluate_candidate(
            trades,
            rules,
            masks,
            starting_bankroll=starting_bankroll,
            train_fraction=train_fraction,
            half_life_days=half_life_days,
        )
        if result is not None:
            evaluated.append(result)

    evaluated.sort(
        key=lambda candidate: (
            {"CREDIBLE": 0, "PROMISING": 1, "REJECTED": 2}.get(
                candidate.get("status"),
                3,
            ),
            -_safe_float(candidate.get("optimization_score")),
            -_safe_float(
                candidate.get("validation_sample", {})
                .get("expectancy_interval", {})
                .get("expectancy_dollars")
            ),
            -_safe_int(
                candidate.get("full_sample", {}).get(
                    "total_trades"
                )
            ),
        )
    )

    credible = [
        candidate
        for candidate in evaluated
        if candidate.get("status") == "CREDIBLE"
    ]
    promising = [
        candidate
        for candidate in evaluated
        if candidate.get("status") == "PROMISING"
    ]
    rejected = [
        candidate
        for candidate in evaluated
        if candidate.get("status") == "REJECTED"
    ]

    top_credible = _remove_near_duplicates(
        credible,
        maximum_results=result_limit,
    )
    top_promising = _remove_near_duplicates(
        promising,
        maximum_results=result_limit,
    )
    top_rejected = _remove_near_duplicates(
        rejected,
        maximum_results=min(10, result_limit),
    )

    best = (
        top_credible[0]
        if top_credible
        else top_promising[0]
        if top_promising
        else None
    )

    runtime_ms = (
        time.perf_counter() - started
    ) * 1000.0

    result = {
        "status": "ok",
        "phase": "phase-4-fast-edge-discovery",
        "read_only": True,
        "account_name": account_name,
        "closed_trades_analyzed": len(trades),
        "runtime_ms": _round(runtime_ms, 2),
        "search": {
            **search_stats,
            "rule_library_size": len(library),
            "full_statistical_evaluations": len(evaluated),
        },
        "configuration": {
            "max_filters": max_filters,
            "result_limit": result_limit,
            "train_fraction": _round(train_fraction, 2),
            "validation_fraction": _round(
                1.0 - train_fraction,
                2,
            ),
            "beam_width": beam_width,
            "finalist_limit": finalist_limit,
            "minimum_discovery_trades": (
                MINIMUM_DISCOVERY_TRADES
            ),
            "minimum_optimizer_sample": (
                MINIMUM_OPTIMIZER_SAMPLE
            ),
            "minimum_validation_trades": (
                MINIMUM_VALIDATION_TRADES
            ),
            "recency_half_life_days": _round(
                half_life_days,
                2,
            ),
        },
        "cache": {
            "hit": False,
            "age_seconds": 0.0,
            "ttl_seconds": cache_seconds,
        },
        "summary": {
            "credible_candidates": len(credible),
            "promising_candidates": len(promising),
            "rejected_finalists": len(rejected),
            "best_candidate_status": (
                best.get("status") if best else None
            ),
            "best_candidate": best,
        },
        "credible": top_credible,
        "promising": top_promising,
        "rejected_examples": top_rejected,
        "methodology": {
            "search": (
                "Beam search over cached rule masks"
            ),
            "screening": (
                "Lightweight expectancy, holdout, stability, "
                "sample-size, and profit-factor metrics"
            ),
            "validation": (
                "Full confidence analysis only for finalists"
            ),
            "cache_invalidation": (
                "Automatic when trade count, latest trade, "
                "P/L total, or parameters change"
            ),
            "safety": (
                "Research-only; no settings are changed"
            ),
        },
    }

    if cache_seconds > 0:
        with _CACHE_LOCK:
            _RESULT_CACHE[cache_key] = {
                "created_at": time.time(),
                "trade_count": len(trades),
                "result": result,
            }

            if len(_RESULT_CACHE) > 12:
                oldest_key = min(
                    _RESULT_CACHE,
                    key=lambda key: _safe_float(
                        _RESULT_CACHE[key].get("created_at")
                    ),
                )
                _RESULT_CACHE.pop(oldest_key, None)

    return result


def print_optimizer_snapshot(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> None:
    report = run_optimizer(account_name)

    if report.get("status") != "ok":
        print(f"Optimizer error: {report.get('reason')}")
        return

    summary = report.get("summary", {})
    best = summary.get("best_candidate")

    print("")
    print("=" * 76)
    print("NEXORA PHASE 4 — FAST EDGE DISCOVERY ENGINE")
    print("=" * 76)
    print(
        f"Closed trades analyzed............. "
        f"{report.get('closed_trades_analyzed', 0)}"
    )
    print(
        f"Runtime............................ "
        f"{report.get('runtime_ms', 0):.2f} ms"
    )
    print(
        f"Candidates screened................ "
        f"{report.get('search', {}).get('unique_candidates_screened', 0)}"
    )
    print(
        f"Full analyses...................... "
        f"{report.get('search', {}).get('full_statistical_evaluations', 0)}"
    )
    print(
        f"Credible candidates................ "
        f"{summary.get('credible_candidates', 0)}"
    )
    print(
        f"Promising candidates............... "
        f"{summary.get('promising_candidates', 0)}"
    )

    if best:
        validation = best.get("validation_sample", {})
        validation_expectancy = (
            validation.get("expectancy_interval", {})
            .get("expectancy_dollars", 0)
        )

        print("-" * 76)
        print(f"Best candidate: {best.get('description')}")
        print(
            f"Status / score..................... "
            f"{best.get('status')} / "
            f"{best.get('optimization_score')}"
        )
        print(
            f"Full sample........................ "
            f"{best.get('full_sample', {}).get('total_trades', 0)}"
        )
        print(
            f"Holdout trades..................... "
            f"{validation.get('total_trades', 0)}"
        )
        print(
            f"Holdout win rate................... "
            f"{validation.get('observed_win_rate', 0):.2f}%"
        )
        print(
            f"Holdout expectancy................. "
            f"${validation_expectancy:.4f}"
        )
    else:
        print("No candidate passed the discovery minimums.")

    print("=" * 76)


if __name__ == "__main__":
    print_optimizer_snapshot()