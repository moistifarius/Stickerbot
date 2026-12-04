"""Core ops on catalogue stickers, run by the one worker (so they are serialised with adds):

  remove  {sticker_id, by, reason}                    = Hoover.remove_row (copies, deferred last sticker, hook)
  restore {sticker_id, by}                            cancel a pending delete, or re-add from the archive (force)
  move    {sticker_id, by, to_pack}                   upload from the archive into an existing main pack
                                                      (look-first), then delete the old copy; never creates a pack
  retag   {sticker_id, by, emoji?, tags?, add_tags?, remove_tags?}   catalogue + Telegram emoji / keywords

`app.request(op, ids, by=..., ...)` queues one job per sticker as ONE batch; `app.batch_info(id)` reports it;
`app.cancel_batch(id)` stops the jobs that have not started (a grace delay + cancel is how "undo" works).
While a job is queued or running the row has `stickers.pending = <op>`.
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import BufferedInputFile, InputSticker

from . import errors
from .engine import DUP, FAIL, OK, SKIPPED, Permanent, is_full_error, is_missing_set_error
from .keywords import build_keywords, telegram_emoji_list

if TYPE_CHECKING:  # pragma: no cover
    from .app import App

log = logging.getLogger("stickerbot")

OPS = {"remove": "active", "restore": "removed", "move": "active", "retag": "active"}   # op -> required status
FNAME = {"static": "sticker.webp", "video": "sticker.webm", "animated": "sticker.tgs"}


class Unknown(ValueError):
    """Some ids are not catalogue stickers (or are in the wrong state for the op). `.ids` lists them."""

    def __init__(self, ids: list[int]):
        super().__init__(f"unknown or unsuitable stickers: {ids}")
        self.ids = ids


class Busy(ValueError):
    """Some stickers already have a queued request (`stickers.pending`). `.ids` lists them."""

    def __init__(self, ids: list[int]):
        super().__init__(f"already queued: {ids}")
        self.ids = ids


def parse_tags(raw: str | None) -> list[str]:
    return [t for t in (raw or "").split(",") if t]


class Requests:
    def __init__(self, app: "App"):
        self.app, self.h, self.store = app, app.hoover, app.store
        for op, fn in (("remove", self._remove), ("restore", self._restore), ("move", self._move),
                       ("retag", self._retag)):
            self.h.register_op(op, fn, 5, owner="core")
        self.h.hooks.on("outcome", self._outcome, owner="core")
        self.h.hooks.on("startup", self.sweep, owner="core")

    # ------------------------------------------------------------------ request
    def request(self, op: str, ids: list[int], *, by: str, args: dict | None = None, priority: int = 5,
                delay: float = 0) -> int:
        if op not in OPS:
            raise ValueError(f"unknown request op {op!r}")
        ids = list(dict.fromkeys(int(i) for i in ids))
        if not ids:
            raise ValueError("no stickers given")
        args = dict(args or {})
        st = self.store
        with st.tx():
            rows = {i: st.sticker(i) for i in ids}
            bad = [i for i, r in rows.items() if r is None or r["status"] != OPS[op]]
            if bad:
                raise Unknown(bad)
            busy = [i for i, r in rows.items() if r["pending"]
                    or st.db.execute("SELECT 1 FROM jobs WHERE dedup=?", (f"{op}:{i}",)).fetchone()]
            if busy:
                raise Busy(busy)
            self._check_args(op, rows, args)
            cur = st.db.execute('INSERT INTO batches(op,"by",total,created) VALUES(?,?,?,?)',
                                (op, by, len(ids), st.now()))
            batch = cur.lastrowid
            for i in ids:
                st.update_sticker(i, pending=op)
                st.enqueue({"sticker_id": i, "by": by, "batch": batch, **args}, priority=priority, dedup=f"{op}:{i}", op=op,
                           not_before=st.now() + delay if delay else 0, batch=batch)
        self.h.wake.set()
        return batch

    def _check_args(self, op: str, rows: dict, args: dict) -> None:
        if op == "move":
            tp = self.store.pack(args.get("to_pack") or "")
            if tp is None or tp["name"] in self.store.frozen_names():
                raise ValueError(f"unknown target pack {args.get('to_pack')!r}")
            moving = sum(1 for r in rows.values() if r["pack_name"] != tp["name"])
            if tp["full"] or tp["count"] + moving > self.app.cfg.pack_limit:
                raise ValueError(f"{tp['name']} has no room for {moving} stickers")
        elif op == "retag":
            if not any(k in args for k in ("emoji", "tags", "add_tags", "remove_tags")):
                raise ValueError("retag needs emoji, tags, add_tags or remove_tags")

    def batch_info(self, batch_id: int) -> dict | None:
        r = self.store.db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if r is None:
            return None
        done = r["ok"] + r["dup"] + r["failed"]
        return {"id": r["id"], "op": r["op"], "total": r["total"], "ok": r["ok"], "dup": r["dup"],
                "failed": r["failed"], "cancelled": r["cancelled"], "done": done,
                "errors": json.loads(r["errors"])[:20], "by": r["by"], "created": r["created"],
                "finished": r["finished"]}

    def cancel_batch(self, batch_id: int) -> int:
        """Drop the batch's jobs that never started (not the running one, not ones already retrying) and clear
        their `pending` marks. Returns how many were cancelled."""
        st = self.store
        with st.tx():
            jobs = st.db.execute("SELECT id, op, payload FROM jobs WHERE batch=? AND attempts=0 AND id IS NOT ?",
                                 (batch_id, self.h._running_job)).fetchall()
            for j in jobs:
                st.db.execute("DELETE FROM jobs WHERE id=?", (j["id"],))
                sid = json.loads(j["payload"]).get("sticker_id")
                st.db.execute("UPDATE stickers SET pending=NULL WHERE id=? AND pending=?", (sid, j["op"]))
            if jobs:
                st.db.execute("UPDATE batches SET cancelled=cancelled+? WHERE id=?", (len(jobs), batch_id))
            self._maybe_finish(batch_id)
        return len(jobs)

    def _maybe_finish(self, batch_id: int) -> None:
        self.store.db.execute(
            "UPDATE batches SET finished=? WHERE id=? AND finished IS NULL AND ok+dup+failed+cancelled>=total",
            (self.store.now(), batch_id))

    # ------------------------------------------------------------------ bookkeeping
    async def _outcome(self, job: dict, outcome: str, detail: str) -> None:
        op = job.get("op")
        if op not in OPS or job.get("sticker_id") is None:
            return
        st = self.store
        st.db.execute("UPDATE stickers SET pending=NULL WHERE id=? AND pending=?", (job["sticker_id"], op))
        b = job.get("batch")
        if b is None:
            return
        col = "ok" if outcome == OK else "failed" if outcome == FAIL else "dup"
        st.db.execute(f"UPDATE batches SET {col}={col}+1 WHERE id=?", (b,))
        if outcome == FAIL:
            r = st.db.execute("SELECT errors FROM batches WHERE id=?", (b,)).fetchone()
            errs = json.loads(r["errors"])
            if len(errs) < 20:
                errs.append(f"#{job['sticker_id']}: {detail[:200]}")
                st.db.execute("UPDATE batches SET errors=? WHERE id=?", (json.dumps(errs), b))
        self._maybe_finish(b)

    async def sweep(self) -> None:
        """At start-up: a `pending` mark with no queued job behind it (a lost outcome hook, a crash) is cleared."""
        st = self.store
        for r in st.db.execute("SELECT id, pending FROM stickers WHERE pending IS NOT NULL").fetchall():
            if not st.db.execute("SELECT 1 FROM jobs WHERE dedup=?", (f"{r['pending']}:{r['id']}",)).fetchone():
                st.db.execute("UPDATE stickers SET pending=NULL WHERE id=?", (r["id"],))

    # ------------------------------------------------------------------ handlers
    async def _remove(self, job: dict) -> tuple[str, str]:
        row = self.store.sticker(job["sticker_id"])
        if row is None:
            return SKIPPED, "no such sticker"
        if row["status"] != "active":
            return DUP, "already removed"
        pack, deferred = await self.h.remove_row(row["id"], job.get("by") or "owner", job.get("reason") or "manual")
        return OK, pack

    async def _restore(self, job: dict) -> tuple[str, str]:
        row = self.store.sticker(job["sticker_id"])
        if row is None:
            return SKIPPED, "no such sticker"
        if row["status"] != "removed":
            return DUP, "not removed"
        if self.h.catalog.restore_in_place(row["id"]):   # the delete never ran: just cancel it
            return OK, row["pack_name"]
        fmt = row["fmt"] or self.h.archive.format_of(row["archive"]) or "static"
        rjob = {"kind": "sticker", "file_id": row["pack_file_id"], "uid": row["source_uid"], "format": fmt,
                "emoji": row["emoji"], "force": True, "from_archive": row["archive"], "origin": "command",
                "user_id": None}
        outcome, detail = await self.h.process(rjob)
        return outcome, detail

    def keywords(self, row, emoji: str | None = None, tags: list[str] | None = None) -> list[str]:
        """Telegram-side keywords for a catalogue row (tags, emoji names, source pack words)."""
        kw = build_keywords(row["set_title"], row["set_name"], emoji if emoji is not None else row["emoji"],
                            row["caption"], None, tags=tags if tags is not None else parse_tags(row["tags"]))
        return kw.telegram

    async def _data(self, row) -> bytes:
        data = self.h.archive.read(row["archive"]) if row["archive"] else None
        if data is None:
            if not row["pack_file_id"]:
                raise Permanent("no archived file and no file id to copy from")
            data = await self.h._download(row["pack_file_id"])
        return data

    async def _move(self, job: dict) -> tuple[str, str]:
        sid, to = job["sticker_id"], job["to_pack"]
        row = self.store.sticker(sid)
        if row is None or row["status"] != "active":
            return SKIPPED, "no such active sticker"
        if row["pack_name"] == to:
            return DUP, "already there"
        tp = self.store.pack(to)
        if tp is None or tp["name"] in self.store.frozen_names():
            raise Permanent("target pack unknown or frozen (a move never creates a pack)")
        if tp["full"] or tp["count"] >= self.app.cfg.pack_limit:
            raise Permanent("target pack is full")
        state = job["_state"]
        if "new" not in state:
            data = await self._data(row)
            fmt = row["fmt"] or self.h.archive.format_of(row["archive"]) or "static"
            inp = InputSticker(sticker=BufferedInputFile(data, FNAME.get(fmt, "sticker.webp")), format=fmt,
                               emoji_list=telegram_emoji_list(row["emoji"], default=self.app.cfg.default_emoji),
                               keywords=self.keywords(row) or None)
            try:
                new = await self.h.add_into_pack(to, inp, "madd", f"move:{sid}")
            except TelegramBadRequest as e:
                if is_full_error(e.message):
                    self.store.mark_full(to)
                    raise Permanent("target pack is full") from e
                if is_missing_set_error(e.message):
                    self.store.drop_pack(to)
                    raise Permanent("target pack vanished") from e
                raise Permanent(e.message) from e
            except TelegramForbiddenError as e:
                raise Permanent(e.message) from e
            state["new"] = {"file_id": new[-1].file_id, "uid": new[-1].file_unique_id}
            self.h.save_job(job)
        n = state["new"]
        old = {"pack_name": row["pack_name"], "pack_uid": row["pack_uid"], "pack_file_id": row["pack_file_id"]}
        self.store.update_sticker(sid, pack_name=to, pack_file_id=n["file_id"], pack_uid=n["uid"])
        self.store.link_uids(sid, pack_uid=n["uid"])
        self.store.mark_seen(n["uid"])
        listing = self.store.get(f"listing:{to}", [])
        self.store.set_pack_count(to, len(listing) or tp["count"] + 1, self.app.cfg.pack_limit)
        self.h.hooks.changed(sid)
        try:   # the old copy; never delete a pack's last sticker, never fail the move over it
            sset = await self.h.get_set(old["pack_name"])
            if sset is not None:
                if len(sset.stickers) <= 1:
                    self.h._defer_delete(sid, old["pack_name"], old["pack_uid"], old["pack_file_id"])
                else:
                    await self.h._delete_from_listing(old, sset, uid=old["pack_uid"])
        except Exception as e:  # noqa: BLE001
            log.warning("move #%d: could not delete the old copy now (%s); queued", sid, e)
            self.h._defer_delete(sid, old["pack_name"], old["pack_uid"], old["pack_file_id"])
        return OK, to

    async def _retag(self, job: dict) -> tuple[str, str]:
        sid = job["sticker_id"]
        row = self.store.sticker(sid)
        if row is None or row["status"] != "active":
            return SKIPPED, "no such active sticker"
        cols: dict[str, Any] = {}
        emoji = row["emoji"]
        if job.get("emoji"):
            emoji = "".join(telegram_emoji_list(job["emoji"], default=self.app.cfg.default_emoji))
            cols["emoji"] = emoji
        tags = parse_tags(row["tags"])
        if "tags" in job:
            tags = [str(t).strip().lower() for t in job["tags"] or [] if str(t).strip()]
        tags = [t for t in tags + [str(t).strip().lower() for t in job.get("add_tags") or []] if t]
        tags = [t for t in dict.fromkeys(tags) if t not in {str(x).strip().lower() for x in job.get("remove_tags") or []}]
        cols["tags"] = ",".join(tags) or None
        self.h.catalog.update(sid, **cols)
        # Telegram side (idempotent edits): look the CURRENT file id up by uid, edits may change ids
        try:
            sset = await self.h.get_set(row["pack_name"])
            match = [s for s in (sset.stickers if sset else []) if s.file_unique_id == row["pack_uid"]]
            if match:
                fid = match[0].file_id
                if "emoji" in cols:
                    el = telegram_emoji_list(emoji, default=self.app.cfg.default_emoji)
                    await self.h.edit(lambda: self.h.bot.set_sticker_emoji_list(sticker=fid, emoji_list=el), "set emoji")
                    sset = await self.h.get_set(row["pack_name"])
                    match = [s for s in sset.stickers if s.file_unique_id == row["pack_uid"]] or match
                    fid = match[0].file_id
                kw = self.keywords(self.store.sticker(sid), emoji, tags)
                await self.h.edit(lambda: self.h.bot.set_sticker_keywords(sticker=fid, keywords=kw), "set keywords")
                if match[0].file_id != row["pack_file_id"]:
                    self.h.catalog.update(sid, pack_file_id=match[0].file_id)
        except TelegramBadRequest as e:
            if errors.is_not_modified(e.message):
                return OK, "unchanged on Telegram"
            raise Permanent(f"saved here; Telegram edit failed: {e.message}") from e
        return OK, "retagged"
