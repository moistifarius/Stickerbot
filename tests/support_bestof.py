"""Helpers for the Best-of tests: seed stickers, give them uses, run the refresh job, read the pack."""
import itertools

import helpers as hp
from helpers import GROUP, RANDO, H

OP = "bestof_refresh"
_mid = itertools.count(900_000)


def make(tmp_path, group=hp.GROUP, **env):
    """An app with only the bestof feature loaded; `env` are BESTOF_* settings."""
    cfg = {"environ": {k: str(v) for k, v in env.items()}}
    return H(tmp_path, group=group, features=["bestof"], **cfg)


async def seed(t, *uids):
    """Hoover stickers `uids` (each counts as one use) and let the worker archive them."""
    for u in uids:
        n = sum(ord(ch) * (k + 1) for k, ch in enumerate(u))
        t.fake.files["F" + u] = hp.webp_bytes((n * 37 % 256, n * 91 % 256, n * 13 % 256))
        await t.send(t.msg(user=RANDO, **t.sticker(u, emoji="😂")))
    await t.drain(advance=True)


def use(t, uid, n):
    """n more uses of a sticker in the group (distinct messages)."""
    for _ in range(n):
        t.app.catalog.note_usage(GROUP, next(_mid), uid, RANDO, t.clock.now())
        t.clock.advance(1)


def sid(t, uid):
    return t.store.sticker_for_uid(uid)["id"]


async def refresh(t, rounds=60):
    """Queue a refresh like the timer does and run the queue (and its deferred follow-ups) dry."""
    t.app._every  # noqa: B018  (the timer function is registered; the tick is called by hand)
    await t.app.run_task_once("bestof-refresh")
    for _ in range(rounds):
        t.clock.advance(2)
        await t.drain(advance=True)
        if not t.store.db.execute("SELECT 1 FROM jobs WHERE op IN (?, 'unlink')", (OP,)).fetchone():
            return
    raise AssertionError("refresh did not finish")


def pack_uids(t, name="best_1_by_hooverbot"):
    return [s.file_unique_id for s in t.fake.sets[name]["stickers"]]


def members(t):
    """sticker ids that have a live Best-of copy"""
    rows = t.store.db.execute("SELECT sticker_id FROM copies WHERE kind='bestof' AND missing_since IS NULL").fetchall()
    return {r["sticker_id"] for r in rows}


def calls(t, what):
    return [c for c in t.fake.calls if c[0] == what]


def best_writes(t):
    """add / create calls that went to a Best-of pack"""
    return [c for c in t.fake.calls if c[0] in ("add", "create") and c[1].startswith("best_")]
