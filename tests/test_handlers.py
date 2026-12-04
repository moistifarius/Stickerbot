"""Handlers end to end: the real Dispatcher fed with updates, Telegram replaced by the fake."""
import asyncio
from types import SimpleNamespace

import pytest

from stickerbot.bot import memory_handler

from helpers import FRIEND, OWNER, RANDO, H, run

def test_group_sticker_hoovered_then_packs_status_logs(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        await t.send(t.msg(text="/packs"))
        await t.send(t.msg(text="/status"))
        await t.send(t.msg(user=RANDO, text="/status"))
        import logging
        logging.getLogger("stickerbot").addHandler(memory_handler)
        logging.getLogger("stickerbot").warning("<b>not html</b>")
        await t.send(t.msg(text="/logs 5"))

    run(go())
    texts = t.bot.texts()
    assert any("New pack created" in x for x in texts)
    packs = [x for x in texts if "Packs" in x][0]
    assert "stickies_1_by_hooverbot" in packs and "1/120" in packs
    assert sum("Status" in x for x in texts) == 1  # rando gets nothing
    status = [x for x in texts if "Status" in x][0]
    assert "stickies_1_by_hooverbot (1)" in status
    logs = [x for x in texts if x.startswith("<pre>")][0]
    assert "&lt;b&gt;not html" in logs
    assert "👍" in t.bot.reacts()


def test_grab_whole_pack(tmp_path):
    t = H(tmp_path)
    ns = lambda u: SimpleNamespace(file_id="f" + u, file_unique_id=u, type="regular", is_animated=False,
                                   is_video=False, emoji="🙂")
    t.fake.sets["coolpack"] = {"title": "Cool", "stickers": [ns("x"), ns("y"), ns("z")]}

    async def go():
        await t.h.start()
        t.store.mark_seen("y")
        await t.send(t.msg(user=FRIEND, text="/grab", reply=t.msg(user=RANDO, **t.sticker("x", "coolpack"))))
        await t.drain()
        await t.send(t.msg(user=RANDO, text="/grab https://t.me/addstickers/coolpack"))  # untrusted: ignored

    run(go())
    texts = t.bot.texts()
    assert any("Hoovering 2 stickers" in x for x in texts)
    assert any("2 added, 0 already had, 0 failed" in x for x in texts)
    assert len(t.fake.sets["stickies_1_by_hooverbot"]["stickers"]) == 2
    assert sum("Hoovering" in x for x in texts) == 1


def test_steal_photo_in_group_and_dm_media_rules(tmp_path):
    import io
    from PIL import Image
    t = H(tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(buf, "JPEG")
    t.fake.files["PH1"] = buf.getvalue()
    photo = {"photo": [{"file_id": "PH1", "file_unique_id": "ph1", "width": 800, "height": 600}]}

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **photo)))
        await t.drain()
        await t.send(t.msg(user=RANDO, chat=RANDO, **photo))   # a stranger's DM: never a reply
        assert not [x for x in t.bot.texts() if "Only the owner" in x or "only use" in x]
        await t.send(t.msg(user=RANDO, text="hi"))              # now RANDO is seen in the group: a member
        await t.send(t.msg(user=RANDO, chat=RANDO, **photo))   # member, not trusted: told why
        await t.send(t.msg(user=OWNER, chat=OWNER, **photo))   # dupe now

    run(go())
    st = t.fake.sets["stickies_1_by_hooverbot"]["stickers"]
    assert len(st) == 1 and st[0].source == "upload"
    assert len([x for x in t.bot.texts() if "Only the owner" in x]) == 1
    assert t.store.queue_size() == 0


def test_undo_and_remove(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        for u in ("a", "b", "c"):
            await t.send(t.msg(user=RANDO, **t.sticker(u)))
        await t.drain()
        await t.send(t.msg(text="/undo"))
        first = t.fake.sets["stickies_1_by_hooverbot"]["stickers"][0]
        ours = t.sticker(first.file_unique_id, "stickies_1_by_hooverbot")
        ours["sticker"]["file_id"] = first.file_id
        await t.send(t.msg(text="/remove", reply=t.msg(user=RANDO, **ours)))
        await t.send(t.msg(user=RANDO, text="/undo"))  # not owner: ignored

    run(go())
    left = t.fake.sets["stickies_1_by_hooverbot"]["stickers"]
    assert len(left) == 1
    assert not t.store.is_seen("c") and not t.store.is_seen("a")
    assert any("Removed the last sticker" in x for x in t.bot.texts())
    assert any("Removed 🗑" in x for x in t.bot.texts())


def test_steal_sticker_replies_with_new_sticker(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("zz", "theirs"))))
        await t.drain()

    run(go())
    sent = [m for n, m in t.bot.sent if n == "SendSticker"]
    assert len(sent) == 1
    assert sent[0].chat_id == -100 and sent[0].reply_parameters.message_id is not None


