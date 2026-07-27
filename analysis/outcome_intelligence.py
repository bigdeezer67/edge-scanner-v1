"""
Nexora Phase 5.4 — Category-Safe Outcome Intelligence

This module matches live signals against Nexora's closest full-profile
historical paper trades and converts that evidence into
human-readable probability and outcome estimates for a live signal.

Design goals:
- Observation only. It never changes the canonical Decision Engine action.
- Uses local database truth through core.database.get_connection().
- Works with the existing paper_trades / paper_positions schema.
- Degrades safely when history is sparse or optional columns are absent.
- Avoids pretending that unsupported metrics are known.

Primary public function:
    evaluate_outcome_intelligence(signal, decision=None)
"""

from __future__ import annotations

from math import exp, sqrt
from statistics import median
from typing import Any

from core.database import get_connection


PHASE = "5.4-category-safe-outcome-matching"
MODE = "observation_only"

MIN_ACTIONABLE_MATCHES = 10
TARGET_STRONG_MATCHES = 40
MAX_DATASET_ROWS = 5000
RELIABILITY_PRIOR_MATCHES = 35

# Phase 5.3 compares the complete signal profile. Weights are
# dynamically renormalized when a historical schema does not contain
# one of the optional features, so missing columns never become fake
# zero-value evidence.
SIMILARITY_WEIGHTS = {
    "decision_score": 0.15,
    "adaptive_score": 0.10,
    "entry_price": 0.14,
    "wallet_quality": 0.10,
    "wallet_count": 0.07,
    "convergence": 0.10,
    "pressure": 0.09,
    "market_category": 0.09,
    "market_duration": 0.05,
    "side_family": 0.04,
    "opportunity_tier": 0.04,
    "signal_age_seconds": 0.03,
}

STRONG_SIMILARITY_THRESHOLD = 0.74
GOOD_SIMILARITY_THRESHOLD = 0.62
MAX_STRONG_MATCHES = 150
MIN_PROFILE_COVERAGE = 0.45
MIN_CATEGORY_ACTIONABLE_MATCHES = 10
TARGET_CATEGORY_MATCHES = 40
MIN_FAMILY_ACTIONABLE_MATCHES = 10
MAX_CROSS_CATEGORY_SHARE = 0.25


def _safe_float(
    value: Any,
    default: float = 0.0,
) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(
    value: Any,
    default: int = 0,
) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp(
    value: float,
    minimum: float,
    maximum: float,
) -> float:
    return max(minimum, min(maximum, value))


def _normalize_price(value: Any) -> float:
    price = _safe_float(value)

    if price > 1.0 and price <= 100.0:
        price /= 100.0

    return _clamp(price, 0.0, 1.0)


def _normalize_text(value: Any) -> str:
    return str(value or "").strip().upper()


def _first_number(
    *values: Any,
    default: float = 0.0,
) -> float:
    for value in values:
        if value is None:
            continue

        try:
            return float(value)
        except (TypeError, ValueError):
            continue

    return default


def _table_columns(
    cursor,
    table_name: str,
) -> set[str]:
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {
        str(row["name"])
        for row in cursor.fetchall()
    }


def _column_expression(
    *,
    alias: str,
    columns: set[str],
    candidates: tuple[str, ...],
    output_name: str,
    default_sql: str = "NULL",
) -> str:
    for candidate in candidates:
        if candidate in columns:
            return f"{alias}.{candidate} AS {output_name}"

    return f"{default_sql} AS {output_name}"


