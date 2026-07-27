from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from core.database import db_stats
from app.services.market_cache import CACHE
from app.services.startup import startup_event, shutdown_event
from app.services.runtime_manager import runtime_manager

from app.routers.dashboard import router as dashboard_router
from app.routers.markets import router as markets_router
from app.routers.wallets import router as wallets_router
from app.routers.intelligence import router as intelligence_router
from app.routers.system import router as system_router
from app.routers.research import router as research_router
from app.routers.research_lab import router as research_lab_router
from app.routers.market_intelligence import router as market_intelligence_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    await startup_event()
    try:
        yield
    finally:
        await shutdown_event()


app = FastAPI(
    title="Nexora",
    version="2.2",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(dashboard_router)
app.include_router(markets_router)
app.include_router(wallets_router)
app.include_router(intelligence_router)
app.include_router(system_router)
app.include_router(research_router)
app.include_router(research_lab_router)
app.include_router(market_intelligence_router)


@app.get("/health")
def health():
    runtime = runtime_manager.get_runtime_status()
    return {
        "status": "ok" if runtime["status"] == "ok" else "degraded",
        "app": "Nexora",
        "version": "2.2",
        "markets_loaded": len(CACHE["markets"]),
        "last_updated": CACHE["last_updated"],
        "error": CACHE["error"],
        "runtime": runtime,
        "db": db_stats(),
    }
