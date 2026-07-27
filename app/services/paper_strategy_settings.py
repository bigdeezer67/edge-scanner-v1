from __future__ import annotations

import json
import os
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

SETTINGS_PATH = Path(
    os.getenv(
        "NEXORA_PAPER_STRATEGY_PATH",
        "app/data/paper_strategy_settings.json",
    )
)

_LOCK = threading.RLock()

DEFAULT_SETTINGS: dict[str, Any] = {
    "version": 1,
    "paper_only": True,
    "live_trading_enabled": False,
    "minimum_decision_score": 52.0,
    "minimum_wallet_quality": 0.0,
    "minimum_convergence": 0.0,
    "minimum_pressure": 0.0,
    "minimum_opportunity_tier": "WATCH",
    "maximum_entry_price": 0.92,
    "minimum_execution_readiness": 20.0,
    "maximum_open_positions": 10,
    "maximum_market_exposure_pct": 15.0,
    "maximum_total_exposure_pct": 40.0,
    "updated_at": None,
    "updated_by": "defaults",
    "optimizer_run_id": None,
}

BOUNDS = {
    "minimum_decision_score": (0.0, 100.0),
    "minimum_wallet_quality": (0.0, 100.0),
    "minimum_convergence": (0.0, 100.0),
    "minimum_pressure": (0.0, 100.0),
    "maximum_entry_price": (0.30, 0.99),
    "minimum_execution_readiness": (0.0, 100.0),
    "maximum_open_positions": (1, 100),
    "maximum_market_exposure_pct": (1.0, 100.0),
    "maximum_total_exposure_pct": (1.0, 100.0),
}


def _coerce_number(key: str, value: Any) -> float | int:
    low, high = BOUNDS[key]
    number = float(value)
    number = max(float(low), min(float(high), number))
    if key == "maximum_open_positions":
        return int(round(number))
    return round(number, 4)


def _normalize(raw: dict[str, Any] | None) -> dict[str, Any]:
    settings = deepcopy(DEFAULT_SETTINGS)
    raw = raw if isinstance(raw, dict) else {}

    for key in BOUNDS:
        if key in raw:
            try:
                settings[key] = _coerce_number(key, raw[key])
            except (TypeError, ValueError):
                pass

    tier = str(raw.get("minimum_opportunity_tier") or settings.get("minimum_opportunity_tier") or "WATCH").upper()
    settings["minimum_opportunity_tier"] = tier if tier in {"WATCH", "PRIME", "ELITE"} else "WATCH"

    settings["version"] = max(1, int(raw.get("version") or 1))
    settings["paper_only"] = True
    settings["live_trading_enabled"] = False
    settings["updated_at"] = raw.get("updated_at")
    settings["updated_by"] = str(raw.get("updated_by") or "defaults")
    settings["optimizer_run_id"] = raw.get("optimizer_run_id")
    return settings


def _read_document() -> dict[str, Any]:
    if not SETTINGS_PATH.exists():
        return {"current": deepcopy(DEFAULT_SETTINGS), "history": []}

    try:
        payload = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"current": deepcopy(DEFAULT_SETTINGS), "history": []}

    if not isinstance(payload, dict):
        return {"current": deepcopy(DEFAULT_SETTINGS), "history": []}

    history = payload.get("history")
    return {
        "current": _normalize(payload.get("current")),
        "history": history if isinstance(history, list) else [],
    }


def _write_document(document: dict[str, Any]) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(document, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(SETTINGS_PATH)


def get_paper_strategy_settings() -> dict[str, Any]:
    with _LOCK:
        document = _read_document()
        return deepcopy(_normalize(document.get("current")))


def get_paper_strategy_history(limit: int = 20) -> list[dict[str, Any]]:
    safe_limit = max(1, min(int(limit), 100))
    with _LOCK:
        history = _read_document().get("history", [])
        return deepcopy(history[-safe_limit:][::-1])


def apply_paper_strategy_settings(
    updates: dict[str, Any],
    *,
    updated_by: str = "optimizer",
    optimizer_run_id: str | None = None,
) -> dict[str, Any]:
    with _LOCK:
        document = _read_document()
        previous = _normalize(document.get("current"))
        merged = dict(previous)

        for key in BOUNDS:
            if key in updates:
                merged[key] = _coerce_number(key, updates[key])

        if "minimum_opportunity_tier" in updates:
            tier = str(updates["minimum_opportunity_tier"]).upper()
            if tier in {"WATCH", "PRIME", "ELITE"}:
                merged["minimum_opportunity_tier"] = tier

        merged["version"] = int(previous.get("version") or 1) + 1
        merged["paper_only"] = True
        merged["live_trading_enabled"] = False
        merged["updated_at"] = int(time.time())
        merged["updated_by"] = str(updated_by or "optimizer")
        merged["optimizer_run_id"] = optimizer_run_id
        merged = _normalize(merged)

        history = document.get("history", [])
        history.append(
            {
                "changed_at": merged["updated_at"],
                "changed_by": merged["updated_by"],
                "optimizer_run_id": optimizer_run_id,
                "previous": previous,
                "applied": merged,
            }
        )

        document = {"current": merged, "history": history[-100:]}
        _write_document(document)
        return deepcopy(merged)


def rollback_paper_strategy_settings() -> dict[str, Any]:
    with _LOCK:
        document = _read_document()
        history = document.get("history", [])
        if not history:
            return _normalize(document.get("current"))

        last = history.pop()
        restored = _normalize(last.get("previous"))
        restored["version"] = int(
            _normalize(document.get("current")).get("version") or 1
        ) + 1
        restored["updated_at"] = int(time.time())
        restored["updated_by"] = "rollback"
        restored["optimizer_run_id"] = None

        history.append(
            {
                "changed_at": restored["updated_at"],
                "changed_by": "rollback",
                "optimizer_run_id": None,
                "previous": _normalize(document.get("current")),
                "applied": restored,
            }
        )
        _write_document({"current": restored, "history": history[-100:]})
        return deepcopy(restored)