def _load_closed_trade_dataset(
    limit: int = MAX_DATASET_ROWS,
) -> list[dict]:
    """
    Load resolved paper trades with the signal features captured on the
    corresponding paper position.

    Optional fields are selected dynamically so schema evolution does
    not break the engine.
    """
    safe_limit = max(1, min(_safe_int(limit, 1000), MAX_DATASET_ROWS))
    conn = get_connection()

    try:
        cur = conn.cursor()

        trade_columns = _table_columns(cur, "paper_trades")
        position_columns = _table_columns(cur, "paper_positions")

        if not trade_columns or not position_columns:
            return []

        select_parts = [
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("id",),
                output_name="trade_id",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("position_id",),
                output_name="position_id",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("signal_uuid",),
                output_name="signal_uuid",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("condition_id",),
                output_name="condition_id",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("market_slug",),
                output_name="market_slug",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("outcome", "side"),
                output_name="outcome",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("entry_price",),
                output_name="entry_price",
                default_sql="0",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("exit_price",),
                output_name="exit_price",
                default_sql="0",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("position_size", "stake"),
                output_name="position_size",
                default_sql="0",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("realized_pnl", "pnl"),
                output_name="realized_pnl",
                default_sql="0",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("roi_pct", "return_pct"),
                output_name="roi_pct",
                default_sql="0",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("result",),
                output_name="result",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("opened_at", "created_at"),
                output_name="opened_at",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=("closed_at", "resolved_at"),
                output_name="closed_at",
            ),
            _column_expression(
                alias="pt",
                columns=trade_columns,
                candidates=(
                    "max_drawdown_pct",
                    "drawdown_pct",
                    "max_adverse_excursion_pct",
                    "mae_pct",
                ),
                output_name="drawdown_pct",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("opportunity_tier",),
                output_name="opportunity_tier",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("decision_score",),
                output_name="decision_score",
                default_sql="0",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("adaptive_score",),
                output_name="adaptive_score",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("entry_value",),
                output_name="entry_value",
                default_sql="0",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=(
                    "wallet_count",
                    "participating_wallets",
                    "smart_wallet_count",
                ),
                output_name="wallet_count",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=(
                    "wallet_quality",
                    "avg_wallet_score",
                    "wallet_score",
                ),
                output_name="wallet_quality",
                default_sql="0",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("convergence_score", "convergence"),
                output_name="convergence",
                default_sql="0",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("pressure_score", "pressure"),
                output_name="pressure",
                default_sql="0",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=("side", "outcome"),
                output_name="side",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=(
                    "signal_age_seconds",
                    "age_seconds",
                ),
                output_name="signal_age_seconds",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=(
                    "market_category",
                    "category",
                    "sport",
                    "league",
                ),
                output_name="market_category",
            ),
            _column_expression(
                alias="pp",
                columns=position_columns,
                candidates=(
                    "market_duration",
                    "duration",
                    "timeframe",
                ),
                output_name="market_duration",
            ),
        ]

        order_column = (
            "pt.closed_at"
            if "closed_at" in trade_columns
            else "pt.id"
        )

        result_filter = (
            "WHERE pt.result IS NOT NULL"
            if "result" in trade_columns
            else ""
        )

        query = f"""
            SELECT
                {", ".join(select_parts)}
            FROM paper_trades AS pt
            LEFT JOIN paper_positions AS pp
                ON pp.id = pt.position_id
            {result_filter}
            ORDER BY {order_column} DESC
            LIMIT ?
        """

        cur.execute(query, (safe_limit,))
        return [dict(row) for row in cur.fetchall()]

    finally:
        conn.close()


def _market_category(
    market_slug: Any,
    explicit_category: Any = None,
) -> str:
    explicit = _normalize_text(explicit_category)

    if explicit:
        return explicit

    slug = str(market_slug or "").strip().lower()

    category_rules = (
        ("CRYPTO", ("btc", "bitcoin", "eth", "ethereum", "sol", "xrp",
                    "crypto", "updown-5m", "updown-15m", "updown-1h")),
        ("MLB", ("mlb-", "baseball")),
        ("NBA", ("nba-", "basketball")),
        ("WNBA", ("wnba-",)),
        ("NFL", ("nfl-", "football")),
        ("NHL", ("nhl-", "hockey")),
        ("SOCCER", ("epl-", "ucl-", "soccer", "premier-league")),
        ("TENNIS", ("atp-", "wta-", "tennis")),
        ("UFC", ("ufc-", "mma")),
        ("POLITICS", ("election", "president", "senate", "governor",
                      "congress", "politic")),
    )

    for category, tokens in category_rules:
        if any(token in slug for token in tokens):
            return category

    return "OTHER" if slug else ""



def _market_family(category: Any) -> str:
    normalized = _normalize_text(category)

    if normalized in {
        "MLB",
        "NBA",
        "WNBA",
        "NFL",
        "NHL",
        "SOCCER",
        "TENNIS",
        "UFC",
    }:
        return "SPORTS"

    if normalized == "CRYPTO":
        return "CRYPTO"

    if normalized == "POLITICS":
        return "POLITICS"

    if normalized:
        return "OTHER"

    return ""


def _market_duration(
    market_slug: Any,
    explicit_duration: Any = None,
) -> str:
    explicit = _normalize_text(explicit_duration)

    if explicit:
        return explicit

    slug = str(market_slug or "").strip().lower()

    duration_rules = (
        ("5M", ("updown-5m", "-5m-", "5-minute")),
        ("15M", ("updown-15m", "-15m-", "15-minute")),
        ("1H", ("updown-1h", "-1h-", "hourly")),
        ("DAILY", ("daily", "today", "tonight")),
        ("EVENT", ("mlb-", "nba-", "wnba-", "nfl-", "nhl-", "ufc-",
                   "atp-", "wta-", "epl-", "ucl-")),
    )

    for duration, tokens in duration_rules:
        if any(token in slug for token in tokens):
            return duration

    return "GENERAL" if slug else ""


def _side_family(value: Any) -> str:
    side = _normalize_text(value)

    if side in {"YES", "Y", "TRUE", "BUY YES"}:
        return "YES"
    if side in {"NO", "N", "FALSE", "BUY NO"}:
        return "NO"
    if "UP" in side:
        return "UP"
    if "DOWN" in side:
        return "DOWN"

    # Named sports teams and event outcomes should be compared by market
    # structure, not by requiring the exact same team name.
    return "EVENT_OUTCOME" if side else ""


