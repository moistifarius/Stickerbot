"""Watchers: failed adds in a row (outcome hook), ERROR log lines, failing getUpdates, long flood waits.

The log observer is a logging.Handler on the root logger, installed at start-up and removed at shutdown. It runs on
whatever thread logged, so it only reads `record.name`, `record.levelno`, `record.msg` and `record.args`, never
formats a record or reads a traceback, never logs, never touches the store and never awaits: it appends
numbers to deques and a periodic task does the alerting.
"""
from __future__ import annotations

import logging
import re

from stickerbot.engine import FAIL, OK

from . import core
from .core import CLASS_RE, ERROR_WINDOW, LOGGER, POLL_RECENT, WHAT_RE, State, log

POLL_PREFIX = "Failed to fetch updates"
FLOOD_PREFIX = "Flood control on"
_POLL_CLS = re.compile(r"^Failed to fetch updates - ([A-Za-z]{1,64}):")
_FLOOD_WAIT = re.compile(r"retry_after=(\d{1,9})")

ADDS = "{count} adds in a row have failed, last error kind {kind}"
ERRORS = "{count} errors in the last 10 minutes, see /logs"
POLLING = "getUpdates has been failing for {seconds} s ({error})"
FLOOD = "Telegram is rate limiting the bot: a wait of {seconds} s on {what}"


class Observer(logging.Handler):
    def __init__(self, app, st: State):
        super().__init__(level=logging.WARNING)
        self.app, self.st = app, st

    def emit(self, record: logging.LogRecord) -> None:
        try:
            name, level, msg = record.name, record.levelno, record.msg
            if name == LOGGER or name.startswith(LOGGER + "."):
                return                                       # our own lines: no feedback loop
            now = self.app.clock.now()
            st = self.st
            if name == "aiogram.dispatcher" and isinstance(msg, str) and msg.startswith(POLL_PREFIX):
                cls = "unknown"
                args = record.args
                if isinstance(args, tuple) and args and isinstance(args[0], str) and CLASS_RE.match(args[0]):
                    cls = args[0]
                elif isinstance(msg, str) and (m := _POLL_CLS.match(msg)):
                    cls = m.group(1)
                if st.poll_fail_first is None or (self.app.poll_ok_at or 0) > (st.poll_fail_last or 0):
                    st.poll_fail_first = now
                st.poll_fail_last, st.poll_fail_class = now, cls
            elif level >= logging.ERROR:
                st.errors.append(now)
            elif name == "stickerbot" and isinstance(msg, str) and msg.startswith(FLOOD_PREFIX):
                self._flood(now, record)
        except Exception:  # noqa: BLE001 - a log handler never raises
            pass

    def _flood(self, now: float, record: logging.LogRecord) -> None:
        args, wait, what = record.args, None, "call"
        if isinstance(args, tuple) and len(args) >= 2 and isinstance(args[1], (int, float)) and not isinstance(args[1], bool):
            wait = float(args[1])
            if isinstance(args[0], str) and WHAT_RE.match(args[0]):
                what = args[0]
        elif isinstance(record.msg, str) and (m := _FLOOD_WAIT.search(record.msg)):
            wait = float(m.group(1))
        if wait is None:
            return
        st = self.st
        st.flood_seq += 1
        st.floods.append((st.flood_seq, now, wait, what))


def install(app, st: State) -> Observer:
    obs = Observer(app, st)
    logging.getLogger().addHandler(obs)
    return obs


def uninstall(obs: Observer) -> None:
    logging.getLogger().removeHandler(obs)


# --------------------------------------------------------------- failed adds
def error_kind(detail) -> str:
    """A closed vocabulary instead of the failure text (which may hold names, captions or paths)."""
    d = str(detail or "").lower()
    if not d:
        return "none"
    if d.startswith("internal error"):
        return "internal"
    if any(w in d for w in ("timeout", "timed out", "network", "connection")):
        return "network"
    return "rejected"


def make_on_outcome(app, st: State):
    async def alerts_outcome(job: dict, outcome: str, detail=None) -> None:
        """Hook `outcome`, no I/O besides the alert itself. Only the built-in add job, never batch members."""
        if job.get("op") not in (None, "add") or job.get("batch"):
            return
        jid = job.get("_id")
        if jid is not None:
            if jid == st.streak_job:
                return                                       # a repeated hook call for the same job
            st.streak_job = jid
        if outcome == OK:
            st.streak = 0
            await st.healthy(app, "alerts-adds")
        elif outcome == FAIL:
            st.streak += 1
            if st.cfg.failed_adds and st.streak >= st.cfg.failed_adds:
                await app.alert("stickerbot: alerts-adds", ADDS.format(count=st.streak, kind=error_kind(detail)),
                                key="alerts-adds", priority="high")
                st.raised.add("alerts-adds")
        # dup / blocked / skipped neither prove nor disprove that adds work
    return alerts_outcome


# -------------------------------------------------------------------- tasks
def make_errors_task(app, st: State):
    async def alerts_errors() -> None:
        now = app.clock.now()
        n = sum(1 for t in list(st.errors) if t > now - ERROR_WINDOW)
        if st.cfg.errors_min and n >= st.cfg.errors_min:
            await app.alert("stickerbot: alerts-errors", ERRORS.format(count=n), key="alerts-errors")
            st.raised.add("alerts-errors")
        elif n == 0:
            await st.healthy(app, "alerts-errors")
    return alerts_errors


def make_polling_task(app, st: State):
    async def alerts_polling() -> None:
        now = app.clock.now()
        ok_at, last = app.poll_ok_at, st.poll_fail_last
        if last is None or (ok_at is not None and ok_at >= last):
            if ok_at is not None and now - ok_at < 90:
                await st.healthy(app, "alerts-polling")
            return
        if now - last > POLL_RECENT:
            return                                           # no fresh evidence
        first = st.poll_fail_first if st.poll_fail_first is not None else last
        if st.cfg.poll_seconds and now - first >= st.cfg.poll_seconds:
            await app.alert("stickerbot: alerts-polling",
                            POLLING.format(seconds=int(now - first), error=st.poll_fail_class),
                            key="alerts-polling", priority="high")
            st.raised.add("alerts-polling")
    return alerts_polling


def make_flood_task(app, st: State):
    async def alerts_flood() -> None:
        now = app.clock.now()
        new = [f for f in list(st.floods) if f[0] > st.flood_seen]
        if new:
            st.flood_seen = new[-1][0]
            st.flood_end = max([st.flood_end] + [ts + w for _, ts, w, _ in new])
        long = [f for f in new if f[2] >= st.cfg.flood_seconds]
        if long:
            _, _, wait, what = max(long, key=lambda f: f[2])
            await app.alert("stickerbot: alerts-flood", FLOOD.format(seconds=int(wait), what=what), key="alerts-flood")
            st.raised.add("alerts-flood")
        elif now >= st.flood_end:
            await st.healthy(app, "alerts-flood")
    return alerts_flood
