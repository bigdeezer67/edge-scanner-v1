import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from core.database import get_connection
from core.gamma import get_closed_markets


GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
GAMMA_BATCH_SIZE = 20
GAMMA_TIMEOUT_SECONDS = 20
GAMMA_MAX_RETRIES = 3


def parse_json_list(value: Any) -> list:
    if value is None:
        return []

    if isinstance(value, list):
        return value

    if isinstance(value, str):
        try:
            parsed = json.loads(value)

            if isinstance(parsed, list):
                return parsed

        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    return []


def normalize_outcome(value: Any) -> str:
    """
    Normalize outcome values before comparing them.

    Examples:
        "Down" -> "DOWN"
        " down " -> "DOWN"
        None -> ""
    """
    if value is None:
        return ""

    return str(value).strip().upper()


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default

        return float(value)

    except (TypeError, ValueError):
        return default


def infer_winning_outcome(market: dict) -> str | None:
    """
    Determine the winning outcome from a closed market.

    First checks direct winner fields. If those are missing, it checks
    outcome prices and selects an outcome only when its terminal price
    is at least 0.98.
    """
    direct_fields = [
        "winningOutcome",
        "winning_outcome",
        "winner",
        "resolvedOutcome",
        "resolved_outcome",
    ]

    for field in direct_fields:
        value = market.get(field)

        if value:
            return str(value).strip()

    outcomes = parse_json_list(market.get("outcomes"))
    prices = parse_json_list(market.get("outcomePrices"))

    if not outcomes or not prices:
        return None

    if len(outcomes) != len(prices):
        return None

    numeric_prices = [
        safe_float(price)
        for price in prices
    ]

    if not numeric_prices:
        return None

    max_price = max(numeric_prices)

    if max_price < 0.98:
        return None

    winner_index = numeric_prices.index(max_price)

    return str(outcomes[winner_index]).strip()



def _chunked(values: list[str], size: int) -> list[list[str]]:
    safe_size = max(1, int(size))

    return [
        values[index:index + safe_size]
        for index in range(0, len(values), safe_size)
    ]


