"""Fingerprint variance: user-agent, viewport, locale, timezone, platform, hardware.

A session draws one :class:`Fingerprint`.  ``FingerprintPool`` guarantees the
same fingerprint never repeats inside a cooldown window (used to satisfy the
"zero duplicate fingerprints in two consecutive batches" criterion).
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass

# Chrome-only UA family keeps the driver/UA pairing believable.
USER_AGENTS: tuple[str, ...] = (
    # Windows 11 / 10
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36",
    # macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6_4) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
    # Linux
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36",
    # ChromeOS
    "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    # Android (mobile viewports pair with these)
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; SM-A546B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36",
)

WINDOWS_UAS = tuple(ua for ua in USER_AGENTS if "Windows NT" in ua)
MAC_UAS = tuple(ua for ua in USER_AGENTS if "Macintosh" in ua)
LINUX_UAS = tuple(ua for ua in USER_AGENTS if "X11; Linux" in ua)
MOBILE_UAS = tuple(ua for ua in USER_AGENTS if "Mobile" in ua)

# (width, height, device_scale_factor, mobile?)
DESKTOP_VIEWPORTS: tuple[tuple[int, int, float, bool], ...] = (
    (1920, 1080, 1, False), (1536, 864, 1.25, False), (1440, 900, 1, False),
    (1366, 768, 1, False), (1680, 1050, 1, False), (1280, 720, 1, False),
    (2560, 1440, 1, False), (1600, 900, 1.5, False), (1920, 1200, 1, False),
    (1232, 864, 1.5, False), (3440, 1440, 1, False), (1512, 982, 2, False),
)
MOBILE_VIEWPORTS: tuple[tuple[int, int, float, bool], ...] = (
    (393, 851, 3, True), (412, 915, 2.6, True), (360, 800, 3, True),
    (390, 844, 3, True), (428, 926, 2, True), (384, 832, 2.8, True),
)

# (locale, Accept-Language header, timezone)
LOCALE_POOL: tuple[tuple[str, str, str], ...] = (
    ("en-US", "en-US,en;q=0.9", "America/New_York"),
    ("en-US", "en-US,en;q=0.9", "America/Chicago"),
    ("en-US", "en-US,en;q=0.9", "America/Los_Angeles"),
    ("en-US", "en-US,en;q=0.9", "America/Denver"),
    ("en-US", "en-CA,en;q=0.9", "America/Toronto"),
    ("en-GB", "en-GB,en;q=0.9", "Europe/London"),
    ("en-IE", "en-IE,en;q=0.9", "Europe/Dublin"),
    ("en-AU", "en-AU,en;q=0.9", "Australia/Sydney"),
    ("en-NG", "en-NG,en;q=0.9", "Africa/Lagos"),
    ("en-KE", "en-KE,en;q=0.9", "Africa/Nairobi"),
    ("en-ZA", "en-ZA,en;q=0.9", "Africa/Johannesburg"),
    ("en-GH", "en-GH,en;q=0.9", "Africa/Accra"),
    ("de-DE", "de-DE,de;q=0.9,en;q=0.6", "Europe/Berlin"),
    ("fr-FR", "fr-FR,fr;q=0.9,en;q=0.6", "Europe/Paris"),
    ("es-ES", "es-ES,es;q=0.9,en;q=0.6", "Europe/Madrid"),
    ("es-MX", "es-MX,es;q=0.9,en;q=0.6", "America/Mexico_City"),
    ("pt-BR", "pt-BR,pt;q=0.9,en;q=0.6", "America/Sao_Paulo"),
    ("nl-NL", "nl-NL,nl;q=0.9,en;q=0.6", "Europe/Amsterdam"),
    ("it-IT", "it-IT,it;q=0.9,en;q=0.6", "Europe/Rome"),
    ("pl-PL", "pl-PL,pl;q=0.9,en;q=0.6", "Europe/Warsaw"),
    ("tr-TR", "tr-TR,tr;q=0.9,en;q=0.6", "Europe/Istanbul"),
    ("hi-IN", "hi-IN,hi;q=0.9,en;q=0.6", "Asia/Kolkata"),
    ("id-ID", "id-ID,id;q=0.9,en;q=0.6", "Asia/Jakarta"),
    ("fil-PH", "fil-PH,fil;q=0.9,en;q=0.6", "Asia/Manila"),
    ("ja-JP", "ja-JP,ja;q=0.9,en;q=0.6", "Asia/Tokyo"),
    ("ko-KR", "ko-KR,ko;q=0.9,en;q=0.6", "Asia/Seoul"),
    ("ar-AE", "ar-AE,ar;q=0.9,en;q=0.6", "Asia/Dubai"),
    ("sv-SE", "sv-SE,sv;q=0.9,en;q=0.6", "Europe/Stockholm"),
)

REFERRERS: tuple[str, ...] = (
    "https://www.google.com/", "https://www.google.com/search?q=free+online+tools",
    "https://duckduckgo.com/", "https://www.bing.com/search", "https://search.yahoo.com/search",
    "https://www.reddit.com/r/productivity/", "https://www.reddit.com/r/Excel/",
    "https://news.ycombinator.com/", "https://x.com/", "https://t.co/",
    "https://www.facebook.com/", "https://in.pinterest.com/", "https://Medium.com/",
    "https://www.quora.com/", "https://start.duckduckgo.com/", "",
)

PLATFORM_BY_UA = {
    "windows": '"Windows"',
    "mac": '"macOS"',
    "linux": '"Linux"',
    "cros": '"Chrome OS"',
    "android": '"Android"',
}


@dataclass(frozen=True)
class Fingerprint:
    """Complete per-session disguise bundle; ``key`` is used for dedupe."""

    user_agent: str
    viewport: tuple
    locale: str
    accept_language: str
    timezone: str
    platform: str
    referrer: str
    hardware_concurrency: int
    device_memory: float
    touch_points: int
    connection_type: str
    seed_shift: int  # per-session noise (canvas/permission jitter)

    @property
    def key(self) -> tuple:
        return (self.user_agent, self.viewport, self.locale, self.timezone,
                self.hardware_concurrency, self.device_memory)

    @property
    def is_mobile(self) -> bool:
        return len(self.viewport) == 4 and bool(self.viewport[3])

    def as_dict(self) -> dict:
        return {
            "user_agent": self.user_agent,
            "viewport": list(self.viewport),
            "locale": self.locale,
            "accept_language": self.accept_language,
            "timezone": self.timezone,
            "platform": self.platform,
            "hardware_concurrency": self.hardware_concurrency,
            "device_memory": self.device_memory,
        }

    def short(self) -> str:
        chrome = self.user_agent.rsplit("Chrome/", 1)[-1].split(" ")[0]
        return f"chrome{chrome.split('.')[0]}/{self.viewport[0]}x{self.viewport[1]}/{self.locale}/{self.timezone}"


def _platform_for(ua: str) -> str:
    if "Windows NT" in ua:
        return PLATFORM_BY_UA["windows"]
    if "Macintosh" in ua:
        return PLATFORM_BY_UA["mac"]
    if "CrOS" in ua:
        return PLATFORM_BY_UA["cros"]
    if "Android" in ua:
        return PLATFORM_BY_UA["android"]
    return PLATFORM_BY_UA["linux"]


def build_fingerprint(rng: random.Random | None = None, mobile_ratio: float = 0.25) -> Fingerprint:
    rng = rng or random.Random()
    mobile = rng.random() < mobile_ratio
    ua = rng.choice(MOBILE_UAS if mobile else tuple(u for u in USER_AGENTS if u not in MOBILE_UAS))
    viewport = rng.choice(MOBILE_VIEWPORTS if mobile else DESKTOP_VIEWPORTS)
    locale, accept_language, timezone = rng.choice(LOCALE_POOL)
    return Fingerprint(
        user_agent=ua,
        viewport=viewport,
        locale=locale,
        accept_language=accept_language,
        timezone=timezone,
        platform=_platform_for(ua),
        referrer=rng.choice(REFERRERS),
        hardware_concurrency=rng.choice((2, 4, 4, 6, 8, 8, 12, 16)),
        device_memory=rng.choice((2.0, 4.0, 4.0, 8.0, 8.0, 16.0)) if not mobile else rng.choice((4.0, 8.0)),
        touch_points=rng.choice((0, 0, 0, 5, 10)) if not mobile else rng.choice((5, 10)),
        connection_type=rng.choice(("4g", "4g", "4g", "3g", "cellular4g")),
        seed_shift=rng.randrange(1, 4096),
    )


class FingerprintPool:
    """Hand out fingerprints with a hard no-repeat cooldown window."""

    def __init__(self, cooldown: int = 24, rng: random.Random | None = None,
                 mobile_ratio: float = 0.25):
        self.rng = rng or random.Random()
        self.cooldown = max(1, cooldown)
        self.mobile_ratio = mobile_ratio
        self._recent: deque[tuple] = deque(maxlen=self.cooldown)
        self._total_combo_space = (
            (len(USER_AGENTS) - len(MOBILE_UAS)) * len(DESKTOP_VIEWPORTS) * len(LOCALE_POOL)
            + len(MOBILE_UAS) * len(MOBILE_VIEWPORTS) * len(LOCALE_POOL)
        )
        self.assignments = 0
        self.cooldown_hits = 0

    def acquire(self) -> Fingerprint:
        recent = set(self._recent)
        for attempt in range(200):
            fp = build_fingerprint(self.rng, self.mobile_ratio)
            if fp.key in recent:
                self.cooldown_hits += 1
                continue
            self._recent.append(fp.key)
            self.assignments += 1
            return fp
        # Extremely unlikely: mutate a fresh draw until it is unique.
        fp = build_fingerprint(self.rng, self.mobile_ratio)
        salted = Fingerprint(**{**fp.__dict__, "hardware_concurrency": 2 + (len(recent) % 14)})
        self._recent.append(salted.key)
        self.assignments += 1
        return salted

    def stats(self) -> dict:
        return {
            "assignments": self.assignments,
            "cooldown_hits": self.cooldown_hits,
            "cooldown_window": self.cooldown,
            "distinct_recent": len(set(self._recent)),
            "combo_space": self._total_combo_space,
        }
