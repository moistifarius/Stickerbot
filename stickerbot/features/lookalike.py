"""Look-alike dedup: the same picture posted again from another pack is not added twice.

  archived  -> sign every archived sticker (static: crop-box signature + 64 px thumbnail; video: three frames;
               .tgs: canonical drawing hash) and remember exact digests
  identify  -> compare the sticker about to be added: `same` (skip), `similar` (add, remember the link) or
               `blocked` (look-alike of a REMOVED sticker; wins over `same`). `/steal` overrides both
  startup / every -> back-process rows archived before this feature existed (bulk jobs, one per second)

Only a static look-alike that passes the pixel check may skip a sticker, and only with LOOKALIKE=auto.
Video look-alikes are flagged, never skipped. Every decision is logged with its numbers (/lookalikes).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from .. import lookalike_hash as lh
from ..hooks import Verdict

log = logging.getLogger("stickerbot")

DDL = """
CREATE TABLE IF NOT EXISTS lookalike_sig(
    sticker_id INTEGER NOT NULL, frame INTEGER NOT NULL, kind TEXT NOT NULL,
    dhash INTEGER NOT NULL, amask INTEGER NOT NULL, aspect REAL NOT NULL, thumb BLOB NOT NULL,
    PRIMARY KEY(sticker_id, frame));
CREATE INDEX IF NOT EXISTS lookalike_sig_kind ON lookalike_sig(kind, frame);
CREATE TABLE IF NOT EXISTS lookalike_done(
    sticker_id INTEGER PRIMARY KEY, kind TEXT, state TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS lookalike_exact(
    digest TEXT NOT NULL, sticker_id INTEGER NOT NULL, PRIMARY KEY(digest, sticker_id));
CREATE INDEX IF NOT EXISTS lookalike_exact_sticker ON lookalike_exact(sticker_id);
CREATE TABLE IF NOT EXISTS lookalike_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, uid TEXT, origin TEXT, mode TEXT NOT NULL,
    kind TEXT, verdict TEXT NOT NULL, row_id INTEGER, dhash INTEGER, amask INTEGER, block INTEGER, detail TEXT);
