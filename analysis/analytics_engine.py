"""
Nexora Research Analytics Engine
================================

Phase 1 of the Nexora Research Lab.

This module reads existing paper-trading data and produces:
- Core performance metrics
- Win/loss and P/L statistics
- Profit factor and expectancy
- Hold-time analysis
- Equity curve and drawdown
- Winning and losing streaks
- Performance grouped by signal variables
- Threshold sweeps for later optimization work

The engine is read-only. It does not modify trades, positions, accounts,
signals, decisions, or execution settings.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from core.database import get_connection, get_paper_account


DEFAULT_ACCOUNT_NAME = "Nexora Paper"
MIN_RELIABLE_SAMPLE_SIZE = 20

DECISION_SCORE_BUCKETS = [
    (0.0, 55.0, "<55"),
    (55.0, 60.0, "55-59.99"),
    (60.0, 65.0, "60-64.99"),
    (65.0, 70.0, "65-69.99"),
    (70.0, 75.0, "70-74.99"),
    (75.0, 80.0, "75-79.99"),
    (80.0, float("inf"), "80+"),
]

ENTRY_PRICE_BUCKETS = [
    (0.0, 0.25, "<0.25"),
    (0.25, 0.40, "0.25-0.39"),
    (0.40, 0.55, "0.40-0.54"),
    (0.55, 0.70, "0.55-0.69"),
    (0.70, 0.80, "0.70-0.79"),
    (0.80, 0.92, "0.80-0.91"),
    (0.92, float("inf"), "0.92+"),
]

QUALITY_BUCKETS = [
    (0.0, 40.0, "<40"),
    (40.0, 50.0, "40-49.99"),
    (50.0, 60.0, "50-59.99"),
    (60.0, 70.0, "60-69.99"),
    (70.0, 80.0, "70-79.99"),
    (80.0, float("inf"), "80+"),
]

SIGNAL_METRIC_BUCKETS = [
    (0.0, 20.0, "<20"),
    (20.0, 30.0, "20-29.99"),
    (30.0, 40.0, "30-39.99"),
    (40.0, 50.0, "40-49.99"),
    (50.0, 60.0, "50-59.99"),
    (60.0, 70.0, "60-69.99"),
    (70.0, 80.0, "70-79.99"),
    (80.0, float("inf"), "80+"),
]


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


def _percent(numerator: float, denominator: float) -> float:
    if denominator == 0:
        return 0.0
    return round((numerator / denominator) * 100.0, 2)


def _utc_iso(timestamp: Any) -> str | None:
    value = _safe_int(timestamp)
    if value <= 0:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _mean(values: Iterable[float]) -> float:
    cleaned = [_safe_float(value) for value in values]
    return statistics.fmean(cleaned) if cleaned else 0.0


def _median(values: Iterable[float]) -> float:
    cleaned = [_safe_float(value) for value in values]
    return statistics.median(cleaned) if cleaned else 0.0


def _sample_stddev(values: Iterable[float]) -> float:
    cleaned = [_safe_float(value) for value in values]
    return statistics.stdev(cleaned) if len(cleaned) >= 2 else 0.0


def _bucket_label(value: Any, buckets: list[tuple[float, float, str]]) -> str:
    number = _safe_float(value)
    for lower, upper, label in buckets:
        if lower <= number < upper:
            return label
    return "UNKNOWN"


def _infer_market_category(market_slug: Any) -> str:
    slug = str(market_slug or "").strip().lower()

    category_keywords = {
        "BTC": ("bitcoin", "btc"),
        "ETH": ("ethereum", "eth"),
        "SOL": ("solana", "sol"),
        "XRP": ("xrp", "ripple"),
        "CRYPTO_OTHER": (
            "crypto", "dogecoin", "doge", "cardano", "ada", "bnb",
            "avalanche", "avax",
        ),
        "POLITICS": (
            "president", "election", "senate", "congress", "trump",
            "democrat", "republican", "governor", "politic",
        ),
        "SPORTS": (
            "nba", "nfl", "mlb", "nhl", "ufc", "tennis", "soccer",
            "football", "basketball", "baseball", "hockey",
            "championship", "match", "game",
        ),
        "ECONOMY": (
            "fed", "inflation", "cpi", "gdp", "interest-rate",
            "unemployment", "recession",
        ),
        "WEATHER": (
            "weather", "temperature", "rain", "snow", "hurricane",
            "storm",
        ),
    }

    for category, keywords in category_keywords.items():
        if any(keyword in slug for keyword in keywords):
            return category

    return "OTHER"


def _enrich_trade(row: dict) -> dict:
    trade = dict(row)
    opened_at = _safe_int(trade.get("opened_at"))
    closed_at = _safe_int(trade.get("closed_at"))
    hold_seconds = (
        max(0, closed_at - opened_at)
        if opened_at > 0 and closed_at > 0
        else 0
    )

    numeric_fields = (
        "entry_price", "exit_price", "position_size", "shares",
        "realized_pnl", "roi_pct", "decision_score", "entry_value",
        "wallet_quality", "convergence_score", "pressure_score",
    )
    for field in numeric_fields:
        trade[field] = _safe_float(trade.get(field))

    trade["hold_seconds"] = hold_seconds
    trade["hold_minutes"] = round(hold_seconds / 60.0, 2)
    trade["hold_hours"] = round(hold_seconds / 3600.0, 2)
    trade["opened_at_iso"] = _utc_iso(opened_at)
    trade["closed_at_iso"] = _utc_iso(closed_at)
    trade["result"] = str(trade.get("result") or "").upper()
    trade["opportunity_tier"] = str(
        trade.get("opportunity_tier") or "UNKNOWN"
    ).upper()
    trade["market_category"] = _infer_market_category(
        trade.get("market_slug")
    )
    trade["decision_score_bucket"] = _bucket_label(
        trade["decision_score"], DECISION_SCORE_BUCKETS
    )
    trade["entry_price_bucket"] = _bucket_label(
        trade["entry_price"], ENTRY_PRICE_BUCKETS
    )
    trade["wallet_quality_bucket"] = _bucket_label(
        trade["wallet_quality"], QUALITY_BUCKETS
    )
    trade["convergence_bucket"] = _bucket_label(
        trade["convergence_score"], SIGNAL_METRIC_BUCKETS
    )
    trade["pressure_bucket"] = _bucket_label(
        trade["pressure_score"], SIGNAL_METRIC_BUCKETS
    )
    return trade


def load_closed_trades(
    account_name: str = DEFAULT_ACCOUNT_NAME,
    *,
    limit: int | None = None,
) -> list[dict]:
    """Load finalized trades and their stored signal-quality features."""
    account = get_paper_account(account_name)
    if not account:
        return []

    params: list[Any] = [_safe_int(account.get("id"))]
    limit_sql = ""
    if limit is not None:
        safe_limit = max(1, min(_safe_int(limit, 5000), 100000))
        limit_sql = "LIMIT ?"
        params.append(safe_limit)

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            f"""
            SELECT
                t.id,
                t.account_id,
                t.position_id,
                t.signal_uuid,
                t.condition_id,
                t.market_slug,
                t.outcome,
                t.entry_price,
                t.exit_price,
                t.position_size,
                t.shares,
                t.realized_pnl,
                t.roi_pct,
                t.result,
                t.close_reason,
                t.opened_at,
                t.closed_at,
                p.opportunity_tier,
                p.decision_score,
                p.entry_value,
                p.wallet_quality,
                p.convergence_score,
                p.pressure_score,
                p.winning_outcome
            FROM paper_trades AS t
            LEFT JOIN paper_positions AS p
                ON p.id = t.position_id
            WHERE t.account_id = ?
            ORDER BY t.closed_at ASC, t.id ASC
            {limit_sql}
            """,
            tuple(params),
        )
        return [_enrich_trade(dict(row)) for row in cur.fetchall()]
    finally:
        conn.close()


def load_open_positions(
    account_name: str = DEFAULT_ACCOUNT_NAME,
) -> list[dict]:
    account = get_paper_account(account_name)
    if not account:
        return []

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT *
            FROM paper_positions
            WHERE account_id = ?
              AND status = 'OPEN'
            ORDER BY opened_at ASC, id ASC
            """,
            (_safe_int(account.get("id")),),
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def _trade_statistics(trades: list[dict]) -> dict:
    total_trades = len(trades)
    wins = [trade for trade in trades if trade.get("result") == "WIN"]
    losses = [trade for trade in trades if trade.get("result") == "LOSS"]
    breakeven = [
        trade for trade in trades
        if trade.get("result") not in {"WIN", "LOSS"}
        or abs(_safe_float(trade.get("realized_pnl"))) < 0.005
    ]

    pnl_values = [_safe_float(t.get("realized_pnl")) for t in trades]
    roi_values = [_safe_float(t.get("roi_pct")) for t in trades]
    win_pnls = [
        _safe_float(t.get("realized_pnl")) for t in wins
        if _safe_float(t.get("realized_pnl")) > 0
    ]
    loss_pnls = [
        _safe_float(t.get("realized_pnl")) for t in losses
        if _safe_float(t.get("realized_pnl")) < 0
    ]

    gross_profit = sum(win_pnls)
    gross_loss = abs(sum(loss_pnls))
    net_pnl = sum(pnl_values)
    total_staked = sum(_safe_float(t.get("position_size")) for t in trades)

    if gross_loss > 0:
        profit_factor: float | None = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = None
    else:
        profit_factor = 0.0

    average_win = _mean(win_pnls)
    average_loss = _mean(loss_pnls)
    payoff_ratio = (
        average_win / abs(average_loss)
        if average_win > 0 and average_loss < 0
        else 0.0
    )

    return {
        "total_trades": total_trades,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(breakeven),
        "win_rate": _percent(len(wins), total_trades),
        "loss_rate": _percent(len(losses), total_trades),
        "net_pnl": _round(net_pnl),
        "gross_profit": _round(gross_profit),
        "gross_loss": _round(gross_loss),
        "profit_factor": round(profit_factor, 4) if profit_factor is not None else None,
        "profit_factor_label": (
            "INFINITE_NO_LOSSES"
            if profit_factor is None and gross_profit > 0
            else "FINITE"
        ),
        "total_staked": _round(total_staked),
        "return_on_staked_capital_pct": _percent(net_pnl, total_staked),
        "expectancy_dollars": _round(_mean(pnl_values), 4),
        "expectancy_roi_pct": _round(_mean(roi_values), 4),
        "median_pnl": _round(_median(pnl_values), 4),
        "median_roi_pct": _round(_median(roi_values), 4),
        "average_win": _round(average_win, 4),
        "average_loss": _round(average_loss, 4),
        "average_win_roi_pct": _round(
            _mean(_safe_float(t.get("roi_pct")) for t in wins), 4
        ),
        "average_loss_roi_pct": _round(
            _mean(_safe_float(t.get("roi_pct")) for t in losses), 4
        ),
        "payoff_ratio": round(payoff_ratio, 4),
        "largest_win": _round(max(pnl_values), 4) if pnl_values else 0.0,
        "largest_loss": _round(min(pnl_values), 4) if pnl_values else 0.0,
        "pnl_stddev": _round(_sample_stddev(pnl_values), 4),
        "roi_stddev": _round(_sample_stddev(roi_values), 4),
        "average_entry_price": _round(
            _mean(_safe_float(t.get("entry_price")) for t in trades), 4
        ),
        "average_position_size": _round(
            _mean(_safe_float(t.get("position_size")) for t in trades), 4
        ),
        "average_hold_minutes": _round(
            _mean(_safe_float(t.get("hold_minutes")) for t in trades), 2
        ),
        "median_hold_minutes": _round(
            _median(_safe_float(t.get("hold_minutes")) for t in trades), 2
        ),
        "sample_reliable": total_trades >= MIN_RELIABLE_SAMPLE_SIZE,
        "minimum_reliable_sample_size": MIN_RELIABLE_SAMPLE_SIZE,
    }


