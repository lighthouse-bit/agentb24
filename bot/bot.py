"""Traffic engine: one session = one simulated user visiting SITE_URL.

``SessionRunner.run_session`` performs the whole lifecycle:

1. draw a unique fingerprint + proxy + timing profile (no uniform signatures);
2. open the site, browse a weighted random tool path (never a repeated order);
3. for each tool: fill real inputs -> click calculate -> wait for result -> view it;
4. hold the page for a randomised dwell window so Adsterra registers the impression;
5. with per-session probability p in [CLICK_P_MIN, CLICK_P_MAX], fire a real click
   on the SmartLink and follow redirects to the final landing; else exit cleanly;
6. emit one JSONL record and release the browser.

Sessions are driver-backed (Selenium / undetected-chromedriver) or, in ``--dry-run``
with ``--no-browser``, driven by the same logic against a stub so the whole loop,
logging and pacing can be verified without Chrome or network access.
"""

from __future__ import annotations

import random
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import config
from bot import browser as B
from bot import flows
from bot.logger import EventLog, utc_now
from bot.pacing import Pacer
from data.fingerprints import Fingerprint, FingerprintPool
from data.random_inputs import InputGenerator, ordered_path
from ip_rotator import Proxy, ProxyPool

try:
    from selenium.common.exceptions import TimeoutException, WebDriverException
except ImportError:  # pragma: no cover - selenium is a declared dependency
    TimeoutException = WebDriverException = Exception


# --------------------------------------------------------------------------
# Support objects
# --------------------------------------------------------------------------
def local_url(site_root, relative: str) -> str | None:
    """file:// URL for the checked-out static copy of the site, if present."""
    if not site_root:
        return None
    candidate = Path(site_root) / relative
    return candidate.resolve().as_uri() if candidate.exists() else None


def load_tools(path: str | Path | None = None) -> list[dict]:
    """Load tools_config.json (the weighted inventory the pathing samples from)."""
    import json

    target = Path(path or config.TOOLS_CONFIG)
    payload = json.loads(target.read_text(encoding="utf-8"))
    tools = payload.get("tools", payload if isinstance(payload, list) else [])
    return [t for t in tools if t.get("path")]


class PathMemory:
    """Remembers recently used ordered tool paths so no order repeats."""

    def __init__(self, keep: int | None = None):
        self.keep = keep or config.PATH_HISTORY_KEEP
        self.history: list[tuple] = []

    def remember(self, path: Iterable[dict]) -> None:
        self.history.append(tuple(t["slug"] for t in path))
        if len(self.history) > self.keep:
            del self.history[: len(self.history) - self.keep]

    def recent(self) -> list[tuple]:
        return self.history[-self.keep:]

    def stats(self) -> dict:
        return {"paths_seen": len(self.history), "unique_paths": len(set(self.history)),
                "window": self.keep}


@dataclass
class SessionOutcome:
    """Result of one simulated visit; converted to a log record by ``to_record``."""

    session_id: str
    tool_used: str
    final_action: str
    ip_address: str
    tools: list[dict] = field(default_factory=list)
    path: tuple = ()
    fingerprint: Fingerprint | None = None
    proxy: str = "direct"
    dwell_seconds: float = 0.0
    click_probability: float = 0.0
    duration_seconds: float = 0.0
    pages_viewed: int = 0
    results_seen: int = 0
    uploads: int = 0
    scroll_px: int = 0
    smartlink: dict = field(default_factory=dict)
    ad_frames: int = 0
    ads_served: bool = False
    ads_blocked: tuple[str, ...] = ()
    bytes_transferred: int = 0
    status: str = "completed"
    error: str = ""
    dry_run: bool = False
    driver_backend: str = "none"
    started_at: str = ""
    finished_at: str = ""

    def to_record(self) -> dict:
        record = EventLog().session_record(
            ip_address=self.ip_address,
            timestamp=self.started_at or utc_now(),
            session_id=self.session_id,
            tool_used=self.tool_used,
            final_action=self.final_action,
            duration_seconds=round(self.duration_seconds, 2),
            dwell_seconds=round(self.dwell_seconds, 2),
            click_probability=round(self.click_probability, 4),
            pages_viewed=self.pages_viewed,
            tools_visited=[t["slug"] for t in self.tools],
            results_seen=self.results_seen,
            uploads=self.uploads,
            scroll_px=self.scroll_px,
            ad_frames=self.ad_frames,
            ads_served=self.ads_served,
            ads_blocked=list(self.ads_blocked),
            bytes_transferred=self.bytes_transferred,
            proxy=self.proxy,
            fingerprint=self.fingerprint.short() if self.fingerprint else "",
            fingerprint_key_hash=(hash(self.fingerprint.key) & 0xFFFFFFFF) if self.fingerprint else None,
            smartlink_final_url=(self.smartlink or {}).get("final_url", ""),
            smartlink_hops=(self.smartlink or {}).get("hops", 0),
            click_method=(self.smartlink or {}).get("method", ""),
            driver_backend=self.driver_backend,
            dry_run=self.dry_run,
            status=self.status,
            error=self.error[:200],
            finished_at=self.finished_at or utc_now(),
        )
        return record


