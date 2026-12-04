"""Seeding helpers for the search tests (plain functions taking the harness `t`)."""
from types import SimpleNamespace as NS

from aiogram.types import Update

import helpers as hp
from helpers import GROUP, OWNER, RANDO, webp_bytes

_n = [0]
PACK = "stickies_1_by_hooverbot"


def mk(tmp_path, **cfg):
    """A harness with the real search feature loaded."""
    return hp.H(tmp_path, features=("search",), **cfg)


def named_message(t, user, name, **kw):
    m = t.msg(user=user, **kw)
    m["from"]["first_name"] = name
    if name:
        m["from"]["username"] = name.lower().replace(" ", "_") + "_u"
    return m


async def add(t, uid, *, emoji="😂", user=RANDO, name="Rando", fmt="static", title=None, set_name="theirs",
              caption=None, tags=None) -> int:
    """Post a sticker in the group as `user` and let the worker add it; then set the text columns."""
    _n[0] += 1
    t.fake.files["F" + uid] = webp_bytes(color=(_n[0] * 37 % 256, _n[0] * 11 % 256, _n[0] * 5 % 256))
    if title is not None:
        t.fake.sets[set_name] = {"title": title, "stickers": []}
    st = t.sticker(uid, set_name, video=fmt == "video", animated=fmt == "animated", emoji=emoji)
    await t.send(named_message(t, user, name, **st))
    await t.drain()
    row = t.app.catalog.by_uid(uid)
    assert row is not None, f"sticker {uid} was not added"
    cols = {}
    if caption is not None:
        cols["caption"] = caption
    if tags is not None:
        cols["tags"] = ",".join(tags)
    if cols:
        t.app.catalog.update(row["id"], **cols)
    return row["id"]


async def use(t, sticker_id, n=1, *, user=RANDO):
    """Send the stored copy in the group n times (the tracker raises use_count)."""
    row = t.store.sticker(sticker_id)
    for _ in range(n):
        await t.send(t.msg(user=user, **{"sticker": {
            "file_id": row["pack_file_id"], "file_unique_id": row["pack_uid"], "type": "regular", "width": 512,
            "height": 512, "is_animated": False, "is_video": False, "emoji": "🙂"}}))


async def ask(t, text, *, user=OWNER, offset=""):
    """One inline query through the dispatcher; returns the AnswerInlineQuery that was sent (None: no call)."""
    before = len(t.bot.of("AnswerInlineQuery"))
    _n[0] += 1
    await t.feed(inline_query=hp.inline_query(user, text, offset, id=f"q{_n[0]}"))
    sent = t.bot.of("AnswerInlineQuery")
    return sent[-1] if len(sent) > before else None


def ids(answer) -> list[int]:
    return [int(r.id) for r in (answer.results if answer else [])]


async def pick(t, sticker_id, *, user=OWNER, query=""):
    await t.feed(chosen_inline_result=hp.chosen_inline_result(user, str(sticker_id), query))


def fts_ids(t, match):
    return [r[0] for r in t.store.db.execute("SELECT rowid FROM search_fts WHERE search_fts MATCH ?", (match,))]
