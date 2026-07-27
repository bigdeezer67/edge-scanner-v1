from __future__ import annotations

import hashlib
import json
import math
import statistics
import time
from collections import defaultdict
from typing import Any, Callable

from core.database import get_connection


def _wilson(wins: int, n: int, z=1.96) -> tuple[float,float]:
    if n <= 0: return 0.0, 0.0
    p=wins/n; d=1+z*z/n; c=(p+z*z/(2*n))/d; m=z*math.sqrt((p*(1-p)+z*z/(4*n))/n)/d
    return max(0,c-m)*100, min(1,c+m)*100


def _max_drawdown(pnls: list[float]) -> float:
    equity=peak=draw=0.0
    for pnl in pnls:
        equity += pnl; peak=max(peak,equity); draw=max(draw,peak-equity)
    return draw


def _grade(n: int, low: float) -> str:
    if n >= 100 and low >= 55: return "HIGH"
    if n >= 40 and low >= 50: return "MEDIUM"
    if n >= 15: return "LOW"
    return "EXPERIMENTAL"


def _bucket(value: float, cuts: list[tuple[float,str]]) -> str:
    for ceiling,label in cuts:
        if value < ceiling: return label
    return cuts[-1][1]


def _definitions() -> list[tuple[str, Callable[[dict],str]]]:
    return [
        ("category", lambda r: r.get("market_category") or "other"),
        ("timeframe", lambda r: r.get("market_timeframe") or "unknown"),
        ("tier", lambda r: r.get("opportunity_tier") or "unknown"),
        ("regime", lambda r: r.get("regime") or "unknown"),
        ("hour_utc", lambda r: f"{int(r.get('opened_hour_utc') or 0):02d}:00 UTC"),
        ("weekday", lambda r: ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"][int(r.get("opened_weekday") or 0)%7]),
        ("decision_band", lambda r: _bucket(float(r.get("decision_score") or 0), [(60,"<60"),(70,"60-69"),(80,"70-79"),(90,"80-89"),(999,"90+")])),
        ("convergence_band", lambda r: _bucket(float(r.get("convergence_score") or 0), [(50,"<50"),(65,"50-64"),(80,"65-79"),(999,"80+")])),
        ("wallet_quality_band", lambda r: _bucket(float(r.get("wallet_quality") or 0), [(50,"<50"),(65,"50-64"),(80,"65-79"),(999,"80+")])),
        ("entry_band", lambda r: _bucket(float(r.get("entry_price") or 0), [(.35,"<0.35"),(.55,"0.35-0.54"),(.75,"0.55-0.74"),(.9,"0.75-0.89"),(999,"0.90+")])),
        ("category_timeframe", lambda r: f"{r.get('market_category') or 'other'} · {r.get('market_timeframe') or 'unknown'}"),
        ("category_tier", lambda r: f"{r.get('market_category') or 'other'} · {r.get('opportunity_tier') or 'unknown'}"),
    ]


def rebuild_segments(minimum_sample: int = 3) -> int:
    conn=get_connection()
    try:
        rows=[dict(r) for r in conn.execute("SELECT * FROM intelligence_trade_features ORDER BY closed_at")]
        groups: dict[tuple[str,str],list[dict]] = defaultdict(list)
        for r in rows:
            for kind, fn in _definitions(): groups[(kind,str(fn(r)))].append(r)
        conn.execute("DELETE FROM intelligence_segments")
        count=0; now=int(time.time())
        for (kind,label), items in groups.items():
            if len(items)<minimum_sample: continue
            rois=[float(x.get("roi_pct") or 0) for x in items]; pnls=[float(x.get("realized_pnl") or 0) for x in items]
            wins=sum(1 for x in items if float(x.get("realized_pnl") or 0)>0); losses=sum(1 for x in items if float(x.get("realized_pnl") or 0)<0)
            low,high=_wilson(wins,len(items)); positives=sum(x for x in pnls if x>0); negatives=abs(sum(x for x in pnls if x<0))
            key=hashlib.sha256(f"{kind}:{label}".encode()).hexdigest()[:24]
            conn.execute("""INSERT INTO intelligence_segments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(
                key,kind,label,json.dumps({kind:label}),len(items),wins,losses,wins/len(items)*100,
                statistics.fmean(rois),statistics.median(rois),statistics.fmean(rois),sum(pnls),
                positives/negatives if negatives else None,_max_drawdown(pnls),low,high,_grade(len(items),low),
                min(x.get("closed_at") or 0 for x in items),max(x.get("closed_at") or 0 for x in items),now))
            count+=1
        conn.commit(); return count
    finally: conn.close()
