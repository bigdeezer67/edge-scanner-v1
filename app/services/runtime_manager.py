from __future__ import annotations

import asyncio
import inspect
import os
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.services.runtime_audit import write_runtime_audit


JobCallable = Callable[[], Any] | Callable[[], Awaitable[Any]]

_TERMINAL_FAILURE_STATES = {"FAILED", "CRASHED", "DISABLED"}
_COUNT_HINTS = (
    "processed",
    "saved",
    "created",
    "updated",
    "resolved",
    "opened",
    "closed",
    "markets",
    "trades",
    "signals",
    "rows",
    "count",
)


def _extract_work_units(value: Any, depth: int = 0) -> int:
    """Best-effort count of useful work represented by a job result."""
    if depth > 4:
        return 0
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, (list, tuple, set)):
        return len(value)
    if not isinstance(value, dict):
        return 0

    total = 0
    matched = False
    for key, item in value.items():
        normalized = str(key).lower()
        if any(hint in normalized for hint in _COUNT_HINTS):
            units = _extract_work_units(item, depth + 1)
            total += units
            matched = True
    if matched:
        return total

    for item in value.values():
        total += _extract_work_units(item, depth + 1)
    return total


@dataclass
class RuntimeJob:
    name: str
    callable: JobCallable
    interval_seconds: float
    initial_delay_seconds: float = 0.0
    run_in_thread: bool = True
    restart_delay_seconds: float = 5.0
    max_consecutive_errors: int = 8
    max_backoff_seconds: float = 300.0
    stale_after_seconds: float | None = None
    enabled: bool = True
    paused: bool = False
    task: asyncio.Task | None = None
    status: str = "REGISTERED"
    health: str = "STARTING"
    runs: int = 0
    successes: int = 0
    errors: int = 0
    consecutive_errors: int = 0
    supervisor_restarts: int = 0
    last_started_at: int | None = None
    last_finished_at: int | None = None
    last_success_at: int | None = None
    last_heartbeat_at: int | None = None
    last_work_at: int | None = None
    last_duration_ms: int | None = None
    average_duration_ms: float | None = None
    next_run_at: int | None = None
    disabled_at: int | None = None
    last_error: str | None = None
    last_traceback: str | None = None
    last_result: Any = None
    last_work_units: int = 0
    total_work_units: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def effective_stale_after(self) -> float:
        if self.stale_after_seconds is not None:
            return max(5.0, self.stale_after_seconds)
        return max(60.0, self.interval_seconds * 3.0)

    def current_health(self, now: int | None = None) -> str:
        now = now or int(time.time())
        if self.paused or self.status == "PAUSED":
            return "PAUSED"
        if not self.enabled or self.status == "DISABLED":
            return "DISABLED"
        if self.status in {"FAILED", "CRASHED"}:
            return "FAILED"
        if self.status == "RUNNING":
            max_run = max(
                60.0,
                self.interval_seconds * 2.0,
                ((self.average_duration_ms or 0) / 1000.0) * 4.0,
            )
            if self.last_started_at and now - self.last_started_at > max_run:
                return "STALLED"
            return "HEALTHY"
        if self.last_heartbeat_at is None:
            return "STARTING"
        if now - self.last_heartbeat_at > self.effective_stale_after():
            return "STALLED"
        if self.last_work_at is None:
            return "IDLE"
        if now - self.last_work_at > self.effective_stale_after() * 2:
            return "IDLE"
        return "HEALTHY"

    def snapshot(self) -> dict[str, Any]:
        task_running = self.task is not None and not self.task.done()
        health = self.current_health()
        self.health = health
        return {
            "name": self.name,
            "status": self.status,
            "health": health,
            "enabled": self.enabled,
            "paused": self.paused,
            "task_running": task_running,
            "interval_seconds": self.interval_seconds,
            "initial_delay_seconds": self.initial_delay_seconds,
            "run_in_thread": self.run_in_thread,
            "restart_delay_seconds": self.restart_delay_seconds,
            "max_consecutive_errors": self.max_consecutive_errors,
            "max_backoff_seconds": self.max_backoff_seconds,
            "stale_after_seconds": self.effective_stale_after(),
            "runs": self.runs,
            "successes": self.successes,
            "errors": self.errors,
            "consecutive_errors": self.consecutive_errors,
            "supervisor_restarts": self.supervisor_restarts,
            "last_started_at": self.last_started_at,
            "last_finished_at": self.last_finished_at,
            "last_success_at": self.last_success_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "last_work_at": self.last_work_at,
            "last_work_units": self.last_work_units,
            "total_work_units": self.total_work_units,
            "last_duration_ms": self.last_duration_ms,
            "average_duration_ms": (
                round(self.average_duration_ms, 2)
                if self.average_duration_ms is not None
                else None
            ),
            "next_run_at": self.next_run_at,
            "disabled_at": self.disabled_at,
            "last_error": self.last_error,
            "metadata": dict(self.metadata),
        }


