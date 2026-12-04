"""The live database is v2.1-shaped: opening it with v2.2 code must keep every row."""
import json
import shutil
import sqlite3

from stickerbot.store import Store

# Frozen copy of the v2.1 schema (do not "fix" this: it is what production has).
V21_DDL = """
CREATE TABLE packs (name TEXT PRIMARY KEY, idx INTEGER NOT NULL, title TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 0, full INTEGER NOT NULL DEFAULT 0);
CREATE TABLE seen (uid TEXT PRIMARY KEY);
CREATE TABLE stickers (id INTEGER PRIMARY KEY AUTOINCREMENT, source_uid TEXT NOT NULL, pack_name TEXT NOT NULL,
    pack_file_id TEXT NOT NULL, pack_uid TEXT NOT NULL, added_at REAL NOT NULL);
CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE frozen (name TEXT PRIMARY KEY);
CREATE TABLE rebuild_items (uid TEXT PRIMARY KEY, src_pack TEXT NOT NULL, pos INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0, new_pack TEXT);
"""


def make_v21(path):
    db = sqlite3.connect(path)
    db.executescript(V21_DDL)
    db.executemany("INSERT INTO packs VALUES(?,?,?,?,?)", [
        ("stickies_1_by_b", 1, "Stickies 1", 120, 1), ("stickies_2_by_b", 2, "", 3, 0)])
    db.executemany("INSERT INTO seen VALUES(?)", [("a",), ("b",), ("m:c",), ("pu1",)])
    db.executemany("INSERT INTO stickers(source_uid,pack_name,pack_file_id,pack_uid,added_at) VALUES(?,?,?,?,?)", [
        ("a", "stickies_2_by_b", "pf1", "pu1", 1700000000.5),
        ("b", "stickies_2_by_b", "", "", 1700000100.0),            # refresh failed: empty ids
        ("m:c", "stickies_2_by_b", "pf3", "pu3", 1700000200.0)])
    db.executemany("INSERT INTO jobs(payload,attempts,not_before,created) VALUES(?,?,?,?)", [
        (json.dumps({"kind": "sticker", "uid": "q1", "file_id": "f", "format": "static"}), 2, 5.0, 1.0),
        (json.dumps({"kind": "sticker", "uid": "q2", "rebuild": True}), 0, 0, 2.0)])
    db.executemany("INSERT INTO kv VALUES(?,?)", [
        ("rebuild", json.dumps({"state": "running", "old": ["stickies_1_by_b"]})),
        ("batch:1:2", json.dumps({"chat": -1, "total": 3})), ("legacy_imported", "true")])
    db.execute("INSERT INTO frozen VALUES('stickies_1_by_b')")
    db.execute("INSERT INTO rebuild_items VALUES('ou1','stickies_1_by_b',0,1,'stickies_2_by_b')")
    db.commit()
    db.close()


