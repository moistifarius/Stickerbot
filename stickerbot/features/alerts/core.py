"""Alerts: settings, channel health, in-memory state and the small pure helpers.

Everything that may leave the process (alert text, push, heartbeat query) is built from closed vocabularies:
counts, outcome kinds, exception CLASS names and setting NAMES. Never message text, names, ids, URLs or secrets.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import re
from dataclasses import dataclass, field

import yarl

LOGGER = "stickerbot.alerts"          # the only logger this unit logs on (WARNING and below)
log = logging.getLogger(LOGGER)

HTTP_TIMEOUT = 8.0                    # seconds, every request of this unit (tests patch it)
ERROR_WINDOW = 600.0                  # the "10 minutes" of alerts-errors
POLL_RECENT = 120.0                   # a logged getUpdates failure younger than this counts as "still failing"
PROGRESS_AGE = 90.0                   # poll / worker liveness older than this means "no progress"
TITLE_MAX, MESSAGE_MAX = 200, 3500
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5, "urgent": 5}
CLASS_RE = re.compile(r"^[A-Za-z]{1,64}$")
WHAT_RE = re.compile(r"^[a-z_]{1,32}$")
STALE_DAYS = 7                        # a gate row older than this (since its last delivery) is forgotten
DM_BURST = (5, 600.0)                 # at most 5 fallback DMs per 10 minutes, the rest is only logged


@dataclass(frozen=True)
class Settings:
    ntfy_url: str = ""
    ntfy_topic: str = ""
    ntfy_token: str = ""
    heartbeat_url: str = ""
    heartbeat_interval: int = 30
    errors_min: int = 3
    failed_adds: int = 5
    poll_seconds: int = 300
    flood_seconds: int = 600
    remind_hours: float = 6.0
    invalid_ntfy: str = ""            # "" or the NAME of the unusable setting
    invalid_heartbeat: str = ""

    @property
    def ntfy_on(self) -> bool:
        return bool(self.ntfy_url and self.ntfy_topic)

    @property
    def heartbeat_on(self) -> bool:
        return bool(self.heartbeat_url)


def usable_url(value: str) -> bool:
    try:
        u = yarl.URL(value)
    except (ValueError, TypeError):
        return False
    return u.scheme in ("http", "https") and bool(u.host)


def _nonneg(x):
    return max(0, x)


def load_settings(cfg) -> Settings:
    """The only reader of cfg.env in this unit. A wrong URL turns that part off (and is alerted at start-up);
    a non-integer stops start-up through cfg.env like every other setting."""
    e = cfg.env
    url, topic = (e("NTFY_URL", "") or "").strip(), (e("NTFY_TOPIC", "") or "").strip()
    token = (e("NTFY_TOKEN", "") or "").strip()
    beat = (e("HEARTBEAT_URL", "") or "").strip()
    invalid_ntfy = invalid_beat = ""
    if url or topic:
        if not url:
            invalid_ntfy, url, topic = "NTFY_URL", "", ""
        elif not topic:
            invalid_ntfy, url = "NTFY_TOPIC", ""
        elif not usable_url(url):
            invalid_ntfy, url, topic = "NTFY_URL", "", ""
        else:
            url = url.rstrip("/")
    if beat and not usable_url(beat):
        invalid_beat, beat = "HEARTBEAT_URL", ""
    for name in (invalid_ntfy, invalid_beat):
        if name:
            log.warning("setting %s is missing or invalid; that part of alerts is off", name)
    return Settings(
        ntfy_url=url, ntfy_topic=topic, ntfy_token=token, heartbeat_url=beat,
        heartbeat_interval=max(5, e("HEARTBEAT_INTERVAL", 30, int)),
        errors_min=_nonneg(e("ALERT_ERRORS_MIN", 3, int)),
        failed_adds=_nonneg(e("ALERT_FAILED_ADDS", 5, int)),
        poll_seconds=_nonneg(e("ALERT_POLL_SECONDS", 300, int)),
        flood_seconds=_nonneg(e("ALERT_FLOOD_SECONDS", 600, int)),
        remind_hours=max(0.0, e("ALERT_REMIND_HOURS", 6.0, float)),
        invalid_ntfy=invalid_ntfy, invalid_heartbeat=invalid_beat,
    )


@dataclass
class Channel:
    """Health of one outbound channel."""
    ok_at: float | None = None
    fail_at: float | None = None
    fail_code: str = ""
    fails: int = 0

    def ok(self, now: float) -> bool:
        """Record a success; True when it ends a run of failures."""
        back = self.fails > 0
        self.ok_at, self.fails = now, 0
        return back

    def fail(self, now: float, code: str) -> bool:
        """Record a failure; True for the first of a run."""
        first = self.fails == 0
        self.fail_at, self.fail_code, self.fails = now, code, self.fails + 1
        return first

    @property
    def failing(self) -> bool:
        return self.fails > 0


@dataclass
class State:
    cfg: Settings
    ntfy: Channel = field(default_factory=Channel)
    beat: Channel = field(default_factory=Channel)
    errors: collections.deque = field(default_factory=lambda: collections.deque(maxlen=1000))
    floods: collections.deque = field(default_factory=lambda: collections.deque(maxlen=100))   # (seq, ts, wait, what)
    flood_seq: int = 0
    flood_seen: int = 0
    flood_end: float = 0.0
    poll_fail_first: float | None = None
    poll_fail_last: float | None = None
    poll_fail_class: str = "unknown"
    streak: int = 0
    streak_job: int | None = None
    seen_healthy: set = field(default_factory=set)
    raised: set = field(default_factory=set)
    dm_times: collections.deque = field(default_factory=lambda: collections.deque(maxlen=20))
    gate: object = None               # the Gate (set by setup)

    async def healthy(self, app, key: str) -> None:
        """First healthy observation after a start, and every problem -> healthy edge: close the alert."""
        if key in self.raised or key not in self.seen_healthy:
            await app.resolve(key)    # a no-op when nothing is open for the key
        self.raised.discard(key)
        self.seen_healthy.add(key)


def code_of(x) -> str:
    """The only failure text this unit stores, logs or shows. Never the text of an exception: aiohttp errors carry the URL."""
    if isinstance(x, int):
        return f"http-{x}"
    if isinstance(x, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    name = type(x).__name__
    return name if CLASS_RE.match(name) else "error"


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def progress_ok(app) -> bool:
    """Is the bot alive and working? Polling answered recently AND the worker's liveness file is fresh
    (the worker stops writing it when one job runs past HEARTBEAT_STUCK; an idle or flood-waiting worker
    keeps writing). Defined by the foundation's own signals; this unit adds no thresholds besides PROGRESS_AGE."""
    now = app.clock.now()
    ok_at = app.poll_ok_at
    if ok_at is None or now - ok_at >= PROGRESS_AGE:
        return False
    try:
        beat = int(app.cfg.heartbeat_path.read_text().strip())
    except (OSError, ValueError):
        return False
    return now - beat < PROGRESS_AGE
