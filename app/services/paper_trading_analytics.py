from __future__ import annotations

import math
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from core.database import get_connection, get_paper_account


def _f(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _i(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _round(value: float, places: int = 2) -> float:
    return round(_f(value), places)


def _pct(numerator: float, denominator: float) -> float:
    return _round((numerator / denominator) * 100.0, 2) if denominator else 0.0


def _profit_factor(gross_profit: float, gross_loss: float) -> float | None:
    if gross_loss > 0:
        return _round(gross_profit / gross_loss, 3)
    return None if gross_profit <= 0 else 999.0


def _max_drawdown(pnls_chronological: list[float]) -> dict[str, float]:
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    max_dd_pct = 0.0
    for pnl in pnls_chronological:
        equity += pnl
        peak = max(peak, equity)
        drawdown = peak - equity
        if drawdown > max_dd:
            max_dd = drawdown
            max_dd_pct = (drawdown / peak * 100.0) if peak > 0 else 0.0
    return {"amount": _round(max_dd), "pct": _round(max_dd_pct)}


def _streaks(results_chronological: list[str]) -> dict[str, int]:
    max_wins = max_losses = current_wins = current_losses = 0
    for result in results_chronological:
        if result == "WIN":
            current_wins += 1
            current_losses = 0
            max_wins = max(max_wins, current_wins)
        elif result == "LOSS":
            current_losses += 1
            current_wins = 0
            max_losses = max(max_losses, current_losses)
        else:
            current_wins = current_losses = 0
    return {"max_win_streak": max_wins, "max_loss_streak": max_losses}


def _band(value: float, cuts: list[tuple[float, str]], fallback: str) -> str:
    for ceiling, label in cuts:
        if value < ceiling:
            return label
    return fallback


def _summarize_groups(groups: dict[str, list[dict]], *, minimum: int = 1) -> list[dict]:
    output: list[dict] = []
    for name, rows in groups.items():
        if len(rows) < minimum:
            continue
        pnls = [_f(row.get("realized_pnl")) for row in rows]
        wins = sum(1 for row in rows if str(row.get("result") or "").upper() == "WIN")
        losses = sum(1 for row in rows if str(row.get("result") or "").upper() == "LOSS")
        gross_profit = sum(p for p in pnls if p > 0)
        gross_loss = abs(sum(p for p in pnls if p < 0))
        output.append({
            "label": name,
            "trades": len(rows),
            "wins": wins,
            "losses": losses,
            "win_rate": _pct(wins, len(rows)),
            "net_pnl": _round(sum(pnls)),
            "avg_pnl": _round(sum(pnls) / len(rows)),
            "avg_roi_pct": _round(sum(_f(r.get("roi_pct")) for r in rows) / len(rows)),
            "profit_factor": _profit_factor(gross_profit, gross_loss),
        })
    return sorted(output, key=lambda item: (item["net_pnl"], item["trades"]), reverse=True)


def _fetch_trades(account_id: int, limit: int) -> list[dict]:
    conn = get_connection(read_only=True)
    try:
        rows = conn.execute(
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
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_paper_trading_analytics(
    account_name: str = "Nexora Paper",
    limit: int = 500,
) -> dict:
    started = time.perf_counter()
    safe_limit = max(25, min(_i(limit, 500), 5000))
    account = get_paper_account(account_name)

    if not account:
        return {
            "status": "empty",
            "account": None,
            "sample": {"requested": safe_limit, "analyzed": 0},
            "summary": {},
            "daily": [],
            "hourly": [],
            "exit_reasons": [],
            "segments": {},
            "recent_trades": [],
            "generated_at": int(time.time()),
            "duration_ms": _round((time.perf_counter() - started) * 1000),
        }

    trades = _fetch_trades(_i(account.get("id")), safe_limit)
    chronological = list(reversed(trades))
    now = datetime.now(timezone.utc)
    today_start = int(datetime(now.year, now.month, now.day, tzinfo=timezone.utc).timestamp())

    pnls = [_f(t.get("realized_pnl")) for t in trades]
    rois = [_f(t.get("roi_pct")) for t in trades]
    wins = [t for t in trades if str(t.get("result") or "").upper() == "WIN"]
    losses = [t for t in trades if str(t.get("result") or "").upper() == "LOSS"]
    breakeven = len(trades) - len(wins) - len(losses)
    gross_profit = sum(max(p, 0.0) for p in pnls)
    gross_loss = abs(sum(min(p, 0.0) for p in pnls))
    total_position_size = sum(_f(t.get("position_size")) for t in trades)
    hold_seconds = [
        max(0, _i(t.get("closed_at")) - _i(t.get("opened_at")))
        for t in trades
        if _i(t.get("closed_at")) and _i(t.get("opened_at"))
    ]
    today_rows = [t for t in trades if _i(t.get("closed_at")) >= today_start]

    daily_groups: dict[str, list[dict]] = defaultdict(list)
    hourly_groups: dict[str, list[dict]] = defaultdict(list)
    reason_groups: dict[str, list[dict]] = defaultdict(list)
    tier_groups: dict[str, list[dict]] = defaultdict(list)
    score_groups: dict[str, list[dict]] = defaultdict(list)
    convergence_groups: dict[str, list[dict]] = defaultdict(list)
    pressure_groups: dict[str, list[dict]] = defaultdict(list)
    wallet_groups: dict[str, list[dict]] = defaultdict(list)
    entry_groups: dict[str, list[dict]] = defaultdict(list)

    for trade in trades:
        closed_at = _i(trade.get("closed_at"))
        dt = datetime.fromtimestamp(closed_at, tz=timezone.utc) if closed_at else None
        if dt:
            daily_groups[dt.strftime("%Y-%m-%d")].append(trade)
            hourly_groups[dt.strftime("%H:00")].append(trade)

        reason_groups[str(trade.get("close_reason") or "UNKNOWN").upper()].append(trade)
        tier_groups[str(trade.get("opportunity_tier") or "UNKNOWN").upper()].append(trade)
        score_groups[_band(_f(trade.get("decision_score")), [(60, "<60"), (70, "60-69"), (80, "70-79"), (90, "80-89")], "90+")].append(trade)
        convergence_groups[_band(_f(trade.get("convergence_score")), [(50, "<50"), (60, "50-59"), (70, "60-69"), (80, "70-79")], "80+")].append(trade)
        pressure_groups[_band(_f(trade.get("pressure_score")), [(50, "<50"), (60, "50-59"), (70, "60-69"), (80, "70-79")], "80+")].append(trade)
        wallet_groups[_band(_f(trade.get("wallet_quality")), [(50, "<50"), (60, "50-59"), (70, "60-69"), (80, "70-79")], "80+")].append(trade)
        entry_groups[_band(_f(trade.get("entry_price")), [(0.45, "<0.45"), (0.60, "0.45-0.59"), (0.75, "0.60-0.74"), (0.90, "0.75-0.89")], "0.90+")].append(trade)

    daily = _summarize_groups(daily_groups)
    daily.sort(key=lambda item: item["label"])
    hourly = _summarize_groups(hourly_groups)
    hourly.sort(key=lambda item: item["label"])
    exit_reasons = _summarize_groups(reason_groups)

    drawdown = _max_drawdown([_f(t.get("realized_pnl")) for t in chronological])
    streaks = _streaks([str(t.get("result") or "").upper() for t in chronological])

    summary = {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": breakeven,
        "win_rate": _pct(len(wins), len(trades)),
        "net_pnl": _round(sum(pnls)),
        "today_pnl": _round(sum(_f(t.get("realized_pnl")) for t in today_rows)),
        "today_trades": len(today_rows),
        "gross_profit": _round(gross_profit),
        "gross_loss": _round(gross_loss),
        "profit_factor": _profit_factor(gross_profit, gross_loss),
        "avg_pnl": _round(sum(pnls) / len(trades)) if trades else 0.0,
        "avg_roi_pct": _round(sum(rois) / len(trades)) if trades else 0.0,
        "avg_winner": _round(sum(_f(t.get("realized_pnl")) for t in wins) / len(wins)) if wins else 0.0,
        "avg_loser": _round(sum(_f(t.get("realized_pnl")) for t in losses) / len(losses)) if losses else 0.0,
        "largest_win": _round(max(pnls)) if pnls else 0.0,
        "largest_loss": _round(min(pnls)) if pnls else 0.0,
        "avg_hold_minutes": _round(sum(hold_seconds) / len(hold_seconds) / 60.0) if hold_seconds else 0.0,
        "capital_deployed": _round(total_position_size),
        "return_on_deployed_pct": _pct(sum(pnls), total_position_size),
        "max_drawdown": drawdown["amount"],
        "max_drawdown_pct": drawdown["pct"],
        **streaks,
    }

    segments = {
        "opportunity_tier": _summarize_groups(tier_groups),
        "decision_score": _summarize_groups(score_groups),
        "convergence": _summarize_groups(convergence_groups),
        "pressure": _summarize_groups(pressure_groups),
        "wallet_quality": _summarize_groups(wallet_groups),
        "entry_price": _summarize_groups(entry_groups),
    }

    recent_trades = []
    for trade in trades[:50]:
        item = dict(trade)
        opened = _i(item.get("opened_at"))
        closed = _i(item.get("closed_at"))
        item["hold_minutes"] = _round(max(0, closed - opened) / 60.0) if opened and closed else 0.0
        item["closed_utc"] = datetime.fromtimestamp(closed, tz=timezone.utc).isoformat() if closed else None
        recent_trades.append(item)

    return {
        "status": "ok",
        "account": account,
        "sample": {
            "requested": safe_limit,
            "analyzed": len(trades),
            "newest_closed_at": _i(trades[0].get("closed_at")) if trades else None,
            "oldest_closed_at": _i(trades[-1].get("closed_at")) if trades else None,
        },
        "summary": summary,
        "daily": daily,
        "hourly": hourly,
        "exit_reasons": exit_reasons,
        "segments": segments,
        "recent_trades": recent_trades,
        "generated_at": int(time.time()),
        "duration_ms": _round((time.perf_counter() - started) * 1000),
        "notes": [
            "All calculations use the newest closed paper trades up to the selected sample limit.",
            "Today is measured in UTC so the API is deterministic across deployments.",
            "Segment results are descriptive analytics, not yet optimizer recommendations.",
        ],
    }
