from __future__ import annotations
from typing import Any
from core.database import get_connection
from intelligence.feature_extractor import infer_category, infer_timeframe


def estimate(context: dict[str, Any]) -> dict[str, Any]:
    category=context.get("market_category") or infer_category(context.get("market_slug", ""), context.get("market_question", ""))
    timeframe=context.get("market_timeframe") or infer_timeframe(context.get("market_slug", ""))
    candidates=[("category_timeframe",f"{category} · {timeframe}"),("category",category),("timeframe",timeframe)]
    conn=get_connection(read_only=True)
    try:
        found=[]
        for kind,label in candidates:
            row=conn.execute("SELECT * FROM intelligence_segments WHERE segment_type=? AND segment_label=?",(kind,label)).fetchone()
            if row: found.append(dict(row))
        if not found:
            return {"status":"INSUFFICIENT_DATA","sample_size":0,"expectancy_pct":0,"win_rate":0,"confidence_grade":"EXPERIMENTAL","matched_segments":[]}
        weighted=sum(x["expectancy_pct"]*x["sample_size"] for x in found)/sum(x["sample_size"] for x in found)
        return {"status":"READY" if max(x["sample_size"] for x in found)>=15 else "EXPERIMENTAL","sample_size":max(x["sample_size"] for x in found),
                "expectancy_pct":round(weighted,3),"win_rate":round(sum(x["win_rate"]*x["sample_size"] for x in found)/sum(x["sample_size"] for x in found),3),
                "confidence_grade":max(found,key=lambda x:x["sample_size"])["confidence_grade"],"matched_segments":found}
    finally: conn.close()
