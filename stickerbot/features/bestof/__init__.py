"""Best-of: a pack of the most used stickers, kept as secondary copies (membership only), plus `/bestof`.

Settings (all optional, see docs/env/bestof.env): BESTOF_SIZE, BESTOF_MIN_USES, BESTOF_INTERVAL_HOURS,
BESTOF_MAX_CHANGES, BESTOF_STEP_PAUSE_SECONDS, BESTOF_REBUILD_AFTER_HOURS, BESTOF_ALLOW_SAME_DOCUMENT.
"""
from __future__ import annotations

from aiogram.types import LinkPreviewOptions

from stickerbot.engine import BULK
from stickerbot.keywords import split_emoji

from . import rank
from .refresh import KIND, OP, Refresher, load

COOLDOWN = 60   # seconds between /bestof answers in the group
NOPREVIEW = LinkPreviewOptions(is_disabled=True)


def setup(app) -> None:
    from stickerbot.engine import PackKind
    s = load(app.cfg)
    app.pack_kind(PackKind(kind=KIND, infix="best", title=lambda n: "Best of" if n <= 1 else f"Best of {n}",
                           cap=120, sticker_type="regular"))
    r = Refresher(app, s)
    kv = r.kv
    app.op(OP, r.refresh, priority=BULK)

    def tick() -> None:
        """Queue ONE refresh (a job with this key that is still alive absorbs the call)."""
        if app.group_id() is None:
            return                                   # nothing is counted until a group is bound
        if r.top_row() is None and not r.members():
            return                                   # nobody used a sticker often enough: no job, no call
        app.enqueue(OP, {}, dedup="bestof:refresh")

    if s.interval > 0:
        app.every(s.interval, tick, "bestof-refresh")

    def state() -> tuple[str, str | None, int]:
        packs = r.packs()
        if packs:
            name = packs[0]["name"]
            n = len([c for c in r.members() if c["pack_name"] == name])
            return "ok", name, n
        if kv.get("lost") or r.orphans():
            return "missing", None, 0
        return "none", None, 0

    @app.command("bestof", "Best-of pack link and the most used stickers", "member")
    async def bestof(msg) -> None:
        # anything typed after /bestof is ignored
        if msg.chat.type != "private":
            now = app.clock.now()
            if now - (kv.get("said_at", 0) or 0) < COOLDOWN:
                await app.react(msg.chat.id, msg.message_id, "👌")
                return
            kv.put("said_at", now)
        st, name, n = state()
        at = kv.get("refreshed_at")
        top = [((split_emoji(row["emoji"]) or [app.cfg.default_emoji])[0], row["use_count"] or 0)
               for row in app.catalog.top(rank.SHOW, min_uses=s.min_uses)]
        text = rank.render(st, name, n, s.size, None if at is None else app.clock.now() - at, top, s.min_uses)
        await app.respond(msg, text, output=True, parse_mode="HTML", link_preview_options=NOPREVIEW)

    def status_line() -> str:
        last = kv.get("last")
        if not last:
            return "bestof: not refreshed yet"
        _, name, _ = state()
        line = (f"bestof: {last['members']}/{s.size} in {name or '-'}, refreshed "
                f"{rank.fmt_age(app.clock.now() - last['at'])} ago, last +{last['entered']} -{last['left']}, "
                f"pending {last['pending']}, skipped {last['skipped']}")
        if kv.get("paused") and not s.allow_same_document:
            line += ", PAUSED (same document)"
        return line

    app.status(status_line)

    async def outcome(job: dict, result: str, detail: str) -> None:
        if job.get("op") != OP:
            return
        if result == "fail":
            await app.alert("Best-of", "Best-of refresh failed", key="bestof-refresh")
        else:
            await app.resolve("bestof-refresh")
            if not r.skips():
                await app.resolve("bestof-skip")
            if not kv.get("paused"):
                await app.resolve("bestof-same-document")

    app.hooks.on("outcome", outcome, owner="bestof")