def get_open_paper_market_references() -> list[dict]:
    """
    Return one reference per distinct open paper market.

    Both condition_id and market_slug are retained because historical
    or malformed condition IDs may no longer resolve through Gamma,
    while the exact market slug can still identify the market.
    """
    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                condition_id,
                MAX(market_slug) AS market_slug
            FROM paper_positions
            WHERE status = 'OPEN'
              AND condition_id IS NOT NULL
              AND TRIM(condition_id) != ''
            GROUP BY condition_id
            ORDER BY condition_id ASC
            """
        )

        references: list[dict] = []

        for row in cur.fetchall():
            condition_id = str(
                row["condition_id"] or ""
            ).strip()
            market_slug = str(
                row["market_slug"] or ""
            ).strip()

            if condition_id:
                references.append(
                    {
                        "condition_id": condition_id,
                        "market_slug": market_slug,
                    }
                )

        return references

    finally:
        conn.close()


def get_open_paper_market_ids() -> list[str]:
    """
    Compatibility helper returning only open condition IDs.
    """
    return [
        reference["condition_id"]
        for reference in get_open_paper_market_references()
    ]


def fetch_markets_by_condition_ids(
    condition_ids: list[str],
    *,
    batch_size: int = GAMMA_BATCH_SIZE,
    timeout_seconds: int = GAMMA_TIMEOUT_SECONDS,
    max_retries: int = GAMMA_MAX_RETRIES,
) -> dict:
    """
    Fetch exact Gamma markets by condition ID.

    The Gamma list-markets endpoint accepts condition_ids filters. IDs
    are batched so recovery remains reliable and requests stay small.
    """
    normalized_ids = list(
        dict.fromkeys(
            str(condition_id).strip()
            for condition_id in condition_ids
            if str(condition_id or "").strip()
        )
    )

    if not normalized_ids:
        return {
            "requested": 0,
            "fetched": 0,
            "missing_condition_ids": [],
            "errors": [],
            "markets": [],
        }

    markets_by_condition_id: dict[str, dict] = {}
    errors: list[dict] = []

    for batch in _chunked(normalized_ids, batch_size):
        query = urlencode(
            [("condition_ids", condition_id) for condition_id in batch]
        )
        url = f"{GAMMA_MARKETS_URL}?{query}"

        last_error: str | None = None

        for attempt in range(1, max(1, max_retries) + 1):
            try:
                request = Request(
                    url,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "Nexora/1.0",
                    },
                )

                with urlopen(
                    request,
                    timeout=max(1, timeout_seconds),
                ) as response:
                    payload = json.loads(
                        response.read().decode("utf-8")
                    )

                if isinstance(payload, dict):
                    payload = (
                        payload.get("data")
                        or payload.get("markets")
                        or []
                    )

                if not isinstance(payload, list):
                    raise ValueError(
                        "Gamma returned an unexpected market payload."
                    )

                for market in payload:
                    if not isinstance(market, dict):
                        continue

                    condition_id = str(
                        market.get("conditionId")
                        or market.get("condition_id")
                        or ""
                    ).strip()

                    if condition_id:
                        markets_by_condition_id[condition_id] = market

                last_error = None
                break

            except (
                HTTPError,
                URLError,
                TimeoutError,
                ValueError,
                json.JSONDecodeError,
            ) as exc:
                last_error = str(exc)

                if attempt < max(1, max_retries):
                    time.sleep(min(2 ** (attempt - 1), 4))

        if last_error:
            errors.append(
                {
                    "condition_ids": batch,
                    "error": last_error,
                }
            )

    missing_condition_ids = [
        condition_id
        for condition_id in normalized_ids
        if condition_id not in markets_by_condition_id
    ]

    return {
        "requested": len(normalized_ids),
        "fetched": len(markets_by_condition_id),
        "missing_condition_ids": missing_condition_ids,
        "errors": errors,
        "markets": list(markets_by_condition_id.values()),
    }



def fetch_market_by_slug(
    market_slug: str,
    *,
    timeout_seconds: int = GAMMA_TIMEOUT_SECONDS,
    max_retries: int = GAMMA_MAX_RETRIES,
) -> dict:
    """
    Fetch one exact Gamma market by slug.
    """
    normalized_slug = str(market_slug or "").strip()

    if not normalized_slug:
        return {
            "status": "error",
            "market": None,
            "error": "Market slug is missing.",
        }

    url = (
        f"{GAMMA_MARKETS_URL}/slug/"
        f"{quote(normalized_slug, safe='')}"
    )
    last_error: str | None = None

    for attempt in range(1, max(1, max_retries) + 1):
        try:
            request = Request(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "Nexora/1.0",
                },
            )

            with urlopen(
                request,
                timeout=max(1, timeout_seconds),
            ) as response:
                payload = json.loads(
                    response.read().decode("utf-8")
                )

            if not isinstance(payload, dict):
                raise ValueError(
                    "Gamma returned an unexpected slug payload."
                )

            return {
                "status": "ok",
                "market": payload,
                "error": None,
            }

        except (
            HTTPError,
            URLError,
            TimeoutError,
            ValueError,
            json.JSONDecodeError,
        ) as exc:
            last_error = str(exc)

            if attempt < max(1, max_retries):
                time.sleep(min(2 ** (attempt - 1), 4))

    return {
        "status": "error",
        "market": None,
        "error": last_error or "Unknown Gamma slug error.",
    }


def fetch_missing_markets_by_slug(
    references: list[dict],
    missing_condition_ids: list[str],
) -> dict:
    """
    Recover markets that Gamma did not return by condition ID.

    The returned market is aliased back to the stored condition ID so
    existing paper positions can settle without destructive database
    rewrites. The original Gamma condition ID is retained in
    sourceConditionId inside raw_json.
    """
    missing_set = set(missing_condition_ids)
    recovered: list[dict] = []
    errors: list[dict] = []

    for reference in references:
        stored_condition_id = str(
            reference.get("condition_id") or ""
        ).strip()
        market_slug = str(
            reference.get("market_slug") or ""
        ).strip()

        if stored_condition_id not in missing_set:
            continue

        result = fetch_market_by_slug(market_slug)

        if result["status"] != "ok":
            errors.append(
                {
                    "condition_id": stored_condition_id,
                    "market_slug": market_slug,
                    "error": result["error"],
                }
            )
            continue

        market = dict(result["market"])
        source_condition_id = str(
            market.get("conditionId")
            or market.get("condition_id")
            or ""
        ).strip()

        market["sourceConditionId"] = source_condition_id
        market["conditionId"] = stored_condition_id
        market["condition_id"] = stored_condition_id
        market["recoveredBySlug"] = True
        recovered.append(market)

    recovered_ids = {
        str(
            market.get("conditionId")
            or market.get("condition_id")
            or ""
        ).strip()
        for market in recovered
    }

    still_missing = [
        condition_id
        for condition_id in missing_condition_ids
        if condition_id not in recovered_ids
    ]

    return {
        "requested": len(missing_condition_ids),
        "recovered": len(recovered),
        "markets": recovered,
        "still_missing_condition_ids": still_missing,
        "errors": errors,
    }


def _save_market_resolution(
    cur,
    *,
    market: dict,
    now: int,
) -> dict:
    """
    Upsert one Gamma market and resolve matching trade/decision history.
    """
    condition_id = str(
        market.get("conditionId")
        or market.get("condition_id")
        or ""
    ).strip()

    if not condition_id:
        return {
            "status": "skipped",
            "reason": "Condition ID is missing.",
            "resolved": False,
            "resolved_trades": 0,
            "resolved_decisions": 0,
        }

    question = market.get("question")
    slug = market.get("slug")
    volume = safe_float(market.get("volume"))
    liquidity = safe_float(market.get("liquidity"))
    winning_outcome = infer_winning_outcome(market)

    closed_value = market.get("closed")
    active_value = market.get("active")

    is_closed = bool(closed_value)

    if isinstance(closed_value, str):
        is_closed = closed_value.strip().lower() == "true"

    is_active = bool(active_value)

    if isinstance(active_value, str):
        is_active = active_value.strip().lower() == "true"

    if winning_outcome:
        is_closed = True
        is_active = False

    cur.execute(
        """
        INSERT INTO markets (
            condition_id,
            question,
            slug,
            active,
            closed,
            volume,
            liquidity,
            raw_json,
            created_at,
            updated_at,
            resolved,
            winning_outcome,
            resolved_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(condition_id) DO UPDATE SET
            question = COALESCE(excluded.question, markets.question),
            slug = COALESCE(excluded.slug, markets.slug),
            active = excluded.active,
            closed = excluded.closed,
            volume = excluded.volume,
            liquidity = excluded.liquidity,
            raw_json = excluded.raw_json,
            updated_at = excluded.updated_at,
            resolved = CASE
                WHEN excluded.resolved = 1 THEN 1
                ELSE markets.resolved
            END,
            winning_outcome = COALESCE(
                excluded.winning_outcome,
                markets.winning_outcome
            ),
            resolved_at = COALESCE(
                excluded.resolved_at,
                markets.resolved_at
            )
        """,
        (
            condition_id,
            question,
            slug,
            1 if is_active else 0,
            1 if is_closed else 0,
            volume,
            liquidity,
            json.dumps(market, default=str),
            now,
            now,
            1 if winning_outcome else 0,
            winning_outcome,
            now if winning_outcome else None,
        ),
    )

    resolved_trades = 0
    resolved_decisions = 0

    if winning_outcome:
        resolved_trades = resolve_trade_history(
            cur,
            condition_id=condition_id,
            winning_outcome=winning_outcome,
            resolved_at=now,
        )

        resolved_decisions = resolve_decision_history_for_market(
            cur,
            condition_id=condition_id,
            winning_outcome=winning_outcome,
            resolved_at=now,
        )

    return {
        "status": "saved",
        "condition_id": condition_id,
        "market_slug": slug,
        "resolved": bool(winning_outcome),
        "winning_outcome": winning_outcome,
        "resolved_trades": resolved_trades,
        "resolved_decisions": resolved_decisions,
    }


def backfill_open_paper_market_outcomes() -> dict:
    """
    Recover every currently open paper market.

    Primary lookup:
        exact condition IDs

    Fallback lookup:
        exact market slugs

    The slug fallback fixes historical positions whose stored condition
    IDs were stale, malformed, or no longer discoverable through the
    Gamma condition_ids filter.
    """
    references = get_open_paper_market_references()
    condition_ids = [
        reference["condition_id"]
        for reference in references
    ]

    fetched = fetch_markets_by_condition_ids(condition_ids)
    slug_recovery = fetch_missing_markets_by_slug(
        references,
        fetched["missing_condition_ids"],
    )

    all_markets = (
        fetched["markets"]
        + slug_recovery["markets"]
    )
    now = int(time.time())

    saved_markets = 0
    resolved_markets = 0
    unresolved_markets = 0
    resolved_trades = 0
    resolved_decisions = 0
    skipped = 0
    results: list[dict] = []

    conn = get_connection()

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        for market in all_markets:
            result = _save_market_resolution(
                cur,
                market=market,
                now=now,
            )
            results.append(result)

            if result["status"] != "saved":
                skipped += 1
                continue

            saved_markets += 1
            resolved_trades += result["resolved_trades"]
            resolved_decisions += result["resolved_decisions"]

            if result["resolved"]:
                resolved_markets += 1
            else:
                unresolved_markets += 1

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

    return {
        "status": (
            "ok"
            if not fetched["errors"] and not slug_recovery["errors"]
            else "partial"
        ),
        "open_condition_ids": len(condition_ids),
        "markets_requested": fetched["requested"],
        "markets_fetched_by_condition_id": fetched["fetched"],
        "markets_recovered_by_slug": slug_recovery["recovered"],
        "saved_markets": saved_markets,
        "resolved_markets": resolved_markets,
        "unresolved_markets": unresolved_markets,
        "resolved_trades": resolved_trades,
        "resolved_decisions": resolved_decisions,
        "missing_condition_ids": (
            slug_recovery["still_missing_condition_ids"]
        ),
        "condition_id_fetch_errors": fetched["errors"],
        "slug_fetch_errors": slug_recovery["errors"],
        "skipped": skipped,
        "results": results,
        "timestamp": now,
    }


def reconcile_open_paper_positions(
    account_name: str = "Nexora Paper",
) -> dict:
    """
    Perform a complete manual/startup recovery cycle:

    1. Fetch exact market records for every open paper position.
    2. Save any newly available winning outcomes.
    3. Settle matching paper positions.
    """
    backfill = backfill_open_paper_market_outcomes()

    # Local import avoids a module-level circular dependency.
    from engines.paper_trading_engine import settle_resolved_positions

    settlement = settle_resolved_positions(
        account_name=account_name
    )

    return {
        "status": (
            "ok"
            if (
                backfill.get("status") == "ok"
                and settlement.get("status") == "ok"
            )
            else "partial"
        ),
        "backfill": backfill,
        "settlement": settlement,
        "timestamp": int(time.time()),
    }


def resolve_trade_history(
    cur,
    *,
    condition_id: str,
    winning_outcome: str,
    resolved_at: int,
) -> int:
    """
    Resolve stored trades for a market.

    BUY wins when its selected outcome won.
    SELL wins when its selected outcome did not win.
    """
    cur.execute(
        """
        UPDATE trades
        SET
            resolved = 1,
            won = CASE
                WHEN UPPER(TRIM(side)) = 'BUY'
                     AND UPPER(TRIM(outcome)) = UPPER(TRIM(?))
                    THEN 1

                WHEN UPPER(TRIM(side)) = 'SELL'
                     AND UPPER(TRIM(outcome)) != UPPER(TRIM(?))
                    THEN 1

                ELSE 0
            END,
            resolved_at = ?
        WHERE condition_id = ?
          AND (
                resolved IS NULL
                OR resolved = 0
              )
        """,
        (
            winning_outcome,
            winning_outcome,
            resolved_at,
            condition_id,
        ),
    )

    return cur.rowcount


def resolve_decision_history_for_market(
    cur,
    *,
    condition_id: str,
    winning_outcome: str,
    resolved_at: int,
) -> int:
    """
    Resolve every pending Decision Engine snapshot for one market.

    A snapshot is correct when its recommended outcome matches the
    market's winning outcome after normalization.
    """
    cur.execute(
        """
        UPDATE decision_history
        SET
            resolved_outcome = ?,
            was_correct = CASE
                WHEN UPPER(TRIM(recommended_outcome))
                     = UPPER(TRIM(?))
                    THEN 1
                ELSE 0
            END,
            resolved_at = ?
        WHERE condition_id = ?
          AND was_correct IS NULL
        """,
        (
            winning_outcome,
            winning_outcome,
            resolved_at,
            condition_id,
        ),
    )

    return cur.rowcount


def resolve_existing_decision_history() -> dict:
    """
    Resolve pending decision snapshots using markets that are already
    marked resolved in the local database.

    This is useful for backfilling snapshots without fetching closed
    markets from Gamma again.
    """
    now = int(time.time())
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                condition_id,
                winning_outcome,
                resolved_at
            FROM markets
            WHERE resolved = 1
              AND winning_outcome IS NOT NULL
              AND TRIM(winning_outcome) != ''
            """
        )

        resolved_markets = cur.fetchall()
        decisions_resolved = 0
        markets_processed = 0

        for market in resolved_markets:
            condition_id = market["condition_id"]
            winning_outcome = market["winning_outcome"]
            resolved_at = market["resolved_at"] or now

            decisions_resolved += resolve_decision_history_for_market(
                cur,
                condition_id=condition_id,
                winning_outcome=winning_outcome,
                resolved_at=resolved_at,
            )

            markets_processed += 1

        conn.commit()

        return {
            "markets_processed": markets_processed,
            "decisions_resolved": decisions_resolved,
            "timestamp": now,
        }

    finally:
        conn.close()