SMARTLINK_LANDINGS = (
    "https://asiafilm.org/landing/tv-series",
    "https://asiafilm.org/landing/loan-offer",
    "https://asiafilm.org/landing/tool-pack",
)


def _smartlink_host() -> str:
    url = config.SMARTLINK_URL
    return url.split("/")[2] if url.count("/") >= 2 else ""


class StubDriver:
    """Headless stand-in used by ``--dry-run --no-browser``.

    Implements just enough of the WebDriver surface for the session loop,
    navigation, dwell and SmartLink bookkeeping to run end to end.
    """

    def __init__(self, tools: list[dict], rng: random.Random):
        self.tools = tools
        self.rng = rng
        self.current_url = config.site_origin()
        self.title = "AgentB24"
        self.closed = False
        self.navigations = 0
        self._chain: list[str] = []

    # navigation ---------------------------------------------------------
    def get(self, url: str) -> None:
        self.navigations += 1
        self._chain.append(url)
        self.current_url = self._resolve(url)

    def _resolve(self, url: str) -> str:
        """Pretend the SmartLink redirects after one hop (no network needed)."""
        host = url.split("/")[2] if url.count("/") >= 2 else ""
        if host == _smartlink_host() and len(self._chain) > 1:
            landing = self.rng.choice(SMARTLINK_LANDINGS)
            self._chain.append(landing)
            return landing
        return url

    def set_page_load_timeout(self, *_a, **_k) -> None:
        return None

    def implicitly_wait(self, *_a, **_k) -> None:
        return None

    def set_window_rect(self, *_a, **_k) -> None:
        return None

    def execute_cdp_cmd(self, *_a, **_k) -> dict:
        return {}

    def execute_script(self, script: str = "", *args):
        text = script or ""
        if "scrollY" in text:
            return [self.rng.randrange(0, 2000), self.rng.randrange(2000, 9000), 760]
        if "querySelectorAll('iframe')" in text:
            return [{"src": "highperformanceformat", "w": 728, "h": 90, "visible": True}]
        if "document.title" in text:
            return {"scroll": 1200, "height": 5000, "title": self.title,
                    "url": self.current_url, "ads": 3}
        return True

    def find_elements(self, *_a, **_k) -> list:
        return []

    def find_element(self, *_a, **_k):
        return None

    def quit(self) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True

    @property
    def chain(self) -> list[str]:
        return list(self._chain)