def _signal_age_seconds(signal: dict, opportunity: dict) -> float | None:
    explicit = _first_number(
        signal.get("signal_age_seconds"),
        signal.get("age_seconds"),
        opportunity.get("age_seconds"),
        default=-1.0,
    )

    if explicit >= 0:
        return explicit

    return None


def _signal_features(
    signal: dict,
    decision: dict | None,
) -> dict:
    decision = decision if isinstance(decision, dict) else {}
    components = decision.get("components")

    if not isinstance(components, dict):
        components = {}

    opportunity = signal.get("opportunity")

    if not isinstance(opportunity, dict):
        opportunity = {}

    adaptive = decision.get("adaptive")

    if not isinstance(adaptive, dict):
        adaptive = {}

    market_slug = (
        signal.get("market_slug")
        or signal.get("slug")
        or signal.get("market")
        or ""
    )

    decision_score = _first_number(
        decision.get("decision_score"),
        signal.get("decision_score"),
        opportunity.get("score"),
    )
    adaptive_score = _first_number(
        decision.get("adaptive_score"),
        adaptive.get("adaptive_score"),
        decision_score,
    )

    raw_side = (
        signal.get("outcome")
        or signal.get("side")
        or opportunity.get("recommended_outcome")
        or decision.get("side")
    )

    return {
        "decision_score": _clamp(decision_score, 0.0, 100.0),
        "adaptive_score": _clamp(adaptive_score, 0.0, 100.0),
        "entry_price": _normalize_price(
            _first_number(
                signal.get("avg_entry"),
                signal.get("entry_price"),
                opportunity.get("entry_price"),
            )
        ),
        "wallet_quality": _clamp(
            _first_number(
                components.get("wallet_quality"),
                signal.get("avg_wallet_score"),
                signal.get("wallet_quality"),
                opportunity.get("wallet_quality"),
            ),
            0.0,
            100.0,
        ),
        "wallet_count": max(
            0.0,
            _first_number(
                signal.get("wallet_count"),
                opportunity.get("wallet_count"),
            ),
        ),
        "convergence": _clamp(
            _first_number(
                components.get("convergence"),
                signal.get("convergence_score"),
                signal.get("convergence"),
                opportunity.get("convergence"),
            ),
            0.0,
            100.0,
        ),
        "pressure": _clamp(
            _first_number(
                components.get("pressure"),
                signal.get("pressure_score"),
                signal.get("pressure"),
                opportunity.get("pressure"),
            ),
            0.0,
            100.0,
        ),
        "side": _normalize_text(raw_side),
        "side_family": _side_family(raw_side),
        "opportunity_tier": _normalize_text(
            opportunity.get("tier")
            or signal.get("opportunity_tier")
        ),
        "market_category": _market_category(
            market_slug,
            signal.get("market_category")
            or signal.get("category")
            or signal.get("sport")
            or signal.get("league"),
        ),
        "market_family": _market_family(
            _market_category(
                market_slug,
                signal.get("market_category")
                or signal.get("category")
                or signal.get("sport")
                or signal.get("league"),
            )
        ),
        "market_duration": _market_duration(
            market_slug,
            signal.get("market_duration")
            or signal.get("duration")
            or signal.get("timeframe"),
        ),
        "signal_age_seconds": _signal_age_seconds(
            signal,
            opportunity,
        ),
    }


def _numeric_similarity(
    live_value: float,
    historical_value: float,
    scale: float,
) -> float:
    """
    Smooth similarity in [0, 1]. A closer historical observation receives
    more influence without imposing brittle hard buckets.
    """
    if scale <= 0:
        return 0.0

    distance = abs(live_value - historical_value)
    return exp(-((distance / scale) ** 2))


def _categorical_similarity(
    live_value: Any,
    historical_value: Any,
    *,
    missing_score: float = 0.0,
    mismatch_score: float = 0.0,
) -> tuple[float, bool]:
    live = _normalize_text(live_value)
    historical = _normalize_text(historical_value)

    if not live or not historical:
        return missing_score, False

    return (
        (1.0, True)
        if live == historical
        else (mismatch_score, True)
    )


def _historical_feature_value(
    row: dict,
    feature: str,
) -> Any:
    if feature == "market_category":
        return _market_category(
            row.get("market_slug"),
            row.get("market_category"),
        )
    if feature == "market_duration":
        return _market_duration(
            row.get("market_slug"),
            row.get("market_duration"),
        )
    if feature == "side_family":
        return _side_family(
            row.get("side") or row.get("outcome")
        )

    return row.get(feature)


