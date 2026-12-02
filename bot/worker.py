"""Worker pool: N concurrent session workers with auto-restart.

Sessions are blocking (Selenium), so each worker runs in its own thread and the
orchestrator fans them out on a dedicated thread pool.  A worker that dies
(driver crash, unexpected exception) is respawned by ``WorkerPool``, which is
what keeps the pipeline near-99.5% uptime across restarts.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

import config
from bot.bot import SessionOutcome, SessionRunner
from bot.logger import EventLog


@dataclass
class WorkerState:
    """Bookkeeping for a single worker slot."""

    worker_id: str
    sessions: int = 0
    clicks: int = 0
    errors: int = 0
    restarts: int = 0
    alive: bool = True
    busy: bool = False
    last_session_at: float = 0.0
    last_error: str = ""
    started_at: float = field(default_factory=time.time)
    recent: deque = field(default_factory=lambda: deque(maxlen=20))

    def as_dict(self) -> dict:
        uptime = max(1e-6, time.time() - self.started_at)
        return {"worker_id": self.worker_id, "alive": self.alive, "busy": self.busy,
                "sessions": self.sessions, "clicks": self.clicks, "errors": self.errors,
                "restarts": self.restarts,
                "sessions_per_hour": round(self.sessions / (uptime / 3600), 2),
                "last_error": self.last_error[:160],
                "idle_seconds": round(time.time() - self.last_session_at, 1) if self.last_session_at else None}


class WorkerPool:
    """Runs sessions concurrently and respawns workers that crash."""

    def __init__(self, runner: SessionRunner, log: EventLog | None = None,
                 concurrency: int | None = None,
                 logger: Callable[[str], None] | None = None,
                 max_restarts_per_hour: int | None = None):
        self.runner = runner
        self.log = log or runner.log
        self.concurrency = max(1, concurrency or config.MAX_CONCURRENT_BOTS)
        self._log = logger or (lambda message: None)
        self.max_restarts_per_hour = max_restarts_per_hour or config.MAX_WORKER_RESTARTS_PER_HOUR
        self.states: dict[str, WorkerState] = {f"w{i}": WorkerState(f"w{i}") for i in range(self.concurrency)}
        # Dedicated executor: asyncio.to_thread shares a small default pool, which
        # silently dropped sessions when several workers were free at once.
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(2, self.concurrency), thread_name_prefix="session-worker")
        self._lock = threading.RLock()
        self._restart_times: deque[float] = deque(maxlen=max(8, self.max_restarts_per_hour))
        self.stopping = threading.Event()
        self.total_restarts = 0
        self.last_heartbeat = time.time()

    # ------------------------------------------------------------------
    def stop(self) -> None:
        self.stopping.set()

    def shutdown(self, wait: bool = True) -> None:
        """Stop accepting sessions and release the thread pool."""
        self.stop()
        # Sessions are long (dwell is 32-86s by design), so cancelling queued
        # work while a browser is mid-page leaves Chrome orphaned and the
        # summary short one record. Let started sessions finish instead.
        self._executor.shutdown(wait=wait, cancel_futures=not wait)

    def should_stop(self) -> bool:
        return self.stopping.is_set()

    def busy_workers(self) -> int:
        with self._lock:
            return sum(1 for state in self.states.values() if state.busy)

    def alive_workers(self) -> int:
        with self._lock:
            return sum(1 for state in self.states.values() if state.alive)

    # ------------------------------------------------------------------
    def _run_sync(self, worker_id: str) -> SessionOutcome:
        """Execute one session for ``worker_id`` (worker already marked busy)."""
        state = self.states[worker_id]
        try:
            outcome = self.runner.run_session(worker_id=worker_id, should_stop=self.should_stop)
        finally:
            with self._lock:
                state.busy = False
        state.sessions += 1
        state.last_session_at = time.time()
        state.recent.append({"session_id": outcome.session_id, "action": outcome.final_action,
                             "status": outcome.status, "at": round(state.last_session_at, 1)})
        if outcome.final_action == "smartlink_click":
            state.clicks += 1
        if outcome.status not in ("completed", "stopped_early"):
            state.errors += 1
            state.last_error = outcome.error
        return outcome

    def _claim_worker(self, worker_id: str | None) -> str | None:
        """Atomically mark an idle live worker busy; None when all are taken."""
        with self._lock:
            candidates = [s for s in self.states.values() if s.alive and not s.busy]
            if not candidates:
                return None
            preferred = next((s for s in candidates if s.worker_id == worker_id), None) if worker_id else None
            chosen = preferred or min(candidates, key=lambda s: s.last_session_at)
            chosen.busy = True
            return chosen.worker_id

    def _maybe_restart(self, worker_id: str, error: str) -> bool:
        """Respawn a crashed worker unless the restart budget is exhausted."""
        state = self.states[worker_id]
        now = time.time()
        self._restart_times.append(now)
        recent = [t for t in self._restart_times if now - t <= 3600]
        self._restart_times = deque(recent, maxlen=max(8, self.max_restarts_per_hour))
        state.alive = True
        if len(recent) > self.max_restarts_per_hour:
            self._log(f"[{worker_id}] restart budget exhausted ({len(recent)}/h); staying down")
            state.alive = False
            state.last_error = f"restart budget exhausted: {error[:120]}"
            return False
        state.restarts += 1
        self.total_restarts += 1
        state.last_error = error[:160]
        self._log(f"[{worker_id}] auto-restart #{state.restarts} after: {error[:120]}")
        time.sleep(min(5.0, 0.5 * state.restarts))  # backoff so a hard crash cannot spin
        return True

    # ------------------------------------------------------------------
    async def run_session(self, worker_id: str | None = None,
                          wait_seconds: float | None = None) -> SessionOutcome | None:
        """Run one session on an idle worker.

        ``wait_seconds=None`` returns immediately when every worker is busy; a
        number waits up to that long for a worker to free up.  Returns ``None``
        when nothing ran.
        """
        if self.should_stop():
            return None

        def _guarded() -> SessionOutcome | None:
            timeout = 0.001 if wait_seconds is None else max(0.001, wait_seconds)
            deadline = time.monotonic() + timeout
            while True:
                if self.should_stop():
                    return None
                chosen = self._claim_worker(worker_id)
                if chosen is not None:
                    break
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.05)
            self.last_heartbeat = time.time()
            try:
                return self._run_sync(chosen)
            except (RuntimeError, OSError) as exc:
                self._handle_worker_crash(chosen, f"{type(exc).__name__}: {exc}")
                return None
            except Exception as exc:  # noqa: BLE001 - one session must not kill the pool
                self._handle_session_error(chosen, exc)
                return None

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, _guarded)

    def active_sessions(self) -> int:
        """Sessions currently executing on a worker thread."""
        with self._lock:
            return sum(1 for state in self.states.values() if state.busy)

    async def run_session_blocking(self, worker_id: str | None = None) -> SessionOutcome | None:
        """Like :meth:`run_session` but waits for a free worker instead of skipping."""
        budget = max(60.0, float(config.PAGE_LOAD_TIMEOUT_SECONDS) * 3.0)
        return await self.run_session(worker_id, wait_seconds=budget)

    def _handle_worker_crash(self, worker_id: str | None, error: str) -> bool:
        with self._lock:
            state = self.states.get(worker_id or "")
            if state is None:
                state = WorkerState(worker_id or "w?")
                self.states[state.worker_id] = state
        alive = self._maybe_restart(state.worker_id, error)
        if not alive:
            state.alive = False
        return alive

    def _handle_session_error(self, worker_id: str | None, exc: Exception) -> None:
        with self._lock:
            state = self.states.get(worker_id or "")
        if state is None:
            return
        state.errors += 1
        state.last_error = f"{type(exc).__name__}: {exc}"[:160]
        self._log(f"[{state.worker_id}] session error: {state.last_error}")

    def note_worker_crash(self, worker_id: str, error: str) -> bool:
        """Public hook so an outer supervisor can flag a dead worker."""
        return self._maybe_restart(worker_id, error)

    # ------------------------------------------------------------------
    def stats(self) -> dict:
        with self._lock:
            states = [s.as_dict() for s in self.states.values()]
            sessions = sum(s["sessions"] for s in states)
            clicks = sum(s["clicks"] for s in states)
            errors = sum(s["errors"] for s in states)
            oldest = min((s.started_at for s in self.states.values()), default=time.time())
            uptime = max(1e-6, time.time() - oldest)
            return {
                "concurrency": self.concurrency,
                "alive_workers": sum(1 for s in states if s["alive"]),
                "busy_workers": sum(1 for s in states if s["busy"]),
                "sessions": sessions,
                "clicks": clicks,
                "errors": errors,
                "click_rate": round(clicks / sessions, 4) if sessions else 0.0,
                "success_rate": round((sessions - errors) / sessions, 4) if sessions else 0.0,
                "restarts": self.total_restarts,
                "sessions_per_hour": round(sessions / (uptime / 3600), 2),
                "uptime_seconds": round(uptime, 1),
                "workers": states,
            }
