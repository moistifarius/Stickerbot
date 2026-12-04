"""packmeta: date-range pack titles (batched sweep) and `/cover` (trusted). See docs/features/packmeta.md.

Telegram calls happen only inside the two worker ops; the command handler, the sweep and the outcome hook
only read the database, queue jobs and write this feature's own tables.
"""
from __future__ import annotations

import html
import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import BufferedInputFile

from ... import errors, media
from ...engine import FAIL, OK, Defer, OwnerUnreachable, Permanent, pack_name
from . import cover, texts, titles

log = logging.getLogger("stickerbot")

DDL = """
CREATE TABLE IF NOT EXISTS packmeta_cover (
    pack TEXT PRIMARY KEY, sticker_id INTEGER NOT NULL, set_by TEXT NOT NULL, set_at REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS packmeta_title_refused (
    pack TEXT PRIMARY KEY, title TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', at REAL NOT NULL
) WITHOUT ROWID;
"""
OP_COVER = "packmeta_cover"
FROZEN_WAIT = 300.0


def _minutes(raw: str) -> int:
    v = int(raw)
    if v < 0:
        raise ValueError("must be >= 0")
    return v


def _batch(raw: str) -> int:
    v = int(raw)
    if v < 1:
        raise ValueError("must be >= 1")
    return v


def _style(raw: str) -> str:
    if raw not in titles.STYLES:
        raise ValueError("unknown style")
    return raw