"""

MODES = ("auto", "flag", "off")
SKIP_REACTION = "🤔"       # a look-alike (not an exact duplicate) was skipped
BACKFILL_PRIORITY = 9      # bulk: paced to one per second, interactive jobs first
OP = "lookalike-sign"


@dataclass
class Match:
    row_id: int
    removed: bool
    level: str                 # exact | tgs | static | video
    block: int | None = None
    dh: int | None = None
    am: int | None = None
    same: bool = False         # the evidence alone would justify a skip (before the mode is applied)


def _mode(cfg) -> str:
    raw = str(cfg.env("LOOKALIKE", "auto", str)).strip().lower()
    if raw in MODES:
        return raw
    log.error("LOOKALIKE=%r is not auto|flag|off; using flag (never skips)", raw)
    return "flag"


def sign(data: bytes, fmt: str, t: lh.Thresholds = lh.T) -> dict:
    """Pure and thread-safe: everything we store for one file. Raises lh.BadMedia."""
    digests = ["raw:" + lh.raw_digest(data)]
    if fmt == "animated":
        digests.append("tgs:" + lh.tgs_canonical_hash(data, t))
        return {"kind": "animated", "sigs": [], "digests": digests}
    if fmt == "video":
        return {"kind": "video", "sigs": lh.video_signatures(data, t), "digests": digests}
    return {"kind": "static", "sigs": [lh.static_signature(data, t)], "digests": digests}


def decide(matches: list[Match], mode: str, force: bool) -> tuple[str | None, Match | None]:
    """(verdict kind, the match it is about) from the evidence. Pure.

    Exact byte copies skip in every mode. Perceptual and canonical-tgs matches skip only in `auto`; in `flag` they
    become `similar`. Video never skips. A removed sticker's strong match is `blocked` and wins over an active one.
    `force` (/steal) overrides blocked and same: the sticker is added and only linked as similar."""
    def strong(m: Match) -> bool:
        if m.level == "exact":
            return True
        if m.level in ("static", "tgs"):
            return m.same and mode == "auto"
        return False

    removed = [m for m in matches if m.removed and strong(m)]
    active = [m for m in matches if not m.removed]
    strong_active = [m for m in active if strong(m)]
    if removed and not force:
        return "blocked", min(removed, key=lambda m: (m.block if m.block is not None else -1, m.row_id))
    if strong_active and not force:
        return "same", min(strong_active, key=lambda m: (m.block if m.block is not None else -1, m.row_id))
    weak = [m for m in active if m.level in ("static", "video", "tgs", "exact") and (m.same or m.level == "static")]
    if weak:
        return "similar", min(weak, key=lambda m: (m.block if m.block is not None else 255, m.row_id))
    return None, None


def setup(app) -> None:
    mode = _mode(app.cfg)
    store, T = app.store, lh.T
    batch = max(0, int(app.cfg.env("LOOKALIKE_BACKFILL", 100, int)))
    keep = max(100, int(app.cfg.env("LOOKALIKE_LOG_KEEP", 2000, int)))
    app.ensure(DDL)
    db = store.db

    # ---------------------------------------------------------------- storage
    def save(row_id: int, res: dict | None, kind: str | None = None) -> None:
        """Replace everything stored for a sticker (res None = could not be signed)."""
        with store.tx():
            db.execute("DELETE FROM lookalike_sig WHERE sticker_id=?", (row_id,))
            db.execute("DELETE FROM lookalike_exact WHERE sticker_id=?", (row_id,))
            if res is not None:
                for i, s in enumerate(res["sigs"]):
                    db.execute("INSERT INTO lookalike_sig VALUES(?,?,?,?,?,?,?)",
                               (row_id, i, res["kind"], lh.to_sql_int(s.dhash), lh.to_sql_int(s.amask), s.aspect,
                                lh.pack_thumb(s.thumb)))
                for dg in res["digests"]:
                    db.execute("INSERT OR IGNORE INTO lookalike_exact VALUES(?,?)", (dg, row_id))
            db.execute("INSERT OR REPLACE INTO lookalike_done VALUES(?,?,?,?)",
                       (row_id, res["kind"] if res else kind, "ok" if res else "bad", app.now()))

    def load(row_id: int, frame: int) -> lh.Sig | None:
        r = db.execute("SELECT dhash,amask,aspect,thumb FROM lookalike_sig WHERE sticker_id=? AND frame=?",
                       (row_id, frame)).fetchone()
        if r is None:
            return None
        try:
            return lh.Sig(lh.from_sql_int(r["dhash"]), lh.from_sql_int(r["amask"]), r["aspect"],
                          lh.unpack_thumb(r["thumb"]))
        except Exception:  # noqa: BLE001 - a damaged stored thumbnail is skipped, not fatal
            log.warning("lookalike: stored thumbnail of #%s is damaged", row_id)
            return None

    def log_decision(ctx, verdict: str, m: Match | None, kind: str, detail: str) -> None:
        db.execute("INSERT INTO lookalike_log(ts,uid,origin,mode,kind,verdict,row_id,dhash,amask,block,detail) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (app.now(), ctx.job.get("uid"), ctx.job.get("origin"), mode, kind, verdict,
                    m.row_id if m else None, m.dh if m else None, m.am if m else None,
                    m.block if m else None, detail[:200]))
        db.execute("DELETE FROM lookalike_log WHERE id <= (SELECT MAX(id) FROM lookalike_log) - ?", (keep,))

    # ---------------------------------------------------------------- matching
    def find(res: dict, own_row: int | None = None) -> list[Match]:
        out: dict[tuple[int, str], Match] = {}
        for dg in res["digests"]:
            for r in db.execute("SELECT e.sticker_id id, s.status st FROM lookalike_exact e "
                                "JOIN stickers s ON s.id=e.sticker_id WHERE e.digest=?", (dg,)):
                if r["id"] != own_row:
                    level = "tgs" if dg.startswith("tgs:") else "exact"
                    out[(r["id"], level)] = Match(r["id"], r["st"] == "removed", level, 0, 0, 0, True)
        sigs = res["sigs"]
        if res["kind"] == "static" and sigs:
            a = sigs[0]
            for r in db.execute("SELECT g.sticker_id id, g.dhash, g.amask, g.aspect, s.status st FROM lookalike_sig g "
                                "JOIN stickers s ON s.id=g.sticker_id WHERE g.kind='static' AND g.frame=0"):
                if r["id"] == own_row:
                    continue
                b = lh.Sig(lh.from_sql_int(r["dhash"]), lh.from_sql_int(r["amask"]), r["aspect"], b"")
                if not lh.is_candidate(a, b, T):
                    continue
                other = load(r["id"], 0)
                if other is None:
                    continue
                c = lh.compare(a, other, T)
                out[(r["id"], "static")] = Match(r["id"], r["st"] == "removed", "static", c.block,
                                                 lh.hamming(a.dhash, other.dhash), lh.hamming(a.amask, other.amask),
                                                 c.same)
        elif res["kind"] == "video" and len(sigs) == 3:
            for r in db.execute("SELECT g.sticker_id id, s.status st FROM lookalike_sig g "
                                "JOIN stickers s ON s.id=g.sticker_id WHERE g.kind='video' AND g.frame=0"):
                if r["id"] == own_row:
                    continue
                other = [load(r["id"], i) for i in range(3)]
                if None in other:
                    continue
                same, worst = lh.video_compare(sigs, other, T)
                if worst is not None and same:   # video: only a full match is worth flagging
                    out[(r["id"], "video")] = Match(r["id"], r["st"] == "removed", "video", worst,
                                                    lh.hamming(sigs[0].dhash, other[0].dhash),
                                                    lh.hamming(sigs[0].amask, other[0].amask), True)
        return list(out.values())

    # ---------------------------------------------------------------- hooks
    async def identify(ctx):
        if mode == "off" or ctx.data is None:
            return None
        if ctx.kind == "media" and ctx.fmt != "static":
            return None            # a phone video is not a sticker yet: nothing to compare
        try:
            res = await asyncio.to_thread(sign, ctx.data, ctx.fmt, T)
        except lh.BadMedia as e:
            log.info("lookalike: cannot sign %s (%s); adding without a check", ctx.job.get("uid"), e)
            return None
        matches = find(res)
        if not matches:
            return None
        kind, m = decide(matches, mode, ctx.force)
        near = [x for x in matches if x.level == "static"]
        if kind is None:
            best = min(near, key=lambda x: x.block if x.block is not None else 255, default=None)
            log_decision(ctx, "none", best, res["kind"], "candidate only" if best else "")
            return None
        ev = {"exact": "same file", "tgs": "same drawing", "static": "look-alike", "video": "look-alike (video)"}[m.level]
        shown = f"{ev} of #{m.row_id}" + (f" (block {m.block})" if m.block and m.level in ("static", "video") else "")
        if kind == "blocked":
            detail = f"{ev} of #{m.row_id}, which was removed earlier (use /steal to bring it back)"
            log_decision(ctx, "blocked", m, res["kind"], detail)
            return Verdict("blocked", m.row_id, detail)
        if kind == "same":
            ctx.job["_lookalike"] = "same" if m.level == "exact" else "skip"
            log_decision(ctx, "same", m, res["kind"], shown)
            return Verdict("same", m.row_id, shown)
        flagged = ("flagged (video)" if m.level == "video" else
                   "flagged (would skip in auto)" if mode == "flag" and m.same else "similar")
        log_decision(ctx, "similar", m, res["kind"], f"{shown}; {flagged}")
        return Verdict("similar", m.row_id, shown)

    async def archived(row, data) -> None:
        if mode == "off" or data is None:
            return
        fmt = row["fmt"] or "static"
        try:
            res = await asyncio.to_thread(sign, data, fmt, T)
        except lh.BadMedia as e:
            log.info("lookalike: #%s cannot be signed (%s)", row["id"], e)
            save(row["id"], None, fmt)
            return
        save(row["id"], res)

    async def outcome(job, out, detail) -> None:
        """A skipped look-alike gets its own reaction (the engine's 👌 means exact duplicate)."""
        if out == "dup" and job.get("_lookalike") == "skip" and job.get("chat_id") and job.get("message_id"):
            await app.react(job["chat_id"], job["message_id"], SKIP_REACTION)

    app.hooks.on("identify", identify, order=10, owner="lookalike")
    app.hooks.on("archived", archived, owner="lookalike")
    app.hooks.on("outcome", outcome, owner="lookalike")

    # ---------------------------------------------------------------- back-processing
    async def sign_op(payload: dict) -> tuple[str, str]:
        rid = int(payload["sticker_id"])
        if mode == "off":
            return "skipped", "LOOKALIKE=off"
        row = store.sticker(rid)
        if row is None:
            return "skipped", "no such sticker"
        if db.execute("SELECT 1 FROM lookalike_done WHERE sticker_id=? AND state!='missing'", (rid,)).fetchone():
            return "dup", "already signed"
        path = app.catalog.archive_path(row)
        if path is None:                      # remember the miss so scan() backs off instead of re-picking it forever
            db.execute("INSERT OR REPLACE INTO lookalike_done VALUES(?,?,?,?)", (rid, row["fmt"], "missing", app.now()))
            return "skipped", "no archived file yet"
        data = await asyncio.to_thread(path.read_bytes)
        fmt = row["fmt"] or app.hoover.archive.format_of(row["archive"]) or "static"
        try:
            res = await asyncio.to_thread(sign, data, fmt, T)
        except lh.BadMedia as e:
            save(rid, None, fmt)
            return "ok", f"unreadable ({e})"
        save(rid, res)
        return "ok", res["kind"]

    app.op(OP, sign_op, priority=BACKFILL_PRIORITY)

    SETTLED = ("id NOT IN (SELECT sticker_id FROM lookalike_done WHERE state!='missing' "
               "OR ts > ?)")
    MISSING_BACKOFF = 86400

    def pending() -> int:
        return db.execute("SELECT COUNT(*) n FROM stickers WHERE archive IS NOT NULL AND " + SETTLED,
                          (app.now() - MISSING_BACKOFF,)).fetchone()["n"]

    async def scan() -> None:
        if mode == "off" or batch <= 0:
            return
        for r in db.execute("SELECT id FROM stickers WHERE archive IS NOT NULL AND " + SETTLED + " ORDER BY id LIMIT ?",
                            (app.now() - MISSING_BACKOFF, batch)).fetchall():
            app.enqueue(OP, {"sticker_id": r["id"]}, priority=BACKFILL_PRIORITY, dedup=f"lookalike:{r['id']}")

    app.hooks.on("startup", scan, owner="lookalike")
    app.every(600, scan, "lookalike-scan")

    # ---------------------------------------------------------------- owner view
    def counts() -> dict[str, int]:
        return {r["verdict"]: r["n"] for r in db.execute("SELECT verdict, COUNT(*) n FROM lookalike_log GROUP BY verdict")}

    def status() -> str:
        c = counts()
        signed = db.execute("SELECT COUNT(*) n FROM lookalike_done WHERE state='ok'").fetchone()["n"]
        return (f"look-alike: {mode}, {signed} signed, {pending()} waiting; "
                f"skipped {c.get('same', 0)}, blocked {c.get('blocked', 0)}, similar {c.get('similar', 0)}")

    app.status(status)

    @app.command("lookalikes", "Show the look-alike mode and the latest decisions", "owner")
    async def lookalikes(msg) -> None:
        lines = [status(), ""]
        rows = db.execute("SELECT * FROM lookalike_log ORDER BY id DESC LIMIT 10").fetchall()
        for r in rows:
            nums = " ".join(f"{k}={r[k]}" for k in ("dhash", "amask", "block") if r[k] is not None)
            when = time.strftime("%m-%d %H:%M", time.gmtime(r["ts"]))
            lines.append(f"{when} {r['verdict']} #{r['row_id'] or '-'} {nums} {r['detail'] or ''}".strip())
        if not rows:
            lines.append("No decisions yet.")
        await app.respond(msg, "\n".join(lines))
