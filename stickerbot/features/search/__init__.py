"""Inline search over every hoovered sticker, the index behind it, per-user recents, /reindex, and the
`search` service other features (the gallery) call. Also fills Telegram's per-sticker search keywords on add.

Everything here is derived from the catalogue: the index can be dropped and rebuilt at any time.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

from ...keywords import EmojiWords, emoji_words, fit_telegram_keywords
from . import index as ix
from . import query as Q
from .inline import SUSPECT_MEMORY, Inline, allowed, parse_offset  # noqa: F401 - re-exported for tests

log = logging.getLogger("stickerbot")

REPAIR_PERIOD = 600.0
REPAIR_BATCH = 200
FORMATS = ("static", "animated", "video")
DENY_TEXT_DEFAULT = "Members only: post in the group first"


def _formats(raw: str) -> tuple[str, ...]:
    items = tuple(x.strip() for x in raw.split(",") if x.strip())
    if not items or any(i not in FORMATS for i in items):
        raise ValueError(raw)
    return items


@dataclass
class Settings:
    formats: tuple[str, ...]
    deny_text: str
    recents: int
    suspect_seconds: float
    cache_seconds: int


def read_settings(cfg) -> Settings:
    return Settings(
        formats=cfg.env("INLINE_FORMATS", FORMATS, _formats),
        deny_text=cfg.environ.get("INLINE_DENY_TEXT", DENY_TEXT_DEFAULT).strip()[:64],
        recents=max(0, min(200, cfg.env("INLINE_RECENTS", 30, int))),
        suspect_seconds=max(60.0, cfg.env("INLINE_SUSPECT_SECONDS", 960.0, float)),
        cache_seconds=max(0, cfg.env("INLINE_CACHE_SECONDS", 0, int)),
    )


def setup(app) -> None:
    app.ensure(ix.DDL)
    app.kv("search")            # claims the `search:` key prefix (search:rebuilt)
    s = read_settings(app.cfg)
    holder: dict = {"ew": None, "inline_on": None}

    def ew() -> EmojiWords:
        if holder["ew"] is None:
            holder["ew"] = emoji_words()
        return holder["ew"]

    inline = Inline(app, s, ew)
    app.search = inline        # type: ignore[attr-defined]  (tests reach the handler state)

    # ------------------------------------------------------------- hooks
    def on_changed(sticker_id: int) -> None:
        try:
            ix.reindex_one(app, sticker_id)
        except Exception:  # noqa: BLE001 - the hook layer would only log; keep the row for the repair task
            log.exception("search: could not index sticker %s", sticker_id)
            try:
                app.store.db.execute(
                    "INSERT INTO search_dirty(sticker_id) VALUES(?) "
                    "ON CONFLICT(sticker_id) DO UPDATE SET failures = failures + 1", (sticker_id,))
            except Exception:  # noqa: BLE001
                log.exception("search: could not flag sticker %s", sticker_id)

    async def on_startup() -> None:
        r = ix.safe_rebuild(app)
        log.info("search: %d stickers indexed (%d skipped) in %.1f s", r.indexed, r.skipped, r.seconds)
        try:
            me = await app.bot.me()
            holder["inline_on"] = getattr(me, "supports_inline_queries", None)
        except Exception:  # noqa: BLE001
            holder["inline_on"] = None
        if holder["inline_on"] is False:
            log.warning("search: inline mode is off; enable it with BotFather /setinline")

    async def on_prepare(ctx) -> None:
        """Telegram-side keywords for the sticker being added: emoji names and source-pack title words.
        Never captions or people's names (those exist only in our own index)."""
        try:
            k = keywords_for_ctx(app, ctx)
        except Exception:  # noqa: BLE001 - keywords are a nicety; the add goes ahead without them
            log.exception("search: could not build keywords")
            return
        ctx.keywords = fit_telegram_keywords(list(ctx.keywords) + k)

    app.hooks.on("changed", on_changed, order=50)
    app.hooks.on("startup", on_startup, order=50)
    app.hooks.on("prepare", on_prepare, order=50)

    # ------------------------------------------------------------- handlers
    r = app.inline()
    r.inline_query()(inline.on_inline)
    r.chosen_inline_result()(inline.on_chosen)

    @app.command("reindex", "Rebuild the search index", "owner")
    async def reindex(msg):
        await app.react(msg.chat.id, msg.message_id, "👀")
        ok = True
        try:
            recreate = False
            try:
                app.store.db.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
            except sqlite3.DatabaseError:
                recreate = True
            res = ix.rebuild_all(app, recreate=recreate)
            app.store.db.execute("DELETE FROM search_suspect")
            app.store.db.execute("DELETE FROM search_dirty")
            text = f"Search index rebuilt: {res.indexed} stickers in {res.seconds:.1f} s."
            if res.skipped:
                text += f" {res.skipped} could not be indexed, see /logs."
            else:
                await app.resolve("search-index")
            if res.recreated:
                text += " The index tables were recreated."
        except Exception:  # noqa: BLE001
            log.exception("reindex failed")
            text, ok = "Reindex failed, see /logs.", False
        if msg.chat.type == "private":
            await app.say_plain(msg.chat.id, text, reply_to=msg.message_id)
        elif await app.dm(msg.from_user.id, text) is None:
            await app.explain(msg, text)
        await app.react(msg.chat.id, msg.message_id, "👍" if ok else "👎")

    async def repair() -> None:
        db = app.store.db
        failed = 0
        for row in db.execute("SELECT sticker_id FROM search_dirty ORDER BY sticker_id LIMIT ?",
                              (REPAIR_BATCH,)).fetchall():
            sid = row["sticker_id"]
            try:
                with app.store.tx():
                    ix.reindex_one(app, sid)
                    db.execute("DELETE FROM search_dirty WHERE sticker_id=?", (sid,))
            except Exception:  # noqa: BLE001
                failed += 1
                log.exception("search: repair of sticker %s failed", sid)
        if failed:
            await app.alert("Search index", f"{failed} stickers could not be indexed. Send /reindex.",
                            key="search-index")
        elif db.execute("SELECT COUNT(*) FROM search_dirty").fetchone()[0] == 0:
            await app.resolve("search-index")
        now = app.clock.now()
        db.execute("DELETE FROM search_suspect WHERE until < ?", (now - SUSPECT_MEMORY,))
        if db.execute("SELECT COUNT(*) FROM search_suspect WHERE until > ?", (now,)).fetchone()[0] == 0:
            await app.resolve("search-bad-page")

    async def resync(payload: dict) -> tuple[str, str]:
        """Re-read ONE pack (in the worker, so it is serialised with adds) and reconcile only what search needs:
        a changed file_id is refreshed (which fires `changed` and drops the suspicion), a copy the listing no longer
        shows is marked missing, but only when it is older than the listing cache could explain (a stale listing
        must not hide a sticker added a minute ago). A FIRST rejection is then released at once; a repeat proves
        the first look could not see the cause, so the clock keeps holding it."""
        pack = payload["pack"]
        sset = await app.hoover.get_set(pack)
        if sset is None:
            return "ok", "pack not found"
        listed = {st.file_unique_id: st.file_id for st in sset.stickers}
        now = app.clock.now()
        grace = s.suspect_seconds
        for row in app.store.db.execute(
                "SELECT id, pack_uid, pack_file_id, missing_since, added_at FROM stickers "
                "WHERE pack_name=? AND status='active' AND pack_uid<>''", (pack,)).fetchall():
            fid = listed.get(row["pack_uid"])
            if fid is not None:
                if fid != row["pack_file_id"] or row["missing_since"] is not None:
                    app.catalog.update(row["id"], pack_file_id=fid, missing_since=None)
            elif row["missing_since"] is None and now - (row["added_at"] or 0) > grace:
                app.catalog.update(row["id"], missing_since=now)
        app.store.db.execute("UPDATE search_suspect SET until = ? WHERE pack = ? AND strikes = 1 AND until > ?",
                             (now, pack, now))
        return "ok", "re-read"

    app.op("search-resync", resync, priority=0)
    app.every(REPAIR_PERIOD, repair, "search_repair")

    def status_lines() -> str:
        db = app.store.db
        n = db.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0]
        hidden = db.execute("SELECT COUNT(*) FROM search_suspect WHERE until > ?",
                            (app.clock.now(),)).fetchone()[0]
        dirty = db.execute("SELECT COUNT(*) FROM search_dirty").fetchone()[0]
        on = holder["inline_on"]
        mode = "on" if on is None or on else "OFF (BotFather /setinline)"
        return f"search: {n} indexed, {hidden} hidden as suspect, {dirty} flagged for reindex, inline mode {mode}"

    app.status(status_lines)

    # ------------------------------------------------------------- service
    def search_ids(text: str, *, limit: int = 50, offset: int = 0, before: float | None = None,
                   user_id: int | None = None) -> list[int]:
        """Sticker row ids, best first (the order of the inline answer). Synchronous, never raises, writes
        nothing. INLINE_FORMATS and the suspect list do not apply. Ask for limit+1 to learn if more exist."""
        try:
            limit = max(1, min(Q.SERVICE_LIMIT_MAX, int(limit)))
            offset = max(0, int(offset))
            page = Q.run(app.store, ew(), text, limit=limit, offset=offset, user_id=user_id,
                         recents=s.recents > 0, formats=None, now=None, before=before)
            return [h.id for h in page.hits]
        except Exception:  # noqa: BLE001
            log.exception("search service failed")
            return []

    app.services["search"] = search_ids


def keywords_for_ctx(app, ctx) -> list[str]:
    from ...keywords import build_keywords
    bot = getattr(app.hoover, "bot_username", None)
    return build_keywords(ctx.source_title, ctx.source_set, ctx.emoji_list, None, None,
                          bot_usernames=(bot,) if bot else ()).telegram
