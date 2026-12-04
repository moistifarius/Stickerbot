"""Index sync through `changed`, rebuild, repair, service, status and the keywords wiring."""
import logging
from types import SimpleNamespace as NS

import pytest

from stickerbot.features.search import index as ix
from stickerbot.features.search import query as Q
from stickerbot.keywords import emoji_words

import support_search as ss
import helpers as hp
from helpers import FRIEND, OWNER, RANDO, H, run, tgs_bytes, webp_bytes

EW = emoji_words()
PACK = ss.PACK


def found(t, text, **kw):
    return [h.id for h in Q.run(t.store, EW, text, limit=50, **kw).hits]


def boot(t, *coros):
    async def go():
        await t.h.start()
        return [await c(t) for c in coros]
    return run(go())


def test_the_loader_finds_the_feature():
    from stickerbot.features import discover
    assert "search" in discover()


def test_ensure_ddl_accepted_and_idempotent(tmp_path):
    t = ss.mk(tmp_path)
    t2 = ss.mk(tmp_path)                                   # same database again: setup twice raises nothing
    assert t2.app.features["loaded"] == ["search"] and not t2.app.features["failed"]
    names = {r["name"] for r in t.store.db.execute("SELECT name FROM sqlite_master")}
    assert {"search_fts", "search_emoji", "search_picks", "search_suspect", "search_live", "search_dirty",
            "search_emoji_by_emoji", "search_picks_recent"} <= names
    assert "search" in t.app.services and t.app.commands["reindex"].role == "owner"


