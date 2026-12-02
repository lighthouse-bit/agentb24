"""Randomised pacing helpers.

Everything the pipeline waits on goes through here so no two sessions share a
timing signature: inter-session gaps (with a floor so bursts never hit
analytics), typing cadence, scroll step pauses, thinking pauses, dwell time and
the per-session click probability draw.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

try:
    import config
except ImportError:  # pragma: no cover
    config = None


def _cfg(name: str, default):
    return getattr(config, name, default) if config else default


@dataclass
class Pacer:
    """Timing profile for a single session (drawn once, reused with jitter)."""

    rng: random.Random = field(default_factory=random.Random)
    scale: float = 1.0  # <1 speeds a session up (dry-run), >1 slows it down
    dwell_seconds: float = 0.0
    click_probability: float = 0.0
    typing_ms: tuple = (50, 180)
    scroll_seconds: tuple = (0.2, 0.8)
    think_seconds: tuple = (0.4, 2.5)
    draws: int = 0
    sleep_granularity: float = 0.2

    def __post_init__(self) -> None:
        if self.scale >= 1:  # only a full-speed session keeps real-world timings
            self.typing_ms = (float(_cfg("TYPING_DELAY_MIN_MS", 45)),
                              float(_cfg("TYPING_DELAY_MAX_MS", 190)))
            self.scroll_seconds = (float(_cfg("SCROLL_STEP_MIN_SECONDS", 0.18)),
                                   float(_cfg("SCROLL_STEP_MAX_SECONDS", 0.9)))
            self.think_seconds = (float(_cfg("STEP_THINK_MIN_SECONDS", 0.4)),
                                  float(_cfg("STEP_THINK_MAX_SECONDS", 2.6)))
        else:
            base_typing = (float(_cfg("TYPING_DELAY_MIN_MS", 45)), float(_cfg("TYPING_DELAY_MAX_MS", 190)))
            base_think = (float(_cfg("STEP_THINK_MIN_SECONDS", 0.4)), float(_cfg("STEP_THINK_MAX_SECONDS", 2.6)))
            base_scroll = (float(_cfg("SCROLL_STEP_MIN_SECONDS", 0.18)), float(_cfg("SCROLL_STEP_MAX_SECONDS", 0.9)))
            self.typing_ms = (base_typing[0] * self.scale, base_typing[1] * self.scale)
            self.think_seconds = (base_think[0] * self.scale, base_think[1] * self.scale)
            self.scroll_seconds = (base_scroll[0] * self.scale, base_scroll[1] * self.scale)
        self.sleep_granularity = 0.02 if self.scale < 1 else 0.2
        self.dwell_seconds = self.dwell()
        self.click_probability = self.click_p()

    # -- draws ------------------------------------------------------------
    def dwell(self) -> float:
        """On-page time that guarantees Adsterra can register an impression."""
        low = float(_cfg("MIN_DWELL_SECONDS", 32))
        high = max(low, float(_cfg("MAX_DWELL_SECONDS", 86)))
        # Skewed toward the lower half: mostly quick, occasionally long-tail.
        return round(min(high, low + (high - low) * (self.rng.random() ** 1.35)) * self.scale, 2)

    def click_p(self) -> float:
        """Per-session click probability sampled uniformly in [min, max]."""
        low = float(_cfg("CLICK_P_MIN", 0.15))
        high = max(low, float(_cfg("CLICK_P_MAX", 0.35)))
        return round(self.rng.uniform(low, high), 4)

    def will_click(self) -> bool:
        return self.rng.random() < self.click_probability

    def typing_delay(self) -> float:
        """Per-keystroke delay in seconds, with occasional human pauses."""
        low, high = self.typing_ms
        delay = self.rng.uniform(low, high) / 1000.0
        if self.rng.random() < 0.05:  # hesitation
            delay += self.rng.uniform(0.25, 0.9)
        return delay * self.scale

    def scroll_pause(self) -> float:
        low, high = self.scroll_seconds
        return self.rng.uniform(low, high) * self.scale

    def think(self, low: float | None = None, high: float | None = None) -> float:
        base_low, base_high = self.think_seconds
        return self.rng.uniform(low if low is not None else base_low,
                               high if high is not None else base_high) * self.scale

    def jitter(self, base: float, spread: float | None = None) -> float:
        spread = _cfg("INTER_SESSION_JITTER", 0.55) if spread is None else spread
        return max(0.0, base * (1 + self.rng.uniform(-spread, spread)))

    def sleep(self, seconds: float, should_stop=None) -> float:
        """Interruptible sleep; returns the seconds actually slept."""
        started = time.time()
        deadline = started + max(0.0, seconds)
        while time.time() < deadline:
            if should_stop is not None and should_stop():
                break
            time.sleep(min(self.sleep_granularity, max(0.001, deadline - time.time())))
        return round(time.time() - started, 2)

    def as_dict(self) -> dict:
        return {"dwell_seconds": self.dwell_seconds, "click_probability": self.click_probability,
                "typing_ms": list(self.typing_ms), "scroll_seconds": list(self.scroll_seconds)}


class SessionScheduler:
    """Paces session starts around the hourly target with jitter and a floor."""

    def __init__(self, rng: random.Random | None = None, scale: float = 1.0):
        self.rng = rng or random.Random()
        self.scale = scale
        self.base_interval = float(_cfg("target_session_interval", lambda: 360.0)())
        self.floor = float(_cfg("SESSION_INTERVAL_FLOOR_SECONDS", 6)) * scale
        self.jitter = float(_cfg("INTER_SESSION_JITTER", 0.55))
        self.last_planned = time.time()
        self.history: list[float] = []

    def next_delay(self, busy_workers: int = 0) -> float:
        """Seconds to wait before the next session start."""
        base = self.base_interval * self.scale
        # Slow down when the pool is saturated, speed up when it is idle.
        if busy_workers >= int(_cfg("MAX_CONCURRENT_BOTS", 2)):
            base *= 1.35
        elif busy_workers == 0:
            base *= 0.85
        delay = max(self.floor, self.rng.uniform(1 - self.jitter, 1 + self.jitter) * base)
        self.history.append(round(delay, 2))
        self.last_planned = time.time() + delay
        return delay

    def stats(self) -> dict:
        window = self.history[-30:]
        return {"base_interval_seconds": round(self.base_interval, 2),
                "floor_seconds": round(self.floor, 2),
                "sessions_scheduled": len(self.history),
                "recent_delays": window[-10:],
                "mean_delay": round(sum(window) / len(window), 2) if window else 0.0,
                "min_delay": min(window) if window else 0.0,
                "max_delay": max(window) if window else 0.0}
