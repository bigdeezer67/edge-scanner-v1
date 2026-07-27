from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services.evolution_history import get_evolution_history
from app.services.paper_strategy_settings import get_paper_strategy_history, get_paper_strategy_settings
from app.services.regime_detection import get_regime_dashboard
from core.database import get_connection, get_paper_account

REPORTS_PATH = Path("app/data/research_scientist_reports.json")
TIMELINE_PATH = Path("app/data/research_scientist_timeline.json")
MAX_REPORTS = 180
MAX_TIMELINE = 500


def _f(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _fetch_trades(limit: int = 1500) -> list[dict[str, Any]]:
    try:
        account = get_paper_account("Nexora Paper")
    except Exception:
        return []
    if not account:
        return []
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT t.*, p.opportunity_tier, p.decision_score, p.entry_value,
                   p.wallet_quality, p.convergence_score, p.pressure_score,
                   p.regime_key, p.regime_label, p.regime_confidence
            FROM paper_trades t
            LEFT JOIN paper_positions p ON p.id = t.position_id
            WHERE t.account_id = ?
            ORDER BY t.closed_at DESC
            LIMIT ?
            """,
            (int(account["id"]), max(25, min(int(limit), 10000))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0, "profit_factor": 0.0,
                "net_pnl": 0.0, "average_pnl": 0.0, "max_drawdown": 0.0, "expectancy": 0.0}
    pnls = [_f(r.get("realized_pnl")) for r in rows]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for pnl in reversed(pnls):
        equity += pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": len(rows), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(rows) * 100, 2),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else (9.999 if gross_win > 0 else 0.0),
        "net_pnl": round(sum(pnls), 2), "average_pnl": round(sum(pnls) / len(rows), 3),
        "max_drawdown": round(max_dd, 2), "expectancy": round(sum(pnls) / len(rows), 3),
    }


def _compare_recent(rows: list[dict[str, Any]], size: int) -> dict[str, Any]:
    current = rows[:size]
    previous = rows[size:size * 2]
    cm, pm = _metrics(current), _metrics(previous)
    return {
        "window": size, "current": cm, "previous": pm,
        "pf_change": round(cm["profit_factor"] - pm["profit_factor"], 3),
        "pnl_change": round(cm["net_pnl"] - pm["net_pnl"], 2),
        "win_rate_change": round(cm["win_rate"] - pm["win_rate"], 2),
        "drawdown_change": round(cm["max_drawdown"] - pm["max_drawdown"], 2),
        "enough_data": len(current) >= max(20, int(size * .7)) and len(previous) >= max(20, int(size * .7)),
    }


def _drift(rows: list[dict[str, Any]]) -> dict[str, Any]:
    windows = [_compare_recent(rows, n) for n in (50, 100, 250)]
    usable = [w for w in windows if w["enough_data"]]
    negative = [w for w in usable if w["pf_change"] <= -0.18 or (w["pnl_change"] < 0 and w["win_rate_change"] <= -4)]
    severe = [w for w in usable if w["pf_change"] <= -0.35 and w["pnl_change"] < 0]
    confidence = min(98.0, 45.0 + len(negative) * 18.0 + len(severe) * 12.0)
    detected = len(negative) >= 2 or bool(severe)
    if not usable:
        status, label, confidence = "insufficient_data", "INSUFFICIENT DATA", 30.0
    elif detected:
        status, label = "drift_detected", "DRIFT DETECTED"
    elif negative:
        status, label = "watch", "WATCH"
    else:
        status, label, confidence = "healthy", "STABLE", max(70.0, 92.0 - len(negative) * 12.0)
    cause = "No material deterioration found."
    if detected:
        cause = "Recent profit factor and/or expectancy weakened across multiple forward windows."
    elif negative:
        cause = "One recent window is weaker, but confirmation is incomplete."
    return {"status": status, "label": label, "detected": detected, "confidence": round(confidence, 1),
            "likely_cause": cause, "windows": windows}


def _factor_analysis(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    factors = [
        ("decision_score", "Decision score"), ("wallet_quality", "Wallet quality"),
        ("convergence_score", "Convergence"), ("pressure_score", "Pressure"),
        ("entry_value", "Entry value"),
    ]
    output = []
    for key, label in factors:
        valid = [r for r in rows if r.get(key) is not None]
        if len(valid) < 30:
            continue
        values = sorted(_f(r.get(key)) for r in valid)
        median = values[len(values)//2]
        high = [r for r in valid if _f(r.get(key)) >= median]
        low = [r for r in valid if _f(r.get(key)) < median]
        hm, lm = _metrics(high), _metrics(low)
        edge = round(hm["profit_factor"] - lm["profit_factor"], 3)
        output.append({"key": key, "label": label, "split": round(median, 2), "high": hm, "low": lm,
                       "edge": edge, "direction": "higher" if edge >= 0 else "lower"})
    return sorted(output, key=lambda x: abs(x["edge"]), reverse=True)


def _regime_intelligence(regime: dict[str, Any]) -> dict[str, Any]:
    current = regime.get("current_regime") or {}
    label = current.get("label") or "Unknown"
    confidence = _f(current.get("confidence"))
    reasons = current.get("reasons") or []
    if not reasons:
        performance = regime.get("performance") or []
        reasons = [f"{item.get('label')}: {item.get('metrics', {}).get('trades', 0)} recent trades" for item in performance[:3]]
    explanation = f"Nexora currently classifies conditions as {label}."
    return {"label": label, "key": current.get("key"), "confidence": round(confidence, 1),
            "explanation": explanation, "reasons": reasons[:5]}


def _challenger_analysis(active: dict[str, Any]) -> dict[str, Any]:
    history = get_evolution_history(limit=10)
    candidates = []
    for run in history:
        for profile in run.get("profiles") or []:
            vm = profile.get("validation_metrics") or {}
            gate = profile.get("validation") or {}
            candidates.append({"run_id": run.get("run_id"), "created_at": run.get("created_at"),
                               "profile": profile.get("label") or profile.get("key"), "settings": profile.get("settings") or {},
                               "metrics": vm, "validation": gate})
    if not candidates:
        return {"status": "none", "message": "No evolved challenger history is available yet."}
    candidates.sort(key=lambda c: (bool(c["validation"].get("passed")), _f(c["validation"].get("validation_score")),
                                   _f(c["metrics"].get("profit_factor"))), reverse=True)
    best = candidates[0]
    trades = int(_f(best["metrics"].get("trades")))
    passed = bool(best["validation"].get("passed"))
    another = max(0, 100 - trades)
    recommendation = ("Evidence is sufficient for manual consideration." if passed and trades >= 100
                      else f"Continue paper validation; approximately {another} more unseen trades are recommended.")
    return {"status": "ready" if passed else "testing", "best": best, "recommendation": recommendation,
            "active_version": active.get("version")}


def _recommendation(drift: dict[str, Any], overall: dict[str, Any], challenger: dict[str, Any], factors: list[dict[str, Any]]) -> dict[str, Any]:
    if drift.get("detected"):
        action = "PAUSE STRATEGY CHANGES"
        text = "Strategy drift is confirmed. Keep trading paper-only and investigate regime and factor changes before applying a challenger."
        confidence = drift.get("confidence", 70)
    elif overall["trades"] < 100:
        action = "CONTINUE FORWARD TEST"
        text = "The active DNA does not yet have enough closed paper trades for a high-confidence change."
        confidence = 65.0
    elif challenger.get("status") == "ready":
        action = "REVIEW CHALLENGER"
        text = "A validated challenger has enough unseen trades for manual review. Nexora has not applied it."
        confidence = min(95.0, _f((challenger.get("best") or {}).get("validation", {}).get("validation_score"), 75))
    else:
        action = "CONTINUE ACTIVE DNA"
        text = "The active strategy remains suitable for continued forward testing. No automatic change is recommended."
        confidence = 82.0 if overall["profit_factor"] >= 1 else 68.0
    if factors:
        top = factors[0]
        text += f" The strongest current factor separation is {top['label']} ({top['direction']} values show a {abs(top['edge']):.2f} PF difference)."
    return {"action": action, "text": text, "confidence": round(confidence, 1), "manual_approval_required": True}


def _timeline_event(event_type: str, title: str, detail: str, confidence: float | None = None) -> None:
    items = _read_json(TIMELINE_PATH, [])
    fingerprint = f"{event_type}:{title}:{datetime.now(timezone.utc).date().isoformat()}"
    if any(i.get("fingerprint") == fingerprint for i in items[:30]):
        return
    items.insert(0, {"id": f"evt-{int(time.time()*1000)}", "timestamp": int(time.time()), "type": event_type,
                     "title": title, "detail": detail, "confidence": confidence, "fingerprint": fingerprint})
    _write_json(TIMELINE_PATH, items[:MAX_TIMELINE])


def generate_research_report(limit: int = 1500, save: bool = True) -> dict[str, Any]:
    rows = _fetch_trades(limit)
    active = get_paper_strategy_settings()
    try:
        regime = get_regime_dashboard(limit=min(limit, 5000))
    except Exception as exc:
        regime = {"status": "error", "message": str(exc)}
    overall = _metrics(rows)
    recent_50 = _metrics(rows[:50])
    recent_100 = _metrics(rows[:100])
    drift = _drift(rows)
    factors = _factor_analysis(rows[:500])
    regime_ai = _regime_intelligence(regime if isinstance(regime, dict) else {})
    challenger = _challenger_analysis(active)
    recommendation = _recommendation(drift, overall, challenger, factors)
    strongest = factors[0] if factors else None
    weakest = factors[-1] if factors else None
    report = {
        "status": "ok" if rows else "empty", "report_id": f"rs-{int(time.time())}", "generated_at": int(time.time()),
        "generated_date": datetime.now(timezone.utc).date().isoformat(), "mode": "research_only",
        "paper_only": True, "automation_permissions": {"execute_trades": False, "apply_dna": False,
        "change_thresholds": False, "modify_runtime": False}, "active_strategy": active,
        "summary": {"overall": overall, "recent_50": recent_50, "recent_100": recent_100,
                    "strongest_factor": strongest, "weakest_factor": weakest},
        "drift": drift, "regime": regime_ai, "challenger": challenger, "factor_analysis": factors,
        "recommendation": recommendation,
        "narrative": f"Nexora reviewed {overall['trades']} closed paper trades. The active sample has a {overall['profit_factor']:.3f} profit factor and ${overall['net_pnl']:.2f} net P/L. {recommendation['text']}",
    }
    if save:
        reports = _read_json(REPORTS_PATH, [])
        reports = [r for r in reports if r.get("generated_date") != report["generated_date"]]
        reports.insert(0, report)
        _write_json(REPORTS_PATH, reports[:MAX_REPORTS])
        _timeline_event("report", "Daily research report generated", report["narrative"], recommendation["confidence"])
        if drift.get("detected"):
            _timeline_event("drift", "Strategy drift detected", drift["likely_cause"], drift["confidence"])
        if challenger.get("status") == "ready":
            _timeline_event("challenger", "Validated challenger ready", challenger["recommendation"],
                            _f((challenger.get("best") or {}).get("validation", {}).get("validation_score")))
    return report


def get_research_scientist_dashboard(limit: int = 1500) -> dict[str, Any]:
    report = generate_research_report(limit=limit, save=True)
    return {"status": report.get("status"), "report": report,
            "reports": _read_json(REPORTS_PATH, [])[:30], "timeline": _read_json(TIMELINE_PATH, [])[:100],
            "strategy_history": get_paper_strategy_history(limit=20)}


def explain_decision(features: dict[str, Any], limit: int = 1000) -> dict[str, Any]:
    rows = _fetch_trades(limit)
    targets = {"decision_score": _f(features.get("decision_score")), "wallet_quality": _f(features.get("wallet_quality")),
               "convergence_score": _f(features.get("convergence_score")), "pressure_score": _f(features.get("pressure_score")),
               "entry_price": _f(features.get("entry_price"), .5)}
    scored = []
    scales = {"decision_score": 12, "wallet_quality": 20, "convergence_score": 20, "pressure_score": 20, "entry_price": .18}
    for row in rows:
        distance = sum(abs(_f(row.get(k)) - v) / scales[k] for k, v in targets.items())
        scored.append((distance, row))
    matches = [r for _, r in sorted(scored, key=lambda x: x[0])[:min(200, len(scored))] if _ < 3.2]
    metrics = _metrics(matches)
    confidence = min(95.0, 35 + len(matches) * .35 + max(0, metrics["profit_factor"] - 1) * 20)
    return {"status": "ok", "mode": "research_only", "features": targets, "historical_matches": len(matches),
            "expected_win_rate": metrics["win_rate"], "expected_profit_factor": metrics["profit_factor"],
            "expected_pnl": metrics["average_pnl"], "confidence": round(confidence, 1),
            "explanation": [f"Found {len(matches)} historically similar closed paper trades.",
                            f"Similar trades won {metrics['win_rate']:.1f}% with PF {metrics['profit_factor']:.2f}.",
                            "This explanation is observational and cannot place or modify trades."]}