def _trade_similarity(
    features: dict,
    row: dict,
) -> tuple[float, float, dict]:
    """
    Return similarity, profile coverage, and per-feature evidence.

    Only features available on both the live signal and historical row
    contribute to the score. Their configured weights are renormalized,
    preventing absent optional database columns from behaving like real
    zero values.
    """
    feature_scores: dict[str, dict] = {}
    weighted_score = 0.0
    available_weight = 0.0
    total_weight = sum(SIMILARITY_WEIGHTS.values())

    numeric_rules = {
        "decision_score": 14.0,
        "adaptive_score": 14.0,
        "entry_price": 0.16,
        "wallet_quality": 18.0,
        "wallet_count": 8.0,
        "convergence": 18.0,
        "pressure": 18.0,
        "signal_age_seconds": 1800.0,
    }

    for feature, configured_weight in SIMILARITY_WEIGHTS.items():
        live_value = features.get(feature)
        historical_value = _historical_feature_value(row, feature)

        if feature in numeric_rules:
            live_missing = live_value is None
            historical_missing = historical_value is None

            if live_missing or historical_missing:
                feature_scores[feature] = {
                    "available": False,
                    "similarity": None,
                    "weight": configured_weight,
                }
                continue

            similarity = _numeric_similarity(
                _safe_float(live_value),
                _safe_float(historical_value),
                numeric_rules[feature],
            )
            available = True

        elif feature == "opportunity_tier":
            similarity, available = _categorical_similarity(
                live_value,
                historical_value,
                mismatch_score=0.15,
            )

        elif feature == "market_category":
            similarity, available = _categorical_similarity(
                live_value,
                historical_value,
                mismatch_score=0.05,
            )

        elif feature == "market_duration":
            similarity, available = _categorical_similarity(
                live_value,
                historical_value,
                mismatch_score=0.20,
            )

        elif feature == "side_family":
            similarity, available = _categorical_similarity(
                live_value,
                historical_value,
                mismatch_score=0.25,
            )

        else:
            similarity, available = _categorical_similarity(
                live_value,
                historical_value,
            )

        feature_scores[feature] = {
            "available": available,
            "similarity": round(similarity, 4) if available else None,
            "weight": configured_weight,
        }

        if available:
            weighted_score += similarity * configured_weight
            available_weight += configured_weight

    coverage = (
        available_weight / total_weight
        if total_weight > 0
        else 0.0
    )
    normalized_score = (
        weighted_score / available_weight
        if available_weight > 0
        else 0.0
    )

    # Low-coverage matches are penalized rather than silently treated as
    # equally trustworthy full-profile matches.
    coverage_multiplier = 0.65 + 0.35 * coverage
    final_score = normalized_score * coverage_multiplier

    return (
        _clamp(final_score, 0.0, 1.0),
        _clamp(coverage, 0.0, 1.0),
        feature_scores,
    )


def _is_win(row: dict) -> bool:
    result = _normalize_text(row.get("result"))

    if result == "WIN":
        return True
    if result == "LOSS":
        return False

    return _safe_float(row.get("realized_pnl")) > 0


def _is_loss(row: dict) -> bool:
    result = _normalize_text(row.get("result"))

    if result == "LOSS":
        return True
    if result == "WIN":
        return False

    return _safe_float(row.get("realized_pnl")) < 0


def _wilson_interval(
    wins: int,
    sample_size: int,
    z: float = 1.96,
) -> tuple[float, float]:
    if sample_size <= 0:
        return 0.0, 0.0

    proportion = wins / sample_size
    denominator = 1.0 + (z * z / sample_size)
    center = (
        proportion + z * z / (2.0 * sample_size)
    ) / denominator
    margin = (
        z
        * sqrt(
            (
                proportion * (1.0 - proportion)
                + z * z / (4.0 * sample_size)
            )
            / sample_size
        )
        / denominator
    )

    return (
        max(0.0, center - margin) * 100.0,
        min(1.0, center + margin) * 100.0,
    )


def _weighted_average(
    weighted_rows: list[tuple[float, dict]],
    field: str,
) -> float:
    numerator = 0.0
    denominator = 0.0

    for weight, row in weighted_rows:
        numerator += weight * _safe_float(row.get(field))
        denominator += weight

    return numerator / denominator if denominator > 0 else 0.0


def _weighted_win_rate(
    weighted_rows: list[tuple[float, dict]],
) -> float:
    numerator = 0.0
    denominator = 0.0

    for weight, row in weighted_rows:
        numerator += weight * (1.0 if _is_win(row) else 0.0)
        denominator += weight

    return (
        (numerator / denominator) * 100.0
        if denominator > 0
        else 0.0
    )


def _hold_minutes(row: dict) -> float | None:
    opened_at = _safe_int(row.get("opened_at"))
    closed_at = _safe_int(row.get("closed_at"))

    if opened_at <= 0 or closed_at <= opened_at:
        return None

    return (closed_at - opened_at) / 60.0


def _confidence_label(
    sample_size: int,
    reliability: float,
) -> str:
    if sample_size >= 100 and reliability >= 0.70:
        return "VERY HIGH"
    if sample_size >= 50 and reliability >= 0.55:
        return "HIGH"
    if sample_size >= 25 and reliability >= 0.40:
        return "MEDIUM"
    if sample_size >= MIN_ACTIONABLE_MATCHES:
        return "LOW"
    return "INSUFFICIENT"


