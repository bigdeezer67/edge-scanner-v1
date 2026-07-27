from core.collector import save_markets, save_trades
from analysis.outcomes import save_resolved_markets
from analysis.wallet_score import update_wallet_scores
from analysis.wallet_stats import update_wallet_stats
from app.services.runtime_manager import runtime_manager


def _market_collector_job():
    result = save_markets(limit=50)
    print(f"market collector tick: {result}")
    return result


def _trade_collector_job():
    result = save_trades(limit=100)
    print(f"trade collector tick: {result}")
    return result


def _outcome_collector_job():
    result = save_resolved_markets(limit=100)
    print(f"outcome collector tick: {result}")
    return result


def _wallet_intelligence_job():
    stats_result = update_wallet_stats()
    score_result = update_wallet_scores()
    result = {
        "wallet_stats": stats_result,
        "wallet_scores": score_result,
    }
    print(f"wallet stats tick: {stats_result}")
    print(f"wallet score tick: {score_result}")
    return result


def register_background_jobs() -> None:
    runtime_manager.register_job(
        name="market_collector",
        callable=_market_collector_job,
        interval_seconds=60,
        initial_delay_seconds=5,
        run_in_thread=True,
        metadata={"category": "collector"},
    )
    runtime_manager.register_job(
        name="trade_collector",
        callable=_trade_collector_job,
        interval_seconds=30,
        initial_delay_seconds=10,
        run_in_thread=True,
        metadata={"category": "collector"},
    )
    runtime_manager.register_job(
        name="outcome_collector",
        callable=_outcome_collector_job,
        interval_seconds=300,
        initial_delay_seconds=20,
        run_in_thread=True,
        metadata={"category": "collector"},
    )
    runtime_manager.register_job(
        name="wallet_intelligence",
        callable=_wallet_intelligence_job,
        interval_seconds=120,
        initial_delay_seconds=35,
        run_in_thread=True,
        metadata={"category": "intelligence"},
    )
