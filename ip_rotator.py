"""Proxy pool: load, health-check, rotate, fail over and quarantine dead proxies.

``proxies.txt`` format (one proxy per line, ``#`` comments ignored)::

    http://user:pass@1.2.3.4:8080
    1.2.3.4:8080                 # bare host:port is treated as http
    socks5://user:pass@host:1080

Usage::

    pool = ProxyPool.load()
    proxy = pool.acquire()          # healthy proxy (or None for direct)
    ok, info = pool.probe(proxy)    # optional explicit health check
    pool.report_success(proxy)      # reset failure counter
    pool.report_failure(proxy, "timeout")  # quarantine after N failures
"""

from __future__ import annotations

import hashlib
import random
import copy
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

try:
    import config
except ImportError:  # pragma: no cover
    config = None


def _cfg(name: str, default):
    return getattr(config, name, default) if config else default


LINE_RE = re.compile(r"^(?:(?P<scheme>[a-z0-9]+)://)?"
                     r"(?:(?P<user>[^:@/]+)(?::(?P<password>[^@/]*))?@)?"
                     r"(?P<host>[^:/@\s]+)(?::(?P<port>\d{1,5}))?$", re.IGNORECASE)


@dataclass
class Proxy:
    scheme: str
    host: str
    port: int | None
    username: str | None = None
    password: str | None = None
    username_suffix: str = ""
    gateway: "Proxy | None" = field(default=None, repr=False, compare=False)
    failures: int = 0
    successes: int = 0
    quarantined_until: float = 0.0
    last_error: str = ""
    last_checked: float = 0.0
    last_latency_ms: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def health_owner(self) -> "Proxy":
        """Proxy whose counters should carry this connection's health.

        A sticky clone has its own throwaway username, so failures recorded on
        it would never quarantine a dead gateway. Health always belongs to the
        real pool member.
        """
        return self.gateway or self

    @property
    def effective_username(self) -> str | None:
        """Username plus the sticky-session suffix, if one is attached."""
        if self.username and self.username_suffix:
            template = _cfg("PROXY_STICKY_TEMPLATE", "{user}-{suffix}")
            try:
                return template.format(user=self.username, suffix=self.username_suffix)
            except (KeyError, IndexError, ValueError):
                return f"{self.username}-{self.username_suffix}"
        return self.username

    @property
    def url(self) -> str:
        user = self.effective_username
        auth = f"{user}:{self.password}@" if user else ""
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme}://{auth}{self.host}{port}"

    @property
    def label(self) -> str:
        """Log-safe identity: never leaks the password."""
        user = self.effective_username
        auth = f"{user}@" if user else ""
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme}://{auth}{self.host}{port}"

    @property
    def masked_ip(self) -> str:
        """Stable pseudo client identity for logs when the real egress IP is unknown."""
        digest = hashlib.sha1(self.url.encode()).hexdigest()[:7]
        h = int(digest[:4], 16)
        return f"proxy:{self.host.split('.')[0]}.{(h >> 6) & 255}.{h & 255}.{digest[-2:]}".lower()

    @property
    def requests_proxies(self) -> dict:
        return {"http": self.url, "https": self.url}

    def is_quarantined(self, now: float | None = None) -> bool:
        return self.quarantined_until > (now or time.time())

    def __str__(self) -> str:
        return self.label


def parse_proxy_line(line: str) -> Proxy | None:
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    match = LINE_RE.match(raw)
    if not match:
        return None
    scheme = (match.group("scheme") or "http").lower()
    if scheme in {"socks5", "socks5h", "socks4"}:
        pass  # Selenium accepts these; requests needs PySocks (optional).
    port = match.group("port")
    default_port = 1080 if scheme.startswith("socks") else 8080
    return Proxy(
        scheme=scheme,
        host=match.group("host"),
        port=int(port) if port else default_port,
        username=match.group("user"),
        password=match.group("password"),
    )