def _calibration_score(
    interval_low: float,
    interval_high: float,
    reliability: float,
) -> float:
    """
    A presentation confidence score, not a forecast probability.

    It rewards a narrower Wilson interval and a larger effective sample.
    """
    interval_width = max(0.0, interval_high - interval_low)
    precision = _clamp(1.0 - interval_width / 100.0, 0.0, 1.0)

    return _clamp(
        (reliability * 0.65 + precision * 0.35) * 100.0,
        0.0,
        100.0,
    )


def _select_matches(
    rows: list[dict],
    features: dict,
) -> tuple[list[tuple[float, dict]], dict]:
    scored: list[tuple[float, float, dict, dict, str, str]] = []

    live_category = _normalize_text(
        features.get("market_category")
    )
    live_family = _normalize_text(
        features.get("market_family")
        or _market_family(live_category)
    )

    for row in rows:
        similarity, coverage, evidence = _trade_similarity(
            features,
            row,
        )
        row_category = _market_category(
            row.get("market_slug"),
            row.get("market_category"),
        )
        row_family = _market_family(row_category)

        scored.append(
            (
                similarity,
                coverage,
                row,
                evidence,
                row_category,
                row_family,
            )
        )

    scored.sort(
        key=lambda item: (item[0], item[1]),
        reverse=True,
    )

    eligible = [
        item
        for item in scored
        if item[1] >= MIN_PROFILE_COVERAGE
    ]
    same_category = [
        item
        for item in eligible
        if live_category and item[4] == live_category
    ]
    same_family = [
        item
        for item in eligible
        if live_family
        and item[5] == live_family
        and item[4] != live_category
    ]
    cross_category = [
        item
        for item in eligible
        if item not in same_category
        and item not in same_family
    ]

    same_category_strong = [
        item for item in same_category
        if item[0] >= STRONG_SIMILARITY_THRESHOLD
    ]
    same_category_good = [
        item for item in same_category
        if item[0] >= GOOD_SIMILARITY_THRESHOLD
    ]
    same_family_strong = [
        item for item in same_family
        if item[0] >= STRONG_SIMILARITY_THRESHOLD
    ]
    same_family_good = [
        item for item in same_family
        if item[0] >= GOOD_SIMILARITY_THRESHOLD
    ]

    selected: list[
        tuple[float, float, dict, dict, str, str]
    ] = []
    strategy = "insufficient_category_history"
    fallback_level = 0

    if len(same_category_strong) >= MIN_CATEGORY_ACTIONABLE_MATCHES:
        selected = same_category_strong[:TARGET_CATEGORY_MATCHES]
        strategy = "same_category_strong"
        fallback_level = 1
    elif len(same_category_good) >= MIN_CATEGORY_ACTIONABLE_MATCHES:
        selected = same_category_good[:TARGET_CATEGORY_MATCHES]
        strategy = "same_category_good"
        fallback_level = 1
    elif len(same_category) >= MIN_CATEGORY_ACTIONABLE_MATCHES:
        selected = same_category[:TARGET_CATEGORY_MATCHES]
        strategy = "same_category_nearest"
        fallback_level = 1
    elif (
        len(same_category) + len(same_family_strong)
        >= MIN_FAMILY_ACTIONABLE_MATCHES
    ):
        selected = (
            same_category + same_family_strong
        )[:TARGET_CATEGORY_MATCHES]
        strategy = "same_family_strong_fallback"
        fallback_level = 2
    elif (
        len(same_category) + len(same_family_good)
        >= MIN_FAMILY_ACTIONABLE_MATCHES
    ):
        selected = (
            same_category + same_family_good
        )[:TARGET_CATEGORY_MATCHES]
        strategy = "same_family_good_fallback"
        fallback_level = 2
    elif (
        len(same_category) + len(same_family)
        >= MIN_FAMILY_ACTIONABLE_MATCHES
    ):
        selected = (
            same_category + same_family
        )[:TARGET_CATEGORY_MATCHES]
        strategy = "same_family_nearest_fallback"
        fallback_level = 2
    else:
        max_cross = max(
            0,
            int(TARGET_CATEGORY_MATCHES * MAX_CROSS_CATEGORY_SHARE),
        )
        selected = (
            same_category
            + same_family
            + cross_category[:max_cross]
        )[:TARGET_CATEGORY_MATCHES]
        strategy = "cross_category_diagnostic_only"
        fallback_level = 3

    weighted_rows = [
        (max(similarity, 0.05), row)
        for similarity, _, row, _, _, _ in selected
    ]

    selected_coverages = [
        coverage
        for _, coverage, _, _, _, _ in selected
    ]

    selected_same_category = sum(
        1
        for _, _, _, _, category, _ in selected
        if category == live_category
    )
    selected_same_family = sum(
        1
        for _, _, _, _, category, family in selected
        if family == live_family
        and category != live_category
    )
    selected_cross_category = (
        len(selected)
        - selected_same_category
        - selected_same_family
    )

    category_match_ratio = (
        selected_same_category / len(selected)
        if selected else 0.0
    )
    family_match_ratio = (
        (
            selected_same_category
            + selected_same_family
        ) / len(selected)
        if selected else 0.0
    )
    category_reliability = _clamp(
        category_match_ratio
        + (
            family_match_ratio - category_match_ratio
        ) * 0.45,
        0.0,
        1.0,
    )

    top_evidence = [
        {
            "similarity": round(similarity, 3),
            "profile_coverage": round(coverage, 3),
            "market_slug": row.get("market_slug"),
            "market_category": category,
            "market_family": family,
            "result": row.get("result"),
            "roi_pct": round(_safe_float(row.get("roi_pct")), 2),
            "matched_features": {
                key: value
                for key, value in evidence.items()
                if value.get("available")
            },
        }
        for (
            similarity,
            coverage,
            row,
            evidence,
            category,
            family,
        ) in selected[:5]
    ]

    diagnostics = {
        "strategy": strategy,
        "fallback_level": fallback_level,
        "dataset_rows": len(rows),
        "eligible_profile_rows": len(eligible),
        "live_market_category": live_category,
        "live_market_family": live_family,
        "same_category_available": len(same_category),
        "same_family_available": len(same_family),
        "cross_category_available": len(cross_category),
        "same_category_strong_count": len(
            same_category_strong
        ),
        "same_category_good_count": len(
            same_category_good
        ),
        "same_family_strong_count": len(
            same_family_strong
        ),
        "same_family_good_count": len(
            same_family_good
        ),
        "selected_match_count": len(selected),
        "same_category_matches": selected_same_category,
        "same_family_matches": selected_same_family,
        "cross_category_matches": selected_cross_category,
        "category_match_ratio": round(
            category_match_ratio,
            3,
        ),
        "family_match_ratio": round(
            family_match_ratio,
            3,
        ),
        "category_reliability": round(
            category_reliability,
            3,
        ),
        "average_profile_coverage": round(
            (
                sum(selected_coverages)
                / len(selected_coverages)
                if selected_coverages
                else 0.0
            ),
            3,
        ),
        "strong_similarity_threshold": (
            STRONG_SIMILARITY_THRESHOLD
        ),
        "good_similarity_threshold": GOOD_SIMILARITY_THRESHOLD,
        "minimum_profile_coverage": MIN_PROFILE_COVERAGE,
        "minimum_category_actionable_matches": (
            MIN_CATEGORY_ACTIONABLE_MATCHES
        ),
        "maximum_cross_category_share": (
            MAX_CROSS_CATEGORY_SHARE
        ),
        "top_matches": top_evidence,
    }

    return weighted_rows, diagnostics


