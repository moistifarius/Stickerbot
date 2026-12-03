"""SQLite-backed state: packs, dedup set, catalogue, members, usage and a persistent job queue.

The production database already exists, so every schema change is ADDITIVE and IDEMPOTENT:
`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE ADD COLUMN` guarded by PRAGMA table_info, data fix-ups
that can run any number of times. Nothing is dropped or rewritten.

Conventions for the catalogue (`stickers` table), documented because ALTER cannot relax NOT NULL:
* unknown text/number facts are NULL (never invented);
* `added_at` is NOT NULL in the live table: 0 means "unknown" (imported rows). Read it through
  `known_added_at()`;
* `pack_file_id` / `source_uid` are NOT NULL: '' means unknown file id; imported rows use the pack
  uid as `source_uid`.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable

from .clock import Clock

BULK = 9  # job priority of background work (backfill); interactive jobs are < BULK

SCHEMA = """
CREATE TABLE IF NOT EXISTS packs (
    name   TEXT PRIMARY KEY,
    idx    INTEGER NOT NULL,
    title  TEXT NOT NULL DEFAULT '',
    count  INTEGER NOT NULL DEFAULT 0,
    full   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS seen (uid TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS stickers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source_uid   TEXT NOT NULL,
    pack_name    TEXT NOT NULL,
    pack_file_id TEXT NOT NULL,
    pack_uid     TEXT NOT NULL,
    added_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    payload   TEXT NOT NULL,
    attempts  INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    created   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS frozen (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS rebuild_items (
    uid TEXT PRIMARY KEY, src_pack TEXT NOT NULL, pos INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0, new_pack TEXT
);
"""

# Columns added to existing tables: (table, column, DDL type/default)
ADD_COLUMNS = [
    ("stickers", "emoji", "TEXT"),
    ("stickers", "fmt", "TEXT"),
    ("stickers", "set_name", "TEXT"),
    ("stickers", "set_title", "TEXT"),
    ("stickers", "adder_id", "INTEGER"),
    ("stickers", "adder_name", "TEXT"),
    ("stickers", "caption", "TEXT"),
    ("stickers", "tags", "TEXT"),
    ("stickers", "use_count", "INTEGER NOT NULL DEFAULT 0"),
    ("stickers", "last_used", "REAL"),
    ("stickers", "archive", "TEXT"),
    ("stickers", "sha256", "TEXT"),
    ("stickers", "thumb", "TEXT"),
    ("stickers", "status", "TEXT NOT NULL DEFAULT 'active'"),
    ("stickers", "removed_at", "REAL"),
    ("stickers", "origin", "TEXT"),
    ("stickers", "ord", "INTEGER"),
    ("stickers", "missing_since", "REAL"),
    ("stickers", "dup_of", "INTEGER"),
    ("stickers", "similar_to", "INTEGER"),
    ("jobs", "op", "TEXT NOT NULL DEFAULT 'add'"),
    ("jobs", "priority", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "dedup", "TEXT"),
]
CATALOGUE_COLS = {c for t, c, _ in ADD_COLUMNS if t == "stickers"} | {
    "source_uid", "pack_name", "pack_file_id", "pack_uid", "added_at"}

SCHEMA_V22 = """
CREATE TABLE IF NOT EXISTS sticker_uids (
    uid TEXT PRIMARY KEY,
    sticker_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'alias'          -- source | pack | alias
);
CREATE INDEX IF NOT EXISTS sticker_uids_sid ON sticker_uids(sticker_id);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '', username TEXT, updated REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS members (
    user_id INTEGER PRIMARY KEY,
    in_group INTEGER NOT NULL DEFAULT 0,        -- 1 = evidence says member of the bound group
    source TEXT,
    first_seen REAL NOT NULL, last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    uid TEXT NOT NULL, user_id INTEGER, ts REAL NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS usage_uid ON usage(uid);
CREATE TABLE IF NOT EXISTS autodelete (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, delete_at REAL NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS burned_names (name TEXT PRIMARY KEY, idx INTEGER);
CREATE TABLE IF NOT EXISTS pending_deletes (
    sticker_id INTEGER PRIMARY KEY, pack_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS set_titles (name TEXT PRIMARY KEY, title TEXT, fetched REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_dedup ON jobs(dedup) WHERE dedup IS NOT NULL;
CREATE INDEX IF NOT EXISTS stickers_sha ON stickers(sha256);
CREATE INDEX IF NOT EXISTS stickers_status ON stickers(status);
"""
SCHEMA_VERSION = 22


def _pack_index(name: str) -> int | None:
    import re
    m = re.search(r"_(\d+)_by_", name)
    return int(m.group(1)) if m else None


class Store:
    def __init__(self, path: Path | str, clock: Clock | None = None):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock or Clock()
        self.db = sqlite3.connect(str(path), isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.migrate()

    def now(self) -> float:
        return self.clock.now()

    # -- schema -------------------------------------------------------------
    def migrate(self) -> None:
        """Bring any older database (v2.1 shape included) up to date. Additive and idempotent."""
        self.db.executescript(SCHEMA)
        for table, col, ddl in ADD_COLUMNS:
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self.db.executescript(SCHEMA_V22)
        # fix-ups, safe to repeat
        self.db.execute("UPDATE stickers SET ord=id WHERE ord IS NULL")
        self.db.execute("INSERT OR IGNORE INTO sticker_uids(uid, sticker_id, kind) "
                        "SELECT source_uid, id, 'source' FROM stickers WHERE source_uid<>''")
        self.db.execute("INSERT OR IGNORE INTO sticker_uids(uid, sticker_id, kind) "
                        "SELECT pack_uid, id, 'pack' FROM stickers WHERE pack_uid<>''")
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def ensure(self, ddl: str, owner: str = "") -> None:
        """Feature tables: idempotent DDL (CREATE ... IF NOT EXISTS), names prefixed with the unit."""
        self.db.executescript(ddl)

    # -- kv -----------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM kv WHERE key=?", (key,))

    # -- seen ---------------------------------------------------------------
    def is_seen(self, uid: str) -> bool:
        return self.db.execute("SELECT 1 FROM seen WHERE uid=?", (uid,)).fetchone() is not None

    def mark_seen(self, *uids: str) -> None:
        self.db.executemany("INSERT OR IGNORE INTO seen(uid) VALUES(?)", [(u,) for u in uids if u])

    def unsee(self, *uids: str) -> None:
        self.db.executemany("DELETE FROM seen WHERE uid=?", [(u,) for u in uids if u])

    def seen_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM seen").fetchone()[0]

    # -- packs --------------------------------------------------------------
    def upsert_pack(self, name: str, idx: int, title: str, count: int, full: bool) -> None:
        self.db.execute(
            "INSERT INTO packs(name,idx,title,count,full) VALUES(?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET idx=excluded.idx, title=excluded.title, "
            "count=excluded.count, full=excluded.full",
            (name, idx, title, count, int(full)),
        )

    def set_pack_count(self, name: str, count: int, limit: int) -> None:
        self.db.execute(
            "UPDATE packs SET count=?, full=? WHERE name=?", (count, int(count >= limit), name)
        )

    def mark_full(self, name: str) -> None:
        self.db.execute("UPDATE packs SET full=1 WHERE name=?", (name,))

    def drop_pack(self, name: str) -> None:
        """Forget a pack. Its name is burned: Telegram never frees a deleted pack's name."""
        row = self.db.execute("SELECT idx FROM packs WHERE name=?", (name,)).fetchone()
        idx = row["idx"] if row else _pack_index(name)
        self.db.execute("INSERT OR IGNORE INTO burned_names(name, idx) VALUES(?,?)", (name, idx))
        self.db.execute("DELETE FROM packs WHERE name=?", (name,))

    def burned(self, name: str) -> bool:
        return self.db.execute("SELECT 1 FROM burned_names WHERE name=?", (name,)).fetchone() is not None

    def current_pack(self, limit: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM packs WHERE full=0 AND count<? AND name NOT IN (SELECT name FROM frozen) "
            "ORDER BY idx DESC LIMIT 1", (limit,)
        ).fetchone()

    def pack(self, name: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM packs WHERE name=?", (name,)).fetchone()

    def packs(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM packs ORDER BY idx").fetchall()

    def max_index(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(idx),0) FROM packs").fetchone()[0]

    def next_pack_index(self) -> int:
        """High-water mark over live AND deleted packs, so a deleted pack's name is never reused."""
        burned = self.db.execute("SELECT COALESCE(MAX(idx),0) FROM burned_names").fetchone()[0]
        return max(self.max_index(), burned or 0) + 1

    def pack_names(self) -> set[str]:
        return {r["name"] for r in self.db.execute("SELECT name FROM packs")}

    # -- catalogue ------------------------------------------------------------
    def next_ord(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(ord),0)+1 FROM stickers").fetchone()[0]

    def link_uids(self, sticker_id: int, source_uid: str | None = None, pack_uid: str | None = None,
                  aliases: Iterable[str] = ()) -> None:
        rows = [(u, sticker_id, k) for u, k in ((source_uid, "source"), (pack_uid, "pack")) if u]
        rows += [(u, sticker_id, "alias") for u in aliases if u]
        self.db.executemany("INSERT OR IGNORE INTO sticker_uids(uid, sticker_id, kind) VALUES(?,?,?)", rows)

    def record_sticker(self, source_uid: str, pack: str, file_id: str, pack_uid: str, **cols: Any) -> int:
        bad = set(cols) - CATALOGUE_COLS
        if bad:
            raise ValueError(f"unknown catalogue columns {sorted(bad)}")
        cols.setdefault("added_at", self.now())
        cols.setdefault("ord", self.next_ord())
        allcols = {"source_uid": source_uid, "pack_name": pack, "pack_file_id": file_id,
                   "pack_uid": pack_uid, **cols}
        names = ",".join(allcols)
        cur = self.db.execute(f"INSERT INTO stickers({names}) VALUES({','.join('?' * len(allcols))})",
                              tuple(allcols.values()))
        self.link_uids(cur.lastrowid, source_uid, pack_uid)
        return cur.lastrowid

    def update_sticker(self, row_id: int, **cols: Any) -> None:
        if not cols:
            return
        bad = set(cols) - CATALOGUE_COLS
        if bad:
            raise ValueError(f"unknown catalogue columns {sorted(bad)}")
        sets = ",".join(f"{c}=?" for c in cols)
        self.db.execute(f"UPDATE stickers SET {sets} WHERE id=?", (*cols.values(), row_id))

    def sticker(self, row_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM stickers WHERE id=?", (row_id,)).fetchone()

    def sticker_for_uid(self, uid: str) -> sqlite3.Row | None:
        """The catalogue row a uid (source, pack or learned alias) belongs to."""
        return self.db.execute(
            "SELECT s.* FROM sticker_uids u JOIN stickers s ON s.id=u.sticker_id WHERE u.uid=?", (uid,)
        ).fetchone()

    def last_sticker(self) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM stickers WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()

    def sticker_by_pack_uid(self, pack_uid: str, active_only: bool = False) -> sqlite3.Row | None:
        q = "SELECT * FROM stickers WHERE pack_uid=?" + (" AND status='active'" if active_only else "")
        return self.db.execute(q + " ORDER BY id DESC LIMIT 1", (pack_uid,)).fetchone()

    def forget_sticker(self, row_id: int) -> None:
        self.db.execute("DELETE FROM sticker_uids WHERE sticker_id=?", (row_id,))
        self.db.execute("DELETE FROM stickers WHERE id=?", (row_id,))

    def total_added(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM stickers WHERE status='active'").fetchone()[0]

    @staticmethod
    def known_added_at(row: sqlite3.Row) -> float | None:
        return row["added_at"] or None

    # -- jobs ---------------------------------------------------------------
    def enqueue(self, payload: dict, priority: int = 0, dedup: str | None = None, op: str = "add",
                not_before: float = 0) -> int:
        """Queue a job. With `dedup`, an already-queued job with the same key is returned instead."""
        if dedup:
            row = self.db.execute("SELECT id FROM jobs WHERE dedup=?", (dedup,)).fetchone()
            if row:
                return row["id"]
        cur = self.db.execute(
            "INSERT INTO jobs(payload,created,op,priority,dedup,not_before) VALUES(?,?,?,?,?,?)",
            (json.dumps(payload), self.now(), op, priority, dedup, not_before))
        return cur.lastrowid

    def next_job_row(self, now: float | None = None, bulk_ok: bool = True) -> sqlite3.Row | None:
        now = self.now() if now is None else now
        return self.db.execute(
            "SELECT * FROM jobs WHERE not_before<=? AND (priority<? OR ?) "
            "ORDER BY priority, (payload LIKE '%\"rebuild\": true%'), id LIMIT 1",
            (now, BULK, int(bulk_ok))).fetchone()

    def next_job(self, now: float | None = None) -> tuple[int, dict, int] | None:
        row = self.next_job_row(now)
        return (row["id"], json.loads(row["payload"]), row["attempts"]) if row else None

    def defer_job(self, job_id: int, delay: float, count_attempt: bool = True) -> None:
        self.db.execute(
            "UPDATE jobs SET attempts=attempts+?, not_before=? WHERE id=?",
            (int(count_attempt), self.now() + delay, job_id))

    def finish_job(self, job_id: int) -> None:
        self.db.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    def queue_size(self) -> int:
        """Interactive jobs only; background (BULK) jobs are counted by `bulk_size`."""
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE priority<?", (BULK,)).fetchone()[0]

    def bulk_size(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE priority>=?", (BULK,)).fetchone()[0]

    # -- retired / frozen packs (never receive new stickers) ------------------
    def freeze(self, *names: str) -> None:
        self.db.executemany("INSERT OR IGNORE INTO frozen(name) VALUES(?)", [(n,) for n in names])

    def unfreeze(self, *names: str) -> None:
        self.db.executemany("DELETE FROM frozen WHERE name=?", [(n,) for n in names])

    def frozen_names(self) -> set[str]:
        return {r["name"] for r in self.db.execute("SELECT name FROM frozen")}

    # -- rebuild bookkeeping --------------------------------------------------
    def rb_add_items(self, items: list[tuple[str, str, int]]) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO rebuild_items(uid,src_pack,pos) VALUES(?,?,?)", items
        )

    def rb_mark_done(self, uid: str, new_pack: str) -> None:
        self.db.execute("UPDATE rebuild_items SET done=1,new_pack=? WHERE uid=?", (new_pack, uid))

    def rb_is_done(self, uid: str) -> bool:
        r = self.db.execute("SELECT done FROM rebuild_items WHERE uid=?", (uid,)).fetchone()
        return bool(r and r["done"])

    def rb_counts(self) -> tuple[int, int]:
        r = self.db.execute("SELECT COUNT(*), COALESCE(SUM(done),0) FROM rebuild_items").fetchone()
        return r[0], r[1]

    def rb_clear(self) -> None:
        self.db.execute("DELETE FROM rebuild_items")

    def cancel_rebuild_jobs(self) -> int:
        cur = self.db.execute("DELETE FROM jobs WHERE payload LIKE '%\"rebuild\": true%'")
        return cur.rowcount

    # -- autodelete (silent notes that remove themselves) -------------------------
    def schedule_delete(self, chat_id: int, message_id: int, delay: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO autodelete(chat_id,message_id,delete_at) VALUES(?,?,?)",
                        (chat_id, message_id, self.now() + delay))

    def due_deletes(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM autodelete WHERE delete_at<=?", (self.now(),)).fetchall()

    def clear_delete(self, chat_id: int, message_id: int) -> None:
        self.db.execute("DELETE FROM autodelete WHERE chat_id=? AND message_id=?", (chat_id, message_id))
