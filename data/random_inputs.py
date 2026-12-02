"""Procedural input generation for the traffic pipeline.

Every value a simulated user "types" comes from here: realistic loan/money
ranges, names, emails, sentences, slider positions, dropdown choices, dates,
URLs and file payloads.  All helpers take an optional ``rng`` so a session can
reproduce its own stream and so batches never share identical values.
"""

from __future__ import annotations

import random
import string
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable, Sequence

try:  # Faker is a declared dependency but stay importable without it.
    from faker import Faker

    _FAKER: Faker | None = Faker()
except ImportError:  # pragma: no cover
    _FAKER = None

# --------------------------------------------------------------------------
# Domain pools
# --------------------------------------------------------------------------
EMAIL_DOMAINS = (
    "gmail.com", "outlook.com", "yahoo.com", "protonmail.com", "icloud.com",
    "hotmail.com", "zohomail.com", "fastmail.com", "hey.com", "pm.me",
)

# (name, min, max, typical decimals) - plausible money ranges per use case.
MONEY_SCENARIOS = (
    ("personal loan", 1_000, 45_000, 0),
    ("auto loan", 4_000, 75_000, 0),
    ("mortgage", 60_000, 650_000, 0),
    ("student loan", 2_500, 120_000, 0),
    ("small business loan", 5_000, 250_000, 0),
    ("credit card balance", 300, 22_000, 2),
    ("invoice total", 120, 9_500, 2),
    ("monthly budget", 400, 8_000, 0),
    ("tip bill", 18, 320, 2),
    ("savings goal", 500, 90_000, 0),
)

PERCENT_INTENTS = (2.5, 3.2, 4.75, 5, 6.9, 7.5, 8.25, 9.99, 11.4, 12, 14.6, 18.9, 22.5, 24.99)

LOREM_SENTENCES = (
    "The quick brown fox jumps over the lazy dog while the analytics dashboard loads.",
    "Traffic quality matters more than raw volume for long term ad revenue.",
    "Sessions that finish a real tool flow look identical to organic visitors.",
    "Dwell time and scroll depth are the two signals ad networks watch most closely.",
    "A diversified referral mix keeps a campaign from tripping fraud heuristics.",
    "Randomised typing cadence reads far more human than instant form fill.",
    "Every session should complete the tool before any ad interaction happens.",
    "Pacing bursts below the analytics floor keeps hourly graphs smooth.",
    "Unique fingerprints across consecutive batches defeat naive dedupe rules.",
    "Impressions register once the creative has been visible and in view.",
    "Concurrency limits keep the browser pool stable on modest hardware.",
    "Proxy health checks remove dead exits before they waste a session.",
    "Weighted pathing sends traffic to the tools with the best inventory fill.",
    "Never visit the same ordered tool path twice inside the history window.",
    "Graceful shutdown dumps stats so restarts never lose accounting.",
)

PRODUCT_NOUNS = ("wireless headphones", "standing desk", "camping tent", "espresso machine",
                 "road bike", "mechanical keyboard", "air fryer", "hiking boots",
                 "projector", "robot vacuum", "surfboard", "graphic tablet")
CITIES = ("Lagos", "Nairobi", "Accra", "Cape Town", "London", "Toronto", "Berlin",
          "Austin", "Dublin", "Manila", "Jakarta", "Warsaw", "Lisbon", "Bogota")
JOBS = ("product designer", "backend engineer", "nurse", "teacher", "logistics analyst",
        "content writer", "electrician", "data analyst", "barista", "accountant",
        "project manager", "pharmacy technician")
COMPANIES = ("Northwind Labs", "Bluepeak Digital", "Kite & Co", "Vertex Freight",
             "Lumen Studio", "Harbor Foods", "Quanta Systems", "Willow Health")
