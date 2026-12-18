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

import contextlib
import json
import re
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
CREATE TABLE IF NOT EXISTS album_items (
    chat_id INTEGER NOT NULL, group_id TEXT NOT NULL, message_id INTEGER NOT NULL,
    job TEXT NOT NULL, ts REAL NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS album_items_group ON album_items (chat_id, group_id);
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
    ("jobs", "state", "TEXT"),                 # per-job JSON state an op handler may keep across retries
    ("jobs", "batch", "INTEGER"),
    ("stickers", "removed_by", "TEXT"),
    ("stickers", "removed_reason", "TEXT"),
    ("stickers", "pending", "TEXT"),           # name of a queued request op (remove|restore|move|retag), else NULL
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
-- packs of a feature-registered kind (bestof, emoji ...): NOT the main `packs` stream
CREATE TABLE IF NOT EXISTS kind_packs (
    kind TEXT NOT NULL, name TEXT PRIMARY KEY, idx INTEGER NOT NULL, title TEXT NOT NULL DEFAULT '',
    count INTEGER NOT NULL DEFAULT 0, full INTEGER NOT NULL DEFAULT 0, missing_since REAL
);
-- secondary copies of a catalogue sticker in a kind pack
CREATE TABLE IF NOT EXISTS copies (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sticker_id INTEGER NOT NULL, kind TEXT NOT NULL,
    pack_name TEXT NOT NULL, file_id TEXT NOT NULL DEFAULT '', uid TEXT NOT NULL DEFAULT '',
    pos INTEGER, added_at REAL NOT NULL, missing_since REAL
);
CREATE INDEX IF NOT EXISTS copies_sid ON copies(sticker_id);
CREATE INDEX IF NOT EXISTS copies_pack ON copies(pack_name);
-- request batches (core ops: remove | restore | move | retag)
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL, "by" TEXT, total INTEGER NOT NULL,
    created REAL NOT NULL, finished REAL, ok INTEGER NOT NULL DEFAULT 0, dup INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0, errors TEXT NOT NULL DEFAULT '[]'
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
        self.object_owners: dict[str, str] = {}
        self.kv_owners = {}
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
        legacy_queue = "op" not in {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
        self._add_columns(ADD_COLUMNS)
        if legacy_queue:
            self._stamp_legacy_jobs()
        self.db.executescript(SCHEMA_V22)
        # fix-ups, safe to repeat
        self.db.execute("UPDATE stickers SET ord=id WHERE ord IS NULL")
        self.db.execute("INSERT OR IGNORE INTO sticker_uids(uid, sticker_id, kind) "
                        "SELECT source_uid, id, 'source' FROM stickers WHERE source_uid<>''")
        self.db.execute("INSERT OR IGNORE INTO sticker_uids(uid, sticker_id, kind) "
                        "SELECT pack_uid, id, 'pack' FROM stickers WHERE pack_uid<>''")
        self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _stamp_legacy_jobs(self) -> None:
        """Jobs queued by v2.1 carry no `origin` and no `user_id`, and the guard refuses origin-less jobs.
        They were admitted when queued, so stamp them once, on the upgrade (only a database that has no
        `jobs.op` column yet is a v2.1 one): group jobs count as hoovered, everything else as an explicit
        request. Never touches rows created by this version."""
        for row in self.db.execute("SELECT id, payload FROM jobs").fetchall():
            try:
                job = json.loads(row["payload"])
            except ValueError:
                continue
            if not isinstance(job, dict) or job.get("origin"):
                continue
            chat = job.get("chat_id")
            job["origin"] = "rebuild" if job.get("rebuild") else \
                "hoover" if isinstance(chat, int) and chat < 0 else "command"
            self.db.execute("UPDATE jobs SET payload=? WHERE id=?", (json.dumps(job), row["id"]))

    def _add_columns(self, cols) -> None:
        for table, col, ddl in cols:
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    @contextlib.contextmanager
    def tx(self):
        """One transaction (the connection autocommits otherwise). Nested use joins the outer one."""
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def ensure(self, ddl: str, owner: str = "", extra: Iterable[str] = ()) -> None:
        """Feature tables: idempotent DDL (CREATE ... IF NOT EXISTS). With an `owner`, EVERY table, index,
        view and trigger the DDL creates (or alters / drops) must be named `<owner>_...` or be listed in
        `extra`; this is checked BEFORE anything runs, so a bad name changes nothing. An empty owner is the
        legacy / core path and is not checked."""
        if owner:
            allowed = tuple(e.lower() for e in extra)
            prefix = owner.lower() + "_"
            for name in ddl_names(ddl):
                low = name.lower()
                if not (low.startswith(prefix) or low in allowed):
                    raise ValueError(f"{owner}: DDL object {name!r} must be named {owner}_... "
                                     f"(or be declared in ensure(extra=...))")
                prev = self.object_owners.setdefault(low, owner)
                if prev != owner:
                    raise ValueError(f"DDL object {name!r} belongs to {prev!r}, not {owner!r}")
        self.db.executescript(ddl)

    # Prefixes of keys the core keeps in `kv`; features get their own through `app.kv(prefix)`.
    RESERVED_KV = frozenset({"listing", "batch", "inflight", "legacy", "legacy_packs", "legacy_imported",
                             "group_id", "group_migrated", "extra_groups", "rebuild", "backfill_failed", "core", "kind"})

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

    # -- packs of a registered kind (bestof, emoji ...): never part of the main stream -----------------
    def upsert_kind_pack(self, kind: str, name: str, idx: int, title: str, count: int, full: bool) -> None:
        self.db.execute(
            "INSERT INTO kind_packs(kind,name,idx,title,count,full,missing_since) VALUES(?,?,?,?,?,?,NULL) "
            "ON CONFLICT(name) DO UPDATE SET title=excluded.title, count=excluded.count, full=excluded.full, "
            "missing_since=NULL", (kind, name, idx, title, count, int(full)))

    def kind_pack(self, name: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM kind_packs WHERE name=?", (name,)).fetchone()

    def kind_packs(self, kind: str | None = None) -> list[sqlite3.Row]:
        if kind is None:
            return self.db.execute("SELECT * FROM kind_packs ORDER BY kind, idx").fetchall()
        return self.db.execute("SELECT * FROM kind_packs WHERE kind=? ORDER BY idx", (kind,)).fetchall()

    def current_kind_pack(self, kind: str, cap: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM kind_packs WHERE kind=? AND full=0 AND count<? AND missing_since IS NULL "
            "ORDER BY idx DESC LIMIT 1", (kind, cap)).fetchone()

    def set_kind_count(self, name: str, count: int, cap: int) -> None:
        self.db.execute("UPDATE kind_packs SET count=?, full=? WHERE name=?", (count, int(count >= cap), name))

    def mark_kind_full(self, name: str) -> None:
        self.db.execute("UPDATE kind_packs SET full=1 WHERE name=?", (name,))

    def drop_kind_pack(self, name: str) -> None:
        """Forget a kind pack; its name is burned (never reused). Its `copies` rows are marked missing."""
        self.db.execute("INSERT OR IGNORE INTO burned_names(name, idx) VALUES(?,NULL)", (name,))
        self.db.execute("DELETE FROM kind_packs WHERE name=?", (name,))
        self.db.execute("UPDATE copies SET missing_since=? WHERE pack_name=? AND missing_since IS NULL",
                        (self.now(), name))

    def next_kind_index(self, infix: str, kind: str) -> int:
        """High-water mark over live AND burned packs of this infix, so a name is never reused."""
        pat = re.compile(rf"^{re.escape(infix)}_(\d+)_by_")
        best = self.db.execute("SELECT COALESCE(MAX(idx),0) FROM kind_packs WHERE kind=?", (kind,)).fetchone()[0]
        for r in self.db.execute("SELECT name FROM burned_names"):
            m = pat.match(r["name"])
            if m:
                best = max(best, int(m.group(1)))
        return best + 1

    # -- in-flight look-first markers (one kv key per mutation: `inflight:<op>:<key>`) -------------------
    def inflight_put(self, op: str, key: str, value: dict) -> None:
        self.put(f"inflight:{op}:{key}", {**value, "at": self.now()})

    def inflight_get(self, op: str, key: str) -> dict | None:
        return self.get(f"inflight:{op}:{key}")

    def inflight_clear(self, op: str, key: str) -> None:
        self.delete(f"inflight:{op}:{key}")

    def inflight_sweep(self, max_age: float = 7 * 86400) -> int:
        """Drop markers older than `max_age`, and convert the pre-per-key single `inflight` slot."""
        n = 0
        legacy = self.get("inflight")
        if legacy:
            if legacy.get("op") and legacy.get("uid"):
                self.inflight_put(legacy["op"], legacy["uid"], {k: v for k, v in legacy.items() if k not in ("op", "uid")})
            self.delete("inflight")
        for r in self.db.execute("SELECT key, value FROM kv WHERE key LIKE 'inflight:%'").fetchall():
            try:
                at = json.loads(r["value"]).get("at", 0)
            except (ValueError, AttributeError):
                at = 0
            if self.now() - at > max_age:
                self.delete(r["key"])
                n += 1
        return n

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
                not_before: float = 0, batch: int | None = None) -> int:
        """Queue a job. With `dedup`, an already-queued job with the same key is returned instead."""
        if dedup:
            row = self.db.execute("SELECT id FROM jobs WHERE dedup=?", (dedup,)).fetchone()
            if row:
                return row["id"]
        cur = self.db.execute(
            "INSERT INTO jobs(payload,created,op,priority,dedup,not_before,batch) VALUES(?,?,?,?,?,?,?)",
            (json.dumps(payload), self.now(), op, priority, dedup, not_before, batch))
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

    def defer_job(self, job_id: int, delay: float, count_attempt: bool = True, state: dict | None = None) -> None:
        self.db.execute(
            "UPDATE jobs SET attempts=attempts+?, not_before=? WHERE id=?",
            (int(count_attempt), self.now() + delay, job_id))
        if state is not None:
            self.set_job_state(job_id, state)

    def set_job_state(self, job_id: int, state: dict) -> None:
        self.db.execute("UPDATE jobs SET state=? WHERE id=?", (json.dumps(state), job_id))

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

    # -- albums: Telegram offers no way to ask for an album's other items, so each one is noted on arrival ------
    ALBUM_KEEP_S = 90 * 86400
    RECENT_KEEP_S = 2 * 86400     # loose photos/GIFs/videos, for "the ones I just sent"

    def album_add(self, chat_id: int, group_id: str, message_id: int, job: dict) -> None:
        now = self.now()
        self.db.execute("INSERT OR REPLACE INTO album_items(chat_id,group_id,message_id,job,ts) VALUES(?,?,?,?,?)",
                        (chat_id, group_id, message_id, json.dumps(job), now))
        self.db.execute("DELETE FROM album_items WHERE ts<?", (now - self.ALBUM_KEEP_S,))
        self.db.execute("DELETE FROM album_items WHERE group_id='' AND ts<?", (now - self.RECENT_KEEP_S,))

    def album(self, chat_id: int, group_id: str) -> list[dict]:
        if not group_id:
            return []
        rows = self.db.execute("SELECT job FROM album_items WHERE chat_id=? AND group_id=? ORDER BY message_id",
                               (chat_id, group_id))
        return [json.loads(r["job"]) for r in rows]

    def noted(self, uid: str) -> dict | None:
        """The newest note of the photo/GIF/video with this uid, if it is still kept."""
        for r in self.db.execute("SELECT job FROM album_items ORDER BY ts DESC"):
            job = json.loads(r["job"])
            if job.get("uid") == uid:
                return job
        return None

    def stickers_by_adder(self, user_id: int, since: float, limit: int) -> list:
        return self.db.execute("SELECT * FROM stickers WHERE status='active' AND adder_id=? AND added_at>=? "
                               "ORDER BY id DESC LIMIT ?", (user_id, since, limit)).fetchall()

    def recent_media(self, chat_id: int, since: float, by: int | None = None, limit: int = 30) -> list[dict]:
        """The newest photos/GIFs/videos noted in a chat since `since`, oldest first."""
        rows = self.db.execute("SELECT job FROM album_items WHERE chat_id=? AND ts>=? ORDER BY message_id DESC",
                               (chat_id, since))
        jobs = [j for j in (json.loads(r["job"]) for r in rows) if by is None or j.get("by") == by]
        return jobs[:limit][::-1]


_DDL_CREATE = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?(?:VIRTUAL\s+)?(?:TEMP(?:ORARY)?\s+)?(?:TABLE|INDEX|VIEW|TRIGGER)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?:\w+\.)?[\"`\[]?(\w+)", re.I)
_DDL_ALTER = re.compile(
    r"\b(?:ALTER\s+TABLE|DROP\s+(?:TABLE|INDEX|VIEW|TRIGGER)(?:\s+IF\s+EXISTS)?)\s+(?:\w+\.)?[\"`\[]?(\w+)", re.I)


def ddl_names(ddl: str) -> list[str]:
    """Names of the objects a DDL script creates, alters or drops (comments ignored)."""
    text = re.sub(r"--[^\n]*", " ", ddl)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return _DDL_CREATE.findall(text) + _DDL_ALTER.findall(text)
