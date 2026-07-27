from core.database import init_db
from app.services.market_cache import refresh_markets
from app.services.runtime_manager import runtime_manager
from app.services.scheduler import register_background_jobs
from app.services.signal_scheduler import register_signal_scheduler
from app.services.paper_trading_scheduler import register_paper_trading_scheduler
from app.services.intelligence_scheduler import register_intelligence_scheduler
from intelligence.service import market_intelligence_service


_jobs_registered = False


def _register_runtime_jobs_once() -> None:
    global _jobs_registered
    if _jobs_registered:
        return
    register_background_jobs()
    register_signal_scheduler()
    register_paper_trading_scheduler()
    register_intelligence_scheduler()
    _jobs_registered = True


async def startup_event() -> None:
    init_db()
    market_intelligence_service.initialize()
    refresh_markets()
    _register_runtime_jobs_once()
    await runtime_manager.start()


async def shutdown_event() -> None:
    await runtime_manager.stop()