def build_equity_curve(trades: list[dict], starting_bankroll: float) -> dict:
    """Build realized equity in trade-close order and calculate drawdown."""
    equity = _safe_float(starting_bankroll)
    peak = equity
    max_drawdown_dollars = 0.0
    max_drawdown_pct = 0.0
    points: list[dict] = []

    for index, trade in enumerate(trades, start=1):
        equity += _safe_float(trade.get("realized_pnl"))
        peak = max(peak, equity)
        drawdown_dollars = peak - equity
        drawdown_pct = (
            (drawdown_dollars / peak) * 100.0 if peak > 0 else 0.0
        )
        max_drawdown_dollars = max(max_drawdown_dollars, drawdown_dollars)
        max_drawdown_pct = max(max_drawdown_pct, drawdown_pct)
        points.append({
            "trade_number": index,
            "trade_id": trade.get("id"),
            "position_id": trade.get("position_id"),
            "closed_at": trade.get("closed_at"),
            "closed_at_iso": trade.get("closed_at_iso"),
            "result": trade.get("result"),
            "trade_pnl": _round(trade.get("realized_pnl")),
            "equity": _round(equity),
            "peak_equity": _round(peak),
            "drawdown_dollars": _round(drawdown_dollars),
            "drawdown_pct": _round(drawdown_pct),
        })

    return {
        "starting_bankroll": _round(starting_bankroll),
        "ending_realized_equity": _round(equity),
        "realized_return_pct": _percent(
            equity - starting_bankroll, starting_bankroll
        ),
        "maximum_drawdown_dollars": _round(max_drawdown_dollars),
        "maximum_drawdown_pct": _round(max_drawdown_pct),
        "points": points,
    }


