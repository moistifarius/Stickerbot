"""Custom emoji copies: `/emoji` (trusted) makes a 100x100 custom-emoji version of a replied sticker.

Emoji packs are a pack kind (`emoji_<n>_by_<bot>`, 200 per pack, sticker_type custom_emoji). Using custom emoji in
chats needs Telegram Premium; the bot only makes the packs and posts links, it never sends a custom-emoji entity.
"""
from __future__ import annotations

import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputSticker

from stickerbot import errors
from stickerbot.engine import FAIL, OK, SKIPPED, Added, PackKind, Permanent
from stickerbot.keywords import build_keywords, telegram_emoji_list
from stickerbot.media import ConversionError
from stickerbot.redact import redact

from . import convert

log = logging.getLogger("stickerbot")

LINK = "https://t.me/addemoji/{name}"
PREMIUM = "Using custom emoji in chats needs Telegram Premium."

T_USAGE = ("Reply to a sticker from my packs with /emoji to make a custom emoji of it. "
           "/emoji remove takes it back.\n" + PREMIUM)
T_UNKNOWN = "That sticker is not in my packs. Add it first with /steal, then send /emoji again."
T_REMOVED = "That sticker was removed from my packs."
T_ALREADY = "Already an emoji: {link}"
T_ADDED = "Emoji added: {link}"
T_NEW_PACK = "New emoji pack: {link}\n" + PREMIUM
T_NO_COPY = "That sticker has no emoji."
T_LAST = ("Removed. It is the only emoji in its pack, so Telegram keeps showing it until the next emoji "
          "is added.")
T_TGS = "Animated stickers cannot become emoji."
T_REFUSED = "Telegram refused that emoji."
T_CONVERT = "I could not convert that sticker to a 100x100 emoji."
T_FAILED = "That did not work. Send /emoji again later."

KIND = "emoji"
OP = "emoji_copy"
FAIL_TEXT = {"tgs-refused": T_TGS, "refused": T_REFUSED, "conversion": T_CONVERT}
ALERT = "emoji-refused"


def link(name: str) -> str:
    return LINK.format(name=name)


