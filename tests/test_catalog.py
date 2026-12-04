"""Catalogue: import of existing packs, archive on add, paced backfill, usage counts, rebuild moves rows."""
import hashlib
from types import SimpleNamespace as NS

import pytest

from helpers import FRIEND, OWNER, RANDO, H, png_bytes, run, tgs_bytes, webp_bytes

PACK = "stickies_1_by_hooverbot"


def ns(uid, fid=None, emoji="🙂", video=False, animated=False):
    return NS(file_id=fid or f"pf_{uid}", file_unique_id=uid, type="regular", is_animated=animated,
              is_video=video, emoji=emoji)


def existing_packs(t, sizes=(3,)):
    n = 0
    for i, size in enumerate(sizes, 1):
        sts = []
        for _ in range(size):
            n += 1
            sts.append(ns(f"old{n}", emoji="😂😭" if n == 1 else "🙂", animated=(n == 2)))
        t.fake.sets[f"stickies_{i}_by_hooverbot"] = {"title": f"Stickies {i}", "stickers": sts}
        for s in sts:
            t.fake.files[s.file_id] = tgs_bytes(n) if s.is_animated else webp_bytes(color=(n * 7 % 255, 0, 0))
    return n


def test_startup_imports_every_sticker_in_our_packs_without_downloads(tmp_path):
    t = H(tmp_path)
    existing_packs(t, (3, 2))

    async def go():
        await t.h.start()

    run(go())
    rows = t.store.db.execute("SELECT * FROM stickers ORDER BY ord").fetchall()
    assert len(rows) == 5 and all(r["origin"] == "import" and r["status"] == "active" for r in rows)
    assert [r["pack_uid"] for r in rows] == [f"old{i}" for i in range(1, 6)]            # pack order, then position
    assert rows[0]["emoji"] == "😂😭" and rows[0]["fmt"] == "static" and rows[1]["fmt"] == "animated"
    assert all(r["added_at"] == 0 and t.store.known_added_at(r) is None for r in rows)  # never an invented date
    assert all(r["adder_id"] is None and r["adder_name"] is None and r["sha256"] is None for r in rows)
    assert not [c for c in t.fake.calls if c[0] in ("create", "add")]
    assert not any(n in ("GetFile",) for n, _ in t.bot.sent)                              # no downloads at import
    assert t.store.bulk_size() == 5 and t.store.queue_size() == 0                         # backfill jobs, bulk priority
    # restart: nothing doubled
    run(t.h.start())
    assert t.store.db.execute("SELECT COUNT(*) FROM stickers").fetchone()[0] == 5
    assert t.store.bulk_size() == 5