def save_resolved_markets(limit: int = 100) -> dict:
    """
    Run both resolution paths:

    1. Targeted recovery for every currently open paper position.
    2. Normal ingestion of the newest closed Gamma markets.

    The targeted pass prevents downtime from stranding paper positions
    outside the latest closed-market page.
    """
    recovery = backfill_open_paper_market_outcomes()
    closed_markets = get_closed_markets(limit=limit)
    now = int(time.time())

    conn = get_connection()

    saved_markets = 0
    resolved_trades = 0
    resolved_decisions = 0
    unresolved_markets = 0
    skipped = 0
    results: list[dict] = []

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        for market in closed_markets:
            if not isinstance(market, dict):
                skipped += 1
                continue

            result = _save_market_resolution(
                cur,
                market=market,
                now=now,
            )
            results.append(result)

            if result["status"] != "saved":
                skipped += 1
                continue

            saved_markets += 1
            resolved_trades += result["resolved_trades"]
            resolved_decisions += result["resolved_decisions"]

            if not result["resolved"]:
                unresolved_markets += 1

        conn.commit()

        return {
            "status": "ok",
            "recovery": recovery,
            "closed_markets_checked": len(closed_markets),
            "saved_markets": saved_markets,
            "resolved_trades": (
                resolved_trades
                + int(recovery.get("resolved_trades") or 0)
            ),
            "resolved_decisions": (
                resolved_decisions
                + int(recovery.get("resolved_decisions") or 0)
            ),
            "unresolved_markets": (
                unresolved_markets
                + int(recovery.get("unresolved_markets") or 0)
            ),
            "skipped": skipped,
            "results": results,
            "timestamp": now,
        }

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()


