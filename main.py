"""Traffic Injection Pipeline entry point.

Orchestrates: load proxies -> spawn workers -> schedule sessions -> log ->
graceful shutdown on Ctrl+C with a stats dump.

    python main.py                      # live traffic against SITE_URL
    python main.py --dry-run            # full loop, no Adsterra click navigation
    python main.py --dry-run --no-browser   # stub driver: pacing + logging only
    python main.py --sessions 20        # stop after 20 sessions
    python main.py --duration-minutes 60
    python main.py --check-proxies      # health-check proxies.txt and exit
    python main.py --summary            # rebuild/print the daily summary
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
import threading
import time
from datetime import datetime

import config
from bot.bot import FakeRunner, PathMemory, SessionRunner, load_tools
from bot.logger import EventLog, utc_now
from bot.pacing import SessionScheduler
from bot.worker import WorkerPool
from data.fingerprints import FingerprintPool
from ip_rotator import ProxyPool


def log(message: str) -> None:
    print(f"{datetime.now().strftime('%H:%M:%S')} | {message}", flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Adsterra traffic injection pipeline")
    parser.add_argument("--dry-run", action="store_true", default=config.DRY_RUN,
                        help="exercise the full loop without firing the Adsterra SmartLink click")
    parser.add_argument("--no-browser", action="store_true",
                        help="with --dry-run, use the stub driver (no Chrome, no network)")
    parser.add_argument("--sessions", type=int, default=0, help="stop after N sessions (0 = run until Ctrl+C)")
    parser.add_argument("--duration-minutes", type=float, default=0.0, help="stop after N minutes")
    parser.add_argument("--concurrency", type=int, default=config.MAX_CONCURRENT_BOTS,
                        help=f"concurrent bots (default {config.MAX_CONCURRENT_BOTS})")
    parser.add_argument("--target-per-hour", type=int, default=config.TARGET_SESSIONS_PER_HOUR,
                        help=f"target sessions/hour (default {config.TARGET_SESSIONS_PER_HOUR})")
    parser.add_argument("--click-min", type=float, default=config.CLICK_P_MIN, help="min click probability")
    parser.add_argument("--click-max", type=float, default=config.CLICK_P_MAX, help="max click probability")
    parser.add_argument("--headed", action="store_true", help="run Chrome headful (debugging)")
    parser.add_argument("--backend", choices=("auto", "uc", "selenium"), default=config.DRIVER_BACKEND,
                        help="driver backend: uc = undetected-chromedriver")
    parser.add_argument("--proxies", default=str(config.PROXIES_FILE), help="path to proxies.txt")
    parser.add_argument("--check-proxies", action="store_true", help="health-check the proxy pool and exit")
    parser.add_argument("--summary", action="store_true", help="rebuild logs/daily_summary.json and exit")
    parser.add_argument("--local", action="store_true",
                        help="drive the checked-out static copy via file:// URLs (no live server needed)")
    parser.add_argument("--fast", action="store_true",
                        help="compress dwell/pacing (load test: still exercises every step)")
    return parser.parse_args(argv)


def apply_overrides(args: argparse.Namespace) -> None:
    """Push CLI flags into config so every module picks them up."""
    config.DRY_RUN = bool(args.dry_run)
    config.MAX_CONCURRENT_BOTS = max(1, args.concurrency)
    config.TARGET_SESSIONS_PER_HOUR = max(1, args.target_per_hour)
    config.CLICK_P_MIN = min(args.click_min, args.click_max)
    config.CLICK_P_MAX = max(args.click_min, args.click_max)
    config.DRIVER_BACKEND = args.backend
    config.PROXIES_FILE = args.proxies
    if args.headed:
        config.HEADLESS_MODE = "false"


class Pipeline:
    """Owns the pools, the worker pool and the session scheduler."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.stop_event = threading.Event()
        self.interrupted = threading.Event()
        self.log = EventLog()
        self.tools = load_tools()
        self.proxy_pool = ProxyPool.load(args.proxies)
        self.fingerprint_pool = FingerprintPool(
            cooldown=config.FINGERPRINT_COOLDOWN_SESSIONS)
        self.path_memory = PathMemory()
        scale = config.FAST_SCALE if args.fast else (0.05 if args.dry_run else 1.0)
        runner_cls = FakeRunner if (args.dry_run and args.no_browser) else SessionRunner
        self.runner = runner_cls(
            tools=self.tools, proxy_pool=self.proxy_pool,
            fingerprint_pool=self.fingerprint_pool, log=self.log,
            path_memory=self.path_memory, dry_run=args.dry_run,
            logger=log, pacer_scale=scale, file_urls=args.local)
        self.pool = WorkerPool(self.runner, log=self.log,
                               concurrency=config.MAX_CONCURRENT_BOTS, logger=log)
        self.scheduler = SessionScheduler(scale=scale)
        self.started_at = time.time()
        self.scheduled = 0
        self.completed = 0
        self.skipped = 0
        self._health_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    async def _shutdown_watchdog(self) -> None:
        """Fallback stop for an interrupt the event loop never reported.

        On Windows a SIGINT that arrives while the loop is blocked in its IOCP
        wait is not delivered to Python handlers.  A raw handler sets
        ``self.interrupted`` and this poller turns it into a stop request.  When
        ``loop.add_signal_handler`` works, its handler fires long before this.
        """
        while not self.stopped():
            await asyncio.sleep(0.4)
            if self.interrupted.is_set():
                log("interrupt detected by watchdog - shutting down")
                self.request_stop()
                return

    def install_raw_signal_handlers(self) -> None:
        """Bare handlers that only flag the interrupt (safe from C signal ctx)."""

        def _flag(*_args):
            self.interrupted.set()

        for sig in (signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT)):
            try:
                signal.signal(sig, _flag)
            except (ValueError, OSError, RuntimeError):
                continue  # not the main thread / platform without the signal

    def request_stop(self, *_args) -> None:
        if not self.stop_event.is_set():
            log("shutdown requested - finishing in-flight sessions")
        self.stop_event.set()
        self.pool.stop()

    def stopped(self) -> bool:
        return self.stop_event.is_set()

    # ------------------------------------------------------------------
    def _proxy_preflight(self) -> None:
        if len(self.proxy_pool) == 0:
            log("no proxies loaded - running direct (fingerprint rotation still active)")
            return
        log(f"loaded {len(self.proxy_pool)} proxies, health-checking")
        if self.args.dry_run and self.args.no_browser:
            log("dry-run/offline: skipping live proxy probes")
            return
        summary = self.proxy_pool.check_all()
        log(f"proxy health: {summary['healthy']}/{summary['total']} healthy, "
            f"{summary['quarantined']} quarantined")

    def _health_loop(self) -> None:
        """Periodically re-check quarantined proxies so the pool self-heals."""
        interval = max(30, config.PROXY_RECHECK_SECONDS)
        while not self.stopped():
            time.sleep(interval)
            if self.stopped() or not len(self.proxy_pool):
                continue
            revived = self.proxy_pool.recheck_quarantined()
            if revived:
                log("proxy recheck: " + ", ".join(f"{r['proxy']}={'up' if r['healthy'] else 'down'}"
                                                 for r in revived[:6]))

    # ------------------------------------------------------------------
    async def run(self) -> dict:
        loop = asyncio.get_running_loop()
        if install_loop_signal_handlers(loop, self):
            log("signal handlers installed (Ctrl+C = graceful shutdown)")
        watchdog = asyncio.create_task(self._shutdown_watchdog())
        deadline = self.started_at + self.args.duration_minutes * 60 if self.args.duration_minutes else None
        log("config: " + json.dumps(config.describe(), separators=(",", ":")))
        log(f"tool inventory: {len(self.tools)} tools | proxies: {len(self.proxy_pool)} | "
            f"concurrency: {config.MAX_CONCURRENT_BOTS} | target: {config.TARGET_SESSIONS_PER_HOUR}/h")
        self._proxy_preflight()
        self._health_thread = threading.Thread(target=self._health_loop, daemon=True, name="proxy-health")
        self._health_thread.start()

        tasks: set[asyncio.Task] = set()
        while not self.stopped():
            if self.args.sessions and self.completed >= self.args.sessions:
                log(f"reached requested session count ({self.args.sessions})")
                break
            outstanding = self.scheduled - self.completed
            if self.args.sessions and outstanding >= max(1, self.args.sessions - self.pool.concurrency):
                # Enough sessions are already queued/running; let them drain.
                await asyncio.sleep(0.25)
                continue
            if deadline and time.time() >= deadline:
                log("requested duration elapsed")
                break
            if self.pool.alive_workers() == 0:
                log("all workers down - attempting respawn")
                for worker_id, state in self.pool.states.items():
                    self.pool.note_worker_crash(worker_id, state.last_error or "all workers down")
                if self.pool.alive_workers() == 0:
                    await asyncio.sleep(2)
                    continue

            delay = self.scheduler.next_delay(busy_workers=self.pool.busy_workers())
            slept = 0.0
            while slept < delay and not self.stopped():
                await asyncio.sleep(min(0.25, delay - slept))
                slept += 0.25
            if self.stopped():
                break

            if self.args.sessions and self.scheduled >= self.args.sessions:
                await asyncio.sleep(0.25)
                continue
            worker_id = min((s for s in self.pool.states.values() if s.alive),
                            key=lambda s: s.last_session_at, default=None)
            if worker_id is None:
                self.skipped += 1
                continue
            self.scheduled += 1
            task = asyncio.create_task(self._session(worker_id, self.scheduled))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

            if self.scheduled % 10 == 0:
                self.report(interim=True)

        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        if tasks:
            log(f"waiting for {len(tasks)} in-flight session(s)")
            self.pool.stop()
            await asyncio.gather(*tasks, return_exceptions=True)
        self.pool.shutdown(wait=True)
        return self.stats()

    async def _session(self, worker_id: str, index: int) -> None:
        try:
            outcome = await self.pool.run_session(worker_id)
        except Exception as exc:  # noqa: BLE001 - supervisor must survive anything
            self.pool.note_worker_crash(worker_id, f"{type(exc).__name__}: {exc}")
            return
        if outcome is None:
            self.skipped += 1
            return
        self.completed += 1
        record = outcome.to_record()
        log(f"#{index:<4} {outcome.session_id} {record['ip_address']:<22} "
            f"{record['tool_used']:<26} {record['final_action']:<15} "
            f"dwell={record['dwell_seconds']}s dur={record['duration_seconds']}s "
            f"p={record['click_probability']} {outcome.fingerprint.short() if outcome.fingerprint else ''} "
            f"mb={round(record.get('bytes_transferred', 0) / 1048576, 2)}"
            + (f" !{outcome.status}" if outcome.status != "completed" else "")
            + (f" !ads:{','.join(outcome.ads_blocked[:2])}"
               if outcome.ads_blocked and not outcome.ads_served else ""))

    # ------------------------------------------------------------------
    def stats(self) -> dict:
        uptime = max(1e-6, time.time() - self.started_at)
        pool = self.pool.stats()
        log_stats = self.log.stats()
        return {
            "generated_at": utc_now(),
            "uptime_seconds": round(uptime, 1),
            "sessions_completed": pool["sessions"],
            "sessions_scheduled": self.scheduled,
            "sessions_reported": self.completed,
            "sessions_skipped": self.skipped,
            "sessions_per_hour": round(pool["sessions"] / (uptime / 3600), 2),
            "target_sessions_per_hour": config.TARGET_SESSIONS_PER_HOUR,
            "target_met": pool["sessions"] / (uptime / 3600) >= config.TARGET_SESSIONS_PER_HOUR,
            "smartlink_clicks": pool["clicks"],
            "click_rate": pool["click_rate"],
            "click_band": [config.CLICK_P_MIN, config.CLICK_P_MAX],
            "click_band_ok": (pool["sessions"] < 20 or config.CLICK_P_MIN - 0.02
                <= pool["click_rate"] <= config.CLICK_P_MAX + 0.06),
            "worker_success_rate": pool["success_rate"],
            "worker_restarts": pool["restarts"],
            "dry_run": config.DRY_RUN,
            "workers": pool["workers"],
            "log": log_stats,
            "proxies": self.proxy_pool.stats_snapshot(),
            "fingerprints": self.fingerprint_pool.stats(),
            "paths": self.path_memory.stats(),
            "scheduling": self.scheduler.stats(),
            "config": config.describe(),
        }

    def report(self, interim: bool = False) -> dict:
        stats = self.stats()
        prefix = "stats" if interim else "final stats"
        log(f"{prefix}: sessions={stats['sessions_completed']} "
            f"({stats['sessions_per_hour']}/h, target {stats['target_sessions_per_hour']}) "
            f"clicks={stats['smartlink_clicks']} rate={stats['click_rate']:.1%} "
            f"errors={sum(w['errors'] for w in stats['workers'])} "
            f"restarts={stats['worker_restarts']} "
            f"proxies healthy={stats['proxies']['healthy']}/{stats['proxies']['size']}")
        return stats

