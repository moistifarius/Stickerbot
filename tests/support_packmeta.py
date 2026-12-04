"""Test support for the packmeta feature (own file: the shared harness is not edited).

`PmBot` is a RecBot that also answers `SetStickerSetThumbnail` (the shared fake has no such method) and lets a
test inject failures into `SetStickerSetTitle`. Switches live on the fake:
  thumb_on_mixed   "accept" (default) | "refuse"  - a static cover on a pack with a non-static sticker
  thumb_noop_reset True: a reset on a set without custom cover answers STICKERSET_NOT_MODIFIED
  thumb_always     an exception raised by EVERY thumbnail call (network faults)
Failure injection: fake.fail_next["set_thumbnail"] / ["set_title"] hold exceptions raised before applying.
"""
from __future__ import annotations

import io

from PIL import Image

from fakebot import bad
from helpers import FRIEND, GROUP, RANDO, H, RecBot, webp_bytes

PACK = "stickies_1_by_hooverbot"


class PmBot(RecBot):
    async def __call__(self, method, request_timeout=None):
        name = type(method).__name__
        f = self.fake
        if name == "SetStickerSetTitle":
            self.sent.append((name, method))
            q = f.fail_next.get("set_title")
            if q:
                raise q.pop(0)
            res = await f.set_sticker_set_title(method.name, method.title)
            if f.edits_change_ids and method.name in f.sets:
                for st in f.sets[method.name]["stickers"]:
                    st.file_id += "e"
            return res
        if name == "SetStickerSetThumbnail":
            self.sent.append((name, method))
            return thumbnail(f, method)
        return await super().__call__(method, request_timeout)


def thumbnail(f, m):
    f.calls.append(("set_thumbnail", m.name))
    q = f.fail_next.get("set_thumbnail")
    if q:
        raise q.pop(0)
    if getattr(f, "thumb_always", None) is not None:
        raise f.thumb_always
    out = _apply_thumbnail(f, m)
    if f.edits_change_ids:
        for st in f.sets[m.name]["stickers"]:
            st.file_id += "e"
    q = f.fail_after.get("set_thumbnail")
    if q:
        raise q.pop(0)                       # applied, then the reply is lost
    return out


def _apply_thumbnail(f, m):
    f._check_owner()
    if m.name not in f.sets:
        raise bad("STICKERSET_INVALID")
    s = f.sets[m.name]
    if m.thumbnail is None:
        if getattr(f, "thumb_noop_reset", False) and s.get("thumb") is None:
            raise bad("STICKERSET_NOT_MODIFIED")
        s["thumb"] = None
        f.thumb_calls.append({"name": m.name, "user_id": m.user_id, "format": m.format, "data": None})
        return True
    data = m.thumbnail.data
    img = Image.open(io.BytesIO(data))
    if m.format != "static" or img.format not in ("WEBP", "PNG") or img.size != (100, 100):
        raise bad("STICKER_PNG_DIMENSIONS")
    if len(data) > 131072:
        raise bad("file is too big")
    mixed = any(getattr(st, "is_animated", False) or getattr(st, "is_video", False) for st in s["stickers"])
    if mixed and getattr(f, "thumb_on_mixed", "accept") == "refuse":
        raise bad("STICKER_THUMB_PNG_NOPNG")
    s["thumb"] = data
    f.thumb_calls.append({"name": m.name, "user_id": m.user_id, "format": m.format, "data": data})
    return True


def packmeta_app(tmp_path, env=None, **cfg) -> H:
    t = H(tmp_path, features=["packmeta"], environ=dict(env or {}), **cfg)
    t.bot.__class__ = PmBot
    t.fake.thumb_calls = []
    return t


async def add(t: H, uid: str, *, user=RANDO, video=False, data=None, set_name="theirs"):
    """One group sticker, hoovered; returns its catalogue row."""
    t.fake.files["F" + uid] = data or webp_bytes((sum(map(ord, uid)) * 37 % 255, 40, 200))
    await t.send(t.msg(user=user, **t.sticker(uid, set_name=set_name, video=video)))
    await t.drain()
    return t.app.catalog.by_uid(uid)


def titles_called(t: H) -> list:
    return [m for n, m in t.bot.sent if n == "SetStickerSetTitle"]


def thumbs_called(t: H) -> list:
    return [m for n, m in t.bot.sent if n == "SetStickerSetThumbnail"]


def reply_to(t: H, row, from_pack=False):
    uid = row["pack_uid"] if from_pack else row["source_uid"]
    st = t.sticker(uid, set_name=row["pack_name"] if from_pack else "theirs")
    return t.msg(user=RANDO, **st)


async def cover(t: H, row, args="", user=FRIEND, chat=GROUP, from_pack=False):
    text = ("/cover " + args).strip()
    return await t.send(t.msg(user=user, chat=chat, text=text, reply=reply_to(t, row, from_pack) if row else None))
