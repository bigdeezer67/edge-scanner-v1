import json
import time
import uuid
from typing import Any

from analysis.conviction import calculate_conviction
from core.database import get_connection
from core.wallets import (
    enrich_wallet_with_tier,
    get_condition_wallet_tier_summary,
)


ACTIVE_STATUSES = (
    "NEW",
    "BUILDING",
    "CONFIRMED",
    "STRONG",
    "WEAKENING",
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default

        return float(value)

    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default

        return int(float(value))

    except (TypeError, ValueError):
        return default


def _json_loads_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)

    if not isinstance(value, str) or not value.strip():
        return {}

    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}

    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def _merge_signal_raw_json(signal: dict) -> dict:
    """
    Merge the stored raw signal payload back into a database row.

    Wallet-tier metrics currently live inside raw_json, so this keeps
    API responses and templates aware of them without requiring an
    immediate signals-table migration.
    """
    if not isinstance(signal, dict):
        return {}

    merged = _json_loads_dict(signal.get("raw_json"))
    merged.update(signal)

    return merged


def enrich_signal_with_wallet_tiers(signal: dict) -> dict:
    """
    Attach wallet-tier participation and capital metrics to one signal.
    """
    if not isinstance(signal, dict):
        return {}

    enriched = dict(signal)

    condition_id = str(
        enriched.get("condition_id") or ""
    ).strip()

    outcome = enriched.get("outcome")

    tier_summary = get_condition_wallet_tier_summary(
        condition_id=condition_id,
        outcome=outcome,
    )

    tier_counts = tier_summary.get("tier_counts", {})
    capital_by_tier = tier_summary.get("capital_by_tier", {})

    enriched["wallet_tier_summary"] = tier_summary

    enriched["elite_wallet_count"] = _safe_int(
        tier_summary.get("elite_wallet_count")
    )
    enriched["pro_wallet_count"] = _safe_int(
        tier_counts.get("PRO")
    )
    enriched["strong_wallet_count"] = _safe_int(
        tier_counts.get("STRONG")
    )
    enriched["average_wallet_count"] = _safe_int(
        tier_counts.get("AVERAGE")
    )
    enriched["pro_or_better_count"] = _safe_int(
        tier_summary.get("pro_or_better_count")
    )

    enriched["elite_consensus_score"] = _safe_float(
        tier_summary.get("elite_consensus_score")
    )
    enriched["tier_weighted_quality"] = _safe_float(
        tier_summary.get("tier_weighted_quality")
    )
    enriched["elite_capital_pct"] = _safe_float(
        tier_summary.get("elite_capital_pct")
    )
    enriched["institutional_capital_pct"] = _safe_float(
        tier_summary.get("institutional_capital_pct")
    )

    enriched["elite_capital"] = _safe_float(
        capital_by_tier.get("ELITE")
    )
    enriched["pro_capital"] = _safe_float(
        capital_by_tier.get("PRO")
    )
    enriched["strong_capital"] = _safe_float(
        capital_by_tier.get("STRONG")
    )
    enriched["average_capital"] = _safe_float(
        capital_by_tier.get("AVERAGE")
    )

    return enriched


def run_signal_engine(
    window_seconds: int = 900,
    min_wallets: int = 2,
    min_avg_score: float = 10,
    limit: int = 25,
):
    conviction = calculate_conviction(
        window_seconds=window_seconds,
        min_wallets=min_wallets,
        min_avg_score=min_avg_score,
        limit=limit,
    )

    raw_signals = conviction.get("signals", [])
    processed = []

    for signal in raw_signals:
        if not isinstance(signal, dict):
            continue

        enriched_signal = enrich_signal_with_wallet_tiers(signal)
        processed.append(upsert_signal(enriched_signal))

    return {
        "status": "ok",
        "processed_signals": len(processed),
        "signals": processed,
        "timestamp": int(time.time()),
    }


