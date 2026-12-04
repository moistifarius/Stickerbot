"""Request checks and the password-mode session cookie. Pure functions and small classes; no aiohttp app state."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
from typing import Any

from yarl import URL

CSRF_HEADER, CSRF_VALUE = "X-Requested-With", "stickerbot-gallery"
CLOUDFLARE_MARKERS = ("Cf-Ray", "Cdn-Loop", "CF-Connecting-IP", "Cf-Visitor", "Cf-Access-Jwt-Assertion")
COOKIE = "sbg"
SAFE_METHODS = frozenset({"GET", "HEAD"})


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def cookie_key(token: str) -> bytes:
    return hmac.new(token.encode(), b"stickerbot-gallery-cookie-v1", hashlib.sha256).digest()


def _sig(key: bytes, exp: int) -> str:
    return _b64(hmac.new(key, f"v1.{exp}".encode(), hashlib.sha256).digest())


def make_cookie(key: bytes, now: float, days: int) -> str:
    exp = int(now) + days * 86400
    return f"v1.{exp}.{_sig(key, exp)}"


def check_cookie(key: bytes, value: str | None, now: float) -> bool:
    """`v1.<exp>.<sig>`: three parts, exp 1-12 digits and in the future, signature matches."""
    if not value or len(value) > 200:
        return False
    parts = value.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    exp = parts[1]
    if not (exp.isascii() and exp.isdigit() and 1 <= len(exp) <= 12) or int(exp) <= now:
        return False
    return hmac.compare_digest(parts[2].encode(), _sig(key, int(exp)).encode())


def has_cloudflare_marker(headers: Any) -> bool:
    return any(h in headers for h in CLOUDFLARE_MARKERS)


def ident_tag(identity: str | None) -> str:
    """What a log line may say about who: the first 8 hex of a hash (never the e-mail)."""
    return hashlib.sha256((identity or "").encode()).hexdigest()[:8]


def _host_name(host: str) -> str:
    host = host.strip().lower()
    return host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0] \
        if host.count(":") == 1 else host


def host_allowed(host: str, extra: frozenset[str] = frozenset()) -> bool:
    """IP literals and `localhost` always pass (a DNS-rebinding attack needs a DNS NAME); a name passes only
    when it is listed in `extra` (`name` or `name:port`)."""
    host = (host or "").strip().lower()
    if not host:
        return False
    if host in extra:
        return True
    name = _host_name(host)
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def cross_site_fetch(method: str, headers: Any) -> bool:
    """Fetch Metadata resource isolation: another site may NAVIGATE to us, never fetch or embed."""
    site = headers.get("Sec-Fetch-Site")
    if site in (None, "same-origin", "none"):
        return False
    return not (method == "GET" and headers.get("Sec-Fetch-Mode") == "navigate"
                and headers.get("Sec-Fetch-Dest") == "document")


def csrf_problem(method: str, headers: Any, content_type: str, public_authority: str | None = None) -> str | None:
    """Checks for every state-changing request; each alone stops a cross-site form or fetch."""
    if headers.get(CSRF_HEADER) != CSRF_VALUE:
        return f"missing {CSRF_HEADER} header"
    if content_type != "application/json":
        return "Content-Type must be application/json"
    if headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        return "cross-site request"
    origin = headers.get("Origin")
    if not origin:
        return "missing Origin header"
    try:
        o = URL(origin)
    except ValueError:
        return "Origin does not match Host"
    host = (o.host or "").lower()
    got = (f"[{host}]" if ":" in host else host) + (f":{o.explicit_port}" if o.explicit_port else "")
    ok = {headers.get("Host", "").lower()}
    if public_authority:
        ok.add(public_authority.lower())
    if o.scheme not in ("http", "https") or not got or got not in ok:
        return "Origin does not match Host"
    return None


class LoginThrottle:
    """5 failures within 300 s lock the login for 300 s (process wide, in memory)."""

    def __init__(self, clock: Any, fails: int = 5, window: float = 300.0, lock: float = 300.0):
        self.clock, self.n, self.window, self.lock = clock, fails, window, lock
        self.failures: list[float] = []
        self.locked_until = 0.0

    def retry_after(self) -> float:
        return max(0.0, self.locked_until - self.clock.now())

    def failure(self) -> bool:
        """Record a failure; True when this one caused the lock."""
        now = self.clock.now()
        self.failures = [t for t in self.failures if now - t < self.window] + [now]
        if len(self.failures) >= self.n:
            self.locked_until = now + self.lock
            self.failures = []
            return True
        return False

    def success(self) -> None:
        self.failures = []
        self.locked_until = 0.0


class RateLimiter:
    """Token bucket per identity: `rate` per second, `burst` at once. `take` returns seconds to wait (0 = go)."""

    def __init__(self, clock: Any, rate: float = 5.0, burst: int = 20):
        self.clock, self.rate, self.burst = clock, rate, burst
        self.buckets: dict[str, tuple[float, float]] = {}

    def take(self, key: str) -> float:
        now = self.clock.now()
        tokens, stamp = self.buckets.get(key, (float(self.burst), now))
        tokens = min(float(self.burst), tokens + max(0.0, now - stamp) * self.rate)
        if tokens < 1:
            self.buckets[key] = (tokens, now)
            return (1 - tokens) / self.rate
        self.buckets[key] = (tokens - 1, now)
        if len(self.buckets) > 1000:     # identities are few; never let a flood of keys grow memory
            for k in [k for k, (t, s) in self.buckets.items() if now - s > 60 and k != key]:
                del self.buckets[k]
        return 0.0
