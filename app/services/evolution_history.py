from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

HISTORY_PATH = Path("app/data/dna_evolution_history.json")
MAX_RUNS = 30


def _read() -> list[dict[str, Any]]:
    try:
        payload = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        return payload if isinstance(payload, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def get_evolution_history(limit: int = 10) -> list[dict[str, Any]]:
    return _read()[: max(1, min(int(limit), MAX_RUNS))]


def save_evolution_run(result: dict[str, Any]) -> None:
    if result.get("status") != "ok":
        return
    profiles = result.get("profiles") or []
    summary = {
        "run_id": result.get("run_id"),
        "created_at": int(time.time()),
        "sample": result.get("sample"),
        "search": result.get("search"),
        "duration_ms": result.get("duration_ms"),
        "profiles": [
            {
                "key": profile.get("key"),
                "label": profile.get("label"),
                "settings": profile.get("settings"),
                "validation_metrics": profile.get("validation_metrics"),
                "validation": {
                    "label": (profile.get("validation") or {}).get("label"),
                    "passed": (profile.get("validation") or {}).get("passed"),
                    "validation_score": (profile.get("validation") or {}).get("validation_score"),
                    "generalization_score": (profile.get("validation") or {}).get("generalization_score"),
                },
            }
            for profile in profiles
        ],
    }
    history = [summary] + [item for item in _read() if item.get("run_id") != summary["run_id"]]
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = HISTORY_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(history[:MAX_RUNS], indent=2, sort_keys=True), encoding="utf-8")
    temp.replace(HISTORY_PATH)