def upsert_signal(signal: dict):
    now = int(time.time())

    condition_id = signal["condition_id"]
    outcome = signal["outcome"]
    side = signal.get("side", "BUY")
    confidence = _safe_float(
        signal.get("conviction_score")
    )
    new_status = determine_signal_status(confidence)

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM signals
            WHERE condition_id = ?
              AND outcome = ?
              AND side = ?
              AND status IN (
                    'NEW',
                    'BUILDING',
                    'CONFIRMED',
                    'STRONG',
                    'WEAKENING'
              )
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (condition_id, outcome, side),
        )

        existing = cur.fetchone()

        if existing:
            signal_uuid = existing["signal_uuid"]
            old_status = existing["status"]
            old_confidence = _safe_float(existing["confidence"])

            cur.execute(
                """
                UPDATE signals
                SET
                    market_slug = ?,
                    status = ?,
                    confidence = ?,
                    conviction_score = ?,
                    pressure_score = ?,
                    convergence_score = ?,
                    opposition_penalty = ?,
                    wallet_count = ?,
                    avg_wallet_score = ?,
                    total_size = ?,
                    avg_entry = ?,
                    updated_at = ?,
                    raw_json = ?
                WHERE signal_uuid = ?
                """,
                (
                    signal.get("market_slug"),
                    new_status,
                    confidence,
                    _safe_float(signal.get("conviction_score")),
                    _safe_float(signal.get("pressure_score")),
                    _safe_float(signal.get("convergence_score")),
                    _safe_float(signal.get("opposition_penalty")),
                    _safe_int(signal.get("wallet_count")),
                    _safe_float(signal.get("avg_wallet_score")),
                    _safe_float(signal.get("total_size")),
                    _safe_float(signal.get("avg_entry")),
                    now,
                    json.dumps(signal, default=str),
                    signal_uuid,
                ),
            )

            event_type = determine_event_type(
                old_status=old_status,
                new_status=new_status,
                old_confidence=old_confidence,
                new_confidence=confidence,
            )

            if event_type:
                insert_signal_event(
                    cur=cur,
                    signal_uuid=signal_uuid,
                    event_type=event_type,
                    old_status=old_status,
                    new_status=new_status,
                    old_confidence=old_confidence,
                    new_confidence=confidence,
                    details=signal,
                    created_at=now,
                )

            action = "updated"

        else:
            signal_uuid = str(uuid.uuid4())

            cur.execute(
                """
                INSERT INTO signals (
                    signal_uuid,
                    condition_id,
                    market_slug,
                    outcome,
                    side,
                    status,
                    confidence,
                    conviction_score,
                    pressure_score,
                    convergence_score,
                    opposition_penalty,
                    wallet_count,
                    avg_wallet_score,
                    total_size,
                    avg_entry,
                    created_at,
                    updated_at,
                    raw_json
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    signal_uuid,
                    condition_id,
                    signal.get("market_slug"),
                    outcome,
                    side,
                    new_status,
                    confidence,
                    _safe_float(signal.get("conviction_score")),
                    _safe_float(signal.get("pressure_score")),
                    _safe_float(signal.get("convergence_score")),
                    _safe_float(signal.get("opposition_penalty")),
                    _safe_int(signal.get("wallet_count")),
                    _safe_float(signal.get("avg_wallet_score")),
                    _safe_float(signal.get("total_size")),
                    _safe_float(signal.get("avg_entry")),
                    now,
                    now,
                    json.dumps(signal, default=str),
                ),
            )

            insert_signal_event(
                cur=cur,
                signal_uuid=signal_uuid,
                event_type="CREATED",
                old_status=None,
                new_status=new_status,
                old_confidence=None,
                new_confidence=confidence,
                details=signal,
                created_at=now,
            )

            action = "created"

        conn.commit()

        result = dict(signal)
        result.update(
            {
                "action": action,
                "signal_uuid": signal_uuid,
                "condition_id": condition_id,
                "market_slug": signal.get("market_slug"),
                "outcome": outcome,
                "side": side,
                "status": new_status,
                "confidence": round(confidence, 2),
                "timestamp": now,
            }
        )

        return result

    finally:
        conn.close()


def insert_signal_event(
    cur,
    signal_uuid,
    event_type,
    old_status,
    new_status,
    old_confidence,
    new_confidence,
    details,
    created_at,
):
    cur.execute(
        """
        INSERT INTO signal_events (
            signal_uuid,
            event_type,
            old_status,
            new_status,
            old_confidence,
            new_confidence,
            details_json,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            signal_uuid,
            event_type,
            old_status,
            new_status,
            old_confidence,
            new_confidence,
            json.dumps(details, default=str),
            created_at,
        ),
    )