def calculate_streaks(trades: list[dict]) -> dict:
    longest_win_streak = 0
    longest_loss_streak = 0
    current_win_streak = 0
    current_loss_streak = 0

    for trade in trades:
        result = str(trade.get("result") or "").upper()
        if result == "WIN":
            current_win_streak += 1
            current_loss_streak = 0
            longest_win_streak = max(longest_win_streak, current_win_streak)
        elif result == "LOSS":
            current_loss_streak += 1
            current_win_streak = 0
            longest_loss_streak = max(longest_loss_streak, current_loss_streak)
        else:
            current_win_streak = 0
            current_loss_streak = 0

    current_result = str(trades[-1].get("result") or "").upper() if trades else "NONE"
    return {
        "longest_win_streak": longest_win_streak,
        "longest_loss_streak": longest_loss_streak,
        "current_win_streak": current_win_streak if current_result == "WIN" else 0,
        "current_loss_streak": current_loss_streak if current_result == "LOSS" else 0,
        "current_streak_type": current_result,
    }


def _group_performance(
    trades: list[dict],
    *,
    key_name: str,
    key_function: Callable[[dict], str],
    order: list[str] | None = None,
) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for trade in trades:
        groups[str(key_function(trade) or "UNKNOWN")].append(trade)

    rows = [{key_name: key, **_trade_statistics(group)} for key, group in groups.items()]
    if order:
        ordering = {value: index for index, value in enumerate(order)}
        rows.sort(key=lambda row: (
            ordering.get(str(row.get(key_name)), len(order)),
            str(row.get(key_name)),
        ))
    else:
        rows.sort(key=lambda row: (
            -_safe_int(row.get("total_trades")),
            str(row.get(key_name)),
        ))
    return rows