def _build_explanation(
    *,
    sample_size: int,
    weighted_win_rate: float,
    expected_roi: float,
    expected_value_pct: float,
    confidence_level: str,
    reliability: float,
    median_hold_minutes: float | None,
    average_drawdown_pct: float | None,
    category_match_ratio: float,
    fallback_level: int,
) -> list[str]:
    explanation = [
        (
            f"Outcome estimates use {sample_size} full-profile closed "
            "paper-trade matches."
        ),
        (
            f"Weighted historical win rate is "
            f"{weighted_win_rate:.1f}%."
        ),
        (
            f"Expected ROI is {expected_roi:+.1f}% and expected value "
            f"is {expected_value_pct:+.1f}% of position size."
        ),
        (
            f"Evidence confidence is {confidence_level} with a "
            f"{reliability * 100:.0f}% reliability weight."
        ),
        (
            "Phase 5.4 prioritizes same-category history, then "
            "same-family history, and treats cross-category matches "
            "as diagnostic-only evidence."
        ),
        (
            f"Category match ratio is "
            f"{category_match_ratio * 100:.0f}% with fallback "
            f"level {fallback_level}."
        ),
    ]

    if median_hold_minutes is not None:
        explanation.append(
            f"Median historical hold time is "
            f"{median_hold_minutes:.0f} minutes."
        )
    else:
        explanation.append(
            "Hold-time history is unavailable for the matched trades."
        )

    if average_drawdown_pct is not None:
        explanation.append(
            f"Average recorded drawdown is "
            f"{average_drawdown_pct:.1f}%."
        )
    else:
        explanation.append(
            "Drawdown is not estimated because the current database "
            "does not contain adverse-excursion history."
        )

    explanation.append(
        "Phase 5.4 is observation only and preserves the original "
        "Decision Engine action."
    )

    return explanation