def determine_signal_status(confidence):
    confidence = _safe_float(confidence)

    if confidence >= 85:
        return "STRONG"

    if confidence >= 70:
        return "CONFIRMED"

    if confidence >= 45:
        return "BUILDING"

    return "NEW"


def determine_event_type(
    old_status,
    new_status,
    old_confidence,
    new_confidence,
):
    confidence_delta = (
        _safe_float(new_confidence)
        - _safe_float(old_confidence)
    )

    if old_status != new_status:
        return "STATUS_CHANGED"

    if confidence_delta >= 10:
        return "STRENGTHENED"

    if confidence_delta <= -10:
        return "WEAKENED"

    if abs(confidence_delta) >= 3:
        return "CONFIDENCE_UPDATED"

    return None


def get_live_signals(
    limit: int = 50,
    max_age_seconds: int = 300,
):
    """
    Return only active signals refreshed within the requested age window.

    The freshness filter prevents stale-but-still-active signals from
    outranking newer candidates simply because they have higher confidence.
    """
    safe_limit = max(1, min(int(limit), 500))
    safe_max_age = max(1, int(max_age_seconds))
    now = int(time.time())
    fresh_cutoff = now - safe_max_age

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM signals
            WHERE status IN (
                'NEW',
                'BUILDING',
                'CONFIRMED',
                'STRONG',
                'WEAKENING'
            )
              AND updated_at >= ?
            ORDER BY confidence DESC, updated_at DESC
            LIMIT ?
            """,
            (
                fresh_cutoff,
                safe_limit,
            ),
        )

        signals = [
            _merge_signal_raw_json(dict(row))
            for row in cur.fetchall()
        ]

        return {
            "status": "ok",
            "signals_found": len(signals),
            "signals": signals,
            "max_age_seconds": safe_max_age,
            "fresh_cutoff": fresh_cutoff,
            "timestamp": now,
        }

    finally:
        conn.close()


def get_signal_history(signal_uuid: str):
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM signals
            WHERE signal_uuid = ?
            """,
            (signal_uuid,),
        )

        signal = cur.fetchone()

        cur.execute(
            """
            SELECT *
            FROM signal_events
            WHERE signal_uuid = ?
            ORDER BY created_at ASC
            """,
            (signal_uuid,),
        )

        events = [dict(row) for row in cur.fetchall()]

        if not signal:
            return {
                "status": "not_found",
                "signal_uuid": signal_uuid,
            }

        return {
            "status": "ok",
            "signal": _merge_signal_raw_json(dict(signal)),
            "events_found": len(events),
            "events": events,
            "timestamp": int(time.time()),
        }

    finally:
        conn.close()


def get_signal_by_uuid(signal_uuid: str):
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM signals
            WHERE signal_uuid = ?
            """,
            (signal_uuid,),
        )

        signal = cur.fetchone()

        if not signal:
            return {
                "status": "not_found",
                "signal_uuid": signal_uuid,
            }

        return {
            "status": "ok",
            "signal": _merge_signal_raw_json(dict(signal)),
            "timestamp": int(time.time()),
        }

    finally:
        conn.close()


def get_top_signals(limit: int = 25):
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM signals
            ORDER BY confidence DESC, updated_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        )

        signals = [
            _merge_signal_raw_json(dict(row))
            for row in cur.fetchall()
        ]

        return {
            "status": "ok",
            "signals_found": len(signals),
            "signals": signals,
            "timestamp": int(time.time()),
        }

    finally:
        conn.close()


def get_trending_signals(limit: int = 25):
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                s.*,
                COUNT(e.id) AS recent_events
            FROM signals AS s
            LEFT JOIN signal_events AS e
                ON s.signal_uuid = e.signal_uuid
                AND e.created_at >= ?
            GROUP BY s.signal_uuid
            ORDER BY
                recent_events DESC,
                s.confidence DESC,
                s.updated_at DESC
            LIMIT ?
            """,
            (
                int(time.time()) - 3600,
                safe_limit,
            ),
        )

        signals = [
            _merge_signal_raw_json(dict(row))
            for row in cur.fetchall()
        ]

        return {
            "status": "ok",
            "signals_found": len(signals),
            "signals": signals,
            "timestamp": int(time.time()),
        }

    finally:
        conn.close()