def dump(db, table):
    return [dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")]


def test_v21_database_upgrades_with_all_rows_preserved(tmp_path):
    live = tmp_path / "live.db"
    make_v21(live)
    before = sqlite3.connect(live)
    before.row_factory = sqlite3.Row
    old = {t: dump(before, t) for t in
           ("packs", "seen", "stickers", "jobs", "kv", "frozen", "rebuild_items")}
    before.close()
    copy = tmp_path / "copy.db"
    shutil.copy(live, copy)                      # never open the original when testing an upgrade

    s = Store(copy)
    for table, rows in old.items():
        now = dump(s.db, table)
        assert len(now) == len(rows), table
        for o, n in zip(rows, now):
            if table == "jobs":      # the upgrade only ADDS an `origin` to a queued job's payload (see below)
                o, n = dict(o, payload=json.loads(o["payload"])), dict(n, payload=json.loads(n["payload"]))
                n["payload"].pop("origin", None)
            assert all(n[k] == v for k, v in o.items()), (table, o, n)   # every old value intact

    # new columns exist with the documented defaults; unknown stays NULL
    st = s.db.execute("SELECT * FROM stickers WHERE source_uid='a'").fetchone()
    assert st["status"] == "active" and st["use_count"] == 0
    assert st["emoji"] is None and st["sha256"] is None and st["origin"] is None
    assert st["ord"] == st["id"]
    assert dump(s.db, "jobs")[0]["op"] == "add" and dump(s.db, "jobs")[0]["priority"] == 0
    # uid alias table is back-filled from existing rows (empty uids skipped)
    assert s.sticker_for_uid("pu1")["source_uid"] == "a"
    assert s.sticker_for_uid("m:c")["pack_uid"] == "pu3"
    assert s.db.execute("SELECT COUNT(*) FROM sticker_uids").fetchone()[0] == 5
    # queued jobs are still served in the old order, rebuild jobs last
    assert s.next_job(now=10)[1]["uid"] == "q1"
    assert s.get("rebuild")["state"] == "running" and s.frozen_names() == {"stickies_1_by_b"}


def test_migration_is_idempotent_and_new_rows_work(tmp_path):
    p = tmp_path / "x.db"
    make_v21(p)
    s1 = Store(p)
    rid = s1.record_sticker("zz", "stickies_2_by_b", "pf9", "pu9", origin="hoover", emoji="😂")
    s1.db.close()
    s2 = Store(p)   # second open: nothing duplicated, nothing lost
    s3 = Store(p)
    assert s3.db.execute("SELECT COUNT(*) FROM stickers").fetchone()[0] == 4
    assert s3.sticker_for_uid("zz")["id"] == rid and s3.sticker(rid)["emoji"] == "😂"
    assert s3.db.execute("SELECT COUNT(*) FROM sticker_uids").fetchone()[0] == 7
    cols = [r["name"] for r in s3.db.execute("PRAGMA table_info(stickers)")]
    for c in ("emoji fmt set_name set_title adder_id adder_name caption tags use_count last_used archive sha256 "
              "thumb status removed_at origin ord missing_since dup_of similar_to").split():
        assert cols.count(c) == 1, c
    assert s2.get("legacy_imported") is True


def test_deleted_pack_name_index_is_never_reused(tmp_path):
    s = Store(tmp_path / "d.db")
    s.upsert_pack("stickies_1_by_b", 1, "", 1, False)
    s.upsert_pack("stickies_2_by_b", 2, "", 1, False)
    s.drop_pack("stickies_2_by_b")
    assert s.max_index() == 1 and s.next_pack_index() == 3 and s.burned("stickies_2_by_b")


def test_ensure_runs_feature_ddl_idempotently(tmp_path):
    s = Store(tmp_path / "e.db")
    ddl = "CREATE TABLE IF NOT EXISTS demo_items(id INTEGER PRIMARY KEY, v TEXT);"
    s.ensure(ddl, owner="demo")
    s.db.execute("INSERT INTO demo_items(v) VALUES('x')")
    s.ensure(ddl, owner="demo")
    assert s.db.execute("SELECT COUNT(*) FROM demo_items").fetchone()[0] == 1


def test_enqueue_dedup_and_priority_order(tmp_path):
    s = Store(tmp_path / "q.db")
    a = s.enqueue({"n": 1}, priority=9, dedup="bf:1", op="backfill")
    assert s.enqueue({"n": 1}, priority=9, dedup="bf:1", op="backfill") == a
    b = s.enqueue({"n": 2})
    assert s.queue_size() == 1 and s.bulk_size() == 1
    assert s.next_job_row()["id"] == b
    s.finish_job(b)
    assert s.next_job_row(bulk_ok=False) is None and s.next_job_row()["op"] == "backfill"


def test_v21_queued_jobs_are_stamped_so_the_guard_still_admits_them(tmp_path):
    """v2.1 jobs have no origin and no user_id; the guard refuses origin-less jobs, so the upgrade stamps them."""
    from helpers import GROUP, H, OWNER, run
    p = tmp_path / "old" / "stickerbot.db"
    p.parent.mkdir()
    make_v21(p)
    db = sqlite3.connect(p)
    legacy = [{"kind": "sticker", "uid": "g1", "file_id": "F1", "format": "static", "chat_id": GROUP, "message_id": 7},
              {"kind": "sticker", "uid": "d1", "file_id": "F2", "format": "static", "chat_id": OWNER, "batch": "b"},
              {"kind": "sticker", "uid": "r1", "file_id": "F3", "format": "static", "rebuild": True, "chat_id": None}]
    db.executemany("INSERT INTO jobs(payload,created) VALUES(?,?)", [(json.dumps(j), 1.0) for j in legacy])
    db.commit()
    db.close()
    s = Store(p)
    got = {j["uid"]: j for j in (json.loads(r["payload"]) for r in s.db.execute("SELECT payload FROM jobs"))}
    assert [got[u]["origin"] for u in ("g1", "d1", "r1")] == ["hoover", "command", "rebuild"]
    assert "origin" not in got["q1"] or got["q1"]["origin"] == "command"      # the older fixture job (no chat) too
    s.db.close()
    again = Store(p)                                                          # second open changes nothing
    assert json.loads(again.db.execute("SELECT payload FROM jobs WHERE id=3").fetchone()["payload"])["origin"] == "hoover"
    h = H(tmp_path / "new")
    for u in ("g1", "d1", "r1"):
        assert run(h.app._guard(got[u], None)) is None, u
    assert run(h.app._guard({k: v for k, v in got["d1"].items() if k != "origin"}, None)) == "not allowed in DM"
