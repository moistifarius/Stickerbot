"""/rebuild: consolidate the fragmented packs into fresh, full ones.

Safe by construction:
* the copy phase only ADDS (old packs are frozen, never touched);
* nothing is deleted until the owner confirms with `/rebuild delete yes`, and
  only after every sticker is copied and the new packs are re-read from Telegram;
* `/rebuild keep` retires the old packs (left on Telegram, never written to).
Deleting a pack removes it for everyone who installed it and kills its link.
"""
from __future__ import annotations

import html
import logging
import math
import time
from typing import Any

from .engine import Hoover

log = logging.getLogger("stickerbot")

STATE_KEY = "rebuild"


def _fmt(st: Any) -> str:
    return "animated" if st.is_animated else "video" if st.is_video else "static"


class Rebuilder:
    def __init__(self, hoover: Hoover):
        self.h = hoover
        self.store = hoover.store
        self.cfg = hoover.cfg

    # ----------------------------------------------------------------- state
    def state(self) -> dict | None:
        return self.store.get(STATE_KEY)

    def _set(self, st: dict | None) -> None:
        if st is None:
            self.store.delete(STATE_KEY)
        else:
            self.store.put(STATE_KEY, st)

    def _pending_jobs(self) -> int:
        return self.store.db.execute(
            "SELECT COUNT(*) FROM jobs WHERE payload LIKE '%\"rebuild\": true%'"
        ).fetchone()[0]

    # -------------------------------------------------------------- snapshot
    async def _snapshot(self) -> tuple[list[str], list[dict]]:
        """Read every active pack from Telegram, in pack order then position."""
        frozen = self.store.frozen_names()
        names = [r["name"] for r in self.store.packs() if r["name"] not in frozen]
        items: list[dict] = []
        seen: set[str] = set()
        for name in names:
            sset = await self.h.get_set(name)
            if sset is None:
                continue
            for pos, s in enumerate(sset.stickers):
                if s.file_unique_id in seen:
                    continue
                gone = self.store.sticker_for_uid(s.file_unique_id)
                if gone is not None and gone["status"] == "removed":
                    continue   # removed, Telegram delete still deferred: never copy it into a new pack
                seen.add(s.file_unique_id)
                items.append({"uid": s.file_unique_id, "file_id": s.file_id, "format": _fmt(s),
                              "emoji": s.emoji, "src": name, "pos": pos})
        return names, items

    # ------------------------------------------------------------------ plan
    async def plan(self) -> str:
        st = self.state()
        if st and st.get("state") in ("running", "copied"):
            return "A rebuild is already in progress. Use /rebuild status."
        names, items = await self._snapshot()
        n, limit = len(items), self.cfg.pack_limit
        if not n:
            return "No stickers found in our packs."
        targets = math.ceil(n / limit)
        rows = [r for r in self.store.packs() if r["name"] in names]
        lines = [f"• {html.escape(r['title'] or r['name'])}: {r['count']}" for r in rows]
        eta_min = max(1, round(n * 2 / 60))
        return (
            f"🧹 <b>Rebuild plan</b> (nothing has been changed)\n"
            f"Now: {len(names)} packs, {n} stickers\n" + "\n".join(lines) + "\n\n"
            f"After: {targets} new packs of up to {limit} (oldest stickers first), "
            f"in the same order as today.\n"
            f"Time: about {eta_min} min, longer if Telegram rate-limits adds "
            f"(waits of many minutes have been reported).\n\n"
            f"What happens: the old packs are FROZEN and every sticker is COPIED into the new packs. "
            f"Nothing is deleted. When the copy is done and checked I'll ask you what to do with the old packs:\n"
            f"• <code>/rebuild delete yes</code> deletes them. Deleting removes a pack for EVERYONE who "
            f"installed it and the old links stop working; friends must install the new packs.\n"
            f"• <code>/rebuild keep</code> leaves them on Telegram, retired (nothing new is added to them).\n\n"
            f"Start with <code>/rebuild start</code>."
        )

    # ----------------------------------------------------------------- start
    async def start(self, chat_id: int) -> str:
        st = self.state()
        if st and st.get("state") in ("running", "copied"):
            return "A rebuild is already in progress. Use /rebuild status."
        if self.store.queue_size():
            return f"The queue still has {self.store.queue_size()} jobs. Try again when it is empty."
        names, items = await self._snapshot()
        if not items:
            return "No stickers found in our packs."
        self.store.rb_clear()
        self.store.rb_add_items([(i["uid"], i["src"], i["pos"]) for i in items])
        self.store.freeze(*names)
        batch = self.h.start_batch(chat_id, "Rebuild", len(items))
        self._set({"state": "running", "old": names, "expected": len(items),
                   "started": time.time(), "chat": chat_id})
        for i in items:
            self.h.enqueue({"kind": "sticker", "file_id": i["file_id"], "uid": i["uid"],
                            "format": i["format"], "emoji": i["emoji"], "rebuild": True,
                            "batch": batch, "chat_id": None, "private": False, "origin": "rebuild"})
        log.info("Rebuild started: %d stickers from %d packs", len(items), len(names))
        return (f"🧹 Rebuild started: copying {len(items)} stickers from {len(names)} packs. "
                f"Old packs are frozen and untouched. I'll message you when the copy is done. "
                f"/rebuild status shows progress; /rebuild cancel stops it.")

    # ---------------------------------------------------------------- status
    def _refresh_state(self) -> dict | None:
        st = self.state()
        if st and st["state"] == "running":
            total, done = self.store.rb_counts()
            if self._pending_jobs() == 0 and total:
                st["state"] = "copied"
                st["copied"] = done
                self._set(st)
        return st

    def status(self) -> str:
        st = self._refresh_state()
        if not st:
            return "No rebuild in progress. /rebuild plan shows what it would do."
        total, done = self.store.rb_counts()
        s = st["state"]
        if s == "running":
            return f"🧹 Copying: {done}/{total} stickers, {self._pending_jobs()} jobs left."
        if s == "copied":
            miss = total - done
            tail = (f"⚠️ {miss} stickers were not copied (see /logs). Fix by /rebuild start again after "
                    f"/rebuild cancel, or keep the old packs.") if miss else \
                   ("All copied. Choose: <code>/rebuild delete yes</code> (deletes the old packs for "
                    "everyone, old links die) or <code>/rebuild keep</code>.")
            return f"🧹 Copy finished: {done}/{total}. {tail}"
        return f"Rebuild state: {s}."

    # ----------------------------------------------------------------- cancel
    def cancel(self) -> str:
        st = self.state()
        if not st or st["state"] not in ("running", "copied"):
            return "Nothing to cancel."
        dropped = self.store.cancel_rebuild_jobs()
        self.store.unfreeze(*st["old"])
        self.store.rb_clear()
        self._set(None)
        return (f"Rebuild cancelled: {dropped} queued copies dropped, old packs unfrozen. "
                f"Stickers already copied stay in the new packs (they are duplicates of the old ones).")

    # ------------------------------------------------------------------- keep
    def keep(self) -> str:
        st = self._refresh_state()
        if not st or st["state"] != "copied":
            return "Nothing to keep yet: the copy has not finished (see /rebuild status)."
        st["state"] = "kept"
        self._set(st)
        return "Old packs are retired: left on Telegram, never written to again. Done."

    # ----------------------------------------------------------------- delete
    async def delete(self, confirm: bool) -> str:
        st = self._refresh_state()
        if not st or st["state"] != "copied":
            return "Nothing to delete yet: the copy has not finished (see /rebuild status)."
        total, done = self.store.rb_counts()
        if done != total:
            return f"Not all stickers are copied ({done}/{total}). I won't delete anything."
        # verify against Telegram: new packs must hold at least everything copied
        frozen = self.store.frozen_names()
        new_total = 0
        for r in self.store.packs():
            if r["name"] in frozen:
                continue
            sset = await self.h.get_set(r["name"])
            new_total += len(sset.stickers) if sset else 0
        if new_total < total:
            return (f"Check failed: the new packs hold {new_total} stickers on Telegram but {total} were "
                    f"copied. I won't delete anything.")
        names = st["old"]
        marks = ",".join("?" * len(names))
        left = self.store.db.execute(
            f"SELECT COUNT(*) FROM stickers WHERE status='active' AND pack_name IN ({marks})", list(names)).fetchone()[0] \
            if names else 0
        if left:
            return (f"{left} active stickers still live in the old packs (not copied). "
                    f"I won't delete anything; /rebuild cancel and start again, or /rebuild keep.")
        if not confirm:
            return (f"✅ Verified: the new packs hold {new_total} stickers (copied {total}).\n"
                    f"This will DELETE {len(names)} old packs for everyone who installed them; their "
                    f"links stop working and the names cannot be reused.\n"
                    f"Type <code>/rebuild delete yes</code> to go ahead, or /rebuild keep.")
        deleted, failed = [], []
        for name in names:
            try:
                await self.h.tg(lambda n=name: self.h.bot.delete_sticker_set(name=n), f"delete {name}")
                deleted.append(name)
            except Exception as e:  # noqa: BLE001
                log.error("Could not delete %s: %s", name, e)
                failed.append(name)
        for name in deleted:
            self.store.drop_pack(name)
            self.store.db.execute("DELETE FROM pending_deletes WHERE pack_name=?", (name,))
        st["state"] = "deleted" if not failed else "copied"
        st["old"] = failed
        self._set(st)
        msg = f"🗑 Deleted {len(deleted)} old packs."
        if failed:
            msg += f" {len(failed)} failed (still frozen, see /logs); run /rebuild delete yes again."
        return msg
