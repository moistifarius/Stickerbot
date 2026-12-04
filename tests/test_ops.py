"""Core ops: request / batch_info / cancel_batch, remove, restore, move, retag, grace delay, pending marks."""
import pytest

import helpers as hp
from helpers import OWNER, RANDO, H, run, webp_bytes
from stickerbot.engine import Permanent
from stickerbot.ops import Busy, Unknown

PACK = "stickies_1_by_hooverbot"
PACK2 = "stickies_2_by_hooverbot"


def calls(t, what):
    return [c for c in t.fake.calls if c[0] == what]


def ident(t, u):
    return t.store.sticker_for_uid(u)["id"]


async def post(t, *uids):
    for u in uids:
        t.fake.files["F" + u] = webp_bytes((ord(u[0]) * 37 % 256, ord(u[0]) * 91 % 256, 50, 255))
        await t.send(t.msg(user=RANDO, **t.sticker(u)))
    await t.drain(advance=True)


def test_grace_delay_then_cancel_leaves_the_sticker_active(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        sid = ident(t, "c")
        batch = t.app.request("remove", [sid], by="veto", args={"reason": "veto"}, delay=60)
        assert t.store.sticker(sid)["pending"] == "remove"
        await t.drain()                                         # not due yet
        assert t.store.sticker(sid)["status"] == "active"
        assert t.app.cancel_batch(batch) == 1
        assert t.store.sticker(sid)["pending"] is None
        t.clock.advance(120)
        await t.drain()
        info = t.app.batch_info(batch)
        assert t.store.sticker(sid)["status"] == "active" and len(t.fake.sets[PACK]["stickers"]) == 3
        assert info["cancelled"] == 1 and info["done"] == 0 and info["finished"] is not None
        t.app.request("remove", [sid], by="owner")              # and the sticker can be requested again
        assert t.app.cancel_batch(batch) == 0                   # cancelling a finished batch does nothing

    run(go())


def test_a_delayed_request_runs_after_the_delay(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        sid = ident(t, "b")
        batch = t.app.request("remove", [sid], by="veto", delay=60)
        await t.drain()
        assert t.store.sticker(sid)["status"] == "active"
        t.clock.advance(61)
        await t.drain()
        assert t.store.sticker(sid)["status"] == "removed" and t.store.sticker(sid)["pending"] is None
        assert t.app.batch_info(batch)["ok"] == 1

    run(go())


def test_duplicate_and_unknown_requests_are_refused(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        a, b = ident(t, "a"), ident(t, "b")
        t.app.request("remove", [a], by="x")
        with pytest.raises(Busy) as ei:
            t.app.request("remove", [a, b], by="y")
        assert ei.value.ids == [a] and isinstance(ei.value, ValueError)
        assert t.store.sticker(b)["pending"] is None            # all or nothing: the whole request was refused
        with pytest.raises(Unknown) as ei:
            t.app.request("remove", [b, 999], by="y")
        assert ei.value.ids == [999] and t.store.sticker(b)["pending"] is None
        with pytest.raises(Unknown):
            t.app.request("restore", [b], by="y")               # restore needs a removed sticker
        with pytest.raises(ValueError):
            t.app.request("bogus", [b], by="y")
        with pytest.raises(ValueError):
            t.app.request("remove", [], by="y")

    run(go())


def test_remove_request_outcome_reaches_the_outcome_hook_and_the_removed_hook(tmp_path):
    outcomes, removed = [], []

    def setup(app):
        app.hooks.on("outcome", lambda job, o, d: outcomes.append((job["op"], job.get("sticker_id"), o)))
        app.hooks.on("removed", lambda row, by, reason: removed.append((row["id"], by, reason)))

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        sid = ident(t, "b")
        batch = t.app.request("remove", [sid], by="veto", args={"reason": "veto:3"})
        await t.drain()
        return sid, batch

    sid, batch = run(go())
    assert ("remove", sid, "ok") in outcomes and removed == [(sid, "veto", "veto:3")]
    row = t.store.sticker(sid)
    assert row["status"] == "removed" and row["removed_by"] == "veto" and row["removed_reason"] == "veto:3"
    assert len(t.fake.sets[PACK]["stickers"]) == 2
    info = t.app.batch_info(batch)
    assert info["ok"] == 1 and info["done"] == 1 and info["total"] == 1 and info["by"] == "veto"
    assert info["finished"] is not None and info["errors"] == []
    assert t.app.batch_info(12345) is None


def test_a_batch_counts_ok_dup_and_failed_with_errors(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c", "d")
        ids = [ident(t, u) for u in "abc"]
        real = t.h.remove_row

        async def flaky(row_id, by="owner", reason="manual"):
            if row_id == ids[1]:
                raise Permanent("telegram said no")
            return await real(row_id, by, reason)
        t.h.remove_row = flaky
        batch = t.app.request("remove", ids, by="owner")
        # one becomes a no-op before it runs (removed by hand meanwhile)
        await real(ids[2])
        await t.drain()
        return batch

    batch = run(go())
    info = t.app.batch_info(batch)
    assert (info["ok"], info["dup"], info["failed"], info["done"]) == (1, 1, 1, 3)
    assert info["errors"] == [f"#{ident(t, 'b')}: telegram said no"] and info["finished"] is not None
    assert t.store.sticker(ident(t, "b"))["pending"] is None      # cleared even though it failed


def test_restore_request_re_adds_from_the_archive_and_in_place_when_the_delete_is_pending(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        c = ident(t, "c")
        await t.h.remove_row(c, by="owner")
        t.app.request("restore", [c], by="owner")
        await t.drain(advance=True)
        assert t.store.sticker(c)["status"] == "active" and len(t.fake.sets[PACK]["stickers"]) == 3
        assert len(calls(t, "add")) == 3                          # b, c (a created the pack), then c again from the archive
        # pack with a single sticker: removal deferred, restore just cancels it
        t2 = H(tmp_path / "x")
        await t2.h.start()
        await post(t2, "z")
        z = ident(t2, "z")
        await t2.h.remove_row(z)
        t2.app.request("restore", [z], by="owner")
        await t2.drain(advance=True)
        assert t2.store.sticker(z)["status"] == "active" and calls(t2, "add") == [] and len(t2.fake.sets[PACK]["stickers"]) == 1

    run(go())


def _two_packs(tmp_path, limit=2):
    t = H(tmp_path, pack_limit=limit)
    t.fake.limit = limit
    return t


def test_move_refuses_a_full_target_and_never_creates_a_pack(tmp_path):
    t = _two_packs(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")                            # pack 1 full (a, b), pack 2 has c
        with pytest.raises(ValueError, match="no room"):
            t.app.request("move", [ident(t, "c")], by="owner", args={"to_pack": PACK})
        with pytest.raises(ValueError, match="unknown target"):
            t.app.request("move", [ident(t, "c")], by="owner", args={"to_pack": "stickies_9_by_hooverbot"})
        assert t.store.sticker(ident(t, "c"))["pending"] is None

    run(go())
    assert list(t.fake.sets) == [PACK, PACK2]


def test_move_uploads_from_the_archive_then_removes_the_old_copy_even_if_it_was_the_last(tmp_path):
    t = _two_packs(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        await t.h.remove_row(ident(t, "b"))                     # room in pack 1 again
        c = t.store.sticker(ident(t, "c"))
        old_uid = c["pack_uid"]
        batch = t.app.request("move", [c["id"]], by="gallery", args={"to_pack": PACK})
        await t.drain()                                         # (no clock advance: the unlink waits for real time)
        row = t.store.sticker(c["id"])
        assert row["pack_name"] == PACK and row["status"] == "active" and row["pending"] is None
        assert row["pack_uid"] != old_uid and row["pack_uid"] in [s.file_unique_id for s in t.fake.sets[PACK]["stickers"]]
        assert t.app.batch_info(batch)["ok"] == 1
        assert t.store.sticker_for_uid(old_uid)["id"] == c["id"]    # the old uid still maps to the row
        # the old copy was pack 2's only sticker: its unlink waits, then runs once the pack has another add
        for _ in range(3):
            await t.bg()
        assert [s.file_unique_id for s in t.fake.sets[PACK2]["stickers"]] == [old_uid] and pending(t) == 0
        unlink = t.store.db.execute("SELECT * FROM jobs WHERE op='unlink'").fetchone()
        assert unlink is not None and unlink["not_before"] > t.clock.now()
        t.fake.files["Fd"] = webp_bytes("white")
        await t.send(t.msg(user=RANDO, **t.sticker("d")))        # pack 2 now has another sticker
        await t.drain()
        for _ in range(3):
            await t.bg()
        assert old_uid not in [s.file_unique_id for s in t.fake.sets[PACK2]["stickers"]]
        assert len(t.fake.sets[PACK2]["stickers"]) == 1 and t.store.db.execute(
            "SELECT COUNT(*) FROM jobs WHERE op='unlink'").fetchone()[0] == 0
        assert len(t.fake.sets[PACK]["stickers"]) == 2
        assert t.store.pack(PACK)["count"] == 2 and t.store.pack(PACK2)["count"] == 1   # counts follow the right pack

    run(go())
    assert len(calls(t, "create")) == 2                          # nothing was created by the move


def test_move_does_not_add_twice_when_the_reply_is_lost(tmp_path):
    from aiogram.exceptions import TelegramNetworkError
    from fakebot import M
    t = _two_packs(tmp_path, limit=3)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c", "d")                       # pack 1: a b c, pack 2: d
        await t.h.remove_row(ident(t, "a"))
        d = ident(t, "d")
        t.fake.fail_after["add"] = [TelegramNetworkError(M, "reset")]
        t.app.request("move", [d], by="gallery", args={"to_pack": PACK})
        await t.drain(advance=True)
        assert t.store.sticker(d)["pack_name"] == PACK

    run(go())
    assert len(t.fake.sets[PACK]["stickers"]) == 3 and len(calls(t, "add")) == 3     # b, c, d once


def pending(t):
    return t.store.db.execute("SELECT COUNT(*) FROM pending_deletes").fetchone()[0]


def test_retag_updates_catalogue_and_telegram_and_fires_changed(tmp_path):
    changed = []
    t = H(tmp_path, features=[("demo", lambda app: app.hooks.on("changed", lambda sid: changed.append(sid)))])

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        sid = ident(t, "a")
        changed.clear()
        t.app.request("retag", [sid], by="gallery", args={"emoji": "😀", "add_tags": ["Cat", "pet"]})
        await t.drain()
        t.app.request("retag", [sid], by="gallery", args={"remove_tags": ["pet"]})
        await t.drain()
        return sid

    sid = run(go())
    row = t.store.sticker(sid)
    assert row["tags"] == "cat" and row["emoji"] == "😀" and sid in changed
    st = [s for s in t.fake.sets[PACK]["stickers"] if s.file_unique_id == row["pack_uid"]][0]
    assert st.emoji == "😀" and "cat" in st.keywords and "pet" not in st.keywords
    with pytest.raises(ValueError):
        t.app.request("retag", [sid], by="x", args={})


def test_pending_marks_are_swept_at_startup_when_no_job_is_behind_them(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        sid = ident(t, "a")
        t.store.update_sticker(sid, pending="remove")           # a crash left a mark and no job
        await t.app.start()
        await t.app.close()
        assert t.store.sticker(sid)["pending"] is None

    run(go())


def test_restore_command_goes_through_the_worker_and_busy_is_reported(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        row_id = ident(t, "b")
        await t.send(t.msg(text="/undo"))
        await t.send(t.msg(text=f"/restore {row_id}"))
        await t.send(t.msg(text=f"/restore {row_id}"))          # second one while the first is queued
        assert any("already being handled" in x for x in t.bot.texts())
        await t.drain(advance=True)
        assert t.store.sticker(row_id)["status"] == "active"

    run(go())


def test_a_moved_row_can_be_removed_and_restored_without_the_old_copy_interfering(tmp_path):
    t = _two_packs(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")                            # pack 1: a b (full), pack 2: c
        await t.h.remove_row(ident(t, "b"))
        c = ident(t, "c")
        t.app.request("move", [c], by="gallery", args={"to_pack": PACK})
        await t.drain()
        assert pending(t) == 0                                  # nothing of the move sits in pending_deletes
        await t.send(t.msg(text="/undo"))                       # removes c from pack 1 (it has 2 stickers: now)
        assert t.store.sticker(c)["status"] == "removed"
        await t.send(t.msg(text=f"/restore {c}"))
        await t.drain()
        row = t.store.sticker(c)
        assert row["status"] == "active" and row["pack_uid"] in [s.file_unique_id for s in t.fake.sets[row["pack_name"]]["stickers"]]

    run(go())