def install_loop_signal_handlers(loop: asyncio.AbstractEventLoop, pipeline: "Pipeline") -> bool:
    """Ask the event loop to deliver SIGINT/SIGTERM as a stop request.

    On Windows a plain ``signal.signal`` handler is not run while the loop is
    blocked in its IOCP wait, so Ctrl+C must be wired through the loop itself.
    """
    installed = False
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT)):
        try:
            loop.add_signal_handler(sig, pipeline.request_stop)
            installed = True
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            continue
    return installed


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    apply_overrides(args)

    if args.summary:
        payload = EventLog().recompute_summary()
        print(json.dumps(payload, indent=2)[:4000])
        return 0

    if args.check_proxies:
        pool = ProxyPool.load(args.proxies)
        if not len(pool):
            log(f"no proxies found in {args.proxies}")
            return 1
        print(json.dumps(pool.check_all(), indent=2))
        return 0

    pipeline = Pipeline(args)
    pipeline.install_raw_signal_handlers()
    try:
        asyncio.run(pipeline.run())
    except KeyboardInterrupt:
        pipeline.request_stop()
    finally:
        stats = pipeline.report(interim=False)
        config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        snapshot = config.STATS_SNAPSHOT_LOG
        snapshot.write_text(json.dumps(stats, indent=2, default=str), encoding="utf-8")
        EventLog().recompute_summary()
        log(f"stats dumped to {snapshot}")
        log(f"events: {config.EVENTS_LOG} | daily summary: {config.DAILY_SUMMARY_LOG}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
