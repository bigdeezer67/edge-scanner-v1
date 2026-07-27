from intelligence.service import market_intelligence_service
from app.services.runtime_manager import runtime_manager


def intelligence_tick():
    result=market_intelligence_service.run_cycle(backfill_limit=250)
    print(f"market intelligence tick: {result}")
    return result


def register_intelligence_scheduler() -> None:
    runtime_manager.register_job(name="market_intelligence", callable=intelligence_tick, interval_seconds=300,
        initial_delay_seconds=45, run_in_thread=True, stale_after_seconds=1200,
        metadata={"category":"intelligence","description":"Extracts trade features and rebuilds expectancy segments"})
