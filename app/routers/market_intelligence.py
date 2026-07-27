from __future__ import annotations
from fastapi import APIRouter, Request, Query
from fastapi.templating import Jinja2Templates
from intelligence.service import market_intelligence_service
from intelligence.repository import fetch_dicts

router=APIRouter(); templates=Jinja2Templates(directory="app/templates")

@router.get("/intelligence/market")
def page(request: Request):
    return templates.TemplateResponse("market_intelligence.html", {"request":request})

@router.get("/api/intelligence/summary")
def summary(): return market_intelligence_service.summary()

@router.get("/api/intelligence/segments")
def segments(segment_type: str|None=None, limit:int=Query(100,ge=1,le=500)):
    if segment_type:
        return {"segments":fetch_dicts("SELECT * FROM intelligence_segments WHERE segment_type=? ORDER BY expectancy_pct DESC LIMIT ?",(segment_type,limit))}
    return {"segments":fetch_dicts("SELECT * FROM intelligence_segments ORDER BY expectancy_pct DESC LIMIT ?",(limit,))}

@router.get("/api/intelligence/trades")
def trades(limit:int=Query(100,ge=1,le=500)):
    return {"trades":fetch_dicts("SELECT * FROM intelligence_trade_features ORDER BY closed_at DESC LIMIT ?",(limit,))}

@router.post("/api/intelligence/run")
def run_cycle(): return market_intelligence_service.run_cycle(backfill_limit=5000)

@router.post("/api/intelligence/expectancy")
def expectancy(context: dict): return market_intelligence_service.expectancy(context)
