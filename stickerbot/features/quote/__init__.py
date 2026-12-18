"""Quote stickers (`/quote`) and meme captions (`/text`).

`/quote` (member): reply to a text message; a bubble with the sender's name, avatar and words is drawn into a
static sticker, added to the main pack through the `render` hook and sent back silently as a reply.
`/text` (trusted): reply to a photo, image file or static sticker; the words are drawn on it and the result is
added to the pack (a `transform` hook, after any cutout).

Everything is in memory or in the one table `quote_posts`; avatars are never written to disk.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from collections import deque
from io import BytesIO

from aiogram.types import ReplyParameters

from ...engine import Permanent, emoji_from_caption
from ...errors import HookAbort
from ...keywords import emoji_words, split_emoji
from . import caption, quote_render, richtext, source

log = logging.getLogger("stickerbot.quote")

AVATAR_BUDGET = 10.0
AVATAR_TTL = 86400.0
AVATAR_CACHE_MAX = 64
AVATAR_MAX_BYTES = 1_048_576
POST_DELETE_MAX_AGE = 172800.0
CAPTION_BUDGET = 20.0
MAX_CAPTION_FIELD = 1000

M1 = "Reply to a message with /quote to turn it into a sticker."
M2 = "That message has no text I can quote."
M3 = "In a private chat /quote is for trusted users. Use it in the group."
M4 = "Slow down: at most {n} quotes per hour."
M5 = "Telegram is making me wait before I can add stickers. Your quote will arrive in about {m} min."
M6 = "Reply to a photo or a static sticker with: /text [raw:] [top:|center:|bottom:] your words"
M7 = "/text works on photos, image files and static stickers only."
M8 = "That picture is hidden behind a spoiler. I will not caption it."

DDL = """
CREATE TABLE IF NOT EXISTS quote_posts (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sticker_id INTEGER NOT NULL,
    posted_at  REAL NOT NULL,
    PRIMARY KEY (chat_id, message_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS quote_posts_sticker ON quote_posts(sticker_id);
"""

IMAGE_MIMES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


def _emoji_setting(raw: str) -> str:
    ew = emoji_words()
    if not any(ew.is_emoji(e) for e in split_emoji(raw)):
        raise ValueError("QUOTE_EMOJI needs at least one emoji")
    return raw


def setup(app) -> None:
    cfg = app.cfg
    quote_emoji = cfg.env("QUOTE_EMOJI", "💬", _emoji_setting)
    per_hour = max(0, cfg.env("QUOTE_PER_HOUR", 12, int))
    use_avatar = cfg.env("QUOTE_AVATAR", 1, int)
    min_height = max(0, min(512, cfg.env("QUOTE_MIN_HEIGHT", 0, int)))
    font_dirs = cfg.env("QUOTE_FONT_DIRS", "", str)
    text_upper = cfg.env("TEXT_UPPER", 1, int)

    richtext.configure([d for d in font_dirs.split(":") if d])
    app.ensure(DDL)

    recent: dict[int, deque] = {}            # user id -> times of accepted /quote
    avatars: dict[int, tuple] = {}           # author id -> (fetched_at, photo bytes | None, accent id | None)

    # ------------------------------------------------------------------ helpers
    def now() -> float:
        return app.clock.now()

    def queued(dedup: str) -> bool:
        return app.store.db.execute("SELECT 1 FROM jobs WHERE dedup=?", (dedup,)).fetchone() is not None

    async def clear_reaction(chat: int, msg_id: int) -> None:
        try:
            await app.hoover.tg(lambda: app.bot.set_message_reaction(chat_id=chat, message_id=msg_id, reaction=[]),
                                "react")
        except Exception as e:  # noqa: BLE001 - message gone, reactions off
            log.debug("clearing a reaction failed: %s", type(e).__name__)

    def base_payload(msg, command: str, uid: str, emoji: str | None, cap: str) -> dict:
        return {
            "kind": "media", "media": "image", "uid": uid, "origin": "command", "command": command,
            "chat_id": msg.chat.id, "message_id": msg.message_id,
            "msg_date": msg.date.timestamp() if msg.date else None,
            "user_id": msg.from_user.id if msg.from_user else None,
            "private": msg.chat.type == "private", "acked": True, "emoji": emoji, "caption": cap,
        }

    # ------------------------------------------------------------------ /quote
    @app.command("quote", "Reply to a message: make a quote sticker", "member")
    async def cmd_quote(msg, command) -> None:
        user = msg.from_user.id if msg.from_user else None
        if msg.chat.type == "private" and not app.can(user, "trusted"):
            await app.explain(msg, M3)
            return
        try:
            src = source.quote_source(msg)
        except source.NoReply:
            await app.explain(msg, M1)
            return
        except source.NoText:
            await app.explain(msg, M2)
            return
        ident = source.identity(src)
        dedup = "quote:" + ident
        if queued(dedup):
            return                      # the queued job will post the sticker; nothing more to do
        if per_hour and app.role_of(user) == "member":
            q = recent.setdefault(user, deque())
            while q and now() - q[0] >= 3600:
                q.popleft()
            if len(q) >= per_hour:
                await app.explain(msg, M4.format(n=per_hour))
                return
        emoji = emoji_from_caption(command.args if command else None) or quote_emoji
        payload = base_payload(msg, "quote", "r:quote:" + ident, emoji,
                               f"{src.name}: {src.index_text}"[:MAX_CAPTION_FIELD])
        payload.update({
            "render": "quote", "identity": ident, "target_message_id": src.reply_to,
            "react_dup": msg.chat.type == "private",
            "x": {"quote": {"text": src.text, "name": src.name, "author_kind": src.author_kind,
                            "author_id": src.author_id, "src_chat_id": src.src_chat_id,
                            "src_message_id": src.src_message_id, "partial": src.partial}}})
        reason = await app.hoover.admit(dict(payload), msg)
        if reason:
            log.info("quote refused: %s", reason)
            return
        await app.react(msg.chat.id, msg.message_id, "👀")
        app.enqueue("add", payload, dedup=dedup)
        if per_hour and app.role_of(user) == "member":
            recent.setdefault(user, deque()).append(now())
        until = getattr(app.hoover, "_flood_until", 0.0)
        if until - now() >= 60:
            await app.explain(msg, M5.format(m=math.ceil((until - now()) / 60)))

    # ---------------------------------------------------------------- the picture
    async def fetch_avatar(author_id: int) -> tuple[bytes | None, int | None]:
        hit = avatars.get(author_id)
        if hit and now() - hit[0] < AVATAR_TTL:
            return hit[1], hit[2]
        info = await app.bot.get_chat(author_id)
        accent = getattr(info, "accent_color_id", None)
        photo = getattr(info, "photo", None)
        data = None
        if photo is not None:
            f = await app.bot.get_file(photo.big_file_id)
            if f.file_size and f.file_size > AVATAR_MAX_BYTES:
                raise ValueError("avatar too big")
            buf = BytesIO()
            await app.bot.download_file(f.file_path, destination=buf)
            data = buf.getvalue()
            if len(data) > AVATAR_MAX_BYTES:
                raise ValueError("avatar too big")
        if len(avatars) >= AVATAR_CACHE_MAX:
            avatars.pop(min(avatars, key=lambda k: avatars[k][0]), None)
        avatars[author_id] = (now(), data, accent)
        return data, accent

    async def render_hook(ctx):
        if ctx.job.get("render") != "quote":
            return None
        q = (ctx.job.get("x") or {}).get("quote") or {}
        if any(k not in q for k in ("text", "name", "author_kind", "author_id")):
            raise Permanent("bad-quote")
        avatar, accent = None, None
        if use_avatar and q["author_id"] is not None:
            try:
                avatar, accent = await asyncio.wait_for(fetch_avatar(q["author_id"]), AVATAR_BUDGET)
            except Exception as e:  # noqa: BLE001 - never defer or fail a job for an avatar (incl. timeouts, floods)
                log.info("no avatar (%s)", type(e).__name__)
                avatar, accent = None, None
        png = await asyncio.to_thread(quote_render.render_quote, q["name"], q["text"], avatar,
                                      user_id=q["author_id"], accent_color_id=accent, min_height=min_height)
        ctx.notes["quote"] = {"author_kind": q["author_kind"], "partial": bool(q.get("partial")),
                              "avatar": "photo" if avatar else "initials"}
        log.info("rendered a quote: %d bytes, avatar=%s", len(png), "photo" if avatar else "initials")
        return png

    app.hooks.on("render", render_hook, owner="quote")

    # -------------------------------------------------------------------- /text
    def captioned(job: dict, text: str, pos: str = "bottom") -> bool:
        """Make a still-picture job draw `text` on it, as /text does. False if it cannot."""
        words = caption.normalize(text or "", upper=bool(text_upper))
        if not words or job.get("kind") != "media" or job.get("media") not in ("photo", "image"):
            return False
        h = hashlib.sha256(words.encode("utf-8")).hexdigest()[:12]
        variant = f"text={pos}:{h}" + (";cut=0" if job.get("cutout") == "off" else
                                           f";cut={job['look']}" if job.get("look") else "")
        job.update(uid=f"{job['uid'].split('#')[0]}#{variant}", variant=variant, caption=words,
                   text={"text": words, "pos": pos})
        return True

    app.services["caption_job"] = captioned

    @app.command("text", "Reply to a photo or sticker: add a caption", "member")
    async def cmd_text(msg, command) -> None:
        pos, raw, rest = caption.parse_args(command.args if command else "")
        words = caption.normalize(rest, upper=bool(text_upper))
        src = msg.reply_to_message
        if src is None or not words:
            await app.explain(msg, M6)
            return
        if getattr(src, "has_media_spoiler", False):
            await app.explain(msg, M8)
            return
        st = src.sticker
        doc = src.document
        if src.photo:
            media_kind, f, suffix, emoji = "photo", src.photo[-1], ".jpg", emoji_from_caption(src.caption)
            cutout = "off" if raw else "auto"
        elif doc is not None and (doc.mime_type or "") in IMAGE_MIMES:
            media_kind, f, suffix, emoji = "image", doc, IMAGE_MIMES[doc.mime_type], emoji_from_caption(src.caption)
            cutout = "off" if raw else "auto"
        elif st is not None and st.type == "regular" and not st.is_animated and not st.is_video:
            media_kind, f, suffix, emoji = "image", st, ".webp", st.emoji
            cutout, raw = "off", False
        else:
            await app.explain(msg, M7)
            return
        h = hashlib.sha256(words.encode("utf-8")).hexdigest()[:12]
        variant = f"text={pos}:{h}" + (";cut=0" if raw else "")
        uid = f"m:{f.file_unique_id}#{variant}"
        payload = base_payload(msg, "text", uid, emoji, words)
        payload.update({"file_id": f.file_id, "media": media_kind, "suffix": suffix, "variant": variant,
                        "clip_start": None, "text": {"text": words, "pos": pos}, "cutout": cutout,
                        "target_message_id": src.message_id})
        reason = await app.hoover.admit(dict(payload), msg)
        if reason:
            log.info("text refused: %s", reason)
            return
        if queued("text:" + uid):
            return
        await app.react(msg.chat.id, msg.message_id, "👀")
        app.enqueue("add", payload, dedup="text:" + uid)

    async def caption_transform(ctx) -> None:
        t = ctx.job.get("text")
        if not t:
            return
        if ctx.fmt != "static" or ctx.data is None:
            raise HookAbort("caption target")
        try:
            ctx.data = await asyncio.wait_for(
                asyncio.to_thread(caption.add_caption, ctx.data, t["text"], t["pos"]), CAPTION_BUDGET)
        except Exception as e:  # noqa: BLE001 - bad position, undecodable or oversized image, timeout
            log.info("caption failed (%s)", type(e).__name__)
            raise HookAbort("the caption could not be drawn") from e

    app.hooks.on("transform", caption_transform, order=30, owner="quote")

    # ---------------------------------------------------------------- the reply
    async def on_outcome(job: dict, outcome: str, detail: str) -> None:
        if job.get("render") != "quote" or outcome not in ("ok", "dup"):
            return
        chat, mid = job["chat_id"], job["message_id"]
        row = app.store.sticker_for_uid(job["uid"])
        if row is None or row["status"] != "active" or not row["pack_file_id"]:
            if outcome == "dup":
                await app.react(chat, mid, "👎")
            return
        if outcome == "dup" and not job.get("private"):
            await clear_reaction(chat, mid)
        rp = ReplyParameters(message_id=job.get("target_message_id") or mid, allow_sending_without_reply=True)
        try:
            sent = await app.hoover.tg(lambda: app.bot.send_sticker(
                chat, sticker=row["pack_file_id"], disable_notification=True, reply_parameters=rp), "send_sticker")
        except Exception as e:  # noqa: BLE001 - refused, lost reply: nothing recorded, nothing retried
            log.warning("could not send a quote sticker (%s)", type(e).__name__)
            return
        t = now()
        app.store.db.execute("DELETE FROM quote_posts WHERE posted_at < ?", (t - POST_DELETE_MAX_AGE,))
        app.store.db.execute(
            "INSERT OR REPLACE INTO quote_posts(chat_id, message_id, sticker_id, posted_at) VALUES(?,?,?,?)",
            (chat, sent.message_id, row["id"], t))

    app.hooks.on("outcome", on_outcome, owner="quote")

    async def on_removed(row, by: str, reason: str) -> None:
        if reason == "rebuild":
            return
        posts = app.store.db.execute(
            "SELECT chat_id, message_id, posted_at FROM quote_posts WHERE sticker_id=?", (row["id"],)).fetchall()
        for p in posts:
            if p["posted_at"] < now() - POST_DELETE_MAX_AGE:
                continue
            try:
                await app.hoover.tg(lambda p=p: app.bot.delete_message(p["chat_id"], p["message_id"]), "delete")
            except Exception as e:  # noqa: BLE001 - best effort: already deleted, too old
                log.debug("could not delete a quote post (%s)", type(e).__name__)
        app.store.db.execute("DELETE FROM quote_posts WHERE sticker_id=?", (row["id"],))

    app.hooks.on("removed", on_removed, owner="quote")

    async def on_startup() -> None:
        h = richtext.health()
        if all(h.values()):
            await app.resolve("quote-fonts")
        else:
            await app.alert("quote-fonts", f"quote rendering is degraded: raqm={h['raqm']} "
                            f"emoji_font={h['emoji']} text_font={h['text']}", key="quote-fonts")

    app.hooks.on("startup", on_startup, owner="quote")