FIRST_NAMES = ("Ada", "Marcus", "Priya", "Tomás", "Yuki", "Amara", "Ivan", "Sofia",
               "Kwame", "Elena", "Noah", "Zainab", "Diego", "Mei", "Oscar", "Fatima")
LAST_NAMES = ("Okafor", "Silva", "Novak", "Haddad", "Kimura", "Adeyemi", "Kowalski",
              "Duarte", "Petrov", "Mensah", "Nakamura", "Bello", "Ferrari", "Ortega")
SEARCH_QUERIES = ("free pdf merger no signup", "how to calculate emi manually",
                  "qr code generator for wifi", "convert csv to json online",
                  "word counter for blog post", "percentage calculator tip",
                  "youtube money calculator rpm", "password generator strong")

JSON_SAMPLES = (
    '{"tool":"pdf merger","users":184,"uptime":99.7,"tags":["ads","tools"]}',
    '{"id":4712,"name":"Q3 campaign","channels":["search","native"],"spend":2450.75}',
    '{"visitor":{"country":"NG","device":"desktop"},"events":["view","click"]}',
    '[{"hour":9,"sessions":7},{"hour":10,"sessions":11},{"hour":11,"sessions":9}]',
)

CSV_SAMPLES = (
    "campaign,sessions,clicks\nalpha,312,44\nbravo,208,31\ncharlie,97,12\n",
    "tool,visits,bounce\nword-counter,842,0.31\nqr-code-generator,655,0.24\n",
)

SQL_SAMPLES = (
    "select tool, count(*) c from visits where ts > date('now','-7 day') group by tool having c > 10 order by c desc;",
    "update tools set score = score * 1.05 where category = 'calculators' and active = 1;",
)

REGEX_SAMPLES = (
    (r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "gi"),
    (r"\\b\\d{3}-\\d{2}-\\d{4}\\b", "g"),
    (r"^https?://[\\w.-]+(?:/\\S*)?$", "i"),
)

PEN_NAMES = ("A. Bello", "J. Cartwright", "M. Osei", "R. Tanaka", "S. Lindqvist")


