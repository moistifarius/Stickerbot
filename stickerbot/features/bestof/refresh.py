"""Best-of: the refresh op. Reads the ranking, compares it with the copies in the Best-of pack and makes
changes one at a time (replace a leaver by an entrant, add while there is room, drop a surplus leaver),
then puts the most used sticker at position 0. Only membership is managed: there is no full reorder, the
pack is never deleted, hand-added stickers are left alone.

All Telegram writes go through the foundation's look-first helpers (`add_to_kind`, `replace_in`), keyed by
job id + sticker id, so a retried job never adds twice. Progress is saved in the job state after each change.
"""
from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputSticker

from stickerbot import errors
from stickerbot.engine import BULK, Defer, Permanent
from stickerbot.keywords import build_keywords, telegram_emoji_list

from . import rank
from .rank import Add, Cand, Drop, Replace

log = logging.getLogger("stickerbot")

KIND = "bestof"
OP = "bestof_refresh"
CAP = 120                  # Telegram's limit of stickers per regular pack
TRIES = 2                  # failed copies of one entrant before it is skipped
SKIP_SECONDS = 7 * 86400
GRACE = 600                # a copy younger than this is never called "gone" (the listing may lag)
FNAME = {"static": "sticker.webp", "video": "sticker.webm", "animated": "sticker.tgs"}


@dataclass
class Settings:
    size: int = CAP
    min_uses: int = 2
    interval: float = 6 * 3600      # seconds between automatic refreshes (0 = never)
    max_changes: int = 10           # pack changes per run of the job
    pause: float = 300              # seconds between runs while changes are still due
    rebuild_after: float = 24 * 3600  # how long a vanished pack is waited for before a new one is built
    allow_same_document: bool = False


def load(cfg) -> Settings:
    e = cfg.env
    return Settings(
        size=min(CAP, max(1, e("BESTOF_SIZE", CAP, int))),
        min_uses=max(1, e("BESTOF_MIN_USES", 2, int)),
        interval=max(0.0, e("BESTOF_INTERVAL_HOURS", 6.0, float) * 3600),
        max_changes=max(1, e("BESTOF_MAX_CHANGES", 10, int)),
        pause=max(1.0, e("BESTOF_STEP_PAUSE_SECONDS", 300.0, float)),
        rebuild_after=max(0.0, e("BESTOF_REBUILD_AFTER_HOURS", 24.0, float) * 3600),
        allow_same_document=e("BESTOF_ALLOW_SAME_DOCUMENT", "0", str).strip().lower() in ("1", "true", "yes"),
    )