def evaluate_outcome_intelligence(
    signal: dict,
    decision: dict | None = None,
) -> dict:
    """
    Estimate outcomes for one live Nexora signal.

    The result is intentionally separate from Decision Engine scoring.
    No action, grade, confidence label, or position sizing is modified.
    """
    if not isinstance(signal, dict):
        raise TypeError("signal must be a dictionary")

    decision = decision if isinstance(decision, dict) else {}
    rows = _load_closed_trade_dataset()
    features = _signal_features(signal, decision)

    if not rows:
        return {
            "status": "insufficient_data",
            "mode": MODE,
            "phase": PHASE,
            "actionable": False,
            "historical_matches": 0,
            "effective_sample_size": 0.0,
            "estimated_win_rate": 0.0,
            "win_rate_confidence_low": 0.0,
            "win_rate_confidence_high": 0.0,
            "expected_roi_pct": 0.0,
            "expected_value_pct": 0.0,
            "expected_pnl": 0.0,
            "median_hold_minutes": None,
            "average_drawdown_pct": None,
            "confidence_score": 0.0,
            "confidence_level": "INSUFFICIENT",
            "reliability_weight": 0.0,
            "profit_factor": 0.0,
            "average_win_pct": 0.0,
            "average_loss_pct": 0.0,
            "source_features": features,
            "explanation": [
                (
                    "No closed paper-trade history is available, so "
                    "Nexora cannot estimate outcomes yet."
                ),
                (
                    "The original Decision Engine result remains "
                    "unchanged."
                ),
            ],
        }

    weighted_rows, match_diagnostics = _select_matches(
        rows,
        features,
    )

    sample_size = len(weighted_rows)
    effective_sample_size = sum(weight for weight, _ in weighted_rows)
    wins = sum(1 for _, row in weighted_rows if _is_win(row))
    losses = sum(1 for _, row in weighted_rows if _is_loss(row))

    raw_win_rate = (
        wins / sample_size * 100.0
        if sample_size
        else 0.0
    )
    weighted_win_rate = _weighted_win_rate(weighted_rows)
    expected_roi = _weighted_average(weighted_rows, "roi_pct")
    expected_pnl = _weighted_average(weighted_rows, "realized_pnl")

    position_sizes = [
        _safe_float(row.get("position_size"))
        for _, row in weighted_rows
        if _safe_float(row.get("position_size")) > 0
    ]
    average_position_size = (
        sum(position_sizes) / len(position_sizes)
        if position_sizes
        else 0.0
    )
    expected_value_pct = (
        expected_pnl / average_position_size * 100.0
        if average_position_size > 0
        else expected_roi
    )

    winning_rois = [
        _safe_float(row.get("roi_pct"))
        for _, row in weighted_rows
        if _is_win(row)
    ]
    losing_rois = [
        _safe_float(row.get("roi_pct"))
        for _, row in weighted_rows
        if _is_loss(row)
    ]

    gross_profit = sum(
        max(_safe_float(row.get("realized_pnl")), 0.0) * weight
        for weight, row in weighted_rows
    )
    gross_loss = abs(
        sum(
            min(_safe_float(row.get("realized_pnl")), 0.0) * weight
            for weight, row in weighted_rows
        )
    )

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = 999.0
    else:
        profit_factor = 0.0

    hold_values = [
        hold
        for _, row in weighted_rows
        if (hold := _hold_minutes(row)) is not None
    ]
    median_hold_minutes = (
        median(hold_values)
        if hold_values
        else None
    )

    drawdown_values = [
        abs(_safe_float(row.get("drawdown_pct")))
        for _, row in weighted_rows
        if row.get("drawdown_pct") is not None
    ]
    average_drawdown_pct = (
        sum(drawdown_values) / len(drawdown_values)
        if drawdown_values
        else None
    )

    interval_low, interval_high = _wilson_interval(
        wins,
        sample_size,
    )

    sample_reliability = effective_sample_size / (
        effective_sample_size + RELIABILITY_PRIOR_MATCHES
    )
    average_similarity = (
        effective_sample_size / sample_size
        if sample_size
        else 0.0
    )
    profile_coverage = _safe_float(
        match_diagnostics.get("average_profile_coverage")
    )
    category_reliability = _safe_float(
        match_diagnostics.get("category_reliability")
    )
    reliability = _clamp(
        sample_reliability * 0.40
        + average_similarity * 0.20
        + profile_coverage * 0.15
        + category_reliability * 0.25,
        0.0,
        1.0,
    )
    confidence_level = _confidence_label(
        sample_size,
        reliability,
    )
    confidence_score = _calibration_score(
        interval_low,
        interval_high,
        reliability,
    )
    fallback_level = _safe_int(
        match_diagnostics.get("fallback_level"),
        default=3,
    )
    category_match_ratio = _safe_float(
        match_diagnostics.get("category_match_ratio")
    )
    actionable = (
        sample_size >= MIN_ACTIONABLE_MATCHES
        and effective_sample_size >= 6.0
        and fallback_level <= 2
        and (
            category_match_ratio > 0
            or match_diagnostics.get("live_market_category") in {
                "",
                "OTHER",
            }
        )
    )

    result = {
        "status": "ok" if actionable else "insufficient_data",
        "mode": MODE,
        "phase": PHASE,
        "actionable": actionable,
        "historical_matches": sample_size,
        "effective_sample_size": round(effective_sample_size, 2),
        "average_similarity": round(average_similarity, 3),
        "average_profile_coverage": round(profile_coverage, 3),
        "category_reliability": round(category_reliability, 3),
        "category_match_ratio": round(category_match_ratio, 3),
        "fallback_level": fallback_level,
        "match_strategy": match_diagnostics.get("strategy"),
        "match_diagnostics": match_diagnostics,
        "raw_win_rate": round(raw_win_rate, 2),
        "estimated_win_rate": round(weighted_win_rate, 2),
        "win_rate_confidence_low": round(interval_low, 2),
        "win_rate_confidence_high": round(interval_high, 2),
        "expected_roi_pct": round(expected_roi, 2),
        "expected_value_pct": round(expected_value_pct, 2),
        "expected_pnl": round(expected_pnl, 2),
        "median_hold_minutes": (
            round(median_hold_minutes, 1)
            if median_hold_minutes is not None
            else None
        ),
        "average_drawdown_pct": (
            round(average_drawdown_pct, 2)
            if average_drawdown_pct is not None
            else None
        ),
        "confidence_score": round(confidence_score, 1),
        "confidence_level": confidence_level,
        "reliability_weight": round(reliability, 3),
        "profit_factor": round(profit_factor, 2),
        "wins": wins,
        "losses": losses,
        "average_win_pct": round(
            sum(winning_rois) / len(winning_rois)
            if winning_rois
            else 0.0,
            2,
        ),
        "average_loss_pct": round(
            sum(losing_rois) / len(losing_rois)
            if losing_rois
            else 0.0,
            2,
        ),
        "source_features": features,
    }

    result["explanation"] = _build_explanation(
        sample_size=sample_size,
        weighted_win_rate=weighted_win_rate,
        expected_roi=expected_roi,
        expected_value_pct=expected_value_pct,
        confidence_level=confidence_level,
        reliability=reliability,
        median_hold_minutes=median_hold_minutes,
        average_drawdown_pct=average_drawdown_pct,
        category_match_ratio=category_match_ratio,
        fallback_level=fallback_level,
    )

    return result


