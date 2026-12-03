"""Removal is lasting: a removed sticker is not hoovered again unless /steal or /restore brings it back."""
from helpers import FRIEND, OWNER, RANDO, H, run

PACK = "stickies_1_by_hooverbot"


def deletes(t):
    return [c for c in t.fake.calls if c[0] == "delete"]


def test_undo_blocks_the_sticker_and_steal_unblocks_it(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        for u in ("a", "b", "c"):
            await t.send(t.msg(user=RANDO, **t.sticker(u)))
        await t.drain()
        await t.send(t.msg(text="/undo"))                                 # removes c
        row = t.store.sticker_for_uid("c")
        assert row["status"] == "removed" and row["removed_at"] and row["source_uid"] == "c"
        assert len(t.fake.sets[PACK]["stickers"]) == 2
        # posted again in the group: blocked, 🙈, never added
        m = await t.send(t.msg(user=RANDO, **t.sticker("c")))
        await t.drain()
        assert len(t.fake.sets[PACK]["stickers"]) == 2
        assert (m["chat"]["id"], m["message_id"], "🙈") in t.fake.reactions
        assert t.h.stats["blocked"] == 1
        # /steal un-blocks: the SAME catalogue row comes back
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("c"))))
        await t.drain()
        assert len(t.fake.sets[PACK]["stickers"]) == 3
        again = t.store.sticker_for_uid("c")
        assert again["id"] == row["id"] and again["status"] == "active" and again["removed_at"] is None
        # and a later re-post is a plain duplicate again, not blocked
        m2 = await t.send(t.msg(user=RANDO, **t.sticker("c")))
        await t.drain()
        assert (m2["chat"]["id"], m2["message_id"], "🙈") not in t.fake.reactions

    run(go())


def test_remove_by_reply_and_removed_list_and_restore(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        for u in ("a", "b", "c"):
            await t.send(t.msg(user=RANDO, **t.sticker(u)))
        await t.drain()
        first = t.fake.sets[PACK]["stickers"][0]
        ours = t.sticker(first.file_unique_id, PACK)
        ours["sticker"]["file_id"] = first.file_id
        await t.send(t.msg(text="/remove", reply=t.msg(user=RANDO, **ours)))
        row = t.store.sticker_by_pack_uid(first.file_unique_id)
        assert row["status"] == "removed"
        await t.send(t.msg(user=RANDO, text="/removed"))            # not the owner
        await t.send(t.msg(text="/removed"))
        listing = [x for x in t.bot.texts() if "Removed" in x and "/restore" in x]
        assert len(listing) == 1 and f"#{row['id']}" in listing[0]
        await t.send(t.msg(text=f"/restore {row['id']}"))
        await t.drain()
        assert t.store.sticker(row["id"])["status"] == "active"
        assert len(t.fake.sets[PACK]["stickers"]) == 3

    run(go())


def test_never_delete_a_packs_last_sticker_until_the_next_add(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        await t.send(t.msg(text="/undo"))
        row = t.store.sticker_for_uid("a")
        assert row["status"] == "removed"                           # recorded at once
        assert deletes(t) == []                                     # ...but Telegram keeps its last sticker
        assert len(t.fake.sets[PACK]["stickers"]) == 1
        assert any("waits for the next add" in x for x in t.bot.texts())
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.drain()
        assert len(deletes(t)) == 1                                 # flushed after the successful add
        left = t.fake.sets[PACK]["stickers"]
        assert len(left) == 1 and left[0].file_unique_id != row["pack_uid"]
        assert t.store.db.execute("SELECT COUNT(*) FROM pending_deletes").fetchone()[0] == 0

    run(go())


def test_restart_import_does_not_resurrect_a_removed_row_with_deferred_delete(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        await t.send(t.msg(text="/undo"))                           # delete deferred: still listed on Telegram
        await t.h.start()                                           # "restart": discovery + import again
        row = t.store.sticker_for_uid("a")
        assert row["status"] == "removed"
        assert t.store.db.execute("SELECT COUNT(*) FROM stickers").fetchone()[0] == 1
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()

    run(go())
    assert len(t.fake.sets[PACK]["stickers"]) == 1


def test_same_file_removed_earlier_is_blocked_even_under_a_new_uid(tmp_path):
    from helpers import webp_bytes
    t = H(tmp_path)
    for fid in ("Fa", "Fb", "Fc"):
        t.fake.files[fid] = webp_bytes("red")        # same bytes under three different Telegram ids
    t.fake.files["Fseed"] = webp_bytes("blue")

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("seed")))
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        await t.send(t.msg(text="/undo"))                           # removes a; its file hash stays blocked
        assert t.store.sticker_for_uid("a")["status"] == "removed"
        m = await t.send(t.msg(user=RANDO, **t.sticker("b")))       # same file, new uid
        await t.drain()
        assert (m["chat"]["id"], m["message_id"], "🙈") in t.fake.reactions
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("c"))))
        await t.drain()                                             # force: the same file comes back

    run(go())
    assert not t.store.is_seen("b")
    assert t.store.sticker_for_uid("a")["status"] == "active"