def get_resolved_markets(limit: int = 25) -> list[dict]:
    safe_limit = max(1, min(int(limit), 500))

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                condition_id,
                question,
                slug,
                winning_outcome,
                resolved_at,
                volume,
                liquidity
            FROM markets
            WHERE resolved = 1
            ORDER BY resolved_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        )

        return [
            dict(row)
            for row in cur.fetchall()
        ]

    finally:
        conn.close()


def get_decision_performance() -> dict:
    """
    Return basic Decision Engine performance metrics using resolved
    decision snapshots.
    """
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                COUNT(*) AS resolved,
                SUM(
                    CASE
                        WHEN was_correct = 1 THEN 1
                        ELSE 0
                    END
                ) AS wins,
                SUM(
                    CASE
                        WHEN was_correct = 0 THEN 1
                        ELSE 0
                    END
                ) AS losses,
                AVG(
                    CASE
                        WHEN was_correct = 1 THEN 1.0
                        ELSE 0.0
                    END
                ) * 100 AS accuracy
            FROM decision_history
            WHERE was_correct IS NOT NULL
            """
        )

        overall = dict(cur.fetchone())

        cur.execute(
            """
            SELECT
                grade,
                COUNT(*) AS decisions,
                SUM(
                    CASE
                        WHEN was_correct = 1 THEN 1
                        ELSE 0
                    END
                ) AS wins,
                ROUND(
                    AVG(
                        CASE
                            WHEN was_correct = 1 THEN 1.0
                            ELSE 0.0
                        END
                    ) * 100,
                    2
                ) AS accuracy
            FROM decision_history
            WHERE was_correct IS NOT NULL
            GROUP BY grade
            ORDER BY
                CASE grade
                    WHEN 'A+' THEN 1
                    WHEN 'A' THEN 2
                    WHEN 'B' THEN 3
                    WHEN 'C' THEN 4
                    WHEN 'D' THEN 5
                    WHEN 'F' THEN 6
                    ELSE 7
                END
            """
        )

        by_grade = [
            dict(row)
            for row in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT
                CASE
                    WHEN decision_score >= 90 THEN '90-100'
                    WHEN decision_score >= 80 THEN '80-89'
                    WHEN decision_score >= 70 THEN '70-79'
                    WHEN decision_score >= 60 THEN '60-69'
                    WHEN decision_score >= 50 THEN '50-59'
                    ELSE '0-49'
                END AS score_band,
                COUNT(*) AS decisions,
                SUM(
                    CASE
                        WHEN was_correct = 1 THEN 1
                        ELSE 0
                    END
                ) AS wins,
                ROUND(
                    AVG(
                        CASE
                            WHEN was_correct = 1 THEN 1.0
                            ELSE 0.0
                        END
                    ) * 100,
                    2
                ) AS accuracy
            FROM decision_history
            WHERE was_correct IS NOT NULL
            GROUP BY score_band
            ORDER BY decision_score DESC
            """
        )

        by_score_band = [
            dict(row)
            for row in cur.fetchall()
        ]

        return {
            "resolved": int(overall.get("resolved") or 0),
            "wins": int(overall.get("wins") or 0),
            "losses": int(overall.get("losses") or 0),
            "accuracy": round(
                float(overall.get("accuracy") or 0),
                2,
            ),
            "by_grade": by_grade,
            "by_score_band": by_score_band,
        }

    finally:
        conn.close()