def enrich_decision_with_outcome_intelligence(
    signal: dict,
    decision: dict,
) -> dict:
    """
    Return a copied decision payload with an attached
    `outcome_intelligence` object.

    Existing deterministic and adaptive fields are preserved.
    """
    if not isinstance(signal, dict):
        raise TypeError("signal must be a dictionary")

    if not isinstance(decision, dict):
        raise TypeError("decision must be a dictionary")

    enriched = dict(decision)
    outcome = evaluate_outcome_intelligence(
        signal=signal,
        decision=decision,
    )

    enriched["outcome_intelligence"] = outcome
    enriched["estimated_win_rate"] = outcome.get(
        "estimated_win_rate",
        0.0,
    )
    enriched["expected_roi_pct"] = outcome.get(
        "expected_roi_pct",
        0.0,
    )
    enriched["expected_value_pct"] = outcome.get(
        "expected_value_pct",
        0.0,
    )
    enriched["outcome_confidence_score"] = outcome.get(
        "confidence_score",
        0.0,
    )
    enriched["outcome_action_changed"] = False

    return enriched


def get_outcome_intelligence_health() -> dict:
    """
    Lightweight diagnostic payload for API or startup health checks.
    """
    rows = _load_closed_trade_dataset()

    return {
        "status": "ok",
        "mode": MODE,
        "phase": PHASE,
        "closed_trade_rows": len(rows),
        "minimum_actionable_matches": MIN_ACTIONABLE_MATCHES,
        "target_strong_matches": TARGET_STRONG_MATCHES,
        "strong_similarity_threshold": (
            STRONG_SIMILARITY_THRESHOLD
        ),
        "good_similarity_threshold": GOOD_SIMILARITY_THRESHOLD,
        "minimum_profile_coverage": MIN_PROFILE_COVERAGE,
        "minimum_category_actionable_matches": (
            MIN_CATEGORY_ACTIONABLE_MATCHES
        ),
        "target_category_matches": TARGET_CATEGORY_MATCHES,
        "minimum_family_actionable_matches": (
            MIN_FAMILY_ACTIONABLE_MATCHES
        ),
        "maximum_cross_category_share": (
            MAX_CROSS_CATEGORY_SHARE
        ),
        "configured_profile_features": list(
            SIMILARITY_WEIGHTS.keys()
        ),
        "drawdown_supported": any(
            row.get("drawdown_pct") is not None
            for row in rows
        ),
        "hold_time_supported": any(
            _hold_minutes(row) is not None
            for row in rows
        ),
    }