def test_new_sticker_is_searchable_when_add_commits(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ss.add(t, "n1", emoji="😂", name="Marguerite Duras", title="Frog Party", set_name="frogs")

    sid = run(go())
    for q in ("😂", "laugh", "frog", "marguerite", "from:duras", "pack:party"):
        assert found(t, q) == [sid], q


def test_changed_hook_works_before_startup_hooks(tmp_path):
    t = ss.mk(tmp_path)                                     # NOT started
    rid = t.store.record_sticker("src1", PACK, "pkfile1", "pu1", emoji="🐱", fmt="static", set_title="Cats")
    t.app.hooks.changed(rid)
    assert found(t, "🐱") == [rid] and found(t, "pack:cats") == [rid]


def test_import_rows_are_indexed(tmp_path):
    t = ss.mk(tmp_path)
    sts = [NS(file_id=f"pf{i}", file_unique_id=f"old{i}", type="regular", is_animated=False, is_video=False,
              emoji="🐱" if i == 1 else "🍕") for i in (1, 2)]
    t.fake.sets[PACK] = {"title": "Stickies 1", "stickers": sts}
    for s in sts:
        t.fake.files[s.file_id] = webp_bytes(color=(s.file_id == "pf1" and 9 or 99, 0, 0))
    run(t.h.start())
    assert len(found(t, "🐱")) == 1 and len(found(t, "")) == 2


def test_retag_and_learned_source_update_index(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ss.add(t, "t1", emoji="🍕", tags=["pepperoni"])

    sid = run(go())
    assert found(t, "pepperoni") == [sid]

    async def retag():
        t.app.request("retag", [sid], by="owner", args={"add_tags": ["calzone"], "remove_tags": ["pepperoni"],
                                                        "emoji": "🐶"})
        await t.drain()

    run(retag())
    assert found(t, "calzone") == [sid] and found(t, "pepperoni") == [] and found(t, "🐶") == [sid]
    assert found(t, "🍕") == []
    t.app.catalog.update(sid, caption="completely different")
    assert found(t, "completely") == [sid]


def test_removed_sticker_leaves_index_and_restore_brings_it_back(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        a = await ss.add(t, "x1", emoji="🐱")
        await ss.add(t, "x2", emoji="🐱")                   # a pack's last sticker is never deleted at once
        t.app.request("remove", [a], by="owner")
        await t.drain()
        return a

    a = run(go())
    assert a not in found(t, "🐱") and t.store.db.execute("SELECT COUNT(*) FROM search_emoji WHERE sticker_id=?", (a,)).fetchone()[0] == 0

    async def back():
        t.app.request("restore", [a], by="owner")
        await t.drain()

    run(back())
    assert a in found(t, "🐱")


def test_dup_missing_and_detached_rows_are_not_indexed(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return [await ss.add(t, f"d{i}", emoji="🐱") for i in range(4)]

    a, b, c, d = run(go())
    t.app.catalog.update(b, dup_of=a)
    t.app.catalog.update(c, missing_since=5.0)
    t.app.catalog.update(d, pack_file_id="")                # no main copy
    assert found(t, "🐱") == [a]
    t.app.catalog.update(c, missing_since=None)
    assert set(found(t, "🐱")) == {a, c}


def test_stale_index_cannot_show_unsearchable_row_and_repair_fixes_it(tmp_path, monkeypatch, caplog):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        a = await ss.add(t, "s1", emoji="🐱")
        await ss.add(t, "s2", emoji="🐱")
        return a

    a = run(go())
    real = ix.reindex_one

    def boom(app, sid):
        raise sqlite_error()
    monkeypatch.setattr(ix, "reindex_one", boom)
    with caplog.at_level(logging.ERROR, logger="stickerbot"):
        t.app.catalog.update(a, status="removed")           # the hook fails: the index still holds the row
    assert t.store.db.execute("SELECT 1 FROM search_fts WHERE rowid=?", (a,)).fetchone() is not None
    assert a not in found(t, "🐱")                          # ...but the query-time view hides it
    assert t.store.db.execute("SELECT failures FROM search_dirty WHERE sticker_id=?", (a,)).fetchone()[0] == 1
    monkeypatch.setattr(ix, "reindex_one", real)
    t.app.catalog.update(a, status="active")                # restored while the index was stale
    run(t.app.run_task_once("search_repair"))               # nothing dirty any more after the next change fixed it
    assert a in found(t, "🐱")


def sqlite_error():
    import sqlite3
    return sqlite3.OperationalError("disk I/O error")


def test_repair_task_reindexes_dirty_rows_and_failure_alerts_then_resolves(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ss.add(t, "r1", emoji="🐱")

    a = run(go())
    real = ix.reindex_one
    monkeypatch.setattr(ix, "reindex_one", lambda app, sid: (_ for _ in ()).throw(sqlite_error()))
    t.app.hooks.changed(a)                                   # fails -> dirty
    assert t.store.db.execute("SELECT COUNT(*) FROM search_dirty").fetchone()[0] == 1
    before = len(t.bot.texts())
    run(t.app.run_task_once("search_repair"))                # still failing: one alert
    assert any("could not be indexed" in x for x in t.bot.texts()[before:])
    assert t.store.db.execute("SELECT COUNT(*) FROM search_dirty").fetchone()[0] == 1
    monkeypatch.setattr(ix, "reindex_one", real)
    run(t.app.run_task_once("search_repair"))
    assert t.store.db.execute("SELECT COUNT(*) FROM search_dirty").fetchone()[0] == 0
    assert "search-index" not in t.app._alert_last          # resolved: a new failure alerts at once
    assert found(t, "🐱") == [a]


def test_startup_rebuild_equals_incremental_index(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        r = {}
        r["a"] = await ss.add(t, "i1", emoji="🐱", caption="hello world", title="Cats", set_name="cats")
        r["b"] = await ss.add(t, "i2", emoji="😂", user=FRIEND, name="Luke Sky", title="Memes", set_name="memes")
        return r

    run(go())
    qs = ["🐱", "laugh", "hello", "from:luke", "pack:cats", "cat", "", "new"]
    before = [found(t, q) for q in qs]
    run(t.app.hooks.fire("startup"))                         # what a restart does
    assert [found(t, q) for q in qs] == before and t.store.get("search:rebuilt")["indexed"] == 2


def test_startup_rebuild_picks_up_renamed_user(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ss.add(t, "u1", name="Oldname")

    sid = run(go())
    assert found(t, "from:oldname") == [sid]
    t.app.catalog.touch_user(RANDO, "Brandnew Person", "newhandle")
    assert found(t, "from:brandnew") == []                   # no change event for a rename
    run(t.app.hooks.fire("startup"))
    assert found(t, "from:brandnew") == [sid] and found(t, "from:oldname") == []


def test_rebuild_is_atomic_and_skips_bad_row(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return [await ss.add(t, f"b{i}", emoji="🐱") for i in range(3)]

    ids = run(go())
    real = ix.keywords_for

    def pick(app, row):
        if row["id"] == ids[1]:
            raise ValueError("bad row")
        return real(app, row)
    monkeypatch.setattr(ix, "keywords_for", pick)
    res = ix.rebuild_all(t.app)
    assert (res.indexed, res.skipped) == (2, 1) and set(found(t, "🐱")) == {ids[0], ids[2]}
    assert t.store.get("search:rebuilt")["skipped"] == 1


def test_corrupt_fts_table_is_recreated_and_picks_survive(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        a = await ss.add(t, "c1", emoji="🐱")
        await ss.pick(t, a, user=OWNER)
        return a

    a = run(go())
    t.store.db.execute("UPDATE search_fts_data SET block = x'0102030405'")
    res = ix.safe_rebuild(t.app)
    assert res.recreated and res.indexed == 1 and found(t, "🐱") == [a]
    assert t.store.db.execute("SELECT COUNT(*) FROM search_picks").fetchone()[0] == 1


def test_index_never_stores_file_id(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ss.add(t, "p1", emoji="🐱")

    a = run(go())
    t.store.update_sticker(a, pack_file_id="BRAND_NEW_FILE_ID")        # a move: new copy, no text change
    assert Q.run(t.store, EW, "🐱").hits[0].file_id == "BRAND_NEW_FILE_ID"
    row = t.store.db.execute("SELECT kw||emo||pack||who AS s FROM search_fts WHERE rowid=?", (a,)).fetchone()
    assert "brand" not in row["s"]


# ------------------------------------------------------------------ service
def test_service_ids_best_first_limit_offset_before(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return [await ss.add(t, f"v{i}", emoji="🐱") for i in range(5)]

    ids = run(go())
    svc = t.app.services["search"]
    assert svc("🐱", limit=100) == sorted(ids, reverse=True)           # equal rank: newest first
    assert svc("🐱", limit=2, offset=1) == sorted(ids, reverse=True)[1:3]
    assert svc("🐱", limit=0) == [ids[-1]] and len(svc("", limit=10**6)) == 5      # clamped to 1..1000
    assert svc("new", before=t.store.sticker(ids[2])["ord"]) == [ids[1], ids[0]]
    assert svc("", offset=-5, limit=1) == [ids[-1]]


def test_service_never_raises_and_ignores_inline_filters(tmp_path):
    t = H(tmp_path, features=("search",), environ={"INLINE_FORMATS": "static"})

    async def go():
        await t.h.start()
        a = await ss.add(t, "g1", fmt="animated")
        return a

    a = run(go())
    t.store.db.execute("INSERT INTO search_suspect VALUES(?, 'p', 'f', 1, 0, 10000000000)", (a,))
    svc = t.app.services["search"]
    assert svc("") == [a]                                              # suspect + format filter are inline-only
    for text in ('"', "\x00", None, "from:" * 100):
        assert isinstance(svc(text), list)
    assert svc(5) == []                                                # wrong type: still no exception
    t.store.db.execute("DROP TABLE search_emoji")
    assert svc("🐱") == []                                              # broken index: [] not an exception


def test_service_absent_when_feature_disabled_and_fallback_answers(tmp_path):
    t = H(tmp_path, features=("search",), features_disabled={"search"})
    assert "search" not in t.app.services

    async def go():
        await t.feed(inline_query=hp.inline_query(OWNER, "cat"))
    run(go())
    a = t.bot.of("AnswerInlineQuery")[-1]
    assert a.results == [] and a.is_personal is True


def test_status_line_has_counts_and_no_names(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        await ss.add(t, "st1", name="Secretname")
        await t.send(t.msg(text="/status"))

    run(go())
    line = [x for x in t.app.status_lines() if x.startswith("search:")][0]
    assert line == "search: 1 indexed, 0 hidden as suspect, 0 flagged for reindex, inline mode on"
    assert "Secretname" not in line and any("search:" in x for x in t.bot.texts())


# ------------------------------------------------------------------ keywords wiring
def test_keywords_reach_telegram_from_emoji_and_source_title_only(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        # the caption and the adder's name must never leave the building
        t.fake.sets["frogs"] = {"title": "Frog Party", "stickers": []}
        t.fake.files["Fk1"] = webp_bytes("blue")
        st = t.sticker("k1", "frogs", emoji="🐱")
        await t.send(ss.named_message(t, RANDO, "Zebediah", **st))
        await t.drain()

    run(go())
    fake = t.fake.sets[PACK]["stickers"][0]
    assert "cat" in fake.keywords and "frog" in fake.keywords
    assert not {"zebediah", "rando"} & set(fake.keywords) and len(",".join(fake.keywords)) <= 64


def test_keywords_merge_with_other_features_and_failure_is_fail_open(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)
    t.app.hooks.on("prepare", lambda ctx: setattr(ctx, "keywords", ["manual"]), order=0)

    async def go():
        await t.h.start()
        await ss.add(t, "m1", emoji="🐶")
        import stickerbot.features.search as feat
        monkeypatch.setattr(feat, "keywords_for_ctx", lambda app, ctx: (_ for _ in ()).throw(ValueError("x")))
        await ss.add(t, "m2", emoji="🐱")

    run(go())
    s1, s2 = t.fake.sets[PACK]["stickers"]
    assert s1.keywords[0] == "manual" and "dog" in s1.keywords
    assert s2.keywords == ["manual"]                           # the keyword builder failed: add still went through