def test_interactive_jobs_go_before_the_backfill_and_backfill_is_paced(tmp_path):
    t = H(tmp_path)
    existing_packs(t, (3,))
    t.fake.files["Fnew"] = webp_bytes("blue")

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("new")))                 # interactive job queued behind 3 backfills
        assert await t.h.run_once()
        assert t.store.is_seen("new")                                       # ...and it ran first
        assert await t.h.run_once()                                         # one backfill
        assert not await t.h.run_once()                                     # paced: the next one waits
        t.clock.advance(1.01)
        assert await t.h.run_once()
        await t.bg(); await t.bg()
        assert t.store.bulk_size() == 0

    run(go())
    rows = t.store.db.execute("SELECT * FROM stickers WHERE origin='import'").fetchall()
    assert all(r["sha256"] and r["archive"] for r in rows)
    for r in rows:                                                          # content-addressed on disk
        data = (tmp_path / "archive" / r["archive"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == r["sha256"] and r["archive"].startswith(r["sha256"][:2] + "/")
    assert rows[1]["archive"].endswith(".tgs") and rows[0]["archive"].endswith(".webp")
    assert t.h.stats["bg_ok"] == 3 and t.h.stats["ok"] == 1                 # background work is not counted as adds


def test_backfill_failure_ends_benignly_and_is_not_retried_forever(tmp_path):
    t = H(tmp_path)
    existing_packs(t, (2,))
    del t.fake.files["pf_old1"]                                             # file gone

    async def go():
        await t.h.start()
        await t.bg(); await t.bg(); await t.bg()
        assert t.store.bulk_size() == 0
        await t.h.start()                                                   # restart does not re-queue the failed one
        return t.store.bulk_size()

    assert run(go()) == 0
    assert t.h.stats["bg_fail"] == 1 and t.h.stats["bg_ok"] == 1


def test_add_archives_the_original_once_and_records_provenance(tmp_path):
    t = H(tmp_path)
    data = webp_bytes("green")
    t.fake.files["Fa"] = data

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a", "coolpack")))      # RANDO posts it in the group
        await t.drain()

    run(go())
    row = t.store.sticker_for_uid("a")
    assert row["sha256"] == hashlib.sha256(data).hexdigest() and row["origin"] == "hoover"
    assert (tmp_path / "archive" / row["archive"]).read_bytes() == data
    assert row["emoji"] == "😂" and row["fmt"] == "static" and row["set_name"] == "coolpack"
    assert row["adder_id"] == RANDO and row["adder_name"] == "u" and row["status"] == "active"
    assert row["pack_name"] == PACK and row["pack_uid"] and row["added_at"] > 0
    gets = [m for n, m in t.bot.sent if n == "GetFile"]
    assert len(gets) == 1                                                  # downloaded once for the add


def test_media_job_archives_the_final_bytes_not_the_original(tmp_path):
    from PIL import Image
    import io
    t = H(tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(buf, "JPEG")
    t.fake.files["PH1"] = buf.getvalue()

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, photo=[{"file_id": "PH1", "file_unique_id": "ph1",
                                                             "width": 800, "height": 600}], caption="🔥 hot"))
        await t.drain()

    run(go())
    row = t.store.sticker_for_uid("m:ph1")
    data = (tmp_path / "archive" / row["archive"]).read_bytes()
    assert data != buf.getvalue() and row["archive"].endswith(".png")      # the sticker as added (to_static makes PNG)
    assert row["caption"] == "🔥 hot" and row["emoji"] == "🔥" and row["origin"] == "dm"
    assert row["adder_id"] == FRIEND


def test_identical_file_under_new_uid_is_a_duplicate_and_learns_an_alias(tmp_path):
    t = H(tmp_path)
    t.fake.files["Fa"] = t.fake.files["Fb"] = webp_bytes("red")

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.drain()

    run(go())
    assert len(t.fake.sets[PACK]["stickers"]) == 1
    assert t.store.sticker_for_uid("b")["id"] == t.store.sticker_for_uid("a")["id"]
    assert t.store.is_seen("b") and t.h.stats["dup"] == 1


def test_backfill_marks_identical_imported_rows_as_dup_of(tmp_path):
    t = H(tmp_path)
    existing_packs(t, (3,))
    t.fake.files["pf_old3"] = t.fake.files["pf_old1"]

    async def go():
        await t.h.start()
        for _ in range(3):
            await t.bg()

    run(go())
    r3 = t.store.sticker_for_uid("old3")
    assert r3["dup_of"] == t.store.sticker_for_uid("old1")["id"]


def test_usage_rows_are_counted_through_uid_aliases(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a"), ts=1_700_000_100))
        await t.send(t.msg(user=FRIEND, **t.sticker("a"), ts=1_700_000_200))
        await t.drain()
        row = t.store.sticker_for_uid("a")
        assert row["use_count"] == 2 and row["last_used"] == 1_700_000_200      # earlier usage counted at add time
        pack_uid = row["pack_uid"]                                              # the uid Telegram gave OUR copy
        await t.send(t.msg(user=RANDO, **t.sticker(pack_uid, PACK), ts=1_700_000_300))
        assert t.store.sticker_for_uid("a")["use_count"] == 3                   # resolved through the alias table
        # a replayed update is not counted twice
        m = t.msg(user=RANDO, **t.sticker("a"), ts=1_700_000_400)
        await t.send(m); await t.send(m)
        assert t.store.sticker_for_uid("a")["use_count"] == 4

    run(go())
    n = t.store.db.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
    assert n == 4


def test_missing_since_is_set_when_a_sticker_vanishes_from_its_pack(tmp_path):
    t = H(tmp_path)
    existing_packs(t, (3,))

    async def go():
        await t.h.start()
        t.fake.sets["stickies_1_by_hooverbot"]["stickers"].pop(0)               # someone deleted it by hand
        await t.h.start()

    run(go())
    gone = t.store.sticker_for_uid("old1")
    assert gone["missing_since"] and gone["status"] == "active"
    assert t.store.sticker_for_uid("old2")["missing_since"] is None


def test_rebuild_moves_existing_rows_instead_of_duplicating_them(tmp_path):
    t = H(tmp_path)
    t.cfg.pack_limit = 4
    t.fake.limit = 4
    existing_packs(t, (2, 1, 4))
    t.fake.allow_delete_set = True

    async def go():
        await t.h.start()
        before = {r["pack_uid"]: r["id"] for r in t.store.db.execute("SELECT id, pack_uid FROM stickers")}
        await t.dm(OWNER, "/rebuild start")
        await t.drain()
        await t.dm(OWNER, "/rebuild delete yes")
        return before

    before = run(go())
    rows = t.store.db.execute("SELECT * FROM stickers ORDER BY id").fetchall()
    assert len(rows) == 7 and {r["id"] for r in rows} == set(before.values())          # no duplicates
    live = {n for n in t.fake.sets}
    assert all(r["pack_name"] in live for r in rows)                                 # nothing points at a deleted pack
    live_uids = {s.file_unique_id for p in t.fake.sets.values() for s in p["stickers"]}
    assert all(r["pack_uid"] in live_uids for r in rows)


def test_import_over_v21_rows_with_empty_pack_ids_keeps_them_and_undo_refuses(tmp_path):
    """v2.1 sometimes recorded rows whose pack ids could not be read. They stay as they are (we cannot
    know which listing entry they were); the import adds the listed sticker as its own row (a known twin)."""
    t = H(tmp_path)
    t.fake.sets[PACK] = {"title": "S", "stickers": [ns("u1"), ns("u2")]}
    a = t.store.record_sticker("src_a", PACK, "pf_u1", "u1", added_at=5.0)
    b = t.store.record_sticker("src_b", PACK, "", "", added_at=6.0)       # refresh had failed

    async def go():
        await t.h.start()
        assert t.store.sticker(b)["status"] == "active" and t.store.sticker(b)["pack_uid"] == ""
        assert t.store.sticker_for_uid("src_b")["id"] == b                # its source uid still resolves
        rows = t.store.db.execute("SELECT id, pack_uid, origin FROM stickers ORDER BY id").fetchall()
        assert [(r["pack_uid"], r["origin"]) for r in rows] == [("u1", None), ("", None), ("u2", "import")]
        c = t.store.record_sticker("src_c", PACK, "", "", added_at=7.0)   # the latest add has no usable ids
        await t.send(t.msg(text="/undo"))
        return c

    c = run(go())
    assert any("Nothing to undo" in x for x in t.bot.texts())
    assert t.store.sticker(c)["status"] == "active" and not [x for x in t.fake.calls if x[0] == "delete"]


@pytest.mark.allow_delete_set
def test_rebuild_does_not_copy_a_removed_sticker_whose_delete_is_deferred(tmp_path):
    t = H(tmp_path)
    t.cfg.pack_limit = 4
    t.fake.limit = 4
    t.fake.sets["stickies_1_by_hooverbot"] = {"title": "S1", "stickers": [ns("old1")]}
    t.fake.sets["stickies_2_by_hooverbot"] = {"title": "S2", "stickers": [ns("old2"), ns("old3")]}
    for u in ("old1", "old2", "old3"):
        t.fake.files["pf_" + u] = webp_bytes()

    async def go():
        await t.h.start()
        t.store.db.execute("UPDATE packs SET full=1 WHERE name='stickies_2_by_hooverbot'")   # so /undo sees pack 1 as current
        row = t.store.sticker_for_uid("old1")
        await t.h.remove_row(row["id"])                              # the pack's only sticker: delete deferred
        assert t.store.db.execute("SELECT COUNT(*) FROM pending_deletes").fetchone()[0] == 1
        await t.dm(OWNER, "/rebuild plan")
        await t.dm(OWNER, "/rebuild start")
        await t.drain(advance=True)
        await t.dm(OWNER, "/rebuild delete yes")

    run(go())
    texts = t.bot.texts()
    assert any("2 stickers" in x and "Rebuild plan" in x for x in texts)      # the removed one is not counted
    assert t.store.sticker_for_uid("old1")["status"] == "removed"
    assert sum(len(s["stickers"]) for s in t.fake.sets.values()) == 2          # and not in the new pack
    assert t.store.db.execute("SELECT COUNT(*) FROM pending_deletes").fetchone()[0] == 0
