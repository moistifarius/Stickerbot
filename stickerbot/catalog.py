"""The sticker catalogue: one row per sticker in our packs, with provenance, usage and removal state.

Rows live in the `stickers` table (see store.py for the NULL / 0 / '' conventions). This module holds
the logic around them: import of existing packs, recording adds, lasting removal, usage counting.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .store import BULK

if TYPE_CHECKING:  # pragma: no cover
    from .engine import Hoover

log = logging.getLogger("stickerbot")

ACTIVE, REMOVED = "active", "removed"


def fmt_of(st: Any) -> str:
    return "animated" if st.is_animated else "video" if st.is_video else "static"


class Catalog:
    def __init__(self, hoover: "Hoover"):
        self.h = hoover
        self.store = hoover.store

    def _changed(self, sticker_id: int) -> None:
        self.h.hooks.changed(sticker_id)

    # -- users ---------------------------------------------------------------
    def touch_user(self, user_id: int, name: str = "", username: str | None = None) -> None:
        if not user_id:
            return
        self.store.db.execute(
            "INSERT INTO users(id,name,username,updated) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE users.name END, "
            "username=COALESCE(excluded.username, users.username), updated=excluded.updated",
            (user_id, name or "", username, self.store.now()))

    def user_name(self, user_id: int | None) -> str | None:
        if user_id is None:
            return None
        r = self.store.db.execute("SELECT name FROM users WHERE id=?", (user_id,)).fetchone()
        return (r["name"] or None) if r else None

    # -- import of what is already in our packs --------------------------------
    def import_packs(self, sets: dict[str, Any]) -> dict:
        """Make every sticker already in our packs a catalogue row. No downloads: the listings
        come from the getStickerSet calls discovery already made. Idempotent; never touches a row
        that is known (a removed row whose Telegram delete is still pending stays removed)."""
        st = self.store
        stats = {"new": 0, "updated": 0, "missing": 0}
        for name in sorted(sets, key=lambda n: (st.pack(n)["idx"] if st.pack(n) else 10**9, n)):
            sset = sets[name]
            listed: set[str] = set()
            for s in sset.stickers:
                uid = s.file_unique_id
                listed.add(uid)
                row = st.sticker_for_uid(uid)
                if row is None:
                    rid = st.record_sticker(
                        uid, name, s.file_id, uid, added_at=0, origin="import",
                        emoji=s.emoji, fmt=fmt_of(s))
                    stats["new"] += 1
                    self._changed(rid)
                    continue
                if row["status"] != ACTIVE:
                    continue
                fill: dict[str, Any] = {}
                if row["emoji"] is None and s.emoji:
                    fill["emoji"] = s.emoji
                if row["fmt"] is None:
                    fill["fmt"] = fmt_of(s)
                if not row["pack_file_id"]:
                    fill["pack_file_id"] = s.file_id
                if not row["pack_uid"] and row["pack_name"] == name:
                    fill["pack_uid"] = uid
                if row["missing_since"] is not None:
                    fill["missing_since"] = None
                if fill:
                    st.update_sticker(row["id"], **fill)
                    st.link_uids(row["id"], pack_uid=uid)
                    stats["updated"] += 1
                    self._changed(row["id"])
            # rows we believe are in this pack but Telegram no longer lists
            for r in st.db.execute(
                    "SELECT id, pack_uid FROM stickers WHERE pack_name=? AND status='active' "
                    "AND pack_uid<>'' AND missing_since IS NULL", (name,)).fetchall():
                if r["pack_uid"] not in listed:
                    st.update_sticker(r["id"], missing_since=st.now())
                    stats["missing"] += 1
                    self._changed(r["id"])
        self.enqueue_backfill()
        log.info("Catalogue import: %s", stats)
        return stats

    def enqueue_backfill(self) -> int:
        """One bulk-priority job per active row that has no archived file (idempotent via dedup)."""
        failed = set(self.store.get("backfill_failed", []))
        n = 0
        for r in self.store.db.execute(
                "SELECT id FROM stickers WHERE status='active' AND sha256 IS NULL AND archive IS NULL").fetchall():
            if r["id"] in failed:
                continue
            self.store.enqueue({"sticker_id": r["id"]}, priority=BULK, dedup=f"backfill:{r['id']}", op="backfill")
            n += 1
        if n:
            self.h.wake.set()
        return n

    # -- recording an add ---------------------------------------------------------
    def record_add(self, ctx, placed, file_id: str, pack_uid: str, revive_id: int | None = None) -> int:
        job = ctx.job
        emoji = "".join(ctx.emoji_list) or job.get("emoji")
        cols: dict[str, Any] = dict(
            emoji=emoji, fmt=ctx.fmt, set_name=ctx.source_set, set_title=ctx.source_title,
            adder_id=ctx.adder_id, adder_name=self.user_name(ctx.adder_id), caption=ctx.caption,
            origin=job.get("origin") or "hoover", similar_to=ctx.notes.get("similar_to"))
        if revive_id:
            self.store.update_sticker(
                revive_id, pack_name=placed.pack, pack_file_id=file_id, pack_uid=pack_uid,
                status=ACTIVE, removed_at=None, removed_by=None, removed_reason=None, missing_since=None,
                added_at=self.store.now(),
                **{k: v for k, v in cols.items() if v is not None})
            self.store.link_uids(revive_id, ctx.job["uid"], pack_uid or None)
            # the row now points at the NEW copy: a delete still pending for the old one must not run
            self.store.db.execute("DELETE FROM pending_deletes WHERE sticker_id=?", (revive_id,))
            rid = revive_id
        else:
            rid = self.store.record_sticker(job["uid"], placed.pack, file_id, pack_uid, **cols)
        self.recount(rid)
        return rid

    def repoint(self, uid: str, placed, file_id: str, pack_uid: str, fmt: str, emoji: str | None) -> int:
        """A rebuild copy moves the EXISTING row to its new pack (no duplicate row, no dangling pointer)."""
        row = self.store.sticker_for_uid(uid)
        if row is None:
            return self.store.record_sticker(uid, placed.pack, file_id, pack_uid, origin="rebuild",
                                             emoji=emoji, fmt=fmt, added_at=0)
        self.store.update_sticker(row["id"], pack_name=placed.pack, pack_file_id=file_id,
                                  pack_uid=pack_uid or row["pack_uid"], missing_since=None)
        self.store.link_uids(row["id"], pack_uid=pack_uid or None)
        self._changed(row["id"])
        return row["id"]

    def attach_file(self, row_id: int, sha: str, rel: str, fmt: str | None = None) -> None:
        cols: dict[str, Any] = {"sha256": sha, "archive": rel}
        row = self.store.sticker(row_id)
        if row and row["fmt"] is None and fmt:
            cols["fmt"] = fmt
        self.store.update_sticker(row_id, **cols)
        self._changed(row_id)

    # -- lasting removal ----------------------------------------------------------
    def mark_removed(self, row_id: int, by: str | None = None, reason: str | None = None) -> None:
        """Keep the row and its uids; the sticker will not be hoovered again until /steal or /restore."""
        row = self.store.sticker(row_id)
        if row is None:
            return
        self.store.update_sticker(row_id, status=REMOVED, removed_at=self.store.now(),
                                  removed_by=by, removed_reason=reason)
        # forget the dedup entries (v2.1 behaviour) - the block is the catalogue row, not `seen`
        self.store.unsee(row["pack_uid"], row["source_uid"])
        self._changed(row_id)

    def removed(self, limit: int = 30) -> list[sqlite3.Row]:
        return self.store.db.execute(
            "SELECT * FROM stickers WHERE status='removed' ORDER BY removed_at DESC, id DESC LIMIT ?",
            (limit,)).fetchall()

    def has_pending_delete(self, row_id: int) -> bool:
        return self.store.db.execute("SELECT 1 FROM pending_deletes WHERE sticker_id=?", (row_id,)).fetchone() is not None

    def restore_in_place(self, row_id: int) -> bool:
        """A removed row whose Telegram delete is still deferred: the sticker is STILL in its pack, so cancel the
        pending delete and make the row active again (no re-add, no duplicate). False when nothing was pending."""
        row = self.store.sticker(row_id)
        if row is None or row["status"] != REMOVED or not self.has_pending_delete(row_id):
            return False
        self.store.db.execute("DELETE FROM pending_deletes WHERE sticker_id=?", (row_id,))
        self.store.update_sticker(row_id, status=ACTIVE, removed_at=None, removed_by=None, removed_reason=None,
                                  missing_since=None)
        self.store.mark_seen(row["pack_uid"], row["source_uid"])
        self.recount(row_id)
        return True

    # -- convenience for features ---------------------------------------------------
    def update(self, row_id: int, **cols: Any) -> None:
        """Change catalogue columns (validated against store.CATALOGUE_COLS) and fire `changed` once.
        Features use this instead of store.update_sticker so the search index never goes stale."""
        self.store.update_sticker(row_id, **cols)
        self._changed(row_id)

    def by_uid(self, uid: str) -> sqlite3.Row | None:
        """The row a uid (source, pack, alias or copy) belongs to."""
        return self.store.sticker_for_uid(uid)

    def archive_path(self, row: Any) -> Path | None:
        """Absolute path of the archived file, or None when the row has none or the file is missing."""
        rel = row["archive"] if row is not None else None
        if not rel:
            return None
        p = self.h.archive.root / rel
        return p if p.is_file() else None

    def top(self, n: int = 120, min_uses: int = 1) -> list[sqlite3.Row]:
        """Active stickers by use_count desc, last_used desc, id."""
        return self.store.db.execute(
            "SELECT * FROM stickers WHERE status='active' AND use_count>=? "
            "ORDER BY use_count DESC, COALESCE(last_used,0) DESC, id LIMIT ?", (min_uses, n)).fetchall()

    def page(self, limit: int = 50, offset: int = 0, status: str = ACTIVE) -> list[sqlite3.Row]:
        """Rows in catalogue order (`ord`), newest last."""
        return self.store.db.execute(
            "SELECT * FROM stickers WHERE status=? ORDER BY ord, id LIMIT ? OFFSET ?",
            (status, limit, offset)).fetchall()

    # -- copies: secondary stickers of a row in kind packs (bestof, emoji ...) ---------
    def add_copy(self, sticker_id: int, kind: str, added: Any, pos: int | None = None) -> int:
        """Record a copy (`added` is what Hoover.add_to_kind / replace_in returned). One transaction: the copies
        row, the uid alias (so a member sending the copy counts as use of the original and is never hoovered as
        new) and the seen mark. `changed` fires once, after the commit."""
        with self.store.tx():
            cur = self.store.db.execute(
                "INSERT INTO copies(sticker_id,kind,pack_name,file_id,uid,pos,added_at) VALUES(?,?,?,?,?,?,?)",
                (sticker_id, kind, added.pack, added.file_id or "", added.file_unique_id or "", pos, self.store.now()))
            if added.file_unique_id:
                self.store.link_uids(sticker_id, aliases=[added.file_unique_id])
                self.store.mark_seen(added.file_unique_id)
        self.recount(sticker_id)   # fires `changed`; usage rows that already name this uid now count
        return cur.lastrowid

    def set_copy(self, copy_id: int, **cols: Any) -> None:
        """Update a copy after a replace / re-read (file_id, uid, pos, pack_name, missing_since)."""
        bad = set(cols) - {"file_id", "uid", "pos", "pack_name", "missing_since"}
        if bad:
            raise ValueError(f"unknown copy columns {sorted(bad)}")
        c = self.copy(copy_id)
        if c is None or not cols:
            return
        self.store.db.execute(f"UPDATE copies SET {','.join(f'{k}=?' for k in cols)} WHERE id=?", (*cols.values(), copy_id))
        if cols.get("uid"):
            self.store.link_uids(c["sticker_id"], aliases=[cols["uid"]])
            self.store.mark_seen(cols["uid"])
        self._changed(c["sticker_id"])

    def copy(self, copy_id: int) -> sqlite3.Row | None:
        return self.store.db.execute("SELECT * FROM copies WHERE id=?", (copy_id,)).fetchone()

    def copies(self, sticker_id: int, kind: str | None = None) -> list[sqlite3.Row]:
        q, a = "SELECT * FROM copies WHERE sticker_id=?", [sticker_id]
        if kind:
            q, a = q + " AND kind=?", a + [kind]
        return self.store.db.execute(q + " ORDER BY id", a).fetchall()

    def copies_in(self, pack: str) -> list[sqlite3.Row]:
        return self.store.db.execute("SELECT * FROM copies WHERE pack_name=? ORDER BY pos, id", (pack,)).fetchall()

    def drop_copy(self, copy_id: int) -> bool:
        """Forget a copy and queue the BULK `unlink` op that deletes it from its kind pack. Returns True when a
        delete was queued. A copy that is the SAME DOCUMENT as the main sticker (its uid equals the main
        pack_uid) is never deleted from Telegram (the delete could take the main one): the row goes, an alert is
        raised. The uid alias stays, so the copy still counts as the original and is not hoovered as new."""
        c = self.copy(copy_id)
        if c is None:
            return False
        main = self.store.sticker(c["sticker_id"])
        self.store.db.execute("DELETE FROM copies WHERE id=?", (copy_id,))
        self._changed(c["sticker_id"])
        if main is not None and c["uid"] and c["uid"] == main["pack_uid"]:
            log.warning("copy #%d of #%d is the same document as the main sticker: not deleting it from Telegram",
                        copy_id, c["sticker_id"])
            self.h.alert_soon("Copy not deleted", f"Copy #{copy_id} of sticker #{c['sticker_id']} in "
                              f"{c['pack_name']} is the same document as the main sticker; left on Telegram.",
                              key=f"copy-same-doc:{copy_id}")
            return False
        if not c["file_id"]:
            return False
        self.store.enqueue({"pack": c["pack_name"], "file_id": c["file_id"], "uid": c["uid"]}, priority=BULK,
                           dedup=f"unlink:{c['pack_name']}:{c['file_id']}", op="unlink")
        self.h.wake.set()
        return True

    # -- usage ---------------------------------------------------------------------
    def note_usage(self, chat_id: int, message_id: int, uid: str, user_id: int | None, ts: float) -> None:
        cur = self.store.db.execute(
            "INSERT OR IGNORE INTO usage(chat_id,message_id,uid,user_id,ts) VALUES(?,?,?,?,?)",
            (chat_id, message_id, uid, user_id, ts))
        if cur.rowcount:
            row = self.store.sticker_for_uid(uid)
            if row:
                self.recount(row["id"])

    def recount(self, row_id: int) -> None:
        r = self.store.db.execute(
            "SELECT COUNT(*) n, MAX(ts) last FROM usage WHERE uid IN "
            "(SELECT uid FROM sticker_uids WHERE sticker_id=?)", (row_id,)).fetchone()
        self.store.update_sticker(row_id, use_count=r["n"], last_used=r["last"])
        self._changed(row_id)
