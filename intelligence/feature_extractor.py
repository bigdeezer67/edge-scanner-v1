from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any

from core.database import get_connection
from intelligence.repository import table_columns

FEATURE_VERSION = 1


def _f(value: Any, default=0.0) -> float:
    try: return float(value if value is not None else default)
    except (TypeError, ValueError): return float(default)


def _i(value: Any, default=0) -> int:
    try: return int(float(value if value is not None else default))
    except (TypeError, ValueError): return int(default)


def _loads(value: Any) -> dict[str, Any]:
    if isinstance(value, dict): return value
    try: return json.loads(value or "{}")
    except (TypeError, ValueError, json.JSONDecodeError): return {}


def infer_category(slug: str, question: str = "") -> str:
    text = f"{slug} {question}".lower()
    categories = {
        "crypto": ("btc", "bitcoin", "eth", "ethereum", "sol", "xrp", "doge", "bnb", "crypto", "updown"),
        "sports": ("nba", "nfl", "mlb", "nhl", "soccer", "tennis", "game", "match", "score", "spread", "total-", "btts"),
        "politics": ("president", "election", "nominee", "democratic", "republican", "senate", "congress", "governor"),
        "weather": ("temperature", "weather", "rain", "snow", "hurricane"),
        "economics": ("cpi", "fed", "interest-rate", "gdp", "inflation", "unemployment"),
    }
    for category, needles in categories.items():
        if any(n in text for n in needles): return category
    return "other"


def infer_timeframe(slug: str) -> str:
    text = (slug or "").lower()
    match = re.search(r"(?:^|[-_])(\d+)([mhd])(?:[-_]|$)", text)
    if match: return f"{match.group(1)}{match.group(2)}"
    for token in ("5m", "15m", "30m", "1h", "4h", "1d"):
        if token in text: return token
    return "unknown"


def _latest_decision(conn, signal_uuid: str | None) -> dict[str, Any]:
    if not signal_uuid: return {}
    row = conn.execute("SELECT * FROM decision_history WHERE signal_uuid=? ORDER BY snapshot_created_at DESC LIMIT 1", (signal_uuid,)).fetchone()
    return dict(row) if row else {}


def _signal(conn, signal_uuid: str | None) -> dict[str, Any]:
    if not signal_uuid: return {}
    row = conn.execute("SELECT * FROM signals WHERE signal_uuid=? LIMIT 1", (signal_uuid,)).fetchone()
    return dict(row) if row else {}


def _market(conn, condition_id: str | None) -> dict[str, Any]:
    if not condition_id: return {}
    row = conn.execute("SELECT * FROM markets WHERE condition_id=? LIMIT 1", (condition_id,)).fetchone()
    return dict(row) if row else {}


def extract_pending(limit: int = 1000) -> int:
    conn = get_connection()
    try:
        rows = conn.execute("""SELECT pt.*, pp.opportunity_tier, pp.decision_score AS position_decision_score,
            pp.entry_value AS position_entry_value, pp.wallet_quality AS position_wallet_quality,
            pp.convergence_score AS position_convergence, pp.pressure_score AS position_pressure,
            pp.opportunity_json, pp.decision_json
            FROM paper_trades pt LEFT JOIN paper_positions pp ON pp.id=pt.position_id
            LEFT JOIN intelligence_trade_features itf ON itf.paper_trade_id=pt.id
            WHERE itf.id IS NULL ORDER BY pt.closed_at ASC LIMIT ?""", (max(1, limit),)).fetchall()
        count = 0
        for row in rows:
            trade = dict(row)
            decision = _latest_decision(conn, trade.get("signal_uuid"))
            signal = _signal(conn, trade.get("signal_uuid"))
            market = _market(conn, trade.get("condition_id"))
            opportunity = _loads(trade.get("opportunity_json"))
            decision_json = _loads(trade.get("decision_json"))
            opened_at, closed_at = _i(trade.get("opened_at")), _i(trade.get("closed_at"))
            dt = datetime.fromtimestamp(opened_at or closed_at, tz=timezone.utc)
            slug = trade.get("market_slug") or market.get("slug") or ""
            question = market.get("question") or ""
            result = str(trade.get("result") or ("WIN" if _f(trade.get("realized_pnl")) > 0 else "LOSS" if _f(trade.get("realized_pnl")) < 0 else "PUSH")).upper()
            values = {
                "paper_trade_id": trade["id"], "position_id": trade.get("position_id"),
                "signal_uuid": trade.get("signal_uuid"), "condition_id": trade.get("condition_id"),
                "market_slug": slug, "market_question": question,
                "market_category": infer_category(slug, question), "market_timeframe": infer_timeframe(slug),
                "outcome": trade.get("outcome"), "opportunity_tier": trade.get("opportunity_tier"),
                "result": result, "close_reason": trade.get("close_reason"),
                "entry_price": _f(trade.get("entry_price")), "exit_price": _f(trade.get("exit_price")),
                "position_size": _f(trade.get("position_size")), "realized_pnl": _f(trade.get("realized_pnl")),
                "roi_pct": _f(trade.get("roi_pct")), "duration_seconds": max(0, closed_at-opened_at),
                "opened_hour_utc": dt.hour, "opened_weekday": dt.weekday(),
                "market_volume": _f(market.get("volume")), "market_liquidity": _f(market.get("liquidity")),
                "signal_confidence": _f(signal.get("confidence", decision.get("signal_confidence"))),
                "decision_score": _f(decision.get("decision_score", trade.get("position_decision_score"))),
                "entry_value": _f(decision.get("entry_value", trade.get("position_entry_value"))),
                "wallet_count": _i(signal.get("wallet_count", decision.get("wallet_count"))),
                "wallet_quality": _f(decision.get("wallet_quality", trade.get("position_wallet_quality", signal.get("avg_wallet_score")))),
                "convergence_score": _f(signal.get("convergence_score", trade.get("position_convergence"))),
                "pressure_score": _f(signal.get("pressure_score", trade.get("position_pressure"))),
                "conviction_score": _f(signal.get("conviction_score")),
                "opposition_score": _f(decision.get("opposition_score", signal.get("opposition_penalty"))),
                "regime": str(opportunity.get("regime") or decision_json.get("regime") or "unknown"),
                "feature_version": FEATURE_VERSION, "opened_at": opened_at, "closed_at": closed_at,
                "extracted_at": int(time.time()),
            }
            values["features_json"] = json.dumps({"opportunity": opportunity, "decision": decision_json}, default=str)
            columns = ",".join(values); placeholders = ",".join("?" for _ in values)
            conn.execute(f"INSERT OR IGNORE INTO intelligence_trade_features ({columns}) VALUES ({placeholders})", tuple(values.values()))
            count += 1
        conn.commit()
        return count
    finally:
        conn.close()
