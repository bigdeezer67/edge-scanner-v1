from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any


_DEFAULT_PATH = Path(
    os.getenv(
        "NEXORA_RUNTIME_AUDIT_PATH",
        "app/data/runtime_audit.jsonl",
    )
)
_LOCK = threading.Lock()


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return repr(value)


def write_runtime_audit(
    event: str,
    *,
    job_name: str | None = None,
    severity: str = "INFO",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one durable runtime event to a local JSONL audit file."""
    record = {
        "timestamp": int(time.time()),
        "event": str(event),
        "severity": str(severity).upper(),
        "job_name": job_name,
        "pid": os.getpid(),
        "details": {
            str(key): _json_safe(value)
            for key, value in (details or {}).items()
        },
    }

    with _LOCK:
        _DEFAULT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _DEFAULT_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")))
            handle.write("\n")

    return record


def get_recent_runtime_audit(limit: int = 100) -> list[dict[str, Any]]:
    """Return newest runtime audit events first."""
    safe_limit = max(1, min(int(limit), 1000))
    if not _DEFAULT_PATH.exists():
        return []

    with _LOCK:
        try:
            lines = _DEFAULT_PATH.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    events: list[dict[str, Any]] = []
    for line in reversed(lines[-safe_limit:]):
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def get_runtime_audit_path() -> str:
    return str(_DEFAULT_PATH)