def parse_json_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)

    if not isinstance(value, str) or not value.strip():
        return {}

    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}

    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def classify_market_category(market_slug: Any) -> str:
    slug = str(market_slug or "").strip().lower()

    if not slug:
        return "UNKNOWN"

    if any(token in slug for token in ("btc-", "bitcoin", "eth-", "ethereum", "sol-", "solana", "xrp-")):
        if "updown-5m" in slug:
            return "CRYPTO 5M"
        if "updown-15m" in slug:
            return "CRYPTO 15M"
        if "updown-1h" in slug:
            return "CRYPTO 1H"
        return "CRYPTO"

    if any(token in slug for token in ("fif", "soccer", "premier-league", "champions-league", "mls-", "laliga", "serie-a")):
        if "exact-score" in slug:
            return "SOCCER EXACT SCORE"
        return "SOCCER"

    if any(token in slug for token in ("nba-", "wnba-", "nfl-", "mlb-", "nhl-", "ufc-", "tennis-", "atp-", "wta-")):
        return "SPORTS"

    if any(token in slug for token in ("election", "president", "senate", "congress", "governor", "democrat", "republican", "politic")):
        return "POLITICS"

    if any(token in slug for token in ("fed-", "inflation", "interest-rate", "cpi-", "gdp-", "unemployment")):
        return "ECONOMICS"

    return "OTHER"