class RuntimeManager:
    def __init__(self) -> None:
        self._jobs: dict[str, RuntimeJob] = {}
        self._started_at: int | None = None
        self._stopped_at: int | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._stopping = False

    def register_job(
        self,
        *,
        name: str,
        callable: JobCallable,
        interval_seconds: float,
        initial_delay_seconds: float = 0.0,
        run_in_thread: bool = True,
        restart_delay_seconds: float = 5.0,
        max_consecutive_errors: int = 8,
        max_backoff_seconds: float = 300.0,
        stale_after_seconds: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> RuntimeJob:
        if name in self._jobs:
            raise ValueError(f"Runtime job already registered: {name}")
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be greater than zero")

        job = RuntimeJob(
            name=name,
            callable=callable,
            interval_seconds=float(interval_seconds),
            initial_delay_seconds=max(0.0, float(initial_delay_seconds)),
            run_in_thread=bool(run_in_thread),
            restart_delay_seconds=max(1.0, float(restart_delay_seconds)),
            max_consecutive_errors=max(1, int(max_consecutive_errors)),
            max_backoff_seconds=max(1.0, float(max_backoff_seconds)),
            stale_after_seconds=(
                max(5.0, float(stale_after_seconds))
                if stale_after_seconds is not None
                else None
            ),
            metadata=metadata or {},
        )
        self._jobs[name] = job
        write_runtime_audit(
            "job_registered",
            job_name=name,
            details={
                "interval_seconds": job.interval_seconds,
                "category": job.metadata.get("category"),
            },
        )
        return job

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self._started_at is not None and not self._stopping:
                return self.get_runtime_status()

            self._stopping = False
            self._started_at = int(time.time())
            self._stopped_at = None

            for job in self._jobs.values():
                if job.status == "DISABLED":
                    continue
                job.enabled = True
                job.paused = False
                self._ensure_job_task(job)

            if self._watchdog_task is None or self._watchdog_task.done():
                self._watchdog_task = asyncio.create_task(
                    self._watchdog_loop(),
                    name="nexora-runtime-watchdog",
                )

        write_runtime_audit(
            "runtime_started",
            details={"job_count": len(self._jobs)},
        )
        print(f"Nexora Runtime Manager started with {len(self._jobs)} jobs.")
        return self.get_runtime_status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._stopping = True
            tasks: list[asyncio.Task] = []

            for job in self._jobs.values():
                job.enabled = False
                job.paused = False
                job.status = "STOPPING"
                if job.task is not None and not job.task.done():
                    job.task.cancel()
                    tasks.append(job.task)

            if self._watchdog_task is not None and not self._watchdog_task.done():
                self._watchdog_task.cancel()
                tasks.append(self._watchdog_task)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        now = int(time.time())
        for job in self._jobs.values():
            job.status = "STOPPED"
            job.health = "DISABLED"
            job.next_run_at = None

        self._stopped_at = now
        self._started_at = None
        self._watchdog_task = None
        self._stopping = False
        write_runtime_audit("runtime_stopped")
        print("Nexora Runtime Manager stopped cleanly.")
        return self.get_runtime_status()

    def _ensure_job_task(self, job: RuntimeJob) -> None:
        if not job.enabled or job.paused or job.status == "DISABLED":
            return
        if job.task is not None and not job.task.done():
            return
        job.task = asyncio.create_task(
            self._job_loop(job),
            name=f"nexora-job-{job.name}",
        )

    async def _invoke(self, job: RuntimeJob) -> Any:
        if inspect.iscoroutinefunction(job.callable):
            return await job.callable()
        if job.run_in_thread:
            return await asyncio.to_thread(job.callable)
        result = job.callable()
        if inspect.isawaitable(result):
            return await result
        return result

    def _failure_delay(self, job: RuntimeJob) -> float:
        exponent = max(0, job.consecutive_errors - 1)
        return min(
            job.max_backoff_seconds,
            job.restart_delay_seconds * (2 ** exponent),
        )

    async def _job_loop(self, job: RuntimeJob) -> None:
        try:
            if job.initial_delay_seconds:
                job.status = "WAITING"
                job.next_run_at = int(time.time() + job.initial_delay_seconds)
                await asyncio.sleep(job.initial_delay_seconds)

            while job.enabled and not job.paused and not self._stopping:
                started = time.time()
                job.status = "RUNNING"
                job.last_started_at = int(started)
                job.last_heartbeat_at = int(started)
                job.next_run_at = None
                job.runs += 1

                try:
                    result = await self._invoke(job)
                    finished = time.time()
                    duration_ms = int((finished - started) * 1000)
                    work_units = _extract_work_units(result)
                    job.successes += 1
                    job.consecutive_errors = 0
                    job.last_success_at = int(finished)
                    job.last_heartbeat_at = int(finished)
                    job.last_work_units = work_units
                    job.total_work_units += work_units
                    if work_units > 0:
                        job.last_work_at = int(finished)
                    job.last_error = None
                    job.last_traceback = None
                    job.last_result = result
                    job.last_duration_ms = duration_ms
                    if job.average_duration_ms is None:
                        job.average_duration_ms = float(duration_ms)
                    else:
                        job.average_duration_ms = (
                            job.average_duration_ms * 0.8
                            + duration_ms * 0.2
                        )
                    job.status = "SLEEPING"
                    job.health = job.current_health(int(finished))
                except asyncio.CancelledError:
                    job.status = "CANCELLED"
                    raise
                except Exception as exc:
                    finished = time.time()
                    job.errors += 1
                    job.consecutive_errors += 1
                    job.last_heartbeat_at = int(finished)
                    job.last_duration_ms = int((finished - started) * 1000)
                    job.last_error = f"{type(exc).__name__}: {exc}"
                    job.last_traceback = traceback.format_exc(limit=25)
                    job.status = "FAILED"
                    job.health = "FAILED"
                    write_runtime_audit(
                        "job_run_failed",
                        job_name=job.name,
                        severity="ERROR",
                        details={
                            "error": job.last_error,
                            "consecutive_errors": job.consecutive_errors,
                        },
                    )
                    print(f"Runtime job {job.name} failed: {job.last_error}")

                job.last_finished_at = int(time.time())
                if job.consecutive_errors >= job.max_consecutive_errors:
                    job.enabled = False
                    job.status = "DISABLED"
                    job.health = "DISABLED"
                    job.disabled_at = int(time.time())
                    job.next_run_at = None
                    write_runtime_audit(
                        "job_disabled",
                        job_name=job.name,
                        severity="CRITICAL",
                        details={
                            "consecutive_errors": job.consecutive_errors,
                            "last_error": job.last_error,
                        },
                    )
                    break

                delay = (
                    self._failure_delay(job)
                    if job.status == "FAILED"
                    else job.interval_seconds
                )
                job.next_run_at = int(time.time() + delay)
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            job.status = "CRASHED"
            job.health = "FAILED"
            job.last_error = f"{type(exc).__name__}: {exc}"
            job.last_traceback = traceback.format_exc(limit=25)
            write_runtime_audit(
                "job_loop_crashed",
                job_name=job.name,
                severity="CRITICAL",
                details={"error": job.last_error},
            )
            raise
        finally:
            if job.paused:
                job.status = "PAUSED"
                job.health = "PAUSED"
            elif self._stopping or not job.enabled:
                if job.status != "DISABLED":
                    job.status = "STOPPED"
                job.next_run_at = None

    async def _watchdog_loop(self) -> None:
        try:
            while not self._stopping:
                await asyncio.sleep(10)
                now = int(time.time())
                for job in self._jobs.values():
                    job.health = job.current_health(now)
                    if not job.enabled or job.paused or job.status == "DISABLED":
                        continue
                    if job.task is None or job.task.done():
                        if job.task is not None and job.task.cancelled():
                            job.status = "CANCELLED"
                        elif job.task is not None:
                            try:
                                exc = job.task.exception()
                            except asyncio.CancelledError:
                                exc = None
                            if exc is not None:
                                job.errors += 1
                                job.consecutive_errors += 1
                                job.last_error = f"{type(exc).__name__}: {exc}"
                                job.status = "CRASHED"
                                job.health = "FAILED"

                        if job.consecutive_errors >= job.max_consecutive_errors:
                            job.enabled = False
                            job.status = "DISABLED"
                            job.disabled_at = now
                            write_runtime_audit(
                                "job_disabled_by_supervisor",
                                job_name=job.name,
                                severity="CRITICAL",
                                details={"last_error": job.last_error},
                            )
                            continue

                        job.supervisor_restarts += 1
                        write_runtime_audit(
                            "job_restarted_by_supervisor",
                            job_name=job.name,
                            severity="WARNING",
                            details={
                                "restart_count": job.supervisor_restarts,
                                "last_error": job.last_error,
                            },
                        )
                        print(f"Watchdog restarting runtime job: {job.name}")
                        self._ensure_job_task(job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            write_runtime_audit(
                "watchdog_crashed",
                severity="CRITICAL",
                details={"error": f"{type(exc).__name__}: {exc}"},
            )
            raise


    def _require_job(self, name: str) -> RuntimeJob:
        job = self._jobs.get(name)
        if job is None:
            raise KeyError(f"Unknown runtime job: {name}")
        return job

    async def pause_job(self, name: str) -> dict[str, Any]:
        job = self._require_job(name)
        job.paused = True
        job.enabled = False
        job.next_run_at = None
        task = job.task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        job.task = None
        job.status = "PAUSED"
        job.health = "PAUSED"
        write_runtime_audit("job_paused", job_name=name, severity="WARNING")
        return job.snapshot()

    async def resume_job(self, name: str) -> dict[str, Any]:
        job = self._require_job(name)
        job.paused = False
        job.enabled = True
        job.disabled_at = None
        job.status = "STARTING"
        job.health = "STARTING"
        self._ensure_job_task(job)
        write_runtime_audit("job_resumed", job_name=name)
        return job.snapshot()

    async def restart_job(self, name: str) -> dict[str, Any]:
        job = self._require_job(name)
        task = job.task
        job.paused = False
        job.enabled = True
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        job.task = None
        job.consecutive_errors = 0
        job.disabled_at = None
        job.last_error = None
        job.last_traceback = None
        job.status = "STARTING"
        job.health = "STARTING"
        job.supervisor_restarts += 1
        self._ensure_job_task(job)
        write_runtime_audit(
            "job_restarted_manually",
            job_name=name,
            severity="WARNING",
            details={"restart_count": job.supervisor_restarts},
        )
        return job.snapshot()

    async def run_job_now(self, name: str) -> dict[str, Any]:
        job = self._require_job(name)
        if job.status == "RUNNING":
            return {"accepted": False, "reason": "job_already_running", "job": job.snapshot()}
        await self.restart_job(name)
        write_runtime_audit("job_run_now_requested", job_name=name)
        return {"accepted": True, "job": job.snapshot()}

    def get_job(self, name: str) -> dict[str, Any] | None:
        job = self._jobs.get(name)
        return job.snapshot() if job else None

    def get_jobs(self) -> list[dict[str, Any]]:
        return [job.snapshot() for job in self._jobs.values()]

    def get_runtime_status(self) -> dict[str, Any]:
        now = int(time.time())
        jobs = self.get_jobs()
        health_counts = {
            state: sum(1 for job in jobs if job["health"] == state)
            for state in (
                "HEALTHY",
                "IDLE",
                "STARTING",
                "STALLED",
                "FAILED",
                "DISABLED",
                "PAUSED",
            )
        }
        running_tasks = sum(1 for job in jobs if job["task_running"])
        degraded = health_counts["STALLED"] + health_counts["FAILED"]
        return {
            "status": "ok" if degraded == 0 else "degraded",
            "manager_started": self._started_at is not None,
            "started_at": self._started_at,
            "stopped_at": self._stopped_at,
            "uptime_seconds": (
                now - self._started_at
                if self._started_at is not None
                else 0
            ),
            "pid": os.getpid(),
            "job_count": len(jobs),
            "running_tasks": running_tasks,
            "failed_jobs": health_counts["FAILED"],
            "stalled_jobs": health_counts["STALLED"],
            "disabled_jobs": health_counts["DISABLED"],
            "health_counts": health_counts,
            "watchdog_running": (
                self._watchdog_task is not None
                and not self._watchdog_task.done()
            ),
        }


runtime_manager = RuntimeManager()
