"""The owner command /alerts (state, test) and the /status line."""
from __future__ import annotations

from . import core, net
from .core import State, ago

USAGE = "Usage: /alerts or /alerts test"
TEST_TITLE = "stickerbot: test"
TEST_MESSAGE = "test notification requested with /alerts test"


def _channel(st_cfg_on: bool, off: str, ch, now: float, what: str) -> str:
    if not st_cfg_on:
        return off
    if ch.failing:
        return f"on, last {what} FAILED {ago(now - ch.fail_at)} ago ({ch.fail_code}), {ch.fails} in a row"
    if ch.ok_at is None:
        return f"on, no {what} yet" if what == "ping" else "on, nothing sent yet"
    return f"on, last {what} ok {ago(now - ch.ok_at)} ago"


def ntfy_line(st: State, now: float) -> str:
    c = st.cfg
    if not c.ntfy_on:
        if c.invalid_ntfy:
            return f"off, setting {c.invalid_ntfy} is missing or invalid"
        return "off (alerts go to the owner's DM)"
    return _channel(True, "", st.ntfy, now, "publish")


def beat_line(app, st: State, now: float) -> str:
    c = st.cfg
    if not c.heartbeat_on:
        return "off, setting HEARTBEAT_URL is invalid" if c.invalid_heartbeat else "off"
    line = _channel(True, "", st.beat, now, "ping")
    if not core.progress_ok(app):
        line += "; paused: no progress"
    return line


def watching(st: State) -> str:
    c, parts = st.cfg, []
    if c.errors_min:
        parts.append(f"errors >= {c.errors_min} per 10 min")
    if c.failed_adds:
        parts.append(f"failed adds >= {c.failed_adds} in a row")
    if c.poll_seconds:
        parts.append(f"polling failing >= {c.poll_seconds} s")
    if c.flood_seconds:
        parts.append(f"flood waits >= {c.flood_seconds} s")
    return ", ".join(parts) or "nothing"


def open_line(app, st: State, now: float) -> str:
    rows = st.gate.rows()
    if not rows:
        return "none"
    shown = ", ".join(f"{r['key']} ({ago(now - r['first'])})" for r in rows[:10])
    return shown + (f" +{len(rows) - 10} more" if len(rows) > 10 else "")


def render_state(app, st: State) -> str:
    now = app.clock.now()
    return "\n".join(["Alerts", f"ntfy: {ntfy_line(st, now)}", f"heartbeat: {beat_line(app, st, now)}",
                      f"watching: {watching(st)}", f"open: {open_line(app, st, now)}"])


async def run_test(app, st: State) -> str:
    """One direct publish and one ping, outside the gate (the gate would swallow the second test)."""
    c = st.cfg
    n = "off"
    if c.ntfy_on:
        ok = await net.publish(app, st, title=TEST_TITLE, message=TEST_MESSAGE, priority=3, tags=("test_tube",))
        n = "delivered" if ok else f"FAILED ({st.ntfy.fail_code or 'error'})"
    h = "off"
    if c.heartbeat_on:
        if core.progress_ok(app):
            ok = await net.ping(app, st)
            h = "ok" if ok else f"FAILED ({st.beat.fail_code or 'error'})"
        else:
            h = "not pinged (no progress)"
    return (f"Alert test\nntfy: {n}\nheartbeat: {h}\n"
            "You are reading this in the chat the bot falls back to when ntfy does not deliver.")


def status_line(app, st: State) -> str:
    c = st.cfg
    n = "off" if not c.ntfy_on else "failing" if st.ntfy.failing else "idle" if st.ntfy.ok_at is None else "ok"
    if not c.heartbeat_on:
        h = "off"
    elif not core.progress_ok(app):
        h = "paused"
    else:
        h = "failing" if st.beat.failing else "idle" if st.beat.ok_at is None else "ok"
    return f"alerts: ntfy {n}, heartbeat {h}, open {len(st.gate.rows())}"
