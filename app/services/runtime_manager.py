from __future__ import annotations

import asyncio
import inspect
import os
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


JobCallable = Callable[[], Any] | Callable[[], Awaitable[Any]]


@dataclass
class RuntimeJob:
    name: str
    callable: JobCallable
    interval_seconds: float
    initial_delay_seconds: float = 0.0
    run_in_thread: bool = True
    restart_delay_seconds: float = 5.0
    enabled: bool = True
    task: asyncio.Task | None = None
    status: str = "REGISTERED"
    runs: int = 0
    successes: int = 0
    errors: int = 0
    consecutive_errors: int = 0
    last_started_at: int | None = None
    last_finished_at: int | None = None
    last_success_at: int | None = None
    last_duration_ms: int | None = None
    average_duration_ms: float | None = None
    next_run_at: int | None = None
    last_error: str | None = None
    last_traceback: str | None = None
    last_result: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def snapshot(self) -> dict[str, Any]:
        task_running = self.task is not None and not self.task.done()
        return {
            "name": self.name,
            "status": self.status,
            "enabled": self.enabled,
            "task_running": task_running,
            "interval_seconds": self.interval_seconds,
            "initial_delay_seconds": self.initial_delay_seconds,
            "run_in_thread": self.run_in_thread,
            "runs": self.runs,
            "successes": self.successes,
            "errors": self.errors,
            "consecutive_errors": self.consecutive_errors,
            "last_started_at": self.last_started_at,
            "last_finished_at": self.last_finished_at,
            "last_success_at": self.last_success_at,
            "last_duration_ms": self.last_duration_ms,
            "average_duration_ms": (
                round(self.average_duration_ms, 2)
                if self.average_duration_ms is not None
                else None
            ),
            "next_run_at": self.next_run_at,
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
            metadata=metadata or {},
        )
        self._jobs[name] = job
        return job

    async def start(self) -> dict[str, Any]:
        async with self._lock:
            if self._started_at is not None and not self._stopping:
                return self.get_runtime_status()

            self._stopping = False
            self._started_at = int(time.time())
            self._stopped_at = None

            for job in self._jobs.values():
                self._ensure_job_task(job)

            if self._watchdog_task is None or self._watchdog_task.done():
                self._watchdog_task = asyncio.create_task(
                    self._watchdog_loop(),
                    name="nexora-runtime-watchdog",
                )

        print(f"Nexora Runtime Manager started with {len(self._jobs)} jobs.")
        return self.get_runtime_status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            self._stopping = True
            tasks: list[asyncio.Task] = []

            for job in self._jobs.values():
                job.enabled = False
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
            job.next_run_at = None

        self._stopped_at = now
        self._started_at = None
        self._watchdog_task = None
        self._stopping = False
        print("Nexora Runtime Manager stopped cleanly.")
        return self.get_runtime_status()

    def _ensure_job_task(self, job: RuntimeJob) -> None:
        if not job.enabled:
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

    async def _job_loop(self, job: RuntimeJob) -> None:
        try:
            if job.initial_delay_seconds:
                job.status = "WAITING"
                job.next_run_at = int(time.time() + job.initial_delay_seconds)
                await asyncio.sleep(job.initial_delay_seconds)

            while job.enabled and not self._stopping:
                started = time.time()
                job.status = "RUNNING"
                job.last_started_at = int(started)
                job.next_run_at = None
                job.runs += 1

                try:
                    result = await self._invoke(job)
                    finished = time.time()
                    duration_ms = int((finished - started) * 1000)
                    job.successes += 1
                    job.consecutive_errors = 0
                    job.last_success_at = int(finished)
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
                except asyncio.CancelledError:
                    job.status = "CANCELLED"
                    raise
                except Exception as exc:
                    finished = time.time()
                    job.errors += 1
                    job.consecutive_errors += 1
                    job.last_duration_ms = int((finished - started) * 1000)
                    job.last_error = f"{type(exc).__name__}: {exc}"
                    job.last_traceback = traceback.format_exc(limit=25)
                    job.status = "FAILED"
                    print(f"Runtime job {job.name} failed: {job.last_error}")

                job.last_finished_at = int(time.time())
                delay = (
                    job.restart_delay_seconds
                    if job.status == "FAILED"
                    else job.interval_seconds
                )
                job.next_run_at = int(time.time() + delay)
                await asyncio.sleep(delay)
        finally:
            if self._stopping or not job.enabled:
                job.status = "STOPPED"
                job.next_run_at = None

    async def _watchdog_loop(self) -> None:
        try:
            while not self._stopping:
                await asyncio.sleep(10)
                for job in self._jobs.values():
                    if not job.enabled:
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
                        if not self._stopping:
                            print(f"Watchdog restarting runtime job: {job.name}")
                            self._ensure_job_task(job)
        except asyncio.CancelledError:
            raise

    def get_job(self, name: str) -> dict[str, Any] | None:
        job = self._jobs.get(name)
        return job.snapshot() if job else None

    def get_jobs(self) -> list[dict[str, Any]]:
        return [job.snapshot() for job in self._jobs.values()]

    def get_runtime_status(self) -> dict[str, Any]:
        now = int(time.time())
        jobs = self.get_jobs()
        failed = sum(
            1 for job in jobs
            if job["status"] in {"FAILED", "CRASHED"}
        )
        running_tasks = sum(1 for job in jobs if job["task_running"])
        return {
            "status": "ok" if failed == 0 else "degraded",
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
            "failed_jobs": failed,
            "watchdog_running": (
                self._watchdog_task is not None
                and not self._watchdog_task.done()
            ),
        }


runtime_manager = RuntimeManager()
