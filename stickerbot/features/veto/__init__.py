"""Veto: a one-tap cross button for a minute after each add. See docs/features/veto.md."""
from __future__ import annotations

import logging
import re

from aiogram.types import CallbackQuery

from stickerbot.app import REACTION_EMOJI

from . import offers as of
from .offers import Offers
from .panel import Panel

log = logging.getLogger("stickerbot")

ORIGINS = ("hoover", "steal", "command")
STYLES = ("", "danger", "primary", "success")
PRUNE_EVERY = 3600.0


def _setting(app, name: str, default, cast, lo=None, hi=None):
    v = app.cfg.env(name, default, cast)
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ValueError(f"{name}={v!r} is out of range {lo}..{hi}")
    return v


def setup(app) -> None:
    seconds = _setting(app, "VETO_SECONDS", 60, int, 10, 600)
    max_offers = _setting(app, "VETO_MAX_OFFERS", 24, int, 1, 64)
    per_row = _setting(app, "VETO_PER_ROW", 8, int, 1, 8)
    panel_seconds = _setting(app, "VETO_PANEL_SECONDS", 60, int, 5, 600)
    sweep = _setting(app, "VETO_SWEEP_SECONDS", 3.0, float, 1, 30)
    limit = _setting(app, "VETO_LIMIT", 5, int, 0, 1000)
    window = _setting(app, "VETO_LIMIT_WINDOW", 600, int, 60, 86400)
    reply = _setting(app, "VETO_REPLY", 0, int, 0, 1)
    text = _setting(app, "VETO_TEXT", "Tap ❌ to remove", str)
    if not 1 <= len(text) <= 64:
        raise ValueError("VETO_TEXT must be 1..64 characters")
    style = _setting(app, "VETO_BUTTON_STYLE", "", str)
    if style not in STYLES:
        raise ValueError(f"VETO_BUTTON_STYLE={style!r} must be empty, danger, primary or success")
    ttl = panel_seconds + seconds + 60

    app.ensure(of.DDL)
    if of.VETOED not in REACTION_EMOJI:
        raise ValueError("the vetoed reaction is not one Telegram allows")
    kv = app.kv("veto")
    offers = Offers(app, kv, seconds=seconds, max_offers=max_offers, limit=limit, window=window)
    panel = Panel(app, offers, kv, text=text, reply=bool(reply), per_row=per_row, style=style,
                  panel_seconds=panel_seconds, ttl=ttl)
    prune_at = [0.0]

    # ------------------------------------------------------------------ hooks
    async def on_added(row, ctx) -> None:
        chat = ctx.chat_id
        if chat is None or chat != app.group_id() or ctx.message_id is None:
            return
        if ctx.late or ctx.origin not in ORIGINS:
            return
        cur = app.store.sticker(row["id"])
        if cur is None or cur["status"] != "active":
            return
        if not (cur["pack_uid"] or cur["pack_file_id"]):
            return   # the post-add listing could not identify it: a tap could only record a removal that deletes nothing
        # /steal: the button's reaction goes on the command message (job["reply_to"]), not the old source message
        message_id = ctx.job.get("reply_to") or ctx.message_id
        if offers.create(row["id"], chat, message_id, of.first_emoji(cur["emoji"])) is None:
            return
        await panel.render(first_only=True)

    async def on_removed(row, by, reason) -> None:
        offers.close_sticker(row["id"])

    async def on_outcome(job, outcome, detail) -> None:
        # the engine sets its own thumbs-up after `added`; a veto tapped meanwhile must win
        if job.get("op", "add") != "add" or outcome != "ok" or not job.get("_row_id"):
            return
        r = app.store.db.execute("SELECT chat_id, message_id FROM veto_offers WHERE sticker_id = ? "
                                 "AND state = 'vetoed' ORDER BY id DESC LIMIT 1", (job["_row_id"],)).fetchone()
        if r is not None:
            await app.react(r["chat_id"], r["message_id"], of.VETOED)

    async def on_startup() -> None:
        await tick(startup=True)

    app.hooks.on("added", on_added, order=10)
    app.hooks.on("removed", on_removed)
    app.hooks.on("outcome", on_outcome)
    app.hooks.on("startup", on_startup)

    # ------------------------------------------------------------------- tap
    router = app.callbacks("v")

    @router.callback_query()
    async def on_tap(query: CallbackQuery) -> None:
        result, offer = "late", None
        try:
            m = re.fullmatch(r"v:([0-9]{1,18})", query.data or "")
            msg = query.message
            chat = msg.chat.id if msg is not None else None
            group = app.group_id()
            if m and chat is not None and group is not None and chat == group:
                uid = query.from_user.id
                limited = limit > 0 and not app.can(uid, "trusted")
                result, offer = offers.claim(int(m[1]), chat, uid, limited)
        except Exception:  # noqa: BLE001
            log.exception("veto tap failed")
            result, offer = "late", None
        reply = of.TEXT[result]
        if result == "limit":
            reply = reply.format(limit=limit, minutes=window // 60)
        try:
            await query.answer(reply, show_alert=(result == "limit"))
        except Exception as e:  # noqa: BLE001 - "query is too old" and friends: the veto still counts
            log.info("veto: answer not delivered (%s)", type(e).__name__)
        if result == "ok" and offer is not None:
            await app.react(offer.chat_id, offer.message_id, of.VETOED)
            log.info("veto: offer %d sticker %d by %d", offer.id, offer.sticker_id, offer.vetoed_by)
        elif result == "limit":
            await app.alert("veto limit", f"a member reached the veto limit ({limit} in {window} s); further taps are "
                            "refused; /removed lists the removals", key="veto-limit")

    # ------------------------------------------------------------------ tick
    async def tick(*, startup: bool = False) -> None:
        unseen = offers.expire()
        if unseen and not startup:
            await app.alert("veto unseen", f"{unseen} added stickers got no veto button: the panel could not be shown",
                            key="veto-unseen")
        for o in offers.unrequested():
            with app.store.tx():
                offers.request(o)
        await panel.render()
        until = kv.get("limit_until")
        if until is not None and app.clock.now() >= until:
            kv.delete("limit_until")
            await app.resolve("veto-limit")
        now = app.clock.now()
        if now >= prune_at[0]:
            offers.prune()
            prune_at[0] = now + PRUNE_EVERY

    app.every(sweep, tick, "veto")

    def status_lines() -> list[str]:
        s = offers.stats()
        return [f"veto: {s['open']} open, panel {'yes' if kv.get('panel') else 'no'}, "
                f"{s['vetoed_24h']} vetoed in 24 h, {s['waiting']} waiting for a busy row"]

    app.status(status_lines)