class Refresher:
    def __init__(self, app: Any, s: Settings):
        self.app, self.s = app, s
        self.store = app.store
        self.cat = app.catalog
        self.h = app.hoover
        self.kv = app.kv("bestof")

    # ------------------------------------------------------------------ reads
    def packs(self) -> list:
        return list(self.store.kind_packs(KIND))

    def members(self) -> list:
        """Live copies in live Best-of packs, oldest first, one per sticker."""
        out, seen = [], set()
        for kp in self.packs():
            for c in self.cat.copies_in(kp["name"]):
                if c["kind"] == KIND and c["missing_since"] is None and c["sticker_id"] not in seen:
                    seen.add(c["sticker_id"])
                    out.append(c)
        out.sort(key=lambda c: (c["added_at"], c["id"]))
        return out

    def orphans(self) -> list:
        """Copies whose pack is gone (the foundation marked them missing and forgot the pack)."""
        live = {kp["name"] for kp in self.packs()}
        return [r for r in self.store.db.execute(
            "SELECT * FROM copies WHERE kind=? AND missing_since IS NOT NULL", (KIND,)) if r["pack_name"] not in live]

    def skips(self) -> dict[int, float]:
        now = self.app.clock.now()
        raw = self.kv.get("skip", {}) or {}
        return {int(k): v for k, v in raw.items() if v > now}

    def candidates(self, member_ids: set[int]) -> list[Cand]:
        rows = self.cat.top(100000, min_uses=self.s.min_uses)
        return [Cand(r["id"], r["use_count"] or 0, r["last_used"] or 0, r["id"] in member_ids, bool(r["archive"]))
                for r in rows]

    def top_row(self):
        rows = self.cat.top(1, min_uses=self.s.min_uses)
        return rows[0] if rows else None

    # ------------------------------------------------------------------ the op
    async def refresh(self, job: dict) -> tuple[str, str]:
        st = job["_state"]
        if self.kv.get("paused") and not self.s.allow_same_document:
            return "skipped", "paused: a copy kept the original's sticker id"
        wait = await self.check_lost()
        if wait:
            return "skipped", wait
        await self.sync()
        mem = self.members()
        if "want" not in st:
            ids = {c["sticker_id"] for c in mem}
            st["want"] = rank.target(self.candidates(ids), self.s.size, self.s.min_uses)
            st.update(entered=0, left=0, tried={}, started=self.app.clock.now())
            if not st["want"] and not mem:
                return self.finish(st, "ok", "nothing is used often enough yet")
        want = st["want"]
        made, stop = 0, ""
        while made < self.s.max_changes:
            mem = self.members()
            ids = [c["sticker_id"] for c in mem]
            dead = [i for i in ids if (self.store.sticker(i) or {"status": "removed"})["status"] != "active"]
            skip = set(self.skips()) | {int(k) for k, n in st["tried"].items() if n >= TRIES}
            act = Drop(dead[0]) if dead else rank.next_action(want, ids, self.s.size, skip)
            if act is None:
                break
            res = await self.apply(act, job, mem)
            if res == "done":
                made += 1
                self.app.save_job(job)
            elif res != "retry":
                stop = res
                break
        ids = [c["sticker_id"] for c in self.members()]
        skip = set(self.skips())
        left = rank.pending(want, ids, self.s.size, skip)
        if left and made >= self.s.max_changes and not stop:
            raise Defer(self.s.pause)       # more changes are due: the next run continues from the saved state
        if not left and not stop:
            await self.front()
        await self.announce()
        return self.finish(st, "ok", stop or f"+{st['entered']} -{st['left']}")

    def finish(self, st: dict, outcome: str, detail: str) -> tuple[str, str]:
        now = self.app.clock.now()
        mem = self.members()
        ids = [c["sticker_id"] for c in mem]
        skipped = len(self.skips())
        left = rank.pending(st.get("want", []), ids, self.s.size, set(self.skips()))
        self.kv.put("refreshed_at", now)
        self.kv.put("last", {"at": now, "members": len(mem), "entered": st.get("entered", 0),
                             "left": st.get("left", 0), "pending": left, "skipped": skipped})
        return outcome, detail

    # ------------------------------------------------------------------ pack state
    async def check_lost(self) -> str:
        """A vanished pack is waited for (a read error may be a blip), then a new pack is built. Returns a
        reason to stop now, or ""."""
        gone = []
        for kp in self.packs():
            if await self.h.get_set(kp["name"]) is None:
                gone.append(kp["name"])
        orphans = self.orphans()
        if not gone and not orphans:
            self.kv.delete("lost")
            return ""
        now = self.app.clock.now()
        lost = self.kv.get("lost") or {}
        since = lost.get("since") or min([now] + [o["missing_since"] for o in orphans])
        name = lost.get("pack") or (gone[0] if gone else orphans[0]["pack_name"])
        self.kv.put("lost", {"pack": name, "since": since})
        if now - since < self.s.rebuild_after:
            return "the Best-of pack is unavailable; waiting before building a new one"
        for g in gone:
            self.store.drop_kind_pack(g)       # forgets it (name burned), its copies become missing
        for o in self.orphans():
            self.cat.drop_copy(o["id"])
        self.kv.delete("lost")
        self.kv.delete("announced")
        await self.app.alert("Best-of pack lost", f"Best-of pack {name} is gone on Telegram; a new one is being built",
                             key="bestof-pack-lost")
        return ""

    async def sync(self) -> None:
        """Make the copies' ids and positions match the live listing; forget copies that were deleted by hand."""
        now = self.app.clock.now()
        for kp in self.packs():
            sset = await self.h.get_set(kp["name"])
            if sset is None:
                continue
            stickers = list(sset.stickers)
            by_fid = {s.file_id: i for i, s in enumerate(stickers)}
            by_uid = {s.file_unique_id: i for i, s in enumerate(stickers)}
            unresolved = []
            copies = [c for c in self.cat.copies_in(kp["name"]) if c["kind"] == KIND and c["missing_since"] is None]
            for c in copies:
                i = by_fid.get(c["file_id"]) if c["file_id"] else None
                if i is None and c["uid"]:
                    i = by_uid.get(c["uid"])
                if i is not None:
                    s = stickers[i]
                    cols = {k: v for k, v in (("file_id", s.file_id), ("uid", s.file_unique_id), ("pos", i))
                            if c[k] != v}
                    if cols:
                        self.cat.set_copy(c["id"], **cols)
                elif not c["file_id"] and not c["uid"]:
                    unresolved.append(c)
                elif now - c["added_at"] > GRACE:
                    log.info("Best-of copy #%s was deleted from %s by hand; forgetting it", c["id"], kp["name"])
                    self.cat.set_copy(c["id"], missing_since=now)
                    self.cat.drop_copy(c["id"])
            if len(unresolved) == 1:
                claimed = {c["uid"] for c in copies if c["uid"]}
                free = [(i, s) for i, s in enumerate(stickers) if s.file_unique_id not in claimed]
                if len(free) == 1:
                    i, s = free[0]
                    self.cat.set_copy(unresolved[0]["id"], file_id=s.file_id, uid=s.file_unique_id, pos=i)
            self.store.set_kind_count(kp["name"], len(stickers), CAP)

    # ------------------------------------------------------------------ one change
    def _input(self, row) -> InputSticker:
        data = self.h.archive.read(row["archive"]) if row["archive"] else None
        if data is None:
            raise Permanent("the archived file is missing")
        fmt = row["fmt"] or self.h.archive.format_of(row["archive"]) or "static"
        kw = build_keywords(row["set_title"], row["set_name"], row["emoji"], row["caption"], None,
                            tags=[t for t in (row["tags"] or "").split(",") if t]).telegram
        return InputSticker(sticker=BufferedInputFile(data, FNAME.get(fmt, "sticker.webp")), format=fmt,
                            emoji_list=telegram_emoji_list(row["emoji"], default=self.app.cfg.default_emoji),
                            keywords=kw or None)

    async def apply(self, act, job: dict, mem: list) -> str:
        """Do one change. Returns done | retry (an entrant failed or a copy was found gone: look again) | a
        reason to stop this run."""
        st = job["_state"]
        by_sid = {c["sticker_id"]: c for c in mem}
        if isinstance(act, Drop):
            self.cat.drop_copy(by_sid[act.leaver]["id"])
            st["left"] += 1
            return "done"
        row = self.store.sticker(act.entrant)
        if row is None or row["status"] != "active" or not row["archive"]:
            st["tried"][str(act.entrant)] = TRIES        # not copyable now: skipped for this job
            return "retry"
        if isinstance(act, Add):
            kp = self.store.current_kind_pack(KIND, CAP)
            if kp is None and self.packs():
                return "the Best-of pack is full until pending deletes finish"
        key = f"bestof:{job['_id']}:{act.entrant}"
        old = by_sid.get(act.leaver) if isinstance(act, Replace) else None
        if old is not None and not old["file_id"]:
            return "waiting for Telegram's listing to show a copy"
        try:
            inp = self._input(row)
            if old is not None:
                added = await self.h.replace_in(old["pack_name"], old["file_id"], inp, key)
            else:
                added = await self.h.add_to_kind(KIND, inp, key)
        except (Permanent, TelegramBadRequest) as e:
            msg = getattr(e, "message", None) or str(e)
            if old is not None and errors.has(msg, "STICKER_INVALID", "sticker_invalid") and \
                    not errors.is_missing_set(msg):
                # the copy to replace is no longer in the pack: forget it, the next look adds instead
                self.cat.set_copy(old["id"], missing_since=self.app.clock.now())
                self.cat.drop_copy(old["id"])
                return "retry"
            n = st["tried"].get(str(act.entrant), 0) + 1
            st["tried"][str(act.entrant)] = n
            log.warning("Best-of: copy of sticker #%s failed (%s), try %s", act.entrant, str(msg)[:120], n)
            if n >= TRIES:
                skip = self.kv.get("skip", {}) or {}
                skip[str(act.entrant)] = self.app.clock.now() + SKIP_SECONDS
                self.kv.put("skip", skip)
                await self.app.alert("Best-of", f"Best-of: {len(self.skips())} sticker(s) could not be copied and "
                                     "are skipped for 7 days", key="bestof-skip")
            return "retry"
        pos = old["pos"] if old is not None else None
        self.cat.add_copy(row["id"], KIND, added, pos=pos)
        if old is not None:
            self.cat.drop_copy(old["id"])
            st["left"] += 1
        st["entered"] += 1
        uid = added.file_unique_id
        if uid and uid in (row["pack_uid"], row["source_uid"]) and not self.s.allow_same_document:
            self.kv.put("paused", "same-document")
            await self.app.alert(
                "Best-of paused", "Best-of is paused: Telegram kept the sticker id of a copy. "
                "Set BESTOF_ALLOW_SAME_DOCUMENT=1 to resume.", key="bestof-same-document")
            return "paused: a copy kept the original's sticker id"
        return "done"

    # ------------------------------------------------------------------ position 0 and the link
    async def front(self) -> None:
        """Put the most used sticker at position 0 (never reorder anything else)."""
        top = self.top_row()
        if top is None:
            return
        c = next((c for c in self.members() if c["sticker_id"] == top["id"]), None)
        if c is None or not c["file_id"]:
            return
        sset = await self.h.get_set(c["pack_name"])
        if sset is None or not sset.stickers:
            return
        first = self.cat.by_uid(sset.stickers[0].file_unique_id)
        if not rank.should_move_to_front(top["id"], top["use_count"] or 0, first["id"] if first else -1,
                                         (first["use_count"] or 0) if first else 0):
            return
        try:
            await self.h.edit(lambda: self.h.bot.set_sticker_position_in_set(sticker=c["file_id"], position=0),
                              "position in best-of")
        except TelegramBadRequest as e:      # cosmetic: never fail a refresh over it
            log.warning("Best-of: could not move the top sticker to position 0: %s", e.message)
            return
        await self.sync()       # an edit may give the sticker a new file id

    async def announce(self) -> None:
        """Post the pack link once per pack, as soon as it holds a copy."""
        mem = self.members()
        if not mem:
            return
        name = mem[0]["pack_name"]
        if self.kv.get("announced") == name:
            return
        text = f"Best-of pack: https://t.me/addstickers/{html.escape(name)}"
        gid = self.app.group_id()
        mid = await self.app.say(gid, text) if gid else await self.app.dm(self.app.cfg.owner_id, text)
        if mid is not None:
            self.kv.put("announced", name)
