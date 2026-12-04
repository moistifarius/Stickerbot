"""Web gallery: browse, search, retag, delete (with undo), restore and move stickers from a browser.

Runs inside the bot process (same event loop and Store). Off unless `GALLERY_ENABLED=1`; fixed in-container port
8790, bound to `GALLERY_BIND` (default 127.0.0.1). Exactly one auth mode per process: `password` (LAN) or `access`
(Cloudflare Access JWT). It sends nothing to Telegram itself: every change is queued through `app.request`.
Settings: docs/env/gallery.env. Behaviour: docs/features/gallery.md.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import weakref
from dataclasses import dataclass, field

from . import api, common, server, settings

log = logging.getLogger("stickerbot.gallery")


@dataclass
class GalleryState:
    cfg: settings.GalleryConfig
    reason: str | None = None
    web: object | None = None
    runner: object | None = None
    listening: bool = False
    proxied_alert_at: float = float("-inf")
    thumb_failed: set = field(default_factory=set)
    thumb_sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    tasks: set = field(default_factory=set)


_STATES: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def state(app) -> GalleryState:
    return _STATES[app]


def setup(app) -> None:
    cfg = settings.read(app)
    app.ensure(api.DDL)
    st = GalleryState(cfg=cfg)
    _STATES[app] = st
    app.hooks.on("startup", functools.partial(_startup, app, st), owner="gallery")
    app.shutdown(functools.partial(_shutdown, app, st))
    app.status(functools.partial(_status, app, st))
    app.every(86400, functools.partial(_prune, app, st), "gallery-prune")


async def _startup(app, st: GalleryState) -> None:
    """Never raises: a bad gallery setting must not cost the bot anything."""
    cfg = st.cfg
    if not cfg.enabled:
        return
    code = settings.problem(cfg)
    if code is None:
        try:
            st.web = server.build_web(app, st)
        except common.GalleryConfigError as e:
            code = str(e)
    if code is not None:
        st.reason = code
        await app.alert("gallery-config", f"gallery did not start: {code}", key="gallery-config")
        return
    st.reason = None
    await app.resolve("gallery-config")
    if cfg.auth == "access":
        try:
            await asyncio.wait_for(st.web[common.VERIFIER].warm_up(), 8)
        except Exception:  # noqa: BLE001 - keys are fetched on the first request instead
            pass
        await app.resolve("gallery-proxied")
    try:
        st.runner = await server.start_listener(st.web, cfg.bind, common.LISTEN_PORT)
    except OSError:
        st.runner, st.listening = None, False
        await app.alert("gallery-listen", f"gallery could not listen on port {common.LISTEN_PORT}",
                        key="gallery-listen")
        return
    st.listening = True
    await app.resolve("gallery-listen")
    log.info("gallery: listening (%s mode)", cfg.auth)


async def _shutdown(app, st: GalleryState) -> None:
    runner, st.runner, st.listening = st.runner, None, False
    for t in list(st.tasks):
        t.cancel()
    if runner is not None:
        await runner.cleanup()


def _status(app, st: GalleryState) -> str:
    cfg = st.cfg
    if not cfg.enabled:
        return "gallery: off"
    if st.reason:
        return f"gallery: NOT STARTED ({st.reason})"
    if not st.listening:
        return "gallery: NOT LISTENING"
    n = sum(1 for r in app.store.db.execute("SELECT 1 FROM batches WHERE \"by\" LIKE 'web:%' AND finished IS NULL"))
    return f"gallery: on ({cfg.auth}), {n} open web batches" + (f" {cfg.public_url}" if cfg.public_url else "")


async def _prune(app, st: GalleryState) -> None:
    app.store.db.execute("DELETE FROM gallery_audit WHERE ts<?", (app.clock.now() - st.cfg.audit_days * 86400,))
