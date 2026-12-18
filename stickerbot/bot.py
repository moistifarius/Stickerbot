"""Telegram wiring: routers, the built-in commands and the entry point.

Handlers are split into routers (core commands, intake of stickers/media, a fallback that answers
anything unclaimed). Commands are registered through `app.command`, which enforces the role before
the handler runs and feeds /help. Features add their own routers/commands (see features/).
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import sys
from collections import deque

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineQuery, LinkPreviewOptions, Message

from . import redact as redaction
from .app import ALLOWED_UPDATES, App
from .clock import Clock
from .config import Config
from .engine import Hoover, Transient, emoji_from_caption, is_missing_set_error
from .ops import Busy, Unknown
from .features import load_features
from .rebuild import Rebuilder
from .store import Store

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
log = logging.getLogger("stickerbot")


class MemoryLogHandler(logging.Handler):
    def __init__(self, maxlen: int = 300):
        super().__init__()
        self.logs: deque[str] = deque(maxlen=maxlen)
        self.setFormatter(redaction.RedactingFormatter("%(asctime)s %(levelname).1s %(message)s", "%m-%d %H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.logs.append(self.format(record))
        except Exception:  # noqa: BLE001
            self.handleError(record)


memory_handler = MemoryLogHandler()

INTRO = """<b>Sticker hoover</b> 🧹
Every sticker posted where I can see it lands in our packs (no duplicates).
DM me a photo, image, GIF or short video to make a sticker; put an emoji in the caption to tag it."""


def sticker_job(msg: Message) -> dict | None:
    st = msg.sticker
    if st is None or st.type == "custom_emoji":
        return None
    fmt = "animated" if st.is_animated else "video" if st.is_video else "static"
    return {
        "kind": "sticker", "file_id": st.file_id, "uid": st.file_unique_id,
        "format": fmt, "emoji": st.emoji, "set_name": st.set_name,
    }


def media_job(msg: Message) -> dict | None:
    emoji = emoji_from_caption(msg.caption)
    cap = msg.caption or None

    def job(media: str, f, **extra) -> dict:
        return {"kind": "media", "media": media, "file_id": f.file_id, "uid": "m:" + f.file_unique_id,
                "emoji": emoji, "caption": cap, **extra}

    if msg.photo:
        return job("photo", msg.photo[-1])
    if msg.animation:
        a = msg.animation
        return job("gif", a, suffix=".gif" if (a.mime_type or "") == "image/gif" else ".mp4")
    if msg.video:
        return job("video", msg.video)
    if msg.video_note:
        return job("video", msg.video_note)
    if msg.document and msg.document.mime_type:
        d, mt = msg.document, msg.document.mime_type
        if mt == "image/gif":
            return job("gif", d, suffix=".gif")
        if mt.startswith("image/"):
            return job("image", d)
        if mt.startswith("video/"):
            return job("video", d)
    return None


VARIANTS = {"raw": ("off", "#cut=0"), "cut": ("force", "#cut=1"),
            # look again for people the cutout missed: everywhere, or on one side (still pictures only)
            "all": ("force", "#cut=all"), "left": ("force", "#cut=left"), "right": ("force", "#cut=right")}
LOOKS = ("all", "left", "right")


def split_variant(caption: str | None) -> tuple[str | None, str | None]:
    """A leading `raw` or `cut` word of a DM caption -> (variant, caption without it)."""
    parts = (caption or "").split(None, 1)
    if parts and parts[0].lower() in ("raw", "cut"):       # "right on!" is a caption, not an order
        return parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "") or None
    return None, caption


def apply_variant(job: dict, variant: str | None) -> bool:
    """Mark a photo/image job as `raw` (never cut) or `cut` (must be cut). The variant is part of the job key,
    so the uncut and the cut version of one photo are different stickers. False for anything else."""
    if variant not in VARIANTS or job.get("kind") != "media" or job.get("media") not in ("photo", "image", "gif", "video"):
        return False
    if variant in LOOKS and job.get("media") not in ("photo", "image"):
        return False
    mode, suffix = VARIANTS[variant]
    job["cutout"] = mode
    job["look"] = variant if variant in LOOKS else None
    job["uid"] = job["uid"].split("#")[0] + suffix
    return True


def with_origin(job: dict, msg: Message, origin: str, **extra) -> dict:
    job.update({"chat_id": msg.chat.id, "message_id": msg.message_id,
                "msg_date": msg.date.timestamp() if msg.date else None,   # Ctx.late compares it with now
                "user_id": msg.from_user.id if msg.from_user else None,
                "private": msg.chat.type == "private", "origin": origin})
    job.update(extra)
    return job


def build_app(cfg: Config, bot: Bot, store: Store, clock: Clock | None = None,
              features: list | None = None) -> App:
    """Wire everything. `features=None` loads every module of stickerbot.features; tests pass a list."""
    dp = Dispatcher()
    hoover = Hoover(bot, cfg, store, clock=clock)
    app = App(cfg, store, bot, dp, hoover, clock)
    rebuilder = Rebuilder(hoover)

    @dp.message.outer_middleware()
    async def note_album(handler, msg: Message, data: dict):
        try:
            if msg.chat.id in app.groups() or (msg.chat.type == "private" and app.can(uid(msg), "member")):
                job = media_job(msg)
                if job:
                    job["caption"] = None
                    job["said"] = split_variant(msg.caption)[1] or None    # drawn on the sticker only if asked
                    job["by"] = uid(msg)
                    store.album_add(msg.chat.id, msg.media_group_id or "", msg.message_id, job)
        except Exception:  # noqa: BLE001 - noting an album must never break handling
            log.exception("album tracking failed")
        return await handler(msg, data)

    core = app.router("commands", priority=10)
    intake = app.router("intake", priority=20)
    fallback = app.router("fallback", priority=99)

    def uid(msg: Message) -> int | None:
        return msg.from_user.id if msg.from_user else None

    # ---------------------------------------------------------------- dispatch
    async def is_command(msg: Message, bot: Bot):
        text = msg.text or ""
        if not text.startswith("/"):
            return False
        head, _, args = text.partition(" ")
        name, _, mention = head[1:].partition("@")
        if mention and mention.lower() != (hoover.bot_username or "").lower():
            return False
        if not name or name.lower() not in app.commands:
            return False
        return {"command": CommandObject(prefix="/", command=name, mention=mention or None,
                                         args=args.strip() or None)}

    @core.message(is_command)
    async def on_command(msg: Message, command: CommandObject) -> None:
        await app.dispatch_command(msg, command)

    # ------------------------------------------------------------- commands
    @app.command("start", "Say hello", hidden=True)
    @app.command("help", "How this works")
    async def help_cmd(msg: Message) -> None:
        role = app.role_of(uid(msg))
        await app.respond(msg, INTRO + "\n\n" + app.help_text(role))

    @app.command("packs", "List our sticker packs")
    async def packs_cmd(msg: Message) -> None:
        rows = store.packs()
        if not rows:
            await app.respond(msg, "No packs yet — send me a sticker.")
            return
        lines = [f"• <a href='https://t.me/addstickers/{r['name']}'>{html.escape(r['title'] or r['name'])}</a>"
                 f" — {r['count']}/{cfg.pack_limit}" for r in rows]
        await app.respond(msg, "📦 <b>Packs</b>\n" + "\n".join(lines),
                          link_preview_options=LinkPreviewOptions(is_disabled=True))

    @app.command("status", "Bot status", "owner")
    async def status_cmd(msg: Message) -> None:
        s = hoover.stats
        cur = store.current_pack(cfg.pack_limit)
        up = int(app.now() - hoover.started)
        await app.respond(msg,
            "🤖 <b>Status</b>\n"
            f"• Uptime: {up // 3600}h{up % 3600 // 60:02d}m\n"
            f"• Queue: {store.queue_size()} (+{store.bulk_size()} background)\n"
            f"• This run: {s['ok']} added, {s['dup']} dupes, {s['blocked']} blocked, {s['fail']} failed, "
            f"{s['flood_waits']} flood waits\n"
            f"• All time added: {store.total_added()} · known stickers: {store.seen_count()}\n"
            f"• Group: {'bound' if app.group_id() is not None else 'NOT BOUND (nothing is hoovered from groups)'}"
            f" · features: {', '.join(app.features['loaded']) or 'none'}\n"
            f"• Packs: {len(store.packs())} · current: "
            f"{html.escape(cur['name']) + ' (' + str(cur['count']) + ')' if cur else 'none (next sticker makes one)'}\n"
            f"• Last error: <code>{html.escape(s['last_error'][:200] or '—')}</code>"
            + "".join("\n• " + line for line in app.status_lines()))

    @app.command("logs", "Recent log lines", "owner")
    async def logs_cmd(msg: Message, command: CommandObject) -> None:
        n = int(command.args) if command.args and command.args.isdigit() else 25
        lines = list(memory_handler.logs)[-n:]
        if not lines:
            await app.respond(msg, "No logs yet.")
            return
        body = html.escape("\n".join(lines))
        if len(body) > 3900:
            body = "…" + body[-3900:]
        await app.respond(msg, f"<pre>{body}</pre>")

    @app.command("bind", "File stickers from this group (send it in the group)", "owner")
    async def bind_cmd(msg: Message) -> None:
        if msg.chat.type == "private":
            await app.respond(msg, "Send /bind in the group.")
            return
        result = app.add_group(msg.chat.id)
        text = {"main": "Bound ✅ — stickers in this group are filed from now on.",
                "extra": "Added ✅ — stickers in this group are filed too.",
                "already": "This group is already bound."}[result]
        await app.respond(msg, text, output=False)

    @app.command("unbind", "Stop filing from this extra group", "owner")
    async def unbind_cmd(msg: Message) -> None:
        ok = app.unbind(msg.chat.id)
        await app.respond(msg, "Removed: nothing more is filed from this group." if ok
                          else "This is not an extra group (the main group is set with GROUP_ID).")

    @app.command("rebuild", "Compact the fragmented packs (plan | start | status | cancel | keep | delete)", "owner")
    async def rebuild_cmd(msg: Message, command: CommandObject) -> None:
        if msg.chat.type != "private":
            await app.respond(msg, "Send /rebuild to me in a DM.")
            return
        args = (command.args or "").split()
        sub = args[0].lower() if args else "plan"
        try:
            if sub == "plan":
                text = await rebuilder.plan()
            elif sub == "start":
                text = await rebuilder.start(msg.chat.id)
            elif sub == "status":
                text = rebuilder.status()
            elif sub == "cancel":
                text = rebuilder.cancel()
            elif sub == "keep":
                text = rebuilder.keep()
            elif sub == "delete":
                text = await rebuilder.delete(confirm=len(args) > 1 and args[1].lower() == "yes")
            else:
                text = "Usage: /rebuild plan | start | status | cancel | keep | delete"
        except Exception as e:  # noqa: BLE001
            log.exception("rebuild %s failed", sub)
            text = f"Rebuild error: <code>{html.escape(redaction.redact(str(e))[:300])}</code>"
        await app.respond(msg, text)

    @app.command("undo", "Remove the last added sticker (it will not be hoovered again)", "owner")
    async def undo_cmd(msg: Message) -> None:
        row = store.last_sticker()
        if not row or not (row["pack_file_id"] or row["pack_uid"]):   # no way to find it on Telegram
            await app.respond(msg, "Nothing to undo.")
            return
        try:
            pack, deferred = await hoover.remove_row(row["id"], by=f"user:{uid(msg)}", reason="undo")
        except TelegramBadRequest as e:
            await app.respond(msg, f"Telegram said: <code>{html.escape(e.message)}</code> (removal is recorded)")
            return
        except Transient:
            await app.respond(msg, "The removal is recorded; Telegram could not be reached, the delete will retry.")
            return
        await app.respond(msg, f"Removed the last sticker from {html.escape(pack)}." + (
            " Telegram's delete is deferred: it waits for the next add (or a retry if Telegram was unreachable)."
            if deferred else ""))

    @app.command("remove", "Reply to one of our stickers to remove it (it will not be hoovered again)", "owner")
    async def remove_cmd(msg: Message) -> None:
        target = msg.reply_to_message.sticker if msg.reply_to_message else None
        if not target or target.set_name not in store.pack_names():
            await app.respond(msg, "Reply to a sticker from one of our packs with /remove.")
            return
        try:
            row = store.sticker_by_pack_uid(target.file_unique_id, active_only=True)
            if row:
                await hoover.remove_row(row["id"], by=f"user:{uid(msg)}", reason="remove")
            else:   # not in the catalogue: still never empty a pack (a pack's last sticker stays)
                dropped = await hoover.drop_from(target.set_name, target.file_id)
                if not dropped:
                    await app.respond(msg, "I did not delete that one: it is the last sticker of its pack, "
                                           "or it is already gone.")
                    return
        except TelegramBadRequest as e:
            await app.respond(msg, f"Telegram said: <code>{html.escape(e.message)}</code>")
            return
        except Transient:
            await app.respond(msg, "Telegram could not be reached; if it was one of our stickers the removal is "
                                   "recorded and the delete will retry.")
            return
        await app.respond(msg, "Removed 🗑")

    @app.command("removed", "List removed stickers", "owner")
    async def removed_cmd(msg: Message) -> None:
        rows = app.catalog.removed()
        if not rows:
            await app.respond(msg, "Nothing is removed.")
            return
        now = app.now()

        def age(t: float | None) -> str:
            if not t:
                return "?"
            s = max(0, int(now - t))
            return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h" if s >= 3600 else f"{s // 60}m"

        lines = [f"#{r['id']} {html.escape(r['emoji'] or '')} {html.escape(r['pack_name'])} — "
                 f"{html.escape(r['removed_by'] or '?')}, {html.escape(r['removed_reason'] or '?')}, "
                 f"{age(r['removed_at'])} ago" for r in rows]
        await app.respond(msg, "🗑 <b>Removed</b> (/restore &lt;number&gt;)\n" + "\n".join(lines))

    @app.command("restore", "Put a removed sticker back: /restore <number>", "owner")
    async def restore_cmd(msg: Message, command: CommandObject) -> None:
        arg = (command.args or "").lstrip("#").strip()
        row = store.sticker(int(arg)) if arg.isdigit() else None
        if row is None or row["status"] != "removed":
            await app.respond(msg, "Usage: /restore <number> (see /removed).")
            return
        try:   # a worker op: a row whose Telegram delete is still pending is just un-removed (no re-add)
            app.request("restore", [row["id"]], by=f"user:{uid(msg)}")
        except (Busy, Unknown):
            await app.respond(msg, "That one is already being handled.")
            return
        await app.respond(msg, "Putting it back…", output=False)

    @app.command("steal", "Reply to a photo/GIF/video/sticker to add it (also un-blocks a removed one)", "member")
    async def steal_cmd(msg: Message, command: CommandObject) -> None:
        src = msg.reply_to_message
        job = src and (sticker_job(src) or media_job(src))
        if not job:
            await app.respond(msg, "Reply to a sticker, photo, GIF or video with /steal.")
            return
        word = (command.args or "").split(None, 1)[0].lower() if (command.args or "").strip() else None
        if src.media_group_id:
            items = store.album(msg.chat.id, src.media_group_id)
            if len(items) > 1:
                await steal_items(msg, items, word)
                return
            await app.respond(msg, "I only saw one item of that album (it was posted before I could "
                                   "track albums), so I'm taking just this one.")
        if word in VARIANTS and not apply_variant(job, word):
            await app.respond(msg, "raw and cut work on photos, GIFs and videos; all, left and right only on photos.")
            return
        if store.is_seen(job["uid"]):
            await app.respond(msg, "Already got that one 👌", output=False)
            return
        reason = await hoover.admit(with_origin(dict(job), msg, "steal"), msg)
        if reason:
            log.info("steal refused: %s", reason)
            return
        hoover.enqueue(with_origin(job, src, "steal", user_id=uid(msg), private=msg.chat.type == "private",
                                   send_result=True, reply_to=msg.message_id,
                                   force=app.can(uid(msg), "trusted"),    # only they bring back a removed one
                                   msg_date=msg.date.timestamp() if msg.date else None))
        await app.react(msg.chat.id, msg.message_id, "👀")

    async def steal_items(msg: Message, items: list[dict], word: str | None, title: str = "Album",
                          force: bool = True) -> int | None:
        """Queue many as one batch. Returns how many (0 = all known already), None if not admitted.
        force=False leaves removed stickers removed (a sweep must not undo the group's vetoes)."""
        force = force and app.can(uid(msg), "trusted")
        todo = []
        for job in items:
            if word in VARIANTS:
                apply_variant(job, word)
            if not store.is_seen(job["uid"]):
                todo.append(job)
        if not todo:
            await app.respond(msg, f"Already got all {len(items)} of those 👌", output=False)
            return 0
        reason = await hoover.admit(with_origin(dict(todo[0]), msg, "steal"), msg)
        if reason:
            log.info("steal refused: %s", reason)
            return None
        batch = hoover.start_batch(msg.chat.id, title, len(todo))
        for job in todo:
            job = with_origin(job, msg, "steal", force=force, batch=batch, reply_to=msg.message_id)
            job["message_id"] = None      # no per-item reactions; the undo button uses reply_to
            hoover.enqueue(job)
        await app.react(msg.chat.id, msg.message_id, "👀")
        return len(todo)

    app.steal_items = steal_items                              # for features that file things

    @app.command("grab", "Hoover a whole pack (reply to a sticker, or give a pack link)", "trusted")
    async def grab_cmd(msg: Message, command: CommandObject) -> None:
        name = None
        if msg.reply_to_message and msg.reply_to_message.sticker:
            name = msg.reply_to_message.sticker.set_name
        elif command.args:
            m = re.search(r"(?:addstickers/)?([A-Za-z0-9_]+)\s*$", command.args.strip())
            name = m.group(1) if m else None
        if not name:
            await app.respond(msg, "Reply to a sticker with /grab, or /grab https://t.me/addstickers/NAME")
            return
        if name in store.pack_names():
            await app.respond(msg, "That's one of our own packs.")
            return
        try:
            sset = await hoover.tg(lambda: bot.get_sticker_set(name=name), "get_sticker_set")
        except TelegramBadRequest as e:
            await app.respond(msg, "Pack not found." if is_missing_set_error(e.message)
                              else f"<code>{html.escape(e.message)}</code>")
            return
        todo = [s for s in sset.stickers if s.type != "custom_emoji" and not store.is_seen(s.file_unique_id)]
        if not todo:
            await app.respond(msg, f"Already have all {len(sset.stickers)} from {html.escape(sset.title)} 👌")
            return
        batch = hoover.start_batch(msg.chat.id, sset.title, len(todo))
        for s in todo:
            fmt = "animated" if s.is_animated else "video" if s.is_video else "static"
            job = with_origin({"kind": "sticker", "file_id": s.file_id, "uid": s.file_unique_id, "format": fmt,
                               "emoji": s.emoji, "set_name": name, "batch": batch}, msg, "grab")
            job["message_id"] = None
            hoover.enqueue(job)
        await app.respond(msg, f"Hoovering {len(todo)} stickers from <b>{html.escape(sset.title)}</b> "
                               f"({len(sset.stickers) - len(todo)} already had). I'll report when done.")

    # ----------------------------------------------------------------- intake
    @intake.message(F.sticker)
    async def on_sticker(msg: Message) -> None:
        job = sticker_job(msg)
        if not job:
            return
        private = msg.chat.type == "private"
        job = with_origin(job, msg, "dm" if private else "hoover", react_dup=private)
        reason = await hoover.admit(job, msg)
        if reason:
            log.debug("sticker not admitted: %s", reason)
            return
        if store.is_seen(job["uid"]):
            if private:
                await app.react(msg.chat.id, msg.message_id, "👌")
            return
        hoover.enqueue(job)

    @intake.message(F.chat.type == "private", F.photo | F.animation | F.video | F.video_note | F.document)
    async def on_media(msg: Message) -> None:
        if app.role_of(uid(msg)) == "anyone":
            return   # a stranger's DM never causes a reply
        job = media_job(msg)
        if not job:
            await app.say_plain(msg.chat.id, "I can only use images, GIFs and videos.", reply_to=msg.message_id)
            return
        word, rest = split_variant(job.get("caption"))
        if word and apply_variant(job, word):
            job["caption"] = rest
        if store.is_seen(job["uid"]):
            await app.react(msg.chat.id, msg.message_id, "👌")
            return
        job = with_origin(job, msg, "dm")
        reason = await hoover.admit(job, msg)
        if reason:
            log.debug("media not admitted: %s", reason)
            return
        hoover.enqueue(job)
        await app.react(msg.chat.id, msg.message_id, "👀")

    # --------------------------------------------------------------- fallback
    @fallback.callback_query()
    async def unmatched_callback(cq: CallbackQuery) -> None:
        await cq.answer()   # stops the client's spinner; nothing claimed this button

    @fallback.inline_query()
    async def unmatched_inline(q: InlineQuery) -> None:
        await q.answer([], cache_time=5, is_personal=True)

    @fallback.my_chat_member()
    async def on_my_chat_member(ev: ChatMemberUpdated) -> None:
        log.info("my_chat_member: chat type %s -> %s", ev.chat.type, ev.new_chat_member.status)
        if ev.new_chat_member.status in ("left", "kicked") and app.unbind(ev.chat.id):
            return       # an extra group the bot was removed from: forget it
        if ev.chat.id in app.groups() and ev.new_chat_member.status in ("left", "kicked"):
            await app.alert("Removed from the friend group", "Nothing can be hoovered until I am added back.",
                            key="removed-from-group")

    load_features(app, features)
    app.include_routers()
    return app


def build(cfg: Config, bot: Bot, store: Store, clock: Clock | None = None,
          features: list | None = None) -> tuple[Dispatcher, Hoover]:
    """Compatibility entry point: (dispatcher, hoover). The App is `hoover.app`."""
    app = build_app(cfg, bot, store, clock, features)
    return app.dp, app.hoover


def setup_logging(token: str) -> None:
    redaction.install(token)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(redaction.RedactingFormatter(LOG_FORMAT))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    log.addHandler(memory_handler)


async def main() -> None:
    cfg = Config.from_env()
    setup_logging(cfg.bot_token)
    store = Store(cfg.db_path)
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    app = build_app(cfg, bot, store)

    app.watch_polling(bot)
    await app.start()
    if app.group_id() is None:
        log.warning("No group is bound: nothing is hoovered from groups. Set GROUP_ID or send /bind in the group.")
    for scope, cmds in app.command_menu():
        try:
            await bot.set_my_commands(cmds, scope=scope)
        except Exception as e:  # noqa: BLE001
            log.warning("set_my_commands failed: %s", redaction.redact(str(e)))

    worker = asyncio.create_task(app.hoover.worker())
    log.info("Sticker hoover running as @%s", app.hoover.bot_username)
    try:
        await app.dp.start_polling(bot, handle_signals=True, allowed_updates=ALLOWED_UPDATES)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await app.close()
        await bot.session.close()
