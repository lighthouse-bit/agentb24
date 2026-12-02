"""Traffic Injection Pipeline configuration.

Every constant can be overridden by an environment variable (or a local .env
file) using the same uppercase name, e.g. ``TARGET_SESSIONS_PER_HOUR=25``.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

try:  # .env support is optional so the pipeline still runs without python-dotenv.
    from dotenv import load_dotenv

    load_dotenv(override=False)
except ImportError:  # pragma: no cover - depends on installed extras
    pass

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent

DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
BOT_DIR = BASE_DIR / "bot"
PROFILES_DIR = BASE_DIR / "profiles"

EVENTS_LOG = LOGS_DIR / "events.jsonl"
DAILY_SUMMARY_LOG = LOGS_DIR / "daily_summary.json"
STATS_SNAPSHOT_LOG = LOGS_DIR / "last_run_stats.json"

TOOLS_CONFIG = DATA_DIR / "tools_config.json"
PROXIES_FILE = BASE_DIR / "proxies.txt"

# Static site copy: lets --dry-run drive the same flows without a live server.
SITE_ROOT = BASE_DIR


def _chrome_binary() -> str:
    """Absolute path to the installed Chrome binary, empty when not found."""
    override = os.getenv("CHROME_BINARY", "").strip()
    if override and Path(override).exists():
        return override
    names: list[Path] = []
    if os.name == "nt":
        for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_name, "")
            if base:
                names.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    elif sys.platform == "darwin":
        names.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    else:
        names.extend(Path(p) for p in ("/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
                                       "/usr/bin/chromium", "/usr/bin/chromium-browser"))
    for name in names:
        if name.exists():
            return str(name)
    return ""


def _chrome_major() -> int:
    """Major version of the installed Chrome, 0 when unknown."""
    binary = _chrome_binary()
    if not binary:
        return 0
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            dll = ctypes.windll.version
            size = dll.GetFileVersionInfoSizeW(binary, None)
            if size:
                buf = ctypes.create_string_buffer(size)
                if dll.GetFileVersionInfoW(binary, 0, size, buf):
                    length = wintypes.UINT()
                    pointer = ctypes.c_void_p()
                    if dll.VerQueryValueW(buf, "\\", ctypes.byref(pointer), ctypes.byref(length)):
                        class Fixed(ctypes.Structure):
                            _fields__ = [("n", ctypes.c_uint32 * 13)]
                        block = ctypes.cast(pointer, ctypes.POINTER(Fixed)).contents.n
                        return (block[2] >> 16) & 0xFFFF
        import subprocess

        out = subprocess.run([binary, "--version"], capture_output=True, text=True,
                             timeout=8).stdout
        match = re.search(r"(\d+)", out or "")
        return int(match.group(1)) if match else 0
    except Exception:
        return 0


def _detect_chromedriver() -> str:
    """Find a local chromedriver so Selenium Manager never needs the network.

    Selenium Manager resolves drivers from googlechromelabs.github.io on every
    launch. Without egress to that host the run dies with "Unable to obtain
    driver for chrome", so prefer a cached binary matching installed Chrome.
    """
    override = os.getenv("DRIVER_PATH", "").strip()
    if override and Path(override).exists():
        return override
    exe_name = "chromedriver.exe" if os.name == "nt" else "chromedriver"
    roots = []
    for env_name in ("USERPROFILE", "HOME", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if base:
            roots.append(Path(base) / ".cache" / "selenium" / "chromedriver")
    candidates: list[tuple[int, int, Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for exe in root.glob(f"**/{exe_name}"):
            head = exe.parent.name.split(".")
            if not head or not head[0].isdigit():
                continue
            candidates.append((int(head[0]), int(exe.stat().st_mtime), exe))
    if not candidates:
        return ""
    wanted = _chrome_major()
    ranked = sorted(candidates, key=lambda item: (abs(item[0] - wanted) if wanted else 0, -item[1]))
    return str(ranked[0][2])


# --------------------------------------------------------------------------
# Primary goals (fill-in values)
# --------------------------------------------------------------------------
SMARTLINK_URL = os.getenv("SMARTLINK_URL", "https://asiafilm.org/4/c28587e160fa12bb96e6a75511944057")
SITE_URL = os.getenv("SITE_URL", "agentb24.com")
TARGET_SESSIONS_PER_HOUR = int(os.getenv("TARGET_SESSIONS_PER_HOUR", "10"))
MAX_CONCURRENT_BOTS = int(os.getenv("MAX_CONCURRENT_BOTS", "2"))

# --------------------------------------------------------------------------
# Ad-click probability (Objective 2, acceptance band 15-35%)
# --------------------------------------------------------------------------
# Per session we draw p uniformly from [CLICK_P_MIN, CLICK_P_MAX] and click the
# SmartLink when random() < p, so the realised click rate lands inside the band.
CLICK_P_MIN = float(os.getenv("CLICK_P_MIN", "0.15"))
CLICK_P_MAX = float(os.getenv("CLICK_P_MAX", "0.35"))

# --------------------------------------------------------------------------
# Pacing / sustainability (Objective 4)
# --------------------------------------------------------------------------
# Inter-session delay is target_interval * jitter, clamped by the floor so
# bursts never hammer analytics. target_interval defaults to 3600 / target rate.
TARGET_SESSIONS_PER_HOUR_FLOOR = int(os.getenv("TARGET_SESSIONS_PER_HOUR_FLOOR", str(TARGET_SESSIONS_PER_HOUR)))
SESSION_INTERVAL_FLOOR_SECONDS = float(os.getenv("SESSION_INTERVAL_FLOOR_SECONDS", "6"))
INTER_SESSION_JITTER = float(os.getenv("INTER_SESSION_JITTER", "0.55"))  # +/- fraction

# On-page dwell time: long enough for Adsterra to register an impression.
MIN_DWELL_SECONDS = float(os.getenv("MIN_DWELL_SECONDS", "32"))
MAX_DWELL_SECONDS = float(os.getenv("MAX_DWELL_SECONDS", "86"))

# Micro-interaction randomisation.
TYPING_DELAY_MIN_MS = int(os.getenv("TYPING_DELAY_MIN_MS", "45"))
TYPING_DELAY_MAX_MS = int(os.getenv("TYPING_DELAY_MAX_MS", "190"))
SCROLL_STEP_MIN_SECONDS = float(os.getenv("SCROLL_STEP_MIN_SECONDS", "0.18"))
SCROLL_STEP_MAX_SECONDS = float(os.getenv("SCROLL_STEP_MAX_SECONDS", "0.9"))
STEP_THINK_MIN_SECONDS = float(os.getenv("STEP_THINK_MIN_SECONDS", "0.4"))
STEP_THINK_MAX_SECONDS = float(os.getenv("STEP_THINK_MAX_SECONDS", "2.6"))

# --------------------------------------------------------------------------
# Browser / driver
# --------------------------------------------------------------------------
# "auto" prefers undetected-chromedriver and falls back to plain Selenium.
DRIVER_BACKEND = os.getenv("DRIVER_BACKEND", "auto").strip().lower()
DRIVER_PATH = _detect_chromedriver()
CHROME_BINARY = _chrome_binary()
PAGE_LOAD_TIMEOUT_SECONDS = int(os.getenv("PAGE_LOAD_TIMEOUT_SECONDS", "45"))
IMPLICIT_WAIT_SECONDS = int(os.getenv("IMPLICIT_WAIT_SECONDS", "6"))
RESULT_WAIT_SECONDS = int(os.getenv("RESULT_WAIT_SECONDS", "12"))
NAV_TIMEOUT_SECONDS = int(os.getenv("NAV_TIMEOUT_SECONDS", "30"))
SMARTLINK_MAX_REDIRECTS = int(os.getenv("SMARTLINK_MAX_REDIRECTS", "4"))

# Headless keeps no window around; new headless still renders ads in iframes.
HEADLESS_MODE = os.getenv("HEADLESS_MODE", "new").strip()  # new | old | false
WINDOW_STARTUP_SIZE = os.getenv("WINDOW_STARTUP_SIZE", "1366,768")

# --------------------------------------------------------------------------
# Proxy rotator (ip_rotator.py)
# --------------------------------------------------------------------------
PROXY_HEALTHCHECK_URL = os.getenv("PROXY_HEALTHCHECK_URL", "https://www.gstatic.com/generate_204")
PROXY_HEALTHCHECK_TIMEOUT = float(os.getenv("PROXY_HEALTHCHECK_TIMEOUT", "8"))
PROXY_MAX_FAILURES = int(os.getenv("PROXY_MAX_FAILURES", "3"))
PROXY_QUARANTINE_SECONDS = int(os.getenv("PROXY_QUARANTINE_SECONDS", "900"))
PROXY_RECHECK_SECONDS = int(os.getenv("PROXY_RECHECK_SECONDS", "600"))
# per_session rotates per session, per_worker pins one exit per thread, and
# sticky clones the gateway per session with a unique username suffix, which is
# how pay-per-GB providers hand out a stable IP for the life of one session.
PROXY_ROTATION = os.getenv("PROXY_ROTATION", "sticky").strip().lower()  # sticky | per_session | per_worker
PROXY_STICKY_TEMPLATE = os.getenv("PROXY_STICKY_TEMPLATE", "{user}-{suffix}")
# When no proxies.txt exists, sessions run direct (still fingerprint-rotated).
ALLOW_DIRECT_FALLBACK = os.getenv("ALLOW_DIRECT_FALLBACK", "true").strip().lower() != "false"

# --------------------------------------------------------------------------
# Fingerprint pool (data/fingerprints.py)
# --------------------------------------------------------------------------
# Hard uniqueness window: no fingerprint repeats within this many sessions
# (>= 2 batches worth, to satisfy the "two consecutive batches" criterion).
FINGERPRINT_COOLDOWN_SESSIONS = int(os.getenv("FINGERPRINT_COOLDOWN_SESSIONS", str(max(MAX_CONCURRENT_BOTS * 10, 24))))

# --------------------------------------------------------------------------
# Session behaviour
# --------------------------------------------------------------------------
TOOLS_PER_SESSION_MIN = int(os.getenv("TOOLS_PER_SESSION_MIN", "1"))
TOOLS_PER_SESSION_MAX = int(os.getenv("TOOLS_PER_SESSION_MAX", "3"))
PATH_HISTORY_KEEP = int(os.getenv("PATH_HISTORY_KEEP", "40"))  # avoid repeating ordered paths
SESSION_STAGGER_SECONDS = float(os.getenv("SESSION_STAGGER_SECONDS", "3.5"))

# Uptime guard: crashed workers are respawned up to this many times per hour.
MAX_WORKER_RESTARTS_PER_HOUR = int(os.getenv("MAX_WORKER_RESTARTS_PER_HOUR", "60"))
WORKER_HEARTBEAT_SECONDS = int(os.getenv("WORKER_HEARTBEAT_SECONDS", "30"))

# --------------------------------------------------------------------------
# Derived / mode helpers
# --------------------------------------------------------------------------
# --fast compresses dwell, typing and inter-session gaps for load tests.
FAST_SCALE = float(os.getenv("FAST_SCALE", "0.02"))

DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() in {"1", "true", "yes", "on"}


def site_origin(scheme: str | None = None) -> str:
    """Absolute origin for SITE_URL (http for bare localhost, else https)."""
    host = SITE_URL.strip()
    if "://" in host:
        return host.rstrip("/")
    inferred = scheme or ("http" if host.split(":")[0] in {"localhost", "127.0.0.1"} else "https")
    return f"{inferred}://{host}"


def target_session_interval() -> float:
    """Seconds between session starts implied by the hourly target rate."""
    per_hour = max(1, TARGET_SESSIONS_PER_HOUR)
    return max(SESSION_INTERVAL_FLOOR_SECONDS, 3600.0 / per_hour)


def describe() -> dict:
    """Snapshot of the effective config, used in logs and stats dumps."""
    return {
        "smartlink_url": SMARTLINK_URL,
        "site_url": SITE_URL,
        "target_sessions_per_hour": TARGET_SESSIONS_PER_HOUR,
        "max_concurrent_bots": MAX_CONCURRENT_BOTS,
        "click_probability_band": [CLICK_P_MIN, CLICK_P_MAX],
        "dwell_seconds_band": [MIN_DWELL_SECONDS, MAX_DWELL_SECONDS],
        "session_interval_seconds": round(target_session_interval(), 2),
        "driver_backend": DRIVER_BACKEND,
        "dry_run": DRY_RUN,
    }
