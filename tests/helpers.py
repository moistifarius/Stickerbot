"""Shared test harness: drive the real aiogram Dispatcher with a Bot whose network layer is the fake.

  RecBot       Bot subclass: every API method is answered by FakeBot (and recorded in `.sent`)
  update builders (message / photo / sticker / callback_query / inline_query / chosen_inline_result,
               join / left / migrate service messages)
  H            a whole app on a tmp dir: cfg bound to GROUP, ManualClock, no real sleeps, `drain()`
  real bytes   png_bytes / webp_bytes / tgs_bytes for the fake's file store
"""
from __future__ import annotations

import asyncio
import gzip
import io
import itertools
import json
from pathlib import Path
from types import SimpleNamespace

from aiogram import Bot
from aiogram.types import Update

from stickerbot.bot import build_app
from stickerbot.clock import ManualClock
from stickerbot.config import Config
from stickerbot.store import Store

from fakebot import FakeBot

OWNER, FRIEND, RANDO, OTHER = 42, 43, 44, 45
GROUP = -100
TOKEN = "123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
_upd = itertools.count(1)


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- real bytes
def png_bytes(color="red", size=(64, 64)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def webp_bytes(color="red", size=(64, 64)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "WEBP")
    return buf.getvalue()


def tgs_bytes(n=1) -> bytes:
    return gzip.compress(json.dumps({"v": "5.5.2", "layers": [], "n": n}).encode())


# --------------------------------------------------------------------------- the bot
class RecBot(Bot):
    """A Bot whose HTTP layer is replaced: methods are answered by `fake`; `.sent` records them all."""

    def __init__(self, fake: FakeBot):
        super().__init__(TOKEN)
        self.fake = fake
        self.sent: list[tuple] = []

    async def __call__(self, method, request_timeout=None):
        name = type(method).__name__
        self.sent.append((name, method))
        f = self.fake
        m = method
        if name == "GetMe":
            return await f.get_me()
        if name == "GetStickerSet":
            return await f.get_sticker_set(m.name)
        if name == "AddStickerToSet":
            return await f.add_sticker_to_set(m.user_id, m.name, m.sticker)
        if name == "CreateNewStickerSet":
            return await f.create_new_sticker_set(m.user_id, m.name, m.title, m.stickers, m.sticker_type)
        if name == "ReplaceStickerInSet":
            return await f.replace_sticker_in_set(m.user_id, m.name, m.old_sticker, m.sticker)
        if name == "DeleteStickerSet":
            return await f.delete_sticker_set(m.name)
        if name == "DeleteStickerFromSet":
            return await f.delete_sticker_from_set(m.sticker)
        if name == "SetStickerKeywords":
            return await f.set_sticker_keywords(m.sticker, m.keywords)
        if name == "SetStickerEmojiList":
            return await f.set_sticker_emoji_list(m.sticker, m.emoji_list)
        if name == "SetStickerPositionInSet":
            return await f.set_sticker_position_in_set(m.sticker, m.position)
        if name == "SetStickerSetTitle":
            return await f.set_sticker_set_title(m.name, m.title)
        if name == "GetFile":
            return await f.get_file(m.file_id)
        if name == "SendMessage":
            return await f.send_message(m.chat_id, m.text, reply_to=getattr(m.reply_parameters, "message_id", None),
                                        silent=bool(m.disable_notification))
        if name == "SendSticker":
            return await f.send_sticker(m.chat_id, m.sticker)
        if name == "EditMessageText":
            return await f.edit_message_text(m.chat_id, m.message_id, m.text)
        if name == "DeleteMessage":
            return await f.delete_message(m.chat_id, m.message_id)
        if name == "SetMessageReaction":
            return await f.set_message_reaction(m.chat_id, m.message_id, m.reaction)
        if name == "GetChat":
            return await f.get_chat(m.chat_id)
        if name == "GetChatMember":
            return await f.get_chat_member(m.chat_id, m.user_id)
        if name == "AnswerCallbackQuery":
            return await f.answer_callback_query(m.callback_query_id, text=m.text)
        if name == "AnswerInlineQuery":
            return await f.answer_inline_query(m.inline_query_id, m.results)
        if name == "SetMyCommands":
            return await f.set_my_commands(m.commands, m.scope)
        return True

    async def download_file(self, file_path, destination=None, **kw):
        await self.fake.download_file(file_path, destination)
        return destination

    def of(self, name: str) -> list:
        return [m for n, m in self.sent if n == name]

    def texts(self):
        return [m.text for n, m in self.sent if n == "SendMessage"]

    def reacts(self):
        return [m.reaction[0].emoji if m.reaction else None for n, m in self.sent if n == "SetMessageReaction"]


# --------------------------------------------------------------------------- update builders
def user(uid=OWNER, name="u", **kw):
    return {"id": uid, "is_bot": False, "first_name": name, **kw}


def chat(cid=GROUP):
    return {"id": cid, "type": "private" if cid > 0 else "supergroup", "title": "g"}


def message(user_id=OWNER, chat_id=GROUP, text=None, reply=None, ts=1_700_000_000, **extra):
    i = next(_upd)
    m = {"message_id": i, "date": ts, "chat": chat(chat_id), "from": user(user_id)}
    if text:
        m["text"] = text
        if text.startswith("/"):
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if reply:
        m["reply_to_message"] = reply
    m.update(extra)
    return m


def sticker(uid, set_name="theirs", video=False, animated=False, emoji="😂"):
    return {"sticker": {"file_id": "F" + uid, "file_unique_id": uid, "type": "regular", "width": 512,
                        "height": 512, "is_animated": animated, "is_video": video, "emoji": emoji,
                        "set_name": set_name}}


def photo(file_id="PH1", uid="ph1"):
    return {"photo": [{"file_id": file_id, "file_unique_id": uid, "width": 800, "height": 600}]}


def join(chat_id, *users):
    return message(user_id=users[0], chat_id=chat_id, new_chat_members=[user(u) for u in users])


def left(chat_id, who, by=None):
    return message(user_id=by or who, chat_id=chat_id, left_chat_member=user(who))


def migrate(old, new, user_id=OWNER):
    return message(user_id=user_id, chat_id=old, migrate_to_chat_id=new)


def callback_query(user_id=OWNER, data="x", msg=None, id="cb1"):
    return {"id": id, "from": user(user_id), "chat_instance": "ci", "data": data, "message": msg}


def inline_query(user_id=OWNER, query="cat", offset="", id="iq1"):
    return {"id": id, "from": user(user_id), "query": query, "offset": offset}


def chosen_inline_result(user_id=OWNER, result_id="s:1", query="cat"):
    return {"result_id": result_id, "from": user(user_id), "query": query}


def my_chat_member(chat_id=GROUP, status="kicked"):
    bot_user = {"id": 999, "is_bot": True, "first_name": "bot", "username": "hooverbot"}
    cm = lambda s: {"status": s, "user": bot_user, **({"until_date": 0} if s == "kicked" else {})}  # noqa: E731
    return {"chat": chat(chat_id), "from": user(OWNER), "date": 1_700_000_000,
            "old_chat_member": cm("member"), "new_chat_member": cm(status)}


# --------------------------------------------------------------------------- the app under test
class H:
    """One app on a tmp dir. The friend group is bound (GROUP) unless `group=None`."""

    def __init__(self, tmp_path, group=GROUP, features=(), **cfg):
        self.fake = FakeBot()
        self.bot = RecBot(self.fake)
        self.clock = ManualClock()
        cfg.setdefault("allowed_users", {FRIEND})
        self.cfg = Config(bot_token=TOKEN, owner_id=OWNER, data_dir=tmp_path, group_id=group, **cfg)
        self.store = Store(self.cfg.db_path, clock=self.clock)
        self.app = build_app(self.cfg, self.bot, self.store, clock=self.clock, features=list(features))
        self.dp, self.h = self.app.dp, self.app.hoover

        async def nosleep(s):
            self.clock.advance(s)
        self.h.sleep = nosleep

    # builders as methods (kept from the old harness)
    msg = staticmethod(lambda user=OWNER, chat=GROUP, text=None, reply=None, **extra:
                       message(user, chat, text, reply, **extra))
    sticker = staticmethod(sticker)

    async def feed(self, **kind):
        await self.dp.feed_update(self.bot, Update.model_validate({"update_id": next(_upd), **kind}))

    async def send(self, m):
        await self.feed(message=m)
        return m

    async def dm(self, user_id, text):
        return await self.send(message(user_id, user_id, text))

    async def drain(self, advance=False, limit=1000):
        """Run due jobs. advance=True also moves the clock to the next deferred job until the queue is empty."""
        for _ in range(limit):
            if await self.h.run_once():
                continue
            if not advance:
                return
            row = self.store.db.execute("SELECT MIN(not_before) m FROM jobs").fetchone()
            if row["m"] is None:
                return
            self.clock.t = max(self.clock.t, row["m"]) + 0.01
        raise AssertionError("queue did not drain")

    def bg(self):
        """Let background (paced) jobs run: move the clock past the pacing delay and drain."""
        self.clock.advance(2)
        return self.drain()