def _bucket_entry_price(entry_price: Any) -> str:
    price = safe_float(entry_price)

    if price <= 0:
        return "UNKNOWN"

    if price > 1:
        price /= 100

    if price < 0.20:
        return "0.00-0.19"
    if price < 0.40:
        return "0.20-0.39"
    if price < 0.60:
        return "0.40-0.59"
    if price < 0.75:
        return "0.60-0.74"
    if price < 0.85:
        return "0.75-0.84"
    if price < 0.92:
        return "0.85-0.91"

    return "0.92-1.00"


def _bucket_score(value: Any) -> str:
    score = safe_float(value)

    if score >= 90:
        return "90-100"
    if score >= 80:
        return "80-89"
    if score >= 70:
        return "70-79"
    if score >= 60:
        return "60-69"
    if score >= 50:
        return "50-59"

    return "0-49"


def _bucket_metric(value: Any) -> str:
    score = safe_float(value)

    if score >= 80:
        return "80-100"
    if score >= 60:
        return "60-79"
    if score >= 40:
        return "40-59"
    if score >= 20:
        return "20-39"

    return "0-19"


def _finalize_grouped_accuracy(
    grouped: dict[str, dict],
    *,
    ordered_labels: list[str] | None = None,
) -> list[dict]:
    rows: list[dict] = []

    for label, stats in grouped.items():
        decisions = int(stats.get("decisions") or 0)
        wins = int(stats.get("wins") or 0)
        losses = max(0, decisions - wins)

        rows.append(
            {
                "label": label,
                "decisions": decisions,
                "wins": wins,
                "losses": losses,
                "accuracy": round(
                    (wins / decisions) * 100,
                    2,
                ) if decisions else 0.0,
            }
        )

    if ordered_labels:
        order_map = {
            label: index
            for index, label in enumerate(ordered_labels)
        }
        rows.sort(
            key=lambda row: order_map.get(
                row["label"],
                len(order_map),
            )
        )
    else:
        rows.sort(
            key=lambda row: (
                row["accuracy"],
                row["decisions"],
            ),
            reverse=True,
        )

    return rows


def _extract_decision_snapshot_metrics(row: dict) -> dict:
    decision = parse_json_dict(row.get("decision_json"))
    components = parse_json_dict(row.get("components_json"))

    if not components:
        components = decision.get("components", {})

    wallet_tiers = decision.get("wallet_tiers", {})

    return {
        "decision_score": safe_float(
            row.get("decision_score")
            if row.get("decision_score") is not None
            else decision.get("decision_score")
        ),
        "smart_money_index": safe_float(
            decision.get("smart_money_index")
        ),
        "elite_consensus": safe_float(
            components.get("elite_consensus")
        ),
        "institutional_capital": safe_float(
            components.get("institutional_capital")
            if components.get("institutional_capital") is not None
            else wallet_tiers.get("institutional_capital_pct")
        ),
        "entry_price": safe_float(row.get("entry_price")),
        "entry_value": safe_float(row.get("entry_value")),
        "grade": str(row.get("grade") or "UNKNOWN"),
        "market_category": classify_market_category(
            row.get("market_slug")
        ),
        "was_correct": int(row.get("was_correct") or 0),
    }


