from __future__ import annotations

from collections import defaultdict
from typing import Any

from core.database import get_connection


WALLET_TIER_RULES = {
    "ELITE": {
        "minimum_score": 70.0,
        "minimum_win_rate": 65.0,
        "minimum_total_trades": 25,
    },
    "PRO": {
        "minimum_score": 60.0,
        "minimum_win_rate": 55.0,
        "minimum_total_trades": 10,
    },
    "STRONG": {
        "minimum_score": 50.0,
        "minimum_win_rate": 45.0,
        "minimum_total_trades": 5,
    },
}

WALLET_TIER_WEIGHTS = {
    "ELITE": 1.00,
    "PRO": 0.75,
    "STRONG": 0.50,
    "AVERAGE": 0.25,
}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return default if value is None else int(float(value))
    except (TypeError, ValueError):
        return default


def classify_wallet_tier(*, score: Any, win_rate: Any, total_trades: Any) -> str:
    normalized_score = _safe_float(score)
    normalized_win_rate = _safe_float(win_rate)
    normalized_total_trades = _safe_int(total_trades)

    for tier in ("ELITE", "PRO", "STRONG"):
        rules = WALLET_TIER_RULES[tier]
        if (
            normalized_score >= rules["minimum_score"]
            and normalized_win_rate >= rules["minimum_win_rate"]
            and normalized_total_trades >= rules["minimum_total_trades"]
        ):
            return tier

    return "AVERAGE"


def enrich_wallet_with_tier(wallet: dict) -> dict:
    enriched = dict(wallet)
    tier = classify_wallet_tier(
        score=enriched.get("score"),
        win_rate=enriched.get("win_rate"),
        total_trades=enriched.get("total_trades"),
    )
    enriched["tier"] = tier
    enriched["tier_weight"] = WALLET_TIER_WEIGHTS[tier]
    return enriched


def get_top_wallets(limit: int = 25) -> list[dict]:
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                w.wallet_address,
                w.total_trades,
                w.first_seen,
                w.last_seen,
                w.win_rate,
                w.roi,
                w.score,
                COALESCE(AVG(t.price), 0) AS avg_price,
                COALESCE(AVG(t.size), 0) AS avg_size,
                COALESCE(SUM(t.size), 0) AS total_size,
                COUNT(DISTINCT t.condition_id) AS unique_markets
            FROM wallets AS w
            LEFT JOIN trades AS t
                ON w.wallet_address = t.wallet_address
            GROUP BY w.wallet_address
            ORDER BY w.score DESC, w.total_trades DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        return [enrich_wallet_with_tier(dict(row)) for row in cur.fetchall()]
    finally:
        conn.close()


def get_wallet_profile(wallet_address: str) -> dict | None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                w.wallet_address,
                w.total_trades,
                w.wins,
                w.losses,
                w.win_rate,
                w.roi,
                w.score,
                w.first_seen,
                w.last_seen,
                COALESCE(AVG(t.price), 0) AS avg_price,
                COALESCE(AVG(t.size), 0) AS avg_size,
                COALESCE(SUM(t.size), 0) AS total_size,
                COUNT(DISTINCT t.condition_id) AS unique_markets
            FROM wallets AS w
            LEFT JOIN trades AS t
                ON w.wallet_address = t.wallet_address
            WHERE w.wallet_address = ?
            GROUP BY w.wallet_address
            """,
            (wallet_address,),
        )
        wallet_row = cur.fetchone()
        if not wallet_row:
            return None

        wallet = enrich_wallet_with_tier(dict(wallet_row))

        cur.execute(
            """
            SELECT
                trade_id,
                condition_id,
                market_slug,
                side,
                outcome,
                price,
                size,
                timestamp,
                resolved,
                won
            FROM trades
            WHERE wallet_address = ?
            ORDER BY timestamp DESC
            LIMIT 25
            """,
            (wallet_address,),
        )
        recent_trades = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT
                market_slug,
                COUNT(*) AS trade_count,
                COALESCE(SUM(size), 0) AS total_size
            FROM trades
            WHERE wallet_address = ?
            GROUP BY market_slug
            ORDER BY trade_count DESC
            LIMIT 10
            """,
            (wallet_address,),
        )
        favorite_markets = [dict(row) for row in cur.fetchall()]

        return {
            "wallet": wallet,
            "recent_trades": recent_trades,
            "favorite_markets": favorite_markets,
        }
    finally:
        conn.close()


