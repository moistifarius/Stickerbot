"""Helpers for the quote tests (plain functions taking the harness `h`)."""
import io
from types import SimpleNamespace

from PIL import Image

import helpers as hp
from helpers import FRIEND, GROUP, OWNER, RANDO, OTHER

NAMES = {OWNER: "Owner", FRIEND: "Fred", RANDO: "Ann", OTHER: "Bob"}


def mk(text=None, *, user=RANDO, chat=GROUP, name=None, reply=None, **fields):
    """A message dict, not yet sent; `name` is the sender's first name."""
    m = hp.message(user, chat, text, reply, **fields)
    m["from"] = hp.user(user, name or NAMES.get(user, "Zed"))
    return m


async def say(h, text, *, user=RANDO, **fields):
    """A group message, sent (this also makes `user` a member). Returns the message dict."""
    m = mk(text, user=user, **fields)
    await h.send(m)
    return m


async def quote(h, target, *, user=RANDO, args="", chat=GROUP, drain=True, **fields):
    """Send `/quote` as a reply to `target`, run the queue. Returns the command message dict."""
    cmd = mk("/quote" + (" " + args if args else ""), user=user, chat=chat, reply=target, **fields)
    await h.send(cmd)
    if drain:
        await h.drain()
    return cmd


async def text(h, target, words, *, user=FRIEND, chat=GROUP, drain=True, **fields):
    cmd = mk("/text " + words, user=user, chat=chat, reply=target, **fields)
    await h.send(cmd)
    if drain:
        await h.drain()
    return cmd


def uploads(h) -> list[bytes]:
    """Bytes of every sticker file uploaded to a pack (create or add), in order."""
    out = []
    for n, m in h.bot.sent:
        if n == "CreateNewStickerSet":
            out += [i.sticker.data for i in m.stickers]
        elif n == "AddStickerToSet":
            out.append(m.sticker.sticker.data)
    return out


def last_upload_image(h) -> Image.Image:
    return Image.open(io.BytesIO(uploads(h)[-1]))


def sent_stickers(h) -> list:
    return h.bot.of("SendSticker")


def peer(h, chat_id, *, title=None, photo=None, accent=None):
    """A getChat answer for `chat_id` (photo: bytes)."""
    ans = {}
    if title is not None:
        ans["title"] = title
    if accent is not None:
        ans["accent_color_id"] = accent
    if photo is not None:
        fid = f"AVATAR{chat_id}"
        h.fake.files[fid] = photo
        ans["photo"] = SimpleNamespace(big_file_id=fid)
    h.fake.chats[chat_id] = ans


def jpeg(color="red", size=(200, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def rows(h):
    return h.store.db.execute("SELECT * FROM stickers ORDER BY id").fetchall()


def jobs(h):
    return h.store.db.execute("SELECT * FROM jobs").fetchall()


def count_renders(monkeypatch):
    """Wrap quote_render.render_quote; returns the list of call argument tuples."""
    from stickerbot.features.quote import quote_render
    calls = []
    real = quote_render.render_quote

    def spy(*a, **kw):
        calls.append((a, kw))
        return real(*a, **kw)
    monkeypatch.setattr(quote_render, "render_quote", spy)
    return calls


def payloads(h):
    import json
    return [json.loads(r["payload"]) for r in jobs(h)]


def user_origin(uid, name):
    return {"type": "user", "date": 1_700_000_000, "sender_user": hp.user(uid, name)}


def spoiler(text, word):
    """One spoiler entity over `word` in `text` (UTF-16 offsets, as Telegram sends them)."""
    i = text.index(word)
    off = len(text[:i].encode("utf-16-le")) // 2
    return {"type": "spoiler", "offset": off, "length": len(word.encode("utf-16-le")) // 2}
