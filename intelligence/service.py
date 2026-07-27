from __future__ import annotations
import threading, time
from typing import Any
from intelligence.repository import init_intelligence_schema, record_run, fetch_dicts, scalar
from intelligence.feature_extractor import extract_pending
from intelligence.segment_analyzer import rebuild_segments
from intelligence.alpha_discovery import discover
from intelligence.expectancy_engine import estimate

class MarketIntelligenceService:
    def __init__(self): self._lock=threading.Lock()
    def initialize(self): init_intelligence_schema()
    def run_cycle(self, *, backfill_limit=1000) -> dict[str,Any]:
        if not self._lock.acquire(blocking=False): return {"status":"busy","processed":0}
        started=int(time.time())
        try:
            self.initialize(); extracted=extract_pending(backfill_limit); segments=rebuild_segments(); candidates=discover()
            result={"status":"ok","extracted":extracted,"segments":segments,"candidates":candidates,"timestamp":int(time.time())}
            record_run("cycle","SUCCESS",extracted=extracted,segments=segments,candidates=candidates,details=result,started_at=started)
            return result
        except Exception as exc:
            record_run("cycle","FAILED",error=str(exc),started_at=started); raise
        finally: self._lock.release()
    def summary(self):
        self.initialize()
        return {"features":scalar("SELECT COUNT(*) FROM intelligence_trade_features"),"segments":scalar("SELECT COUNT(*) FROM intelligence_segments"),
                "alpha_candidates":scalar("SELECT COUNT(*) FROM intelligence_alpha_candidates"),"last_run":(fetch_dicts("SELECT * FROM intelligence_runs ORDER BY id DESC LIMIT 1") or [None])[0],
                "top_segments":fetch_dicts("SELECT * FROM intelligence_segments WHERE sample_size>=3 ORDER BY expectancy_pct DESC, sample_size DESC LIMIT 10"),
                "worst_segments":fetch_dicts("SELECT * FROM intelligence_segments WHERE sample_size>=3 ORDER BY expectancy_pct ASC, sample_size DESC LIMIT 5"),
                "candidates":fetch_dicts("SELECT * FROM intelligence_alpha_candidates ORDER BY score DESC LIMIT 10")}
    def expectancy(self, context): return estimate(context)

market_intelligence_service=MarketIntelligenceService()
