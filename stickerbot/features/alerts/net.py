"""Outbound HTTP of this unit: the ntfy publish and the heartbeat ping. Nothing here raises into its caller."""
from __future__ import annotations

import asyncio

import aiohttp
import yarl

from . import core
from .core import State, code_of, log


async def _status(method: str, url, **kw) -> int:
    timeout = aiohttp.ClientTimeout(total=core.HTTP_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.request(method, url, allow_redirects=False, **kw) as r:
            return r.status


def _note(ch, what: str, ok: bool, now: float, code: str = "") -> None:
    """Record the result on the channel; log on the edges only, never a URL, topic, token or exception text."""
    if ok:
        if ch.ok(now):
            log.info("%s works again", what)
    elif ch.fail(now, code):
        log.warning("%s failed: %s", what, code)
    else:
        log.debug("%s failed again: %s", what, code)


async def publish(app, st: State, *, title: str, message: str, priority: int = 3, tags: tuple = ()) -> bool:
    """One push to ntfy: JSON to the ROOT url (the topic travels in the body, never in a URL or header)."""
    cfg = st.cfg
    if not cfg.ntfy_on:
        return False
    body: dict = {"topic": cfg.ntfy_topic, "title": title[:core.TITLE_MAX], "message": message[:core.MESSAGE_MAX]}
    if priority != 3:
        body["priority"] = priority
    if tags:
        body["tags"] = list(tags)
    headers = {"Authorization": f"Bearer {cfg.ntfy_token}"} if cfg.ntfy_token else {}
    now = app.clock.now()
    try:
        status = await _status("POST", cfg.ntfy_url + "/", json=body, headers=headers)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        _note(st.ntfy, "ntfy publish", False, now, code_of(e))
        return False
    if 200 <= status < 300:
        _note(st.ntfy, "ntfy publish", True, now)
        return True
    _note(st.ntfy, "ntfy publish", False, now, code_of(status))
    return False


def push_url(base: str, queued: int, gates: int = 0) -> yarl.URL:
    """The monitor's push URL with status=up and a fixed-shape message. The operator's own query parameters are
    kept except status, msg and ping (a copied Uptime Kuma URL already ends in ?status=up&msg=OK&ping=)."""
    return yarl.URL(base).without_query_params("status", "msg", "ping").update_query(
        {"status": "up", "msg": f"ok queue {int(queued)} gates {int(gates)}"})


async def ping(app, st: State) -> bool:
    """One GET to the heartbeat monitor. Failure is recorded, never raised, never alerted."""
    cfg = st.cfg
    if not cfg.heartbeat_on:
        return False
    now = app.clock.now()
    try:
        prog = app.hoover.progress()
        url = push_url(cfg.heartbeat_url, prog.get("queued", 0) + prog.get("bulk", 0), int(st.flood_end > now))
        status = await _status("GET", url)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        _note(st.beat, "heartbeat ping", False, now, code_of(e))
        return False
    if 200 <= status < 300:
        _note(st.beat, "heartbeat ping", True, now)
        return True
    _note(st.beat, "heartbeat ping", False, now, code_of(status))
    return False


def make_task(app, st: State):
    async def alerts_heartbeat() -> None:
        """Ping only while the bot makes progress. A stuck bot goes quiet; it NEVER reports status=down."""
        if not core.progress_ok(app):
            return
        await ping(app, st)
    return alerts_heartbeat