def get_wallet_performance(wallet_address: str, limit: int = 50) -> list[dict]:
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT timestamp, price, size, won, resolved
            FROM trades
            WHERE wallet_address = ?
            ORDER BY timestamp ASC
            LIMIT ?
            """,
            (wallet_address, safe_limit),
        )
        trades = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    performance: list[dict] = []
    cumulative = 0.0

    for index, trade in enumerate(trades, start=1):
        price = _safe_float(trade.get("price"))
        size = _safe_float(trade.get("size"))

        if _safe_int(trade.get("resolved")) == 1:
            pnl = (1.0 - price) * size if _safe_int(trade.get("won")) == 1 else -price * size
        else:
            pnl = 0.0

        cumulative += pnl
        performance.append(
            {
                "index": index,
                "timestamp": trade.get("timestamp"),
                "pnl": round(cumulative, 4),
            }
        )

    return performance


def get_recent_smart_money_activity(limit: int = 25) -> dict:
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                t.wallet_address,
                t.condition_id,
                t.market_slug,
                t.side,
                t.outcome,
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
            WHERE w.score >= 50
            ORDER BY t.timestamp DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        activity = [enrich_wallet_with_tier(dict(row)) for row in cur.fetchall()]
        return {
            "status": "ok",
            "activity_found": len(activity),
            "activity": activity,
        }
    finally:
        conn.close()


def summarize_wallet_tiers(wallets: list[dict]) -> dict:
    unique_wallets: dict[str, dict] = {}
    capital_by_tier: dict[str, float] = defaultdict(float)
    total_capital = 0.0

    for wallet in wallets:
        if not isinstance(wallet, dict):
            continue

        wallet_address = str(wallet.get("wallet_address") or "").strip()
        if not wallet_address:
            continue

        enriched = enrich_wallet_with_tier(wallet)
        tier = enriched["tier"]
        size = max(0.0, _safe_float(wallet.get("size")))

        total_capital += size
        capital_by_tier[tier] += size

        existing = unique_wallets.get(wallet_address)
        if existing is None or _safe_float(enriched.get("score")) > _safe_float(existing.get("score")):
            unique_wallets[wallet_address] = enriched

    tier_counts = {"ELITE": 0, "PRO": 0, "STRONG": 0, "AVERAGE": 0}
    weighted_consensus_points = 0.0

    for wallet in unique_wallets.values():
        tier = wallet["tier"]
        tier_counts[tier] += 1
        weighted_consensus_points += WALLET_TIER_WEIGHTS[tier]

    unique_wallet_count = len(unique_wallets)
    elite_count = tier_counts["ELITE"]
    pro_or_better_count = elite_count + tier_counts["PRO"]

    elite_capital = capital_by_tier["ELITE"]
    pro_capital = capital_by_tier["PRO"]
    strong_capital = capital_by_tier["STRONG"]
    average_capital = capital_by_tier["AVERAGE"]

    elite_capital_pct = (elite_capital / total_capital) * 100 if total_capital > 0 else 0.0
    institutional_capital_pct = ((elite_capital + pro_capital) / total_capital) * 100 if total_capital > 0 else 0.0

    elite_consensus_score = min(
        100.0,
        elite_count * 22.0
        + tier_counts["PRO"] * 12.0
        + tier_counts["STRONG"] * 5.0
        + min(unique_wallet_count, 10) * 2.0,
    )

    tier_weighted_quality = (
        (weighted_consensus_points / unique_wallet_count) * 100
        if unique_wallet_count > 0
        else 0.0
    )

    return {
        "wallet_count": unique_wallet_count,
        "tier_counts": tier_counts,
        "elite_wallet_count": elite_count,
        "pro_or_better_count": pro_or_better_count,
        "elite_consensus_score": round(elite_consensus_score, 2),
        "tier_weighted_quality": round(tier_weighted_quality, 2),
        "total_capital": round(total_capital, 2),
        "capital_by_tier": {
            "ELITE": round(elite_capital, 2),
            "PRO": round(pro_capital, 2),
            "STRONG": round(strong_capital, 2),
            "AVERAGE": round(average_capital, 2),
        },
        "elite_capital_pct": round(elite_capital_pct, 2),
        "institutional_capital_pct": round(institutional_capital_pct, 2),
        "wallets": list(unique_wallets.values()),
    }


def get_condition_wallet_tier_summary(condition_id: str, outcome: str | None = None) -> dict:
    if not condition_id:
        return summarize_wallet_tiers([])

    conn = get_connection()
    try:
        cur = conn.cursor()
        query = """
            SELECT
                t.wallet_address,
                t.condition_id,
                t.market_slug,
                t.side,
                t.outcome,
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
        """
        params: list[Any] = [condition_id]

        if outcome:
            query += """
              AND UPPER(TRIM(t.outcome)) = UPPER(TRIM(?))
            """
            params.append(outcome)

        query += " ORDER BY t.timestamp ASC"
        cur.execute(query, params)
        wallets = [dict(row) for row in cur.fetchall()]

        summary = summarize_wallet_tiers(wallets)
        summary["condition_id"] = condition_id
        summary["outcome"] = outcome
        return summary
    finally:
        conn.close()