def _fragments(t, sizes):
    from types import SimpleNamespace as NS
    n = 0
    for i, size in enumerate(sizes, 1):
        sts = []
        for _ in range(size):
            n += 1
            sts.append(NS(file_id=f"old{n}", file_unique_id=f"ou{n}", type="regular", is_animated=False,
                          is_video=False, emoji="🙂"))
        t.fake.sets[f"stickies_{i}_by_hooverbot"] = {"title": f"Stickies {i}", "stickers": sts}
    return n


def _owner_dm(t, text):
    return t.send(t.msg(user=OWNER, chat=OWNER, text=text))


@pytest.mark.allow_delete_set
def test_rebuild_plan_start_copy_verify_delete(tmp_path):
    t = H(tmp_path)
    t.cfg.pack_limit = 4
    t.fake.limit = 4
    total = _fragments(t, [2, 1, 4])

    async def go():
        await t.h.start()
        await _owner_dm(t, "/rebuild plan")
        assert t.store.queue_size() == 0 and not t.store.frozen_names()      # plan changes nothing
        await t.send(t.msg(user=RANDO, chat=RANDO, text="/rebuild start"))   # not owner: ignored
        assert t.store.queue_size() == 0
        await _owner_dm(t, "/rebuild start")
        await t.drain()
        await _owner_dm(t, "/rebuild status")
        await _owner_dm(t, "/rebuild delete")        # asks, deletes nothing
        assert not [c for c in t.fake.calls if c[0] == "delete_set"]
        await _owner_dm(t, "/rebuild delete yes")

    run(go())
    texts = t.bot.texts()
    assert any("Rebuild plan" in x and "2 new packs" in x for x in texts)
    new = {n: len(s["stickers"]) for n, s in t.fake.sets.items()}
    assert new == {"stickies_4_by_hooverbot": 4, "stickies_5_by_hooverbot": 3}      # 7 stickers, 4 + 3
    assert [c for c in t.fake.calls if c[0] == "delete_set"] == [("delete_set", f"stickies_{i}_by_hooverbot") for i in (1, 2, 3)]
    assert not [c for c in t.fake.calls if c[0] == "add" and c[1].startswith(("stickies_1", "stickies_2", "stickies_3"))]
    assert any("Copy finished" in x or "Copying" in x for x in texts)
    assert any("Verified" in x for x in texts) and any("Deleted 3 old packs" in x for x in texts)
    assert any("Rebuild</b>" in x and f"{total} added" in x for x in texts)


def test_rebuild_keep_leaves_old_packs_and_retires_them(tmp_path):
    t = H(tmp_path)
    _fragments(t, [2, 2])

    async def go():
        await t.h.start()
        await _owner_dm(t, "/rebuild start")
        await t.drain()
        await _owner_dm(t, "/rebuild keep")
        await t.send(t.msg(user=RANDO, **t.sticker("fresh")))
        await t.drain()

    run(go())
    assert "stickies_1_by_hooverbot" in t.fake.sets and not [c for c in t.fake.calls if c[0] == "delete_set"]
    assert len(t.fake.sets["stickies_1_by_hooverbot"]["stickers"]) == 2    # never written to again
    assert len(t.store.frozen_names()) == 2


def test_rebuild_delete_refused_until_copy_complete_and_cancel_unfreezes(tmp_path):
    t = H(tmp_path)
    _fragments(t, [2, 2])

    async def go():
        await t.h.start()
        await _owner_dm(t, "/rebuild start")
        await _owner_dm(t, "/rebuild delete yes")      # nothing copied yet
        await _owner_dm(t, "/rebuild cancel")

    run(go())
    assert not [c for c in t.fake.calls if c[0] == "delete_set"]
    assert not t.store.frozen_names() and t.store.queue_size() == 0
    assert any("Nothing to delete yet" in x or "not all" in x.lower() for x in t.bot.texts())


def test_rebuild_skips_a_sticker_removed_after_the_plan(tmp_path):
    t = H(tmp_path)
    t.cfg.pack_limit = 2
    t.fake.limit = 2

    async def go():
        await t.h.start()
        for u in ("a", "b", "c", "d"):
            await t.send(t.msg(user=RANDO, **t.sticker(u)))
        await t.drain()
        await _owner_dm(t, "/rebuild start")
        before = len([c for c in t.fake.calls if c[0] in ("add", "create")])
        row = t.store.sticker_for_uid("c")
        assert row is not None and t.store.queue_size() > 0
        await t.h.remove_row(row["id"])                       # removed after the plan, before its copy ran
        await t.drain()
        return row["id"], before

    rid, before = run(go())
    assert t.store.sticker(rid)["status"] == "removed"
    copies = len([c for c in t.fake.calls if c[0] in ("add", "create")]) - before
    assert copies == 3                                   # a, b, d only; c was skipped
