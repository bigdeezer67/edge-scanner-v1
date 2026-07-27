from __future__ import annotations
import json, math, time
from core.database import get_connection


def discover(min_sample: int = 10) -> int:
    conn=get_connection()
    try:
        rows=[dict(r) for r in conn.execute("""SELECT * FROM intelligence_segments
            WHERE sample_size>=? AND expectancy_pct>0 AND win_rate>50 ORDER BY expectancy_pct DESC""",(min_sample,))]
        now=int(time.time()); count=0
        active=set()
        for r in rows[:100]:
            score=(r["expectancy_pct"]*0.45)+(max(0,r["win_rate"]-50)*0.25)+(min(100,math.log10(r["sample_size"]+1)*40)*0.2)+(10 if r["confidence_grade"] in {"HIGH","MEDIUM"} else 0)
            status="VALIDATED" if r["confidence_grade"]=="HIGH" else "PROMISING" if r["confidence_grade"]=="MEDIUM" else "EXPERIMENTAL"
            thesis=f"{r['segment_label']} has produced {r['expectancy_pct']:.2f}% average ROI across {r['sample_size']} closed paper trades with a {r['win_rate']:.1f}% win rate."
            evidence={k:r[k] for k in ("segment_type","segment_label","sample_size","win_rate","expectancy_pct","profit_factor","confidence_low","confidence_high")}
            conn.execute("""INSERT INTO intelligence_alpha_candidates
                (segment_key,title,thesis,status,sample_size,win_rate,expectancy_pct,confidence_grade,score,evidence_json,discovered_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(segment_key) DO UPDATE SET title=excluded.title,thesis=excluded.thesis,status=excluded.status,
                sample_size=excluded.sample_size,win_rate=excluded.win_rate,expectancy_pct=excluded.expectancy_pct,confidence_grade=excluded.confidence_grade,
                score=excluded.score,evidence_json=excluded.evidence_json,updated_at=excluded.updated_at""",
                (r["segment_key"],r["segment_label"],thesis,status,r["sample_size"],r["win_rate"],r["expectancy_pct"],r["confidence_grade"],score,json.dumps(evidence),now,now))
            active.add(r["segment_key"]); count+=1
        if active:
            marks=','.join('?'*len(active)); conn.execute(f"DELETE FROM intelligence_alpha_candidates WHERE segment_key NOT IN ({marks})",tuple(active))
        else: conn.execute("DELETE FROM intelligence_alpha_candidates")
        conn.commit(); return count
    finally: conn.close()