def build_grouped_analysis(trades: list[dict]) -> dict:
    metric_order = [
        "<20", "20-29.99", "30-39.99", "40-49.99", "50-59.99",
        "60-69.99", "70-79.99", "80+", "UNKNOWN",
    ]
    return {
        "by_opportunity_tier": _group_performance(
            trades,
            key_name="opportunity_tier",
            key_function=lambda t: str(t.get("opportunity_tier") or "UNKNOWN"),
            order=["ELITE", "PRIME", "WATCH", "OBSERVE", "MONITOR", "UNKNOWN"],
        ),
        "by_decision_score": _group_performance(
            trades,
            key_name="decision_score_bucket",
            key_function=lambda t: str(t.get("decision_score_bucket") or "UNKNOWN"),
            order=["<55", "55-59.99", "60-64.99", "65-69.99", "70-74.99", "75-79.99", "80+", "UNKNOWN"],
        ),
        "by_entry_price": _group_performance(
            trades,
            key_name="entry_price_bucket",
            key_function=lambda t: str(t.get("entry_price_bucket") or "UNKNOWN"),
            order=["<0.25", "0.25-0.39", "0.40-0.54", "0.55-0.69", "0.70-0.79", "0.80-0.91", "0.92+", "UNKNOWN"],
        ),
        "by_wallet_quality": _group_performance(
            trades,
            key_name="wallet_quality_bucket",
            key_function=lambda t: str(t.get("wallet_quality_bucket") or "UNKNOWN"),
            order=["<40", "40-49.99", "50-59.99", "60-69.99", "70-79.99", "80+", "UNKNOWN"],
        ),
        "by_convergence": _group_performance(
            trades,
            key_name="convergence_bucket",
            key_function=lambda t: str(t.get("convergence_bucket") or "UNKNOWN"),
            order=metric_order,
        ),
        "by_pressure": _group_performance(
            trades,
            key_name="pressure_bucket",
            key_function=lambda t: str(t.get("pressure_bucket") or "UNKNOWN"),
            order=metric_order,
        ),
        "by_market_category": _group_performance(
            trades,
            key_name="market_category",
            key_function=lambda t: str(t.get("market_category") or "OTHER"),
        ),
        "by_outcome": _group_performance(
            trades,
            key_name="outcome",
            key_function=lambda t: str(t.get("outcome") or "UNKNOWN").upper(),
        ),
        "by_close_reason": _group_performance(
            trades,
            key_name="close_reason",
            key_function=lambda t: str(t.get("close_reason") or "UNKNOWN").upper(),
        ),
        "by_open_hour_utc": _group_performance(
            trades,
            key_name="open_hour_utc",
            key_function=lambda t: (
                f"{datetime.fromtimestamp(_safe_int(t.get('opened_at')), tz=timezone.utc).hour:02d}:00"
                if _safe_int(t.get("opened_at")) > 0 else "UNKNOWN"
            ),
            order=[f"{hour:02d}:00" for hour in range(24)] + ["UNKNOWN"],
        ),
    }