class ProxyPool:
    """Thread-safe proxy pool with health checks, failover and quarantine."""

    def __init__(self, proxies: list[Proxy] | None = None, *,
                 healthcheck_url: str | None = None,
                 timeout: float | None = None,
                 max_failures: int | None = None,
                 quarantine_seconds: int | None = None,
                 recheck_seconds: int | None = None,
                 allow_direct: bool | None = None,
                 rotation: str | None = None,
                 rng: random.Random | None = None):
        self.proxies: list[Proxy] = list(proxies or [])
        self.healthcheck_url = healthcheck_url or _cfg("PROXY_HEALTHCHECK_URL", "https://www.gstatic.com/generate_204")
        self.timeout = timeout if timeout is not None else _cfg("PROXY_HEALTHCHECK_TIMEOUT", 8)
        self.max_failures = max_failures if max_failures is not None else _cfg("PROXY_MAX_FAILURES", 3)
        self.quarantine_seconds = quarantine_seconds if quarantine_seconds is not None else _cfg("PROXY_QUARANTINE_SECONDS", 900)
        self.recheck_seconds = recheck_seconds if recheck_seconds is not None else _cfg("PROXY_RECHECK_SECONDS", 600)
        self.allow_direct = _cfg("ALLOW_DIRECT_FALLBACK", True) if allow_direct is None else allow_direct
        self.rotation = (rotation or _cfg("PROXY_ROTATION", "per_session")).lower()
        self.rng = rng or random.Random()
        self._lock = threading.RLock()
        self._cursor = 0
        self._assigned: dict[str, Proxy] = {}
        self.stats = {"loads": 0, "acquires": 0, "direct": 0, "failures": 0,
                      "successes": 0, "quarantined": 0, "released": 0, "probes": 0}

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None = None, **kwargs) -> "ProxyPool":
        path = Path(path or _cfg("PROXIES_FILE", "proxies.txt"))
        proxies: list[Proxy] = []
        if path.exists():
            seen: set[str] = set()
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                proxy = parse_proxy_line(line)
                if proxy and proxy.url not in seen:
                    seen.add(proxy.url)
                    proxies.append(proxy)
        pool = cls(proxies, **kwargs)
        pool.stats["loads"] += 1
        return pool

    def __len__(self) -> int:
        return len(self.proxies)

    # ------------------------------------------------------------------
    def healthy(self) -> list[Proxy]:
        now = time.time()
        with self._lock:
            return [p for p in self.proxies if not p.is_quarantined(now)]

    def acquire(self, worker_id: str | None = None,
                sticky_suffix: str = "") -> Proxy | None:
        """Return the next proxy to use, or ``None`` for a direct connection.

        ``sticky_suffix`` is appended to the username by providers that mint a
        fresh sticky session per suffix, which is what pay-per-GB plans need:
        one suffix for the whole life of a session so the exit IP never moves.
        """
        with self._lock:
            if not self.proxies:
                self.stats["direct"] += 1
                return None if self.allow_direct else None

            if self.rotation == "per_worker" and worker_id:
                pinned = self._assigned.get(worker_id)
                if pinned and not pinned.is_quarantined():
                    return pinned

            sticky = bool(sticky_suffix) or self.rotation == "sticky"

            candidates = self.healthy()
            if not candidates:
                self.stats["direct"] += 1
                return None if self.allow_direct else None

            if len(candidates) == 1:
                chosen = base = candidates[0]
            else:
                chosen = base = self.rng.choice(candidates)
                for _ in range(len(candidates)):  # round-robin bias, avoid immediate reuse
                    self._cursor = (self._cursor + 1) % max(1, len(self.proxies))
                    candidate = self.proxies[self._cursor]
                    if candidate is not chosen and not candidate.is_quarantined():
                        chosen = base = candidate
                        break
            if self.rotation == "per_worker" and worker_id:
                self._assigned[worker_id] = chosen
            self.stats["acquires"] += 1
            if sticky and chosen.username:
                chosen = copy.copy(chosen)
                chosen.gateway = base
                chosen.username_suffix = sticky_suffix or secrets.token_hex(4)
                chosen.failures = 0
                chosen.quarantined_until = 0.0
                chosen._lock = threading.Lock()
            return chosen

    def report_success(self, proxy: Proxy | None) -> None:
        if not proxy:
            return
        owner = proxy.health_owner
        with self._lock:
            with owner._lock:
                owner.successes += 1
                owner.failures = 0
                owner.last_error = ""
                owner.quarantined_until = 0.0
            self.stats["successes"] += 1

    def report_failure(self, proxy: Proxy | None, reason: str = "",
                       latency_ms: float | None = None) -> bool:
        """Record a failure; returns True when the proxy got quarantined."""
        if not proxy:
            return False
        quarantined = False
        owner = proxy.health_owner
        with self._lock:
            with owner._lock:
                owner.failures += 1
                owner.last_error = (reason or "error")[:200]
                if latency_ms is not None:
                    owner.last_latency_ms = latency_ms
                if owner.failures >= self.max_failures:
                    owner.quarantined_until = time.time() + self.quarantine_seconds
                    owner.failures = 0
                    quarantined = True
                    self.stats["quarantined"] += 1
            self.stats["failures"] += 1
            if quarantined:
                for wid, pinned in list(self._assigned.items()):
                    if pinned is proxy or pinned is owner:
                        self._assigned.pop(wid, None)
        return quarantined

    def release(self, proxy: Proxy | None) -> None:
        self.stats["released"] += 1

    # ------------------------------------------------------------------
    def probe(self, proxy: Proxy | None, url: str | None = None) -> tuple[bool, dict]:
        """Health-check one proxy (or direct when ``proxy`` is None)."""
        url = url or self.healthcheck_url
        started = time.time()
        info = {"proxy": proxy.label if proxy else "direct", "url": url}
        self.stats["probes"] += 1
        try:
            response = requests.get(url, proxies=proxy.requests_proxies if proxy else None,
                                    timeout=self.timeout, allow_redirects=False,
                                    headers={"User-Agent": "Mozilla/5.0 (probe)"})
            latency = round((time.time() - started) * 1000, 1)
            info.update(latency_ms=latency, status=response.status_code)
            healthy = response.status_code < 400
        except requests.exceptions.Timeout:
            healthy, info["error"] = False, "timeout"
            info["latency_ms"] = round((time.time() - started) * 1000, 1)
        except requests.exceptions.RequestException as exc:
            healthy, info["error"] = False, f"{type(exc).__name__}: {exc}"[:180]
            info["latency_ms"] = round((time.time() - started) * 1000, 1)
        if proxy:
            if healthy:
                proxy.last_checked = time.time()
                proxy.last_latency_ms = info.get("latency_ms", 0.0)
                self.report_success(proxy)
            else:
                self.report_failure(proxy, info.get("error", "healthcheck failed"))
        return healthy, info

    def check_all(self, settle_seconds: float = 0.0) -> dict:
        """Probe every proxy; dead ones are quarantined, live ones released."""
        results = []
        for proxy in list(self.proxies):
            if settle_seconds:
                time.sleep(settle_seconds)
            healthy, info = self.probe(proxy)
            results.append({"proxy": proxy.label, "healthy": healthy, **info})
        summary = {"total": len(self.proxies),
                   "healthy": sum(1 for r in results if r["healthy"]),
                   "quarantined": sum(1 for r in results if not r["healthy"])}
        summary["results"] = results
        return summary

    def recheck_quarantined(self) -> list[dict]:
        """Re-probe quarantined proxies whose quarantine has expired."""
        now = time.time()
        revived = []
        for proxy in list(self.proxies):
            if proxy.quarantined_until and proxy.quarantined_until <= now:
                proxy.quarantined_until = 0.0
                healthy, info = self.probe(proxy)
                revived.append({"proxy": proxy.label, "healthy": healthy})
        return revived

    def egress_ip(self, proxy: Proxy | None) -> str | None:
        """Best-effort public IP behind ``proxy`` (used for log ip_address)."""
        for endpoint in ("https://api.ipify.org?format=json", "https://httpbin.org/ip"):
            try:
                payload = requests.get(endpoint, proxies=proxy.requests_proxies if proxy else None,
                                       timeout=min(8, self.timeout or 8)).json()
                ip = payload.get("ip") or payload.get("origin")
                if ip:
                    return str(ip).split(",")[0].strip()
            except Exception:  # noqa: BLE001 - any lookup failure falls through
                continue
        return None

    def stats_snapshot(self) -> dict:
        now = time.time()
        return {
            **self.stats,
            "size": len(self.proxies),
            "healthy": len(self.healthy()),
            "quarantined": sum(1 for p in self.proxies if p.is_quarantined(now)),
            "rotation": self.rotation,
            "allow_direct": self.allow_direct,
            "proxies": [{"proxy": p.label, "failures": p.failures, "successes": p.successes,
                         "quarantined": p.is_quarantined(now), "last_error": p.last_error,
                         "latency_ms": p.last_latency_ms} for p in self.proxies][:40],
        }
