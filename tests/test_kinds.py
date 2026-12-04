"""Kind packs (bestof, emoji ...) and copies: the registry, look-first add / replace / drop, cascade."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import BufferedInputFile, InputSticker

import helpers as hp
from fakebot import M
from helpers import OWNER, RANDO, H, run, webp_bytes
from stickerbot.engine import Added, PackKind

PACK = "stickies_1_by_hooverbot"
BEST = "best_1_by_hooverbot"


def net():
    return TelegramNetworkError(M, "connection reset")


def calls(t, what):
    return [c for c in t.fake.calls if c[0] == what]


def up(color="red", fmt="static"):
    return InputSticker(sticker=BufferedInputFile(webp_bytes(color), "s.webp"), format=fmt, emoji_list=["🙂"])


def kinds(t, *extra):
    t.h.register_kind(PackKind("bestof", "best", lambda n: f"Best of {n}", cap=3))
    for k in extra:
        t.h.register_kind(k)


async def post(t, *uids):
    for u in uids:
        await t.send(t.msg(user=RANDO, **t.sticker(u)))
    await t.drain(advance=True)


# ------------------------------------------------------------------ registry
def test_register_kind_rejects_clashes(tmp_path):
    t = H(tmp_path)
    t.app.pack_kind(PackKind("bestof", "best", lambda n: "b"))
    for bad in (PackKind("bestof", "other", lambda n: "b"),            # same kind
                PackKind("x", "best", lambda n: "b"),                  # same infix
                PackKind("y", "stickies", lambda n: "b"),              # the main stream's base name
                PackKind("z", "Bad Infix", lambda n: "b"),
                PackKind("w", "ok", lambda n: "b", sticker_type="weird")):
        with pytest.raises(ValueError):
            t.app.pack_kind(bad)
    assert list(t.h.kinds) == ["bestof"]


def test_a_feature_that_fails_is_rolled_back_including_its_pack_kind(tmp_path):
    def bad(app):
        app.pack_kind(PackKind("bestof", "best", lambda n: "b"))
        raise RuntimeError("boom")

    t = H(tmp_path, features=[("bad", bad)])
    assert t.h.kinds == {}


# ------------------------------------------------------------------ add_to_kind
def test_ambiguous_add_to_a_kind_pack_is_not_resent_and_yields_one_sticker(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        a = await t.h.add_to_kind("bestof", up("red"), "bestof:1")
        assert a.created and a.pack == BEST and a.count == 1 and a.file_unique_id
        t.fake.fail_after["add"] = [net()]                              # applied, the reply is lost
        b = await t.h.add_to_kind("bestof", up("blue"), "bestof:2")
        return a, b

    a, b = run(go())
    assert len(calls(t, "add")) == 1                                    # one request, never resent
    stickers = t.fake.sets[BEST]["stickers"]
    assert len(stickers) == 2 and (b.file_id, b.file_unique_id) == (stickers[1].file_id, stickers[1].file_unique_id)
    assert not t.store.db.execute("SELECT 1 FROM kv WHERE key LIKE 'inflight:%'").fetchone()
    assert t.store.kind_pack(BEST)["count"] == 2


def test_add_to_a_kind_pack_not_applied_is_resent_after_looking(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        await t.h.add_to_kind("bestof", up("red"), "k:1")
        t.fake.fail_next["add"] = [net()]                               # never applied
        await t.h.add_to_kind("bestof", up("blue"), "k:2")

    run(go())
    assert len(calls(t, "add")) == 2 and len(t.fake.sets[BEST]["stickers"]) == 2


def test_a_retried_job_looks_first_with_the_same_key_after_a_failed_reread(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        await t.h.add_to_kind("bestof", up("red"), "k:1")
        real = t.fake.get_sticker_set
        left = {"n": 100}

        async def flaky(name):
            if left["n"] > 0 and any(c[0] == "add" for c in t.fake.calls):
                left["n"] -= 1
                raise net()
            return await real(name)
        t.fake.get_sticker_set = flaky
        t.fake.fail_after["add"] = [net()]
        with pytest.raises(Exception) as ei:                            # Transient: the job would be deferred
            await t.h.add_to_kind("bestof", up("blue"), "k:2")
        assert type(ei.value).__name__ == "Transient"
        left["n"] = 0
        return await t.h.add_to_kind("bestof", up("blue"), "k:2")        # the retry

    got = run(go())
    assert len(calls(t, "add")) == 1 and len(t.fake.sets[BEST]["stickers"]) == 2 and got.file_unique_id


def test_the_main_stream_never_picks_a_kind_pack(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        await t.h.add_to_kind("bestof", up("red"), "k:1")
        assert t.store.current_pack(120) is None and t.store.packs() == []
        await post(t, "x", "y")

    run(go())
    assert [p["name"] for p in t.store.packs()] == [PACK] and len(t.fake.sets[PACK]["stickers"]) == 2
    assert len(t.fake.sets[BEST]["stickers"]) == 1                      # untouched by the hoovered stickers
    assert PACK not in t.store.pack_names() - {PACK} and t.store.kind_pack(PACK) is None


def test_a_custom_emoji_kind_pack_is_created_with_its_sticker_type(tmp_path):
    t = H(tmp_path)
    t.h.register_kind(PackKind("emoji", "emo", lambda n: f"Emoji {n}", cap=200, sticker_type="custom_emoji"))

    async def go():
        await t.h.start()
        return await t.h.add_to_kind("emoji", up("red"), "e:1")

    a = run(go())
    s = t.fake.sets[a.pack]
    assert a.pack == "emo_1_by_hooverbot" and s["sticker_type"] == "custom_emoji"
    assert s["stickers"][0].type == "custom_emoji"
    assert t.store.kind_pack(a.pack)["kind"] == "emoji" and t.fake.limit == 120 and t.fake.custom_limit == 200


def test_a_full_kind_pack_rolls_to_the_next_index_and_names_are_never_reused(tmp_path):
    t = H(tmp_path)
    kinds(t)                                                            # cap 3

    async def go():
        await t.h.start()
        out = []
        for i, c in enumerate(("red", "blue", "green", "black")):
            out.append(await t.h.add_to_kind("bestof", up(c), f"k:{i}"))
        return out

    out = run(go())
    assert [a.pack for a in out] == [BEST] * 3 + ["best_2_by_hooverbot"] and out[3].created
    assert t.store.kind_pack(BEST)["full"] == 1
    t.store.drop_kind_pack("best_2_by_hooverbot")                       # a vanished pack: its name is burned
    assert t.store.next_kind_index("best", "bestof") == 3


def test_a_kind_pack_full_on_telegram_side_rolls_over_too(tmp_path):
    t = H(tmp_path)
    t.h.register_kind(PackKind("bestof", "best", lambda n: "b", cap=120))
    t.fake.limit = 2

    async def go():
        await t.h.start()
        return [await t.h.add_to_kind("bestof", up(c), f"k:{c}") for c in ("red", "blue", "green")]

    out = run(go())
    assert [a.pack for a in out] == [BEST, BEST, "best_2_by_hooverbot"]


@pytest.mark.parametrize("keep", [False, True])
def test_copies_keep_uid_switch_both_ways(tmp_path, keep):
    t = H(tmp_path)
    kinds(t)
    t.fake.copies_keep_uid = keep
    t.fake.file_uids["Fsrc"] = "srcuid"

    async def go():
        await t.h.start()
        return await t.h.add_to_kind("bestof", InputSticker(sticker="Fsrc", format="static", emoji_list=["🙂"]), "k:1")

    a = run(go())
    assert (a.file_unique_id == "srcuid") is keep


def test_discover_adopts_known_kind_packs_after_a_lost_database(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        await t.h.add_to_kind("bestof", up("red"), "k:1")

    run(go())
    t2 = H(tmp_path / "other")
    kinds(t2)
    t2.fake.sets, t2.fake.deleted_names = t.fake.sets, t.fake.deleted_names

    async def go2():
        await t2.h.start()

    run(go2())
    row = t2.store.kind_pack(BEST)
    assert row is not None and row["count"] == 1 and row["kind"] == "bestof" and t2.store.packs() == []


# ------------------------------------------------------------------ replace_in / drop_from
def test_replace_in_is_look_first_and_applied_means_the_uid_set_changed(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        a = await t.h.add_to_kind("bestof", up("red"), "k:1")
        await t.h.add_to_kind("bestof", up("blue"), "k:2")
        t.fake.fail_after["replace"] = [net()]                           # applied, reply lost
        r = await t.h.replace_in(a.pack, a.file_id, up("green"), "r:1")
        return a, r

    a, r = run(go())
    assert len(calls(t, "replace")) == 1                                # not resent
    uids = [s.file_unique_id for s in t.fake.sets[BEST]["stickers"]]
    assert len(uids) == 2 and a.file_unique_id not in uids and r.file_unique_id in uids and r.count == 2


def test_replace_in_resends_when_nothing_changed_and_a_refusal_clears_the_marker(tmp_path):
    from fakebot import bad
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        a = await t.h.add_to_kind("bestof", up("red"), "k:1")
        t.fake.fail_next["replace"] = [net()]                            # never applied
        await t.h.replace_in(a.pack, a.file_id, up("green"), "r:1")
        with pytest.raises(Exception) as ei:
            await t.h.replace_in(a.pack, "nope", up("blue"), "r:2")      # old sticker not in the pack
        assert "STICKER_INVALID" in str(ei.value)

    run(go())
    assert len(calls(t, "replace")) == 3
    assert not t.store.db.execute("SELECT 1 FROM kv WHERE key LIKE 'inflight:%'").fetchone()


def test_drop_from_deletes_but_never_a_packs_last_sticker(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        a = await t.h.add_to_kind("bestof", up("red"), "k:1")
        assert await t.h.drop_from(a.pack, a.file_id) is False           # the only sticker: kept
        b = await t.h.add_to_kind("bestof", up("blue"), "k:2")
        assert await t.h.drop_from(a.pack, a.file_id) is True
        assert await t.h.drop_from(a.pack, a.file_id) is False           # already gone
        assert (await t.h.get_set(a.pack)).stickers[0].file_id == b.file_id

    run(go())
    assert t.store.kind_pack(BEST)["count"] == 1


# ------------------------------------------------------------------ copies
def _add_main_with_copies(t, kind_infos):
    """Main stickers a, b, c hoovered; copies of `a` added to each kind (list of (kind, color))."""
    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        row = t.store.sticker_for_uid("a")
        out = []
        for kind, color in kind_infos:
            added = await t.h.add_to_kind(kind, up(color), f"{kind}:{row['id']}")
            out.append((added, t.app.catalog.add_copy(row["id"], kind, added)))
        return row, out
    return run(go())


def test_removal_drops_every_copy_and_deletes_it_from_its_kind_pack(tmp_path):
    t = H(tmp_path)
    kinds(t, PackKind("emoji", "emo", lambda n: "e", cap=200, sticker_type="custom_emoji"))

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        a, b = t.store.sticker_for_uid("a"), t.store.sticker_for_uid("b")
        # bestof holds copies of a and b (two stickers: one may go), emoji holds only a's copy (its last sticker)
        ca = await t.h.add_to_kind("bestof", up("red"), "bf:a")
        cb = await t.h.add_to_kind("bestof", up("blue"), "bf:b")
        ea = await t.h.add_to_kind("emoji", up("green"), "em:a")
        for kind, added, row in (("bestof", ca, a), ("bestof", cb, b), ("emoji", ea, a)):
            t.app.catalog.add_copy(row["id"], kind, added)
        assert len(t.app.catalog.copies(a["id"])) == 2
        await t.h.remove_row(a["id"], by="veto", reason="veto")
        assert t.app.catalog.copies(a["id"]) == [] and len(t.app.catalog.copies(b["id"])) == 1
        for _ in range(4):
            await t.bg()
        return ca, ea

    ca, ea = run(go())
    assert [s.file_id for s in t.fake.sets[BEST]["stickers"]] != [] and len(t.fake.sets[BEST]["stickers"]) == 1
    assert ca.file_unique_id not in [s.file_unique_id for s in t.fake.sets[BEST]["stickers"]]
    assert len(t.fake.sets["emo_1_by_hooverbot"]["stickers"]) == 1       # its last sticker waits, never deleted
    job = t.store.db.execute("SELECT * FROM jobs WHERE op='unlink'").fetchone()
    assert job is not None and job["not_before"] > t.clock.now()         # deferred, not failed


def test_a_copy_uid_sent_in_the_group_counts_for_the_original_and_is_not_hoovered_as_new(tmp_path):
    t = H(tmp_path)
    kinds(t)
    row, [(added, cid)] = _add_main_with_copies(t, [("bestof", "red")])
    before = len(t.fake.sets[PACK]["stickers"])
    uses = t.store.sticker(row["id"])["use_count"]                      # the original post counted once
    assert t.store.sticker_for_uid(added.file_unique_id)["id"] == row["id"] and t.store.is_seen(added.file_unique_id)

    async def go():
        await t.send(t.msg(user=RANDO, **t.sticker(added.file_unique_id, set_name=BEST)))
        await t.drain(advance=True)

    run(go())
    assert t.store.sticker(row["id"])["use_count"] == uses + 1
    assert len(t.fake.sets[PACK]["stickers"]) == before                  # not hoovered as a new sticker


def test_add_copy_fires_changed_once_in_one_transaction(tmp_path):
    changed = []
    t = H(tmp_path, features=[("demo", lambda app: app.hooks.on("changed", lambda sid: changed.append(sid)))])
    kinds(t)

    async def go():
        await t.h.start()
        await post(t, "a")
        return t.store.sticker_for_uid("a"), await t.h.add_to_kind("bestof", up("red"), "k:1")

    row, added = run(go())
    changed.clear()
    cid = t.app.catalog.add_copy(row["id"], "bestof", added, pos=0)
    assert changed == [row["id"]] and not t.store.db.in_transaction
    c = t.app.catalog.copy(cid)
    assert (c["kind"], c["pack_name"], c["uid"], c["pos"]) == ("bestof", BEST, added.file_unique_id, 0)
    assert [r["id"] for r in t.app.catalog.copies_in(BEST)] == [cid]
    t.app.catalog.set_copy(cid, uid="newuid", file_id="nf")
    assert t.store.sticker_for_uid("newuid")["id"] == row["id"]
    with pytest.raises(ValueError):
        t.app.catalog.set_copy(cid, nonsense=1)


def test_the_same_document_switch_blocks_the_delete_and_raises_an_alert(tmp_path):
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        row = t.store.sticker_for_uid("a")
        same = Added(BEST, False, "kf", row["pack_uid"], 2)              # Telegram kept the uid: same document
        cid = t.app.catalog.add_copy(row["id"], "bestof", same)
        queued = t.app.catalog.drop_copy(cid)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return queued

    queued = run(go())
    assert queued is False and t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='unlink'").fetchone()[0] == 0
    assert any("Copy not deleted" in x for x in t.bot.texts())


def test_a_copy_with_its_own_uid_queues_the_delete(tmp_path):
    t = H(tmp_path)
    kinds(t)
    row, [(added, cid)] = _add_main_with_copies(t, [("bestof", "red")])
    assert t.app.catalog.drop_copy(cid) is True
    job = t.store.db.execute("SELECT * FROM jobs WHERE op='unlink'").fetchone()
    assert job["priority"] >= 9 and t.app.catalog.copy(cid) is None
    assert t.store.sticker_for_uid(added.file_unique_id)["id"] == row["id"]   # the alias stays: usage still counts


def test_a_stale_listing_after_a_good_send_never_makes_the_retry_send_again(tmp_path):
    from stickerbot.engine import Transient
    t = H(tmp_path)
    kinds(t)

    async def go():
        await t.h.start()
        await t.h.add_to_kind("bestof", up("red"), "k:1")
        t.fake.stale_get_set = True                              # the listing cannot show our next add yet
        for _ in range(3):                                       # three job retries
            with pytest.raises(Transient):
                await t.h.add_to_kind("bestof", up("blue"), "k:2")
        assert len(calls(t, "add")) == 1 and t.store.inflight_get("kadd", "k:2")["sent"] is True
        t.fake.stale_get_set = False
        got = await t.h.add_to_kind("bestof", up("blue"), "k:2")  # the listing caught up: found, not resent
        assert got.file_unique_id and len(calls(t, "add")) == 1
        assert t.store.inflight_get("kadd", "k:2") is None

    run(go())
    assert len(t.fake.sets[BEST]["stickers"]) == 2