def threshold_sweep(
    trades: list[dict],
    *,
    field: str,
    thresholds: Iterable[float],
    direction: str = "minimum",
    minimum_trades: int = 5,
) -> list[dict]:
    """Report historical performance under multiple minimum/maximum cutoffs."""
    normalized_direction = str(direction or "minimum").lower()
    if normalized_direction not in {"minimum", "maximum"}:
        raise ValueError("direction must be 'minimum' or 'maximum'.")

    results: list[dict] = []
    for threshold in thresholds:
        threshold_value = _safe_float(threshold)
        if normalized_direction == "minimum":
            selected = [
                t for t in trades
                if _safe_float(t.get(field)) >= threshold_value
            ]
        else:
            selected = [
                t for t in trades
                if _safe_float(t.get(field)) <= threshold_value
            ]

        results.append({
            "field": field,
            "direction": normalized_direction,
            "threshold": threshold_value,
            "eligible": len(selected) >= minimum_trades,
            "minimum_trades": minimum_trades,
            **_trade_statistics(selected),
        })

    results.sort(key=lambda row: (
        not bool(row.get("eligible")),
        -_safe_float(row.get("expectancy_dollars")),
        -_safe_float(row.get("profit_factor")),
        -_safe_int(row.get("total_trades")),
    ))
    return results


def build_threshold_analysis(trades: list[dict]) -> dict:
    return {
        "minimum_decision_score": threshold_sweep(
            trades, field="decision_score", thresholds=range(50, 86)
        ),
        "minimum_wallet_quality": threshold_sweep(
            trades, field="wallet_quality", thresholds=range(30, 86, 5)
        ),
        "minimum_convergence": threshold_sweep(
            trades, field="convergence_score", thresholds=range(20, 86, 5)
        ),
        "minimum_pressure": threshold_sweep(
            trades, field="pressure_score", thresholds=range(20, 86, 5)
        ),
        "maximum_entry_price": threshold_sweep(
            trades,
            field="entry_price",
            thresholds=[0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.92],
            direction="maximum",
        ),
    }