def setup(app) -> None:
    store, hoover, catalog, cfg = app.store, app.hoover, app.catalog, app.cfg
    base = cfg.env("EMOJI_PACK_TITLE", "", str).strip()

    def title(n: int) -> str:
        b = base or f"{cfg.pack_title or cfg.pack_basename.capitalize()} Emoji"
        return f"{b[:63 - len(str(n))]} {n}"

    app.pack_kind(PackKind(kind=KIND, infix="emoji", title=title, cap=200, sticker_type="custom_emoji"))
    tgs = app.kv("emoji")

    def usage_text() -> str:
        packs = store.kind_packs(KIND)
        if not packs:
            return T_USAGE
        return T_USAGE + "\nEmoji packs:\n" + "\n".join(f"{link(p['name'])} ({p['count']})" for p in packs)

    def emoji_copy_of(row_id: int):
        cs = catalog.copies(row_id, KIND)
        return cs[0] if cs else None

    # ------------------------------------------------------------------ command
    @app.command("emoji", "Reply to one of my stickers: make it a custom emoji (needs Premium to use)", "trusted")
    async def cmd_emoji(msg, command=None) -> None:
        args = ((getattr(command, "args", None) or "")).strip().lower()
        target = msg.reply_to_message
        if args not in ("", "remove") or target is None or target.sticker is None:
            await app.explain(msg, usage_text())
            return
        row = catalog.by_uid(target.sticker.file_unique_id)
        if row is not None and row["dup_of"]:
            older = store.sticker(row["dup_of"])
            if older is not None and older["status"] == "active":
                row = older
        if row is None:
            await app.explain(msg, T_UNKNOWN)
            return
        chat, mid = msg.chat.id, msg.message_id
        if args == "remove":
            c = emoji_copy_of(row["id"])
            if c is None:
                await app.explain(msg, T_NO_COPY)
                return
            kp = store.kind_pack(c["pack_name"])
            last = kp is not None and kp["count"] <= 1
            catalog.drop_copy(c["id"])
            await app.react(chat, mid, "👍")
            if last:
                await app.explain(msg, T_LAST)
            return
        if row["status"] != "active":
            await app.explain(msg, T_REMOVED)
            return
        c = emoji_copy_of(row["id"])
        if c is not None:
            await app.react(chat, mid, "👍")
            await app.explain(msg, T_ALREADY.format(link=link(c["pack_name"])))
            return
        dedup = f"emoji:{row['id']}"
        queued = store.db.execute("SELECT 1 FROM jobs WHERE dedup=?", (dedup,)).fetchone() is not None
        if queued:
            await app.react(chat, mid, "👌")
            return
        await app.react(chat, mid, "👀")
        app.enqueue(OP, {"sticker_id": row["id"], "user_id": msg.from_user.id, "chat_id": chat, "message_id": mid,
                         "private": msg.chat.type == "private"}, dedup=dedup)

    # ------------------------------------------------------------------ op
    async def source_bytes(row) -> bytes:
        p = catalog.archive_path(row)
        data = p.read_bytes() if p is not None else None
        if data is None:
            if not row["pack_file_id"]:
                raise Permanent("conversion")
            data = await hoover._download(row["pack_file_id"])
        return data

    async def refused(job: dict, fmt: str, e: TelegramBadRequest) -> Permanent:
        if fmt == "animated":
            tgs.put("tgs", "refused")
            return Permanent("tgs-refused")
        await app.alert("Emoji refused", f"Telegram refused a custom emoji ({fmt}): {redact(e.message)[:200]}", key=ALERT)
        return Permanent("refused")

    async def emoji_copy(job: dict) -> tuple[str, str]:
        sid, state = job["sticker_id"], job["_state"]
        row = store.sticker(sid)
        if row is None or row["status"] != "active":
            return SKIPPED, "sticker is not active"
        c = emoji_copy_of(sid)
        if c is not None:
            return OK, c["pack_name"]
        fmt = row["fmt"] or hoover.archive.format_of(row["archive"]) or "static"
        if "added" not in state:
            try:
                out = await convert.convert(fmt, await source_bytes(row))
            except ConversionError as e:
                log.info("emoji conversion failed for #%s: %s", sid, redact(str(e)))
                raise Permanent("conversion") from e
            if len(out) > convert.CAPS[fmt]:
                raise Permanent("conversion")
            key = f"emoji:{sid}:{job['_id']}"
            for _ in range(3):
                emoji_list = ([cfg.default_emoji] if state.get("default_emoji")
                              else telegram_emoji_list(row["emoji"], default=cfg.default_emoji))
                kw = [] if state.get("nokw") else build_keywords(
                    row["set_title"], row["set_name"], emoji_list, None, None).telegram
                inp = InputSticker(sticker=BufferedInputFile(out, f"emoji.{convert.EXT[fmt]}"), format=fmt,
                                   emoji_list=emoji_list, keywords=kw or None)
                try:
                    added = await hoover.add_to_kind(KIND, inp, key)
                    break
                except TelegramBadRequest as e:
                    if errors.is_emoji_error(e.message) and not state.get("default_emoji"):
                        state["default_emoji"] = 1
                    elif kw and not errors.is_file_error(e.message) and not errors.is_emoji_error(e.message):
                        state["nokw"] = 1
                    else:
                        raise await refused(job, fmt, e) from e
                    hoover.save_job(job)
            else:
                raise Permanent("refused")
            state["added"] = {"pack": added.pack, "created": added.created, "file_id": added.file_id,
                              "uid": added.file_unique_id, "count": added.count}
            hoover.save_job(job)
        a = state["added"]
        now = store.sticker(sid)
        if now is None or now["status"] != "active":      # removed while we were adding: do not keep the emoji
            hoover.queue_unlink(a["pack"], a["file_id"], a["uid"])
            return SKIPPED, "sticker was removed meanwhile"
        catalog.add_copy(sid, KIND, Added(a["pack"], a["created"], a["file_id"], a["uid"], a["count"]))
        if fmt == "animated":
            tgs.put("tgs", "ok")
        else:
            await app.resolve(ALERT)
        return OK, a["pack"] + (" (new pack)" if a["created"] else "")

    app.op(OP, emoji_copy, priority=0)

    # ------------------------------------------------------------------ feedback
    async def clear_reaction(chat: int, mid: int) -> None:
        try:
            await hoover.tg(lambda: app.bot.set_message_reaction(chat_id=chat, message_id=mid, reaction=[]), "react")
        except Exception as e:  # noqa: BLE001
            log.debug("could not clear reaction: %s", redact(str(e)))

    async def feedback(job: dict, outcome: str, detail: str) -> None:
        if job.get("op") != OP:
            return
        chat, mid, user, private = job.get("chat_id"), job.get("message_id"), job.get("user_id"), job.get("private")
        if chat is None or mid is None:
            return
        if outcome == OK:
            await app.react(chat, mid, "👍")
            pack = detail.split(" ")[0]
            if detail.endswith("(new pack)"):
                key = f"emoji:linked:{pack}"
                if store.get(key) is None:
                    store.put(key, app.now())
                    g = app.group_id()
                    await app.say(g if g is not None else cfg.owner_id, T_NEW_PACK.format(link=link(pack)))
            text = T_ADDED.format(link=link(pack))
            if private:
                await app.say_plain(chat, text, reply_to=mid)
            elif user is not None:
                await app.dm(user, text)
            return
        if outcome == FAIL:
            await app.react(chat, mid, "👎")
            text = FAIL_TEXT.get(detail, T_FAILED)
            if private:
                await app.say_plain(chat, text, reply_to=mid)
            elif user is None or await app.dm(user, text) is None:
                m = await app.say(chat, text, reply_to=mid)
                if m:
                    store.schedule_delete(chat, m, 60)
            return
        await clear_reaction(chat, mid)    # skipped / dup: the sticker is gone, drop the 👀

    app.hooks.on("outcome", feedback, order=50)

    def status() -> str:
        n = sum(len(catalog.copies_in(p["name"])) for p in store.kind_packs(KIND))
        return f"emoji: {n} in {len(store.kind_packs(KIND))} packs, animated {tgs.get('tgs', 'untested')}"
    app.status(status)