# --------------------------------------------------------------------------
# Seedable generator
# --------------------------------------------------------------------------
@dataclass
class InputGenerator:
    """One generator per session so a session's values never repeat internally."""

    rng: random.Random = field(default_factory=random.Random)
    _used_words: set = field(default_factory=set, repr=False)

    # -- primitives -------------------------------------------------------
    def choice(self, options: Sequence):
        return self.rng.choice(list(options))

    def integer(self, low: int, high: int) -> int:
        lo, hi = sorted((int(low), int(high)))
        return self.rng.randint(lo, hi)

    def money(self, scenario: str | None = None, low: float | None = None,
              high: float | None = None, decimals: int | None = None) -> str:
        if scenario:
            _, lo, hi, dec = next((s for s in MONEY_SCENARIOS if s[0] == scenario), MONEY_SCENARIOS[0])
        elif low is not None and high is not None:
            lo, hi, dec = low, high, decimals if decimals is not None else 2
        else:
            _, lo, hi, dec = self.rng.choice(MONEY_SCENARIOS)
        if decimals is not None:
            dec = decimals
        # Bias toward round-ish numbers a real person would type.
        value = self.rng.uniform(lo, hi)
        if dec == 0 and self.rng.random() < 0.55:
            value = round(value / 500) * 500 or round(value)
        elif dec:
            value = round(value, dec)
        return f"{value:.{dec}f}".rstrip("0").rstrip(".") if dec else f"{int(value)}"

    def money_range(self) -> tuple[str, str]:
        """Two related money values, e.g. old price / new price."""
        base = float(self.money(low=25, high=9_000, decimals=2))
        delta = base * self.rng.uniform(-0.4, 0.6)
        return f"{base:.2f}", f"{max(1.0, base + delta):.2f}"

    def percent(self, low: float = 1.0, high: float = 95.0, allow_half: bool = True) -> str:
        if allow_half and self.rng.random() < 0.5:
            return str(self.choice([p for p in PERCENT_INTENTS if low <= p <= high] or [5]))
        return f"{self.rng.uniform(low, high):.1f}"

    def slider(self, low: float, high: float, step: float | None = None) -> str:
        low, high = sorted((float(low), float(high)))
        value = self.rng.uniform(low, high)
        if step:
            steps = max(1, round((high - low) / float(step)))
            value = low + round((value - low) / float(step)) * float(step)
            value = round(low + steps * 0 + (round((value - low) / float(step)) * float(step)), 6)
        text = f"{value:.4f}".rstrip("0").rstrip(".")
        return text if "." in text or self.rng.random() < 0.5 else text + ".0"

    # -- identity ---------------------------------------------------------
    def person_name(self) -> str:
        if _FAKER and self.rng.random() < 0.6:
            return _FAKER.name()
        return f"{self.choice(FIRST_NAMES)} {self.choice(LAST_NAMES)}"

    def email(self, name: str | None = None) -> str:
        person = name or self.person_name()
        parts = [p for p in person.lower().split() if p.isalpha()]
        seed = "".join(parts) + str(self.integer(1, 998)) if parts else f"user{self.integer(1000, 9999)}"
        seed = "".join(ch for ch in seed if ch in string.ascii_lowercase + string.digits)
        return f"{seed[:24]}@{self.choice(EMAIL_DOMAINS)}"

    def phone(self) -> str:
        return f"+1{self.integer(200, 989)}{self.integer(100, 999)}{self.integer(1000, 9999)}"

    def job_title(self) -> str:
        return self.choice(JOBS).title()

    def company(self) -> str:
        return self.choice(COMPANIES)

    def city(self) -> str:
        return self.choice(CITIES)

    def username(self) -> str:
        return f"{self.choice(FIRST_NAMES).lower()}{self.integer(10, 9999)}"

    # -- text -------------------------------------------------------------
    def sentence(self) -> str:
        return self.rng.choice(LOREM_SENTENCES)

    def paragraph(self, sentences: int | None = None) -> str:
        count = sentences or self.integer(2, 5)
        pool = list(LOREM_SENTENCES)
        self.rng.shuffle(pool)
        return " ".join(pool[:count])

    def article(self, min_chars: int = 320, max_chars: int = 1_400) -> str:
        low, high = sorted((int(min_chars), int(max_chars)))
        target = self.integer(low, high)
        out: list[str] = []
        total = 0
        while total < target:
            chunk = self.paragraph(self.integer(2, 4))
            out.append(chunk)
            total += len(chunk)
        return "\n\n".join(out)

    def title_phrase(self) -> str:
        if _FAKER and self.rng.random() < 0.5:
            return _FAKER.sentence(nb_words=self.integer(3, 7)).rstrip(".")
        return f"{self.choice(PRODUCT_NOUNS).title()} review for {self.integer(2024, 2026)}"

    def search_query(self) -> str:
        return self.choice(SEARCH_QUERIES)

    def slug(self) -> str:
        words = [w.lower().strip(",.") for w in self.sentence().split()[:3] if w.isalpha()]
        return "-".join(words + [str(self.integer(100, 9999))])

    # -- structured payloads ---------------------------------------------
    def json_payload(self) -> str:
        return self.choice(JSON_SAMPLES)

    def csv_payload(self) -> str:
        return self.choice(CSV_SAMPLES)

    def sql_payload(self) -> str:
        return self.choice(SQL_SAMPLES)

    def regex_pair(self) -> tuple[str, str]:
        return self.choice(REGEX_SAMPLES)

    def markdown_payload(self) -> str:
        return (f"# {self.title_phrase()}\n\n"
                f"{self.paragraph(2)}\n\n"
                f"## Notes\n\n- {self.sentence()}\n- {self.sentence()}\n\n"
                f"```python\nprint('{self.slug()}')\n```\n")

    def urls(self, count: int = 2) -> list[str]:
        pool = ["https://agentb24.com", "https://example.com/pricing",
                "https://www.wikipedia.org/wiki/Traffic_analysis",
                "https://github.com/topics/analytics"]
        out = [self.choice(pool) for _ in range(count)]
        out.append(f"https://{self.username()}.example.com/{self.slug()}")
        return out

    def url(self) -> str:
        return self.urls(1)[0]

    def short_alias(self) -> str:
        base = self.choice(["launch", "promo", "deal", "spring", "tool", "wave"])
        return f"{base}-{self.integer(1000, 99999)}"

    # -- time -------------------------------------------------------------
    def past_date(self, min_days: int = 400, max_days: int = 22_000) -> str:
        return (date.today() - timedelta(days=self.integer(min_days, max_days))).isoformat()

    def future_date(self, min_days: int = 3, max_days: int = 900) -> str:
        return (date.today() + timedelta(days=self.integer(min_days, max_days))).isoformat()

    def nearby_date_pair(self, min_span: int = 4, max_span: int = 400) -> tuple[str, str]:
        start = datetime.now() - timedelta(days=self.integer(5, 700))
        span = self.integer(min_span, max_span)
        return start.date().isoformat(), (start + timedelta(days=span)).date().isoformat()

    def datetime_local(self, days_ahead: int = 21) -> str:
        when = datetime.now() + timedelta(days=self.integer(-60, days_ahead),
                                          hours=self.integer(0, 22), minutes=self.choice((0, 15, 30, 45)))
        return when.replace(second=0, microsecond=0).isoformat(timespec="minutes")

    def year(self, low: int = 1994, high: int = 2026) -> str:
        return str(self.integer(low, high))

    # -- misc tool inputs -------------------------------------------------
    def color_hex(self) -> str:
        return "#{:06X}".format(self.rng.randrange(0x10_0000))

    def rgb(self) -> tuple[str, str, str]:
        return str(self.integer(0, 255)), str(self.integer(0, 255)), str(self.integer(0, 255))

    def dimensions(self) -> tuple[str, str]:
        presets = ((1920, 1080), (1080, 1080), (1200, 628), (800, 600), (2560, 1440), (720, 1280))
        w, h = self.choice(presets)
        if self.rng.random() < 0.3:
            w, h = w // self.integer(2, 4), h // self.integer(2, 4)
        return str(w), str(h)

    def pin(self, length: int = 6) -> str:
        return "".join(self.rng.choice(string.digits) for _ in range(length))

    def password(self, length: int | None = None) -> str:
        length = length or self.integer(10, 20)
        pool = string.ascii_letters + string.digits + "!@#$%^&*"
        return "".join(self.rng.choice(pool) for _ in range(length))

    def uuid_text(self) -> str:
        return self.password(8).lower() + "-" + self.password(4).lower()

    def sentence_list(self, count: int | None = None) -> str:
        count = count or self.integer(3, 7)
        return "\n".join(self.sentence() for _ in range(count))

    def citation_authors(self) -> str:
        return ", ".join(self.person_name() for _ in range(self.integer(1, 3)))

    def pen_name(self) -> str:
        return self.choice(PEN_NAMES)

    def invoice_number(self) -> str:
        return f"INV-{self.integer(2024, 2026)}-{self.integer(1000, 99999)}"

    def card_number(self) -> str:
        return f"{self.integer(4000, 5999)} {self.integer(1000, 9999)} {self.integer(1000, 9999)} {self.integer(1000, 9999)}"

    def amount_with_currency(self) -> tuple[str, str]:
        return self.money(), self.choice(("USD", "EUR", "GBP", "NGN", "KES", "GHS", "ZAR", "INR", "CAD"))

    def youtube_url(self) -> str:
        vid = "".join(self.rng.choice(string.ascii_letters + string.digits + "-_") for _ in range(11))
        style = self.rng.random()
        if style < 0.4:
            return f"https://www.youtube.com/watch?v={vid}"
        if style < 0.75:
            return f"https://youtu.be/{vid}"
        return f"https://www.youtube.com/embed/{vid}"

    def seconds(self, low: int = 3, high: int = 5_400) -> str:
        return str(self.integer(low, high))

    def email_body(self) -> str:
        return (f"Hi {self.choice(FIRST_NAMES)},\n\n{self.paragraph(3)}\n\n"
                f"Best,\n{self.person_name()}")

    def email_subject(self) -> str:
        return self.title_phrase()

    def wifi_ssid(self) -> str:
        return f"{self.choice(COMPANIES + (self.city(),)).replace(' ', '')}-{self.integer(2, 99)}G"

    # -- uploads ----------------------------------------------------------
    def sample_file_bytes(self, kind: str) -> tuple[str, bytes]:
        """Return (filename, payload) for a small valid-ish file of ``kind``."""
        kind = (kind or "bin").lower()
        if kind in {"pdf"}:
            name = f"{self.slug()}.pdf"
            return name, self._tiny_pdf()
        if kind in {"image", "png", "jpg", "jpeg", "webp"}:
            ext = "png" if kind in {"image", "png"} else ("jpg" if kind in {"jpg", "jpeg"} else "webp")
            return f"{self.slug()}.{ext}", _TINY_PNG
        if kind in {"audio", "mp3", "wav", "m4a"}:
            ext = "wav" if kind in {"audio", "wav"} else ("m4a" if kind == "m4a" else "mp3")
            return f"{self.slug()}.{ext}", (_TINY_WAV if ext == "wav" else _TINY_BIN)
        if kind in {"video", "mp4", "webm"}:
            ext = "mp4" if kind in {"video", "mp4"} else "webm"
            return f"{self.slug()}.{ext}", _TINY_BIN
        if kind in {"text", "txt", "md", "csv", "json"}:
            return f"{self.slug()}.{kind}", self.article(200, 600).encode()
        if kind in {"doc", "docx"}:
            return f"{self.slug()}.txt", self.article(200, 500).encode()
        return f"{self.slug()}.bin", bytes(self.rng.randrange(256) for _ in range(256))

    @staticmethod
    def _tiny_pdf() -> bytes:
        return (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 2>>endobj\n"
                b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]>>endobj\n"
                b"trailer<</Root 1 0 R>>\n%%EOF\n")