def get_research_summary(account_name: str = DEFAULT_ACCOUNT_NAME) -> dict:
    account = get_paper_account(account_name)
    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "account": None,
            "performance": {},
        }

    trades = load_closed_trades(account_name)
    open_positions = load_open_positions(account_name)
    performance = _trade_statistics(trades)
    open_unrealized_pnl = sum(
        _safe_float(p.get("unrealized_pnl")) for p in open_positions
    )
    open_exposure = sum(
        _safe_float(p.get("position_size")) for p in open_positions
    )

    return {
        "status": "ok",
        "account": {
            "id": account.get("id"),
            "account_name": account.get("account_name"),
            "starting_bankroll": _round(account.get("starting_bankroll")),
            "cash_balance": _round(account.get("cash_balance")),
            "reserved_balance": _round(account.get("reserved_balance")),
            "realized_pnl": _round(account.get("realized_pnl")),
            "total_equity": _round(account.get("total_equity")),
            "created_at": account.get("created_at"),
            "created_at_iso": _utc_iso(account.get("created_at")),
            "updated_at": account.get("updated_at"),
            "updated_at_iso": _utc_iso(account.get("updated_at")),
        },
        "performance": {
            **performance,
            "open_positions": len(open_positions),
            "open_exposure": _round(open_exposure),
            "open_unrealized_pnl": _round(open_unrealized_pnl),
            "account_return_pct": _percent(
                _safe_float(account.get("total_equity"))
                - _safe_float(account.get("starting_bankroll")),
                _safe_float(account.get("starting_bankroll")),
            ),
        },
        "data_window": {
            "first_trade_closed_at": trades[0].get("closed_at") if trades else None,
            "first_trade_closed_at_iso": trades[0].get("closed_at_iso") if trades else None,
            "last_trade_closed_at": trades[-1].get("closed_at") if trades else None,
            "last_trade_closed_at_iso": trades[-1].get("closed_at_iso") if trades else None,
        },
    }


def get_research_report(
    account_name: str = DEFAULT_ACCOUNT_NAME,
    *,
    include_trades: bool = False,
    include_thresholds: bool = True,
) -> dict:
    """Return the complete Phase 1 Research Lab dataset."""
    account = get_paper_account(account_name)
    if not account:
        return {
            "status": "error",
            "reason": "Paper account was not found.",
            "account": None,
            "summary": {},
            "grouped": {},
            "equity_curve": {},
            "streaks": {},
            "thresholds": {},
            "trades": [],
        }

    trades = load_closed_trades(account_name)
    summary = get_research_summary(account_name)
    report = {
        "status": "ok",
        "phase": "research-lab-phase-1",
        "account": summary.get("account"),
        "summary": summary.get("performance"),
        "data_window": summary.get("data_window"),
        "grouped": build_grouped_analysis(trades),
        "equity_curve": build_equity_curve(
            trades,
            starting_bankroll=_safe_float(account.get("starting_bankroll")),
        ),
        "streaks": calculate_streaks(trades),
        "thresholds": build_threshold_analysis(trades) if include_thresholds else {},
        "methodology": {
            "closed_trade_source": "paper_trades",
            "signal_feature_source": "paper_positions",
            "join_key": "paper_trades.position_id = paper_positions.id",
            "equity_curve_type": "realized close-order equity",
            "market_category_method": "keyword inference from market_slug",
            "sample_warning_below": MIN_RELIABLE_SAMPLE_SIZE,
            "read_only": True,
        },
    }
    if include_trades:
        report["trades"] = trades
    return report


def print_research_snapshot(account_name: str = DEFAULT_ACCOUNT_NAME) -> None:
    """Terminal smoke test for Phase 1."""
    report = get_research_report(
        account_name=account_name,
        include_trades=False,
        include_thresholds=False,
    )
    if report.get("status") != "ok":
        print(f"Research error: {report.get('reason')}")
        return

    summary = report.get("summary", {})
    equity = report.get("equity_curve", {})
    streaks = report.get("streaks", {})

    print("")
    print("=" * 68)
    print("NEXORA RESEARCH LAB — PHASE 1")
    print("=" * 68)
    print(f"Closed trades................. {summary.get('total_trades', 0)}")
    print(f"Wins / losses................ {summary.get('wins', 0)} / {summary.get('losses', 0)}")
    print(f"Win rate...................... {summary.get('win_rate', 0):.2f}%")
    print(f"Net realized P/L.............. ${summary.get('net_pnl', 0):.2f}")
    print(f"Profit factor................. {summary.get('profit_factor')}")
    print(f"Expectancy per trade.......... ${summary.get('expectancy_dollars', 0):.4f}")
    print(f"Return on staked capital...... {summary.get('return_on_staked_capital_pct', 0):.2f}%")
    print(f"Maximum drawdown.............. {equity.get('maximum_drawdown_pct', 0):.2f}%")
    print(f"Longest win streak............ {streaks.get('longest_win_streak', 0)}")
    print(f"Longest loss streak........... {streaks.get('longest_loss_streak', 0)}")
    print(f"Open positions................ {summary.get('open_positions', 0)}")
    print("=" * 68)


if __name__ == "__main__":
    print_research_snapshot()