def expire_old_signals(expire_after_seconds=1800):
    now = int(time.time())
    cutoff = now - int(expire_after_seconds)

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                signal_uuid,
                status,
                confidence
            FROM signals
            WHERE status IN (
                'NEW',
                'BUILDING',
                'CONFIRMED',
                'STRONG',
                'WEAKENING'
            )
              AND updated_at < ?
            """,
            (cutoff,),
        )

        rows = cur.fetchall()
        expired = 0

        for row in rows:
            cur.execute(
                """
                UPDATE signals
                SET
                    status = 'EXPIRED',
                    updated_at = ?
                WHERE signal_uuid = ?
                """,
                (
                    now,
                    row["signal_uuid"],
                ),
            )

            insert_signal_event(
                cur=cur,
                signal_uuid=row["signal_uuid"],
                event_type="EXPIRED",
                old_status=row["status"],
                new_status="EXPIRED",
                old_confidence=row["confidence"],
                new_confidence=row["confidence"],
                details={},
                created_at=now,
            )

            expired += 1

        conn.commit()
        return expired

    finally:
        conn.close()


def resolve_finished_markets():
    now = int(time.time())
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                s.signal_uuid,
                s.status,
                s.confidence,
                m.winning_outcome,
                s.outcome
            FROM signals AS s
            INNER JOIN markets AS m
                ON s.condition_id = m.condition_id
            WHERE m.resolved = 1
              AND s.status != 'RESOLVED'
            """
        )

        rows = cur.fetchall()
        resolved = 0

        for row in rows:
            cur.execute(
                """
                UPDATE signals
                SET
                    status = 'RESOLVED',
                    resolved_at = ?,
                    updated_at = ?
                WHERE signal_uuid = ?
                """,
                (
                    now,
                    now,
                    row["signal_uuid"],
                ),
            )

            insert_signal_event(
                cur=cur,
                signal_uuid=row["signal_uuid"],
                event_type="RESOLVED",
                old_status=row["status"],
                new_status="RESOLVED",
                old_confidence=row["confidence"],
                new_confidence=row["confidence"],
                details={
                    "correct": (
                        str(row["winning_outcome"]).strip().upper()
                        == str(row["outcome"]).strip().upper()
                    )
                },
                created_at=now,
            )

            resolved += 1

        conn.commit()
        return resolved

    finally:
        conn.close()


def get_recent_signal_events(limit: int = 25):
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                e.*,
                s.market_slug,
                s.outcome,
                s.status
            FROM signal_events AS e
            LEFT JOIN signals AS s
                ON e.signal_uuid = s.signal_uuid
            ORDER BY e.created_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        )

        events = [dict(row) for row in cur.fetchall()]

        return {
            "status": "ok",
            "events_found": len(events),
            "events": events,
            "timestamp": int(time.time()),
        }

    finally:
        conn.close()


def get_signal_wallets(
    signal_uuid: str,
    limit: int = 15,
):
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                condition_id,
                outcome
            FROM signals
            WHERE signal_uuid = ?
            """,
            (signal_uuid,),
        )

        signal = cur.fetchone()

        if not signal:
            return {
                "status": "not_found",
                "wallets": [],
            }

        cur.execute(
            """
            SELECT
                t.wallet_address,
                t.price,
                t.size,
                t.timestamp,
                w.score,
                w.win_rate,
                w.roi,
                w.total_trades
            FROM trades AS t
            LEFT JOIN wallets AS w
                ON t.wallet_address = w.wallet_address
            WHERE t.condition_id = ?
              AND t.outcome = ?
              AND t.side = 'BUY'
            ORDER BY w.score DESC, t.size DESC
            LIMIT ?
            """,
            (
                signal["condition_id"],
                signal["outcome"],
                safe_limit,
            ),
        )

        wallets = [
            enrich_wallet_with_tier(dict(row))
            for row in cur.fetchall()
        ]

        return {
            "status": "ok",
            "wallets_found": len(wallets),
            "wallets": wallets,
            "tier_summary": get_condition_wallet_tier_summary(
                condition_id=signal["condition_id"],
                outcome=signal["outcome"],
            ),
            "timestamp": int(time.time()),
        }

    finally:
        conn.close()