# Minimal but structurally valid payloads used for tool upload flows.
_TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000010000000100806000000"
    "1ff3ff610000001d4944415478da63fcffff3f0325fe1f808d41a11d"
    "190876980000b8200b2601e4f2ac0000000049454e44ae426082"
)
_TINY_WAV = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
_TINY_BIN = b"\x00\x00\x00\x20ftypisom" + bytes(range(64))


def pick_weighted(tools: list[dict], rng: random.Random) -> dict:
    """Weighted choice by performance/inventory score."""
    weights = [max(0.01, float(t.get("inventory_score", t.get("traffic_score", 0.5)))) for t in tools]
    return rng.choices(tools, weights=weights, k=1)[0]


def ordered_path(tools: list[dict], rng: random.Random, length: int,
                 history: Iterable[tuple] = ()) -> list[dict]:
    """Weighted path that never repeats an ordered path from ``history``."""
    history = list(history)
    for _ in range(40):
        picks: list[dict] = []
        pool = list(tools)
        for _ in range(max(1, length)):
            if not pool:
                break
            tool = pick_weighted(pool, rng)
            picks.append(tool)
            pool = [t for t in pool if t["slug"] != tool["slug"]]
        key = tuple(t["slug"] for t in picks)
        if key not in history and (not history or key != history[-1]):
            return picks
    return picks  # history window exhausted; accept the last attempt