def setup(app) -> None:
    minutes = app.cfg.env("PACKMETA_TITLE_MINUTES", 60, _minutes)
    batch = app.cfg.env("PACKMETA_TITLE_BATCH", 10, _batch)
    style = app.cfg.env("PACKMETA_TITLE_STYLE", "pretty", _style)
    app.ensure(DDL)
    store, h = app.store, app.hoover
    kv = app.kv("packmeta")

    def pack_ok(name: str | None):
        p = store.pack(name) if name else None
        return None if p is None or store.burned(p["name"]) else p

    # ---------------------------------------------------------------- titles
    async def sweep() -> None:
        """Database reads and `enqueue` only: no Telegram call here."""
        if getattr(h, "_flood_until", 0.0) > app.clock.now():
            return                                       # flood control is running: queue nothing more
        for name, want in titles.sweep_plan(app, style, batch):
            app.enqueue(titles.OP_TITLE, {"pack": name, "title": want}, priority=titles.TITLE_PRIORITY,
                        dedup=f"packmeta_title:{name}")

    async def title_op(job: dict) -> tuple[str, str]:
        name, want = job["pack"], job["title"]
        p = pack_ok(name)
        if p is None:
            return FAIL, "no-pack"
        if name in store.frozen_names():
            raise Defer(FROZEN_WAIT, "pack is frozen")
        try:
            await h.edit(lambda: h.bot.set_sticker_set_title(name=name, title=want), f"set title {name}")
        except TelegramBadRequest as e:
            if errors.is_missing_set(e.message):
                return FAIL, "no-pack"
            if not errors.is_not_modified(e.message):
                return FAIL, f"title refused: {e.message}"
        except TelegramAPIError as e:
            return FAIL, f"title refused: {e.message}"
        fresh = store.pack(name)
        if fresh is not None:
            store.upsert_pack(name, fresh["idx"], want, fresh["count"], bool(fresh["full"]))
        return OK, want

    async def on_outcome(job: dict, outcome: str, detail: str) -> None:
        op = job.get("op")
        if op == OP_COVER:
            await _cover_feedback(job, outcome)
            return
        if op != titles.OP_TITLE:
            return
        name = job.get("pack")
        if store.pack(name) is None:
            return
        if outcome == OK:
            store.db.execute("DELETE FROM packmeta_title_refused WHERE pack=?", (name,))
            if titles.refused_count(store) == 0:
                await app.resolve("packmeta-title")
        elif outcome == FAIL:
            store.db.execute("INSERT OR REPLACE INTO packmeta_title_refused(pack, title, error, at) VALUES(?,?,?,?)",
                             (name, job.get("title", ""), (detail or "")[:200], app.clock.now()))
            await app.alert("Pack titles could not be set",
                            f"{titles.refused_count(store)} pack title(s) could not be set, last error: "
                            f"{html.escape(detail or 'unknown')[:200]}", key="packmeta-title")

    # ----------------------------------------------------------------- cover
    async def _react(job: dict, emoji: str) -> None:
        if job.get("chat_id") is not None and job.get("message_id") is not None:
            await app.react(job["chat_id"], job["message_id"], emoji)

    async def _cover_feedback(job: dict, outcome: str) -> None:
        await _react(job, "👍" if outcome == OK else "👎")

    async def tell(job: dict, text: str, *, fallback: bool) -> None:
        """At most one text per job. A success is never a group message; a failure goes to the caller's DM,
        else (group only) a silent reply that deletes itself after 60 s."""
        state = job.setdefault("_state", {})
        if state.get("told"):
            return
        state["told"] = True
        app.save_job(job)
        user, chat = job.get("user_id"), job.get("chat_id")
        if user is None:
            return
        if fallback and not job.get("private") and chat is not None and chat != user:
            await app.explain_job(job, chat, text)
        else:
            await app.dm(user, text)

    def mixed_pack(name: str) -> bool:
        return store.db.execute(
            "SELECT 1 FROM stickers WHERE pack_name=? AND status='active' AND missing_since IS NULL "
            "AND COALESCE(fmt,'static')!='static' LIMIT 1", (name,)).fetchone() is not None

    async def _sticker_bytes(row) -> bytes:
        data = h.archive.read(row["archive"]) if row["archive"] else None
        if data is None:
            if not row["pack_file_id"]:
                raise Permanent("no archived file and no file id")
            data = await h._download(row["pack_file_id"])
        return data

    async def cover_op(job: dict) -> tuple[str, str]:
        name, action = job["pack"], job["action"]
        p = pack_ok(name)
        if p is None:
            await tell(job, texts.GONE, fallback=True)
            return FAIL, "no-pack"
        if name in store.frozen_names():
            raise Defer(FROZEN_WAIT, "pack is frozen")        # parked until the rebuild unfreezes it
        thumb = None
        row = None
        if action == "set":
            row = store.sticker(job["sticker_id"])
            if row is None or row["status"] != "active" or row["pack_name"] != name or row["fmt"] == "animated":
                await tell(job, texts.GONE, fallback=True)
                return FAIL, "not-active"
            try:
                fmt = row["fmt"] or h.archive.format_of(row["archive"]) or "static"
                data = await _sticker_bytes(row)
                thumb = BufferedInputFile(await cover.build_cover(data, fmt), filename="cover.webp")
            except (Permanent, media.ConversionError, TelegramAPIError, OSError, ValueError) as e:
                log.warning("cover source unreadable for %s: %s", name, type(e).__name__)
                await tell(job, texts.UNREADABLE, fallback=True)
                return FAIL, "cover-source"
        try:
            await h.edit(lambda: h.bot.set_sticker_set_thumbnail(
                name=name, user_id=app.cfg.owner_id, format="static", thumbnail=thumb), f"set cover {name}")
        except TelegramAPIError as e:
            msg = e.message
            if errors.is_owner_unreachable(msg):
                raise OwnerUnreachable("the owner has not started the bot") from e
            if errors.is_missing_set(msg):
                await tell(job, texts.GONE, fallback=True)
                return FAIL, "no-pack"
            if not errors.is_not_modified(msg):
                kind = cover.refusal_kind(msg)
                log.warning("cover refused: %s %s %s", name, kind, msg[:200])    # ONE attempt, no retry
                if action == "set":
                    kv.put("cover_mixed_pack" if mixed_pack(name) else "cover_static_pack",
                           {"result": "refused", "kind": kind, "pack": name, "at": app.clock.now()})
                await tell(job, texts.REFUSED.format(kind=html.escape(kind)), fallback=True)
                return FAIL, "cover-refused"
        title = html.escape(p["title"] or name)
        if action == "reset":
            store.db.execute("DELETE FROM packmeta_cover WHERE pack=?", (name,))
            await tell(job, texts.DONE_RESET.format(title=title), fallback=False)
            return OK, "reset"
        store.db.execute("INSERT OR REPLACE INTO packmeta_cover(pack, sticker_id, set_by, set_at) VALUES(?,?,?,?)",
                         (name, row["id"], job.get("by", ""), app.clock.now()))
        kv.put("cover_mixed_pack" if mixed_pack(name) else "cover_static_pack",
               {"result": "ok", "kind": None, "pack": name, "at": app.clock.now()})
        await tell(job, texts.DONE_SET.format(title=title), fallback=False)
        return OK, "set"

    @app.command("cover", "Reply to a sticker: use it as the cover of its pack", "trusted")
    async def cover_cmd(msg, command) -> None:
        async def refuse(text: str) -> None:
            await app.explain(msg, text)
            await app.react(msg.chat.id, msg.message_id, "👎")

        parts = (command.args or "").split()
        number = None
        if not parts:
            action = "set"
        elif parts[0].lower() == "reset" and len(parts) == 1:
            action = "reset"
        elif parts[0].lower() == "reset" and len(parts) == 2 and parts[1].isascii() and parts[1].isdigit() \
                and len(parts[1]) <= 6:
            action, number = "reset", int(parts[1])
        else:
            return await refuse(texts.USAGE)
        row = None
        if number is not None:
            if number < 1:
                return await refuse(texts.NO_PACK.format(n=number))
            pack = pack_ok(pack_name(app.cfg.pack_basename, number, h.bot_username))
            if pack is None:
                return await refuse(texts.NO_PACK.format(n=number))
        else:
            st = msg.reply_to_message.sticker if msg.reply_to_message else None
            if st is None:
                return await refuse(texts.USAGE)
            row = app.catalog.by_uid(st.file_unique_id)
            if action == "set":
                if row is None or row["status"] != "active" or not row["pack_name"]:
                    return await refuse(texts.NOT_OURS)
                target = row["pack_name"]
            else:
                target = row["pack_name"] if row is not None else (st.set_name or "")
            pack = pack_ok(target)
            if pack is None:
                return await refuse(texts.NOT_OURS)
        if action == "set":
            if row["fmt"] == "animated":
                return await refuse(texts.ANIMATED)
            if row["missing_since"] is not None:
                return await refuse(texts.UNAVAILABLE)
        if pack["name"] in store.frozen_names():
            return await refuse(texts.FROZEN)
        key = f"packmeta_cover:{pack['name']}"
        if store.db.execute("SELECT 1 FROM jobs WHERE dedup=?", (key,)).fetchone():
            return await refuse(texts.BUSY)
        user = msg.from_user.id
        app.enqueue(OP_COVER, {
            "pack": pack["name"], "action": action, "sticker_id": row["id"] if action == "set" else None,
            "by": f"tg:{user}", "user_id": user, "chat_id": msg.chat.id, "message_id": msg.message_id,
            "private": msg.chat.type == "private"}, dedup=key)
        await app.react(msg.chat.id, msg.message_id, "👀")

    def status_lines() -> list[str]:
        covers = store.db.execute("SELECT * FROM packmeta_cover").fetchall()
        lines = [f"packmeta: {len(covers)} custom covers, {titles.refused_count(store)} titles refused"]
        for c in covers:
            r = store.sticker(c["sticker_id"])
            if r is None or r["status"] != "active":
                p = store.pack(c["pack"])
                lines.append(f"packmeta: cover of {c['pack']} shows a sticker that is no longer active"
                             f" (/cover reset {p['idx'] if p else '?'})")
        for key, what in (("cover_static_pack", "static-only pack"), ("cover_mixed_pack", "mixed pack")):
            v = kv.get(key)
            if v:
                lines.append(f"packmeta: static cover on a {what}: {v['result']}"
                             + (f" [{v['kind']}]" if v.get("kind") else ""))
        return lines

    app.op(titles.OP_TITLE, title_op, priority=titles.TITLE_PRIORITY)
    app.op(OP_COVER, cover_op, priority=4)
    app.hooks.on("outcome", on_outcome, order=50, owner="packmeta")
    if minutes > 0:
        app.every(minutes * 60, sweep, "packmeta_titles")
    app.status(status_lines)
