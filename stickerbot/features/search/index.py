"""The search index: derived from the catalogue, never authoritative, rebuildable at any time.

Tables (all named `search_...`): `search_fts` (FTS5; rowid = stickers.id; columns kw / emo / pack / who),
`search_emoji` (exact emoji), `search_picks` (per-user recent picks), `search_suspect` (stickers that were on an
answer page Telegram refused), and the view `search_live` (the searchable predicate; the only way queries read
the catalogue).
"""
from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass

from ...keywords import build_keywords

log = logging.getLogger("stickerbot")

DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    kw, emo, pack, who,
    tokenize = 'unicode61 remove_diacritics 2',
    prefix = '1 2 3'
);
CREATE TABLE IF NOT EXISTS search_emoji (
    sticker_id INTEGER NOT NULL,
    emoji      TEXT NOT NULL,
    PRIMARY KEY (sticker_id, emoji)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS search_emoji_by_emoji ON search_emoji(emoji, sticker_id);
CREATE TABLE IF NOT EXISTS search_picks (
    user_id    INTEGER NOT NULL,
    sticker_id INTEGER NOT NULL,
    ts         REAL NOT NULL,
    PRIMARY KEY (user_id, sticker_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS search_picks_recent ON search_picks(user_id, ts);
CREATE TABLE IF NOT EXISTS search_suspect (
    sticker_id INTEGER PRIMARY KEY,
    pack       TEXT NOT NULL,
    file_id    TEXT NOT NULL,
    strikes    INTEGER NOT NULL DEFAULT 1,
    marked_at  REAL NOT NULL,
    until      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS search_dirty (
    sticker_id INTEGER PRIMARY KEY,
    failures   INTEGER NOT NULL DEFAULT 1
);
DROP VIEW IF EXISTS search_live;
CREATE VIEW search_live AS
    SELECT id, pack_file_id AS file_id, pack_name, COALESCE(fmt, 'static') AS format,
           use_count, COALESCE(ord, id) AS ord, adder_id AS added_by
    FROM stickers
    WHERE status = 'active' AND dup_of IS NULL AND missing_since IS NULL
      AND (pending IS NULL OR pending <> 'remove')
      AND pack_file_id IS NOT NULL AND pack_file_id <> ''
"""
# a recreate drops only the derived tables (never the picks or the suspect list)
DERIVED = ("search_fts", "search_emoji")


def searchable(row) -> bool:
    return bool(row is not None and row["status"] == "active" and row["dup_of"] is None
                and row["missing_since"] is None and row["pack_file_id"])


def _who(app, row) -> str:
    """Adder name tokens: the CURRENT name from `users` (a renamed person is found under the new name), else the
    name stored with the row; plus the @username."""
    uid = row["adder_id"]
    name, username = row["adder_name"] or "", ""
    if uid is not None:
        r = app.store.db.execute("SELECT name, username FROM users WHERE id=?", (uid,)).fetchone()
        if r:
            name, username = r["name"] or name, r["username"] or ""
    return f"{name} {username}".strip()


def keywords_for(app, row):
    tags = [t for t in (row["tags"] or "").split(",") if t.strip()]
    bots = (app.hoover.bot_username,) if getattr(app.hoover, "bot_username", None) else ()
    return build_keywords(row["set_title"], row["set_name"], row["emoji"], row["caption"], _who(app, row),
                          tags=tags, bot_usernames=bots)


def reindex_one(app, sticker_id: int) -> bool:
    """Synchronous; no I/O beyond SQLite. True when the row is now indexed."""
    db = app.store.db
    row = app.store.sticker(sticker_id)
    db.execute("DELETE FROM search_fts WHERE rowid = ?", (sticker_id,))
    db.execute("DELETE FROM search_emoji WHERE sticker_id = ?", (sticker_id,))
    # a suspicion is about one file_id and ends when the copy changes
    db.execute("DELETE FROM search_suspect WHERE sticker_id = ? AND file_id IS NOT ?",
               (sticker_id, row["pack_file_id"] if row is not None else None))
    if not searchable(row):
        return False
    k = keywords_for(app, row)
    db.execute("INSERT INTO search_fts(rowid, kw, emo, pack, who) VALUES (?,?,?,?,?)",
               (sticker_id, k.index["kw"], k.index["emo"], k.index["pack"], k.index["who"]))
    db.executemany("INSERT OR IGNORE INTO search_emoji(sticker_id, emoji) VALUES (?,?)",
                   [(sticker_id, e) for e in k.emoji])
    return True


@dataclass
class Rebuilt:
    indexed: int
    skipped: int
    seconds: float
    recreated: bool


def rebuild_all(app, *, recreate: bool = False) -> Rebuilt:
    """Atomic: readers see the old index or the new one. A row that raises is skipped and counted."""
    store = app.store
    t0 = time.monotonic()
    if recreate:
        for t in DERIVED:
            store.db.execute(f"DROP TABLE IF EXISTS {t}")
        store.ensure(DDL, "search")
    indexed = skipped = 0
    with store.tx():
        store.db.execute("DELETE FROM search_fts")
        store.db.execute("DELETE FROM search_emoji")
        ids = [r["id"] for r in store.db.execute("SELECT id FROM stickers WHERE status='active' ORDER BY id")]
        for sid in ids:
            store.db.execute("SAVEPOINT search_row")
            try:
                if reindex_one(app, sid):
                    indexed += 1
                store.db.execute("RELEASE search_row")
            except Exception:  # noqa: BLE001 - one bad row must not stop the rebuild
                store.db.execute("ROLLBACK TO search_row")
                store.db.execute("RELEASE search_row")
                skipped += 1
                log.exception("search: could not index sticker %s", sid)
        store.db.execute("DELETE FROM search_suspect WHERE sticker_id NOT IN (SELECT id FROM search_live)")
        store.db.execute("INSERT INTO search_fts(search_fts) VALUES('optimize')")
    secs = round(time.monotonic() - t0, 1)
    res = Rebuilt(indexed, skipped, secs, recreate)
    store.put("search:rebuilt", {"at": app.clock.now(), "indexed": indexed, "skipped": skipped,
                                 "seconds": secs, "recreated": recreate})
    return res


def safe_rebuild(app) -> Rebuilt:
    """Full rebuild; a damaged FTS table is recreated and the rebuild tried once more."""
    try:
        return rebuild_all(app)
    except sqlite3.DatabaseError:
        log.exception("search: index damaged, recreating it")
        return rebuild_all(app, recreate=True)