def get_decision_performance_lab(
    minimum_group_size: int = 1,
) -> dict:
    safe_minimum = max(1, int(minimum_group_size))
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                decision_score,
                grade,
                market_slug,
                entry_price,
                entry_value,
                components_json,
                decision_json,
                was_correct,
                resolved_at
            FROM decision_history
            WHERE was_correct IS NOT NULL
            ORDER BY resolved_at ASC, id ASC
            """
        )

        snapshots = [
            _extract_decision_snapshot_metrics(dict(row))
            for row in cur.fetchall()
        ]

    finally:
        conn.close()

    overall_decisions = len(snapshots)
    overall_wins = sum(
        snapshot["was_correct"]
        for snapshot in snapshots
    )
    overall_losses = overall_decisions - overall_wins
    overall_accuracy = (
        round((overall_wins / overall_decisions) * 100, 2)
        if overall_decisions
        else 0.0
    )

    grouped_grade: dict[str, dict] = {}
    grouped_score: dict[str, dict] = {}
    grouped_smi: dict[str, dict] = {}
    grouped_elite: dict[str, dict] = {}
    grouped_capital: dict[str, dict] = {}
    grouped_entry: dict[str, dict] = {}
    grouped_category: dict[str, dict] = {}

    def add(grouped: dict[str, dict], label: str, won: int):
        stats = grouped.setdefault(
            label,
            {
                "decisions": 0,
                "wins": 0,
            },
        )
        stats["decisions"] += 1
        stats["wins"] += int(won)

    for snapshot in snapshots:
        won = snapshot["was_correct"]

        add(grouped_grade, snapshot["grade"], won)
        add(grouped_score, _bucket_score(snapshot["decision_score"]), won)
        add(grouped_smi, _bucket_metric(snapshot["smart_money_index"]), won)
        add(grouped_elite, _bucket_metric(snapshot["elite_consensus"]), won)
        add(grouped_capital, _bucket_metric(snapshot["institutional_capital"]), won)
        add(grouped_entry, _bucket_entry_price(snapshot["entry_price"]), won)
        add(grouped_category, snapshot["market_category"], won)

    grade_order = ["A+", "A", "B", "C", "D", "F", "UNKNOWN"]
    score_order = ["90-100", "80-89", "70-79", "60-69", "50-59", "0-49"]
    metric_order = ["80-100", "60-79", "40-59", "20-39", "0-19"]
    entry_order = [
        "0.00-0.19",
        "0.20-0.39",
        "0.40-0.59",
        "0.60-0.74",
        "0.75-0.84",
        "0.85-0.91",
        "0.92-1.00",
        "UNKNOWN",
    ]

    def filter_groups(rows: list[dict]) -> list[dict]:
        return [
            row
            for row in rows
            if row["decisions"] >= safe_minimum
        ]

    by_grade = filter_groups(
        _finalize_grouped_accuracy(
            grouped_grade,
            ordered_labels=grade_order,
        )
    )
    by_score_band = filter_groups(
        _finalize_grouped_accuracy(
            grouped_score,
            ordered_labels=score_order,
        )
    )
    by_smart_money_index = filter_groups(
        _finalize_grouped_accuracy(
            grouped_smi,
            ordered_labels=metric_order,
        )
    )
    by_elite_consensus = filter_groups(
        _finalize_grouped_accuracy(
            grouped_elite,
            ordered_labels=metric_order,
        )
    )
    by_institutional_capital = filter_groups(
        _finalize_grouped_accuracy(
            grouped_capital,
            ordered_labels=metric_order,
        )
    )
    by_entry_price = filter_groups(
        _finalize_grouped_accuracy(
            grouped_entry,
            ordered_labels=entry_order,
        )
    )
    by_market_category = filter_groups(
        _finalize_grouped_accuracy(grouped_category)
    )

    strongest_group = None
    weakest_group = None

    eligible_groups = [
        {
            **row,
            "dimension": "Smart Money Index",
        }
        for row in by_smart_money_index
        if row["decisions"] >= max(5, safe_minimum)
    ] + [
        {
            **row,
            "dimension": "Elite Consensus",
        }
        for row in by_elite_consensus
        if row["decisions"] >= max(5, safe_minimum)
    ] + [
        {
            **row,
            "dimension": "Institutional Capital",
        }
        for row in by_institutional_capital
        if row["decisions"] >= max(5, safe_minimum)
    ] + [
        {
            **row,
            "dimension": "Entry Price",
        }
        for row in by_entry_price
        if row["decisions"] >= max(5, safe_minimum)
    ]

    if eligible_groups:
        strongest_group = max(
            eligible_groups,
            key=lambda row: (
                row["accuracy"],
                row["decisions"],
            ),
        )
        weakest_group = min(
            eligible_groups,
            key=lambda row: (
                row["accuracy"],
                -row["decisions"],
            ),
        )

    return {
        "summary": {
            "resolved_decisions": overall_decisions,
            "wins": overall_wins,
            "losses": overall_losses,
            "accuracy": overall_accuracy,
            "minimum_group_size": safe_minimum,
            "tier_metrics_available": sum(
                1
                for snapshot in snapshots
                if (
                    snapshot["smart_money_index"] > 0
                    or snapshot["elite_consensus"] > 0
                    or snapshot["institutional_capital"] > 0
                )
            ),
        },
        "by_grade": by_grade,
        "by_score_band": by_score_band,
        "by_smart_money_index": by_smart_money_index,
        "by_elite_consensus": by_elite_consensus,
        "by_institutional_capital": by_institutional_capital,
        "by_entry_price": by_entry_price,
        "by_market_category": by_market_category,
        "strongest_group": strongest_group,
        "weakest_group": weakest_group,
    }


def get_paper_trade_performance_lab(
    minimum_group_size: int = 1,
) -> dict:
    safe_minimum = max(1, int(minimum_group_size))
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT
                t.result,
                t.realized_pnl,
                t.roi_pct,
                t.position_size,
                t.entry_price,
                t.market_slug,
                p.opportunity_tier,
                p.decision_score,
                p.entry_value,
                p.wallet_quality,
                p.convergence_score,
                p.pressure_score
            FROM paper_trades AS t
            LEFT JOIN paper_positions AS p
                ON p.id = t.position_id
            ORDER BY t.closed_at ASC, t.id ASC
            """
        )

        trades = [dict(row) for row in cur.fetchall()]

    finally:
        conn.close()

    closed_trades = len(trades)
    wins = sum(
        1
        for trade in trades
        if str(trade.get("result") or "").upper() == "WIN"
    )
    losses = closed_trades - wins
    realized_pnl = round(
        sum(
            safe_float(trade.get("realized_pnl"))
            for trade in trades
        ),
        2,
    )
    total_risked = sum(
        safe_float(trade.get("position_size"))
        for trade in trades
    )
    average_roi = (
        round(
            sum(
                safe_float(trade.get("roi_pct"))
                for trade in trades
            ) / closed_trades,
            2,
        )
        if closed_trades
        else 0.0
    )
    portfolio_roi = (
        round((realized_pnl / total_risked) * 100, 2)
        if total_risked > 0
        else 0.0
    )
    win_rate = (
        round((wins / closed_trades) * 100, 2)
        if closed_trades
        else 0.0
    )

    grouped_tier: dict[str, dict] = {}
    grouped_score: dict[str, dict] = {}
    grouped_entry: dict[str, dict] = {}
    grouped_category: dict[str, dict] = {}

    def add_trade(
        grouped: dict[str, dict],
        label: str,
        trade: dict,
    ):
        stats = grouped.setdefault(
            label,
            {
                "trades": 0,
                "wins": 0,
                "realized_pnl": 0.0,
                "roi_total": 0.0,
                "risked": 0.0,
            },
        )

        result = str(trade.get("result") or "").upper()

        stats["trades"] += 1
        stats["wins"] += 1 if result == "WIN" else 0
        stats["realized_pnl"] += safe_float(
            trade.get("realized_pnl")
        )
        stats["roi_total"] += safe_float(
            trade.get("roi_pct")
        )
        stats["risked"] += safe_float(
            trade.get("position_size")
        )

    for trade in trades:
        add_trade(
            grouped_tier,
            str(trade.get("opportunity_tier") or "UNKNOWN"),
            trade,
        )
        add_trade(
            grouped_score,
            _bucket_score(trade.get("decision_score")),
            trade,
        )
        add_trade(
            grouped_entry,
            _bucket_entry_price(trade.get("entry_price")),
            trade,
        )
        add_trade(
            grouped_category,
            classify_market_category(trade.get("market_slug")),
            trade,
        )

    def finalize_trade_groups(
        grouped: dict[str, dict],
        ordered_labels: list[str] | None = None,
    ) -> list[dict]:
        rows: list[dict] = []

        for label, stats in grouped.items():
            trade_count = int(stats["trades"])
            group_pnl = round(stats["realized_pnl"], 2)
            group_risked = stats["risked"]

            if trade_count < safe_minimum:
                continue

            rows.append(
                {
                    "label": label,
                    "trades": trade_count,
                    "wins": int(stats["wins"]),
                    "losses": trade_count - int(stats["wins"]),
                    "win_rate": round(
                        (stats["wins"] / trade_count) * 100,
                        2,
                    ) if trade_count else 0.0,
                    "average_roi": round(
                        stats["roi_total"] / trade_count,
                        2,
                    ) if trade_count else 0.0,
                    "realized_pnl": group_pnl,
                    "portfolio_roi": round(
                        (group_pnl / group_risked) * 100,
                        2,
                    ) if group_risked > 0 else 0.0,
                }
            )

        if ordered_labels:
            order_map = {
                label: index
                for index, label in enumerate(ordered_labels)
            }
            rows.sort(
                key=lambda row: order_map.get(
                    row["label"],
                    len(order_map),
                )
            )
        else:
            rows.sort(
                key=lambda row: (
                    row["realized_pnl"],
                    row["trades"],
                ),
                reverse=True,
            )

        return rows

    return {
        "summary": {
            "closed_trades": closed_trades,
            "wins": wins,
            "losses": losses,
            "win_rate": win_rate,
            "realized_pnl": realized_pnl,
            "average_roi": average_roi,
            "portfolio_roi": portfolio_roi,
            "total_risked": round(total_risked, 2),
        },
        "by_opportunity_tier": finalize_trade_groups(
            grouped_tier,
            ordered_labels=["ELITE", "PRIME", "WATCH", "UNKNOWN"],
        ),
        "by_score_band": finalize_trade_groups(
            grouped_score,
            ordered_labels=["90-100", "80-89", "70-79", "60-69", "50-59", "0-49"],
        ),
        "by_entry_price": finalize_trade_groups(
            grouped_entry,
            ordered_labels=[
                "0.00-0.19",
                "0.20-0.39",
                "0.40-0.59",
                "0.60-0.74",
                "0.75-0.84",
                "0.85-0.91",
                "0.92-1.00",
                "UNKNOWN",
            ],
        ),
        "by_market_category": finalize_trade_groups(
            grouped_category
        ),
    }


def get_performance_lab(
    minimum_group_size: int = 1,
) -> dict:
    return {
        "status": "ok",
        "generated_at": int(time.time()),
        "decision_performance": get_decision_performance_lab(
            minimum_group_size=minimum_group_size,
        ),
        "paper_performance": get_paper_trade_performance_lab(
            minimum_group_size=minimum_group_size,
        ),
    }