# --------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------
class SessionRunner:
    """Builds and executes sessions; owns the pools that guarantee dispersion."""

    def __init__(self, tools: list[dict] | None = None, proxy_pool: ProxyPool | None = None,
                 fingerprint_pool: FingerprintPool | None = None, log: EventLog | None = None,
                 path_memory: PathMemory | None = None, rng: random.Random | None = None,
                 dry_run: bool | None = None, use_browser: bool = True,
                 logger: Callable[[str], None] | None = None,
                 pacer_scale: float | None = None, file_urls: bool = False):
        self.tools = tools if tools is not None else load_tools()
        if not self.tools:
            raise RuntimeError(f"no tools found in {config.TOOLS_CONFIG}")
        self.rng = rng or random.Random()
        self.proxy_pool = proxy_pool or ProxyPool.load()
        self.fingerprint_pool = fingerprint_pool or FingerprintPool(
            cooldown=config.FINGERPRINT_COOLDOWN_SESSIONS, rng=self.rng)
        self.log = log or EventLog()
        self.path_memory = path_memory or PathMemory()
        self.dry_run = config.DRY_RUN if dry_run is None else bool(dry_run)
        self.use_browser = bool(use_browser)
        self.pacer_scale = pacer_scale if pacer_scale is not None else (0.05 if self.dry_run else 1.0)
        self.file_urls = bool(file_urls)
        self._log = logger or (lambda message: None)
        self.session_counter = 0
        self.errors: list[str] = []

    # ------------------------------------------------------------------
    def new_session_id(self) -> str:
        self.session_counter += 1
        return f"s{int(time.time()):x}-{uuid.uuid4().hex[:10]}"

    def plan_path(self) -> list[dict]:
        length = self.rng.randint(config.TOOLS_PER_SESSION_MIN,
                                 max(config.TOOLS_PER_SESSION_MIN, config.TOOLS_PER_SESSION_MAX))
        return ordered_path(self.tools, self.rng, length, self.path_memory.recent())

    def tool_url(self, tool: dict) -> str:
        """Absolute URL for a tool; ``--local`` serves the checked-out static copy."""
        local = local_url(config.SITE_ROOT, tool["path"])
        if local and (self.file_urls or not self.use_browser):
            return local
        return f"{config.site_origin()}/{tool['path'].lstrip('/')}"

    def smartlink_url(self) -> str:
        """Real SmartLink, or a local stand-in when --dry-run is active."""
        if self.dry_run:
            local = local_url(config.SITE_ROOT, "tools/url-shortener.html")
            if local:
                return local
        return config.SMARTLINK_URL

    def homepage_url(self) -> str:
        local = local_url(config.SITE_ROOT, "index.html")
        if local and (self.file_urls or not self.use_browser):
            return local
        return config.site_origin() + "/"

    # ------------------------------------------------------------------
    def _resolve_ip(self, proxy: Proxy | None, fingerprint: Fingerprint) -> str:
        """Real egress IP when cheaply available, else a stable proxy-derived label."""
        if proxy is None:
            return f"direct:{fingerprint.timezone.split('/')[-1].lower()}"
        if not self.dry_run:
            ip = self.proxy_pool.egress_ip(proxy)
            if ip:
                return ip
        return proxy.masked_ip

    def _exit_cleanly(self, driver, should_stop) -> None:
        """Fade out like a real user: scroll up a little, then close."""
        try:
            driver.execute_script("window.scrollBy({top: -Math.round(document.body.scrollHeight * 0.25),"
                                  " behavior: 'smooth'});")
        except Exception:  # noqa: BLE001 - cosmetic
            pass
        Pacer(self.rng, scale=self.pacer_scale).sleep(self.rng.uniform(0.4, 1.6), should_stop)

    # ------------------------------------------------------------------
    def run_session(self, worker_id: str = "w0", should_stop=None,
                    record: bool = True) -> SessionOutcome:
        """Execute one complete session and (optionally) write its log record."""
        session_id = self.new_session_id()
        started = time.time()
        fingerprint = self.fingerprint_pool.acquire()
        pacer = Pacer(self.rng, scale=self.pacer_scale)
        generator = InputGenerator(self.rng)
        path = self.plan_path()
        proxy = self.proxy_pool.acquire(worker_id, sticky_suffix=session_id[-8:])
        outcome = SessionOutcome(
            session_id=session_id, tool_used=path[0]["slug"], final_action="impression_only",
            ip_address="unknown", tools=path, path=tuple(t["slug"] for t in path),
            fingerprint=fingerprint, proxy=proxy.label if proxy else "direct",
            dwell_seconds=pacer.dwell_seconds, click_probability=pacer.click_probability,
            dry_run=self.dry_run, started_at=utc_now())
        driver = None
        backend = "stub"
        try:
            if self.use_browser:
                driver, backend = B.build_driver(fingerprint, proxy, log=self._log)
                outcome.driver_backend = backend
            else:
                driver = StubDriver(path, self.rng)
                outcome.driver_backend = "stub"

            outcome.ip_address = self._resolve_ip(proxy, fingerprint)

            # 1. Arrive like a real visitor (search/social referrer when available).
            if fingerprint.referrer and self.use_browser:
                driver.set_page_load_timeout(max(8, config.NAV_TIMEOUT_SECONDS // 2))
                self._log(f"[{session_id}] referrer {fingerprint.referrer[:40]}")
            driver.set_page_load_timeout(config.NAV_TIMEOUT_SECONDS)
            driver.get(self.homepage_url())
            outcome.pages_viewed += 1
            pacer.sleep(pacer.think(1.5, 5.0), should_stop)
            outcome.scroll_px += B.human_scroll(driver, pacer, self.rng.randint(2, 5), should_stop)

            # 2. Walk the weighted tool path, completing each real flow.
            for index, tool in enumerate(path):
                if should_stop is not None and should_stop():
                    outcome.status = "stopped_early"
                    break
                driver.get(self.tool_url(tool))
                outcome.pages_viewed += 1
                pacer.sleep(pacer.think(0.8, 2.6), should_stop)
                flow = flows.run_tool_flow(driver, generator, pacer, tool, should_stop)
                outcome.results_seen += int(flow.result_seen)
                outcome.uploads += flow.uploads
                outcome.scroll_px += flow.scrolled_px
                if index == 0:
                    outcome.tool_used = tool["slug"]
                if flow.error:
                    outcome.error = f"{tool['slug']}: {flow.error}"
                if self.dry_run and not self.use_browser:
                    outcome.ad_frames = max(outcome.ad_frames, 3)
            self.path_memory.remember(path)

            # 3. Impression window: stay visible long enough for Adsterra.
            if self.use_browser:
                outcome.ad_frames = len(B.collect_ad_frames(driver))
                status = B.ad_status(driver)
                outcome.ads_served = bool(status["served"])
                outcome.ads_blocked = tuple(status["blocked"])
                outcome.bytes_transferred = B.transfer_bytes(driver)
            else:
                outcome.ad_frames = 3
                outcome.ads_served = True
            remaining = max(0.0, outcome.dwell_seconds - (time.time() - started))
            if remaining > 0:
                pacer.sleep(remaining, should_stop)
            outcome.scroll_px += B.human_scroll(driver, pacer, self.rng.randint(1, 3), should_stop)

            # 4. Probabilistic SmartLink click, else clean exit.
            if pacer.will_click():
                target = self.smartlink_url()
                B.inject_smartlink(driver, target)
                outcome.smartlink = B.click_smartlink(driver, target, pacer)
                outcome.smartlink["smartlink_url"] = target
                outcome.final_action = "smartlink_click" if outcome.smartlink.get("clicked") else "impression_only"
                if not outcome.smartlink.get("clicked"):
                    outcome.error = outcome.error or f"smartlink click failed: {outcome.smartlink.get('error', '')}"
            else:
                outcome.final_action = "impression_only"
                self._exit_cleanly(driver, should_stop)

            if proxy:
                self.proxy_pool.report_success(proxy)
        except (TimeoutException, WebDriverException) as exc:
            outcome.status = "driver_error"
            outcome.error = f"{type(exc).__name__}: {exc}"[:200]
            outcome.final_action = "impression_only"
            if proxy:
                quarantined = self.proxy_pool.report_failure(proxy, outcome.error)
                if quarantined:
                    self._log(f"[{session_id}] proxy quarantined: {proxy.health_owner.label}")
            self.errors.append(outcome.error)
        except Exception as exc:  # noqa: BLE001 - a session must never kill a worker
            outcome.status = "error"
            outcome.error = f"{type(exc).__name__}: {exc}"[:200]
            self.errors.append(outcome.error)
        finally:
            if proxy:
                self.proxy_pool.release(proxy)
            if self.use_browser:
                B.quit_driver(driver)
            outcome.duration_seconds = time.time() - started
            outcome.finished_at = utc_now()
            if record:
                self.log.write(outcome.to_record())
        return outcome


class FakeRunner(SessionRunner):
    """Force the stub driver path (used by tests and ``--dry-run --no-browser``)."""

    def __init__(self, *args, **kwargs):
        kwargs["use_browser"] = False
        super().__init__(*args, **kwargs)
