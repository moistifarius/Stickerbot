"""/export: zip a pack (or all packs) from the on-disk archive and send it to the requester's DM.

Never reads Telegram for content: the zip is built from archive files only. Stickers with no archive file
are listed in manifest.json and never waited for. See docs/features/export.md.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any, Iterator

from aiogram.exceptions import (ClientDecodeError, TelegramAPIError, TelegramBadRequest, TelegramEntityTooLarge,
                                TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError, TelegramUnauthorizedError)
from aiogram.types import FSInputFile, Message

from ...engine import FAIL, OK, Defer
from ...errors import has, is_owner_unreachable
from ...keywords import split_emoji
from ...redact import redact
from . import plan, zipper
from .plan import Entry

log = logging.getLogger("stickerbot")

PRIORITY = 3                 # below every interactive job (adds are 0), above background work
BACKSTOP_SECONDS = 30.0      # outer limit on one upload, on top of the request timeout (tests shorten it)


# --------------------------------------------------------------------------- entries
def pack_entries(app: Any, pack_name: str) -> list[Entry]:
    """Every active sticker of the pack in export order, with its archive file resolved. Runs on the loop thread.
    A path that leaves ARCHIVE_DIR (or a file that cannot be stat-ed) is never read: it is `missing-file`."""
    store = app.store
    rows = store.db.execute(
        "SELECT * FROM stickers WHERE status='active' AND pack_name=? ORDER BY ord IS NULL, ord, id",
        (pack_name,)).fetchall()
    root = Path(app.cfg.archive_dir).resolve()
    failed = set(store.get("backfill_failed", []) or [])
    names = {r["id"]: r["name"] for r in store.db.execute("SELECT id, name FROM users")}
    out: list[Entry] = []
    for pos, row in enumerate(rows):
        path, size, why, arc = None, 0, None, None
        p = app.catalog.archive_path(row)
        if p is not None:
            try:
                rp = p.resolve()
                rp.relative_to(root)
                size = rp.stat().st_size
                path = str(rp)
                arc = plan.arcname(pack_name, pos + 1, row["id"], rp.suffix)
            except (OSError, ValueError):
                path, size, p = None, 0, None
        if path is None:
            why = ("failed" if row["id"] in failed else "pending") if not row["archive"] else "missing-file"
        adder = row["adder_name"] or (names.get(row["adder_id"]) if row["adder_id"] is not None else None) or None
        meta = plan.sticker_meta(
            id=row["id"], pack=pack_name, pos=pos, file=arc, why=why, fmt=row["fmt"],
            emoji=split_emoji(row["emoji"]), tags=[t for t in (row["tags"] or "").split(",") if t],
            set_name=row["set_name"], set_title=row["set_title"], added_at=store.known_added_at(row),
            added_by=adder, caption=row["caption"], origin=row["origin"], sha256=row["sha256"],
            size=size if path else None, dup_of=row["dup_of"], missing_in_pack=row["missing_since"] is not None)
        out.append(Entry(row["id"], pack_name, arc, path, size, why, meta, plan.meta_len_of(meta)))
    return out


def _walk(app: Any, packs: list[str], pi: int, oi: int) -> Iterator[tuple[int, int, Entry]]:
    """(pack index, entry index within the pack, entry) from the cursor on, reading packs lazily."""
    while pi < len(packs):
        for i, e in enumerate(pack_entries(app, packs[pi])):
            if i >= oi:
                yield pi, i, e
        pi, oi = pi + 1, 0


def select_part(app: Any, packs: list[str], pi: int, oi: int, limit: int) -> tuple[list[Entry], tuple[int, int], bool]:
    """The entries of the next part, the cursor after them, and whether the list is exhausted."""
    chosen: list[Entry] = []
    cost = n = 0
    end = (pi, oi)
    for epi, eoi, e in _walk(app, packs, pi, oi):
        if not plan.fits(cost, n, e, limit):
            return chosen, end, False
        chosen.append(e)
        cost += e.cost
        n += 1
        end = (epi, eoi + 1)
    return chosen, end, True


# --------------------------------------------------------------------------- setup
def setup(app: Any) -> None:
    cfg, store = app.cfg, app.store
    part_mb = cfg.env("EXPORT_PART_MB", 45.0, float)
    max_parts = max(1, cfg.env("EXPORT_MAX_PARTS", 10, int))
    send_timeout = max(0.01, cfg.env("EXPORT_SEND_TIMEOUT", 300.0, float))
    pause = max(0.0, cfg.env("EXPORT_PART_PAUSE", 3.0, float))
    base_limit = plan.part_limit(part_mb)
    work_root = Path(cfg.data_dir) / "work"

    def workdir(job: dict) -> Path:
        return work_root / f"export-{job['_id']}"

    def rm(job: dict) -> None:
        if job.get("_id") is not None:
            shutil.rmtree(workdir(job), ignore_errors=True)

    async def hint(msg: Message, text: str) -> None:
        if msg.chat.type == "private":
            await app.say_plain(msg.chat.id, text, reply_to=msg.message_id)
        else:
            await app.explain(msg, text)

    def find_pack(what: str, val: Any):
        rows = store.packs()
        if what == "newest":
            return rows[-1] if rows else None
        if what == "index":
            return next((r for r in rows if r["idx"] == val), None)
        low = str(val).casefold()
        return next((r for r in rows if r["name"] == val), None) or next(
            (r for r in rows if r["name"].casefold() == low), None)

    def active_count(pack: str) -> int:
        return store.db.execute("SELECT COUNT(*) FROM stickers WHERE status='active' AND pack_name=?",
                                (pack,)).fetchone()[0]

    # ------------------------------------------------------------------ command
    @app.command("export", "[number | name | all] zip a pack's sticker files and send them to your private chat",
                 "trusted")
    async def cmd_export(msg: Message, command) -> None:
        user = msg.from_user.id
        what, val = plan.parse_args(command.args)
        if what == "usage":
            await hint(msg, plan.T_USAGE)
            return
        pack = None
        if what == "all":
            if app.role_of(user) != "owner":
                await hint(msg, plan.T_ALL_OWNER)
                return
            if not store.packs():
                await hint(msg, plan.T_NO_PACKS)
                return
        else:
            if what == "newest" and not store.packs():
                await hint(msg, plan.T_NO_PACKS)
                return
            pack = find_pack(what, val)
            if pack is None:
                await hint(msg, plan.T_NO_SUCH_PACK)
                return
            if active_count(pack["name"]) == 0:
                await hint(msg, plan.T_EMPTY)
                return
        dedup = f"export:{user}"
        if store.db.execute("SELECT 1 FROM jobs WHERE dedup=?", (dedup,)).fetchone():
            await hint(msg, plan.T_BUSY)
            return
        payload = {"scope": "all" if what == "all" else "pack", "pack": pack["name"] if pack else None,
                   "user_id": user, "chat_id": msg.chat.id, "message_id": msg.message_id,
                   "private": msg.chat.type == "private"}
        app.enqueue("export", payload, dedup=dedup)
        await app.react(msg.chat.id, msg.message_id, "👀")

    # ------------------------------------------------------------------ the op
    def done(job: dict, outcome: str, detail: str) -> tuple[str, str]:
        rm(job)
        return outcome, detail

    def init(job: dict) -> tuple[str, str] | None:
        rows = store.packs()
        if job["scope"] == "pack":
            r = next((r for r in rows if r["name"] == job.get("pack")), None)
            if r is None:
                return FAIL, plan.E_NO_PACK
            packs, label, title = [r["name"]], r["name"], r["title"] or r["name"]
        else:
            packs = [r["name"] for r in rows]
            if not packs:
                return FAIL, plan.E_EMPTY
            label, title = f"{cfg.pack_basename}_all", "All packs"
        job["_state"]["export"] = {
            "packs": packs, "scope": job["scope"], "label": label, "title": title, "at": app.clock.now(),
            "phase": "plan", "pi": 0, "oi": 0, "limit": base_limit, "limit0": base_limit, "max_parts": max_parts,
            "halvings": 0,
            "plan": {"parts": 0, "open_cost": 0, "open_n": 0, "stickers": 0, "files": 0, "missing": 0, "bytes": 0},
            "sent": {"parts": 0, "files": 0, "missing": 0, "bytes": 0}, "cur": None,
            "tries": {"sends": 0, "noanswer": 0}, "unsure": False}
        app.save_job(job)
        return None

    async def run_export(job: dict) -> tuple[str, str]:
        if "export" not in job["_state"]:
            early = init(job)
            if early:
                return done(job, *early)
        x = job["_state"]["export"]
        if x["phase"] == "plan":
            return plan_step(job, x)
        return await send_step(job, x)

    def plan_step(job: dict, x: dict) -> tuple[str, str]:
        p, read = x["plan"], 0
        while x["pi"] < len(x["packs"]) and read < plan.PLAN_ROWS_PER_RUN:
            entries = pack_entries(app, x["packs"][x["pi"]])
            for e in entries:
                if not plan.fits(p["open_cost"], p["open_n"], e, x["limit"]):
                    p["parts"] += 1
                    p["open_cost"] = p["open_n"] = 0
                p["open_cost"] += e.cost
                p["open_n"] += 1
                p["stickers"] += 1
                if e.arcname:
                    p["files"] += 1
                    p["bytes"] += e.size
                else:
                    p["missing"] += 1
            read += len(entries)
            x["pi"] += 1
        app.save_job(job)
        if x["pi"] < len(x["packs"]):
            raise Defer(0)
        if p["open_n"] > 0:
            p["parts"] += 1
            p["open_cost"] = p["open_n"] = 0
        if p["stickers"] == 0:
            return done(job, FAIL, plan.E_EMPTY)
        if p["files"] == 0:
            return done(job, FAIL, plan.E_NOTHING)
        if p["parts"] > x["max_parts"]:
            return done(job, FAIL, plan.E_TOO_BIG)
        x["phase"], x["pi"], x["oi"] = "send", 0, 0
        app.save_job(job)
        raise Defer(0)

    def shrink(job: dict, x: dict) -> bool:
        x["halvings"] += 1
        if x["halvings"] > plan.MAX_HALVINGS:
            return False
        x["limit"] = max(plan.MIN_LIMIT_BYTES, x["limit"] // 2)
        (workdir(job) / "part.zip").unlink(missing_ok=True)
        x["cur"] = None
        x["tries"]["noanswer"] = 0
        app.save_job(job)
        return True

    async def too_large(job: dict, x: dict, size: int) -> tuple[str, str] | None:
        """A definite 'too large' answer (or a built file above HARD_MAX_BYTES). None: the part was halved."""
        await app.alert("Export part refused as too large",
                        f"Telegram refused an export part of {size // 1_048_576} MB as too large; "
                        "lower EXPORT_PART_MB", key="export-too-large")
        if shrink(job, x):
            return None
        return done(job, FAIL, plan.E_TOO_LARGE)

    async def send_step(job: dict, x: dict) -> tuple[str, str]:
        wd = workdir(job)
        wd.mkdir(parents=True, exist_ok=True)
        dest = wd / "part.zip"
        cur, tries, sent = x["cur"], x["tries"], x["sent"]
        if cur and cur["inflight"]:                       # S1: the last run ended without an answer
            tries["noanswer"] += 1
            x["unsure"] = True
            cur["inflight"] = False
            app.save_job(job)
        if tries["sends"] >= plan.MAX_SENDS:              # S2
            return done(job, FAIL, plan.E_UNCONFIRMED)
        if tries["noanswer"] >= 2 and not shrink(job, x):
            return done(job, FAIL, plan.E_UNCONFIRMED)
        cur = x["cur"]
        if cur and (not dest.is_file() or dest.stat().st_size != cur["bytes"]):   # S3
            cur = x["cur"] = None
        if cur is None:                                   # S4
            chosen, end, last = select_part(app, x["packs"], x["pi"], x["oi"], x["limit"])
            n = sent["parts"] + 1
            if not chosen:
                if sent["parts"]:
                    return done(job, OK, x["label"])      # everything left was removed meanwhile
                return done(job, FAIL, plan.E_EMPTY)
            titles = {r["name"]: (r["title"] or r["name"], r["idx"]) for r in store.packs()}
            seen: list[str] = []
            for e in chosen:
                if e.pack not in seen:
                    seen.append(e.pack)
            head = {"format": plan.FORMAT, "exported_at": plan.iso(x["at"]), "scope": x["scope"],
                    "label": x["label"], "part": n, "last": last,
                    "packs": [{"name": s, "title": titles.get(s, (s, None))[0], "index": titles.get(s, (s, None))[1]}
                              for s in seen]}
            files = [(e.sticker_id, e.arcname, e.path) for e in chosen if e.path]
            metas = [dict(e.meta) for e in chosen]
            size, skipped = await asyncio.to_thread(zipper.build, dest, files, head, metas, x["at"])
            if size > plan.HARD_MAX_BYTES:
                dest.unlink(missing_ok=True)
                res = await too_large(job, x, size)
                if res:
                    return res
                raise Defer(0)
            nfiles = len(files) - len(skipped)
            cur = x["cur"] = {"n": n, "name": plan.part_filename(x["label"], n, not (n == 1 and last)),
                              "bytes": size, "files": nfiles, "missing": len(chosen) - nfiles,
                              "end": list(end), "last": last, "inflight": False}
            app.save_job(job)
        # S5
        tries["sends"] += 1
        cur["inflight"] = True
        app.save_job(job)
        cap = plan.caption(x["title"], cur["n"], x["plan"]["parts"], cur["files"], cur["last"],
                           halvings=x["halvings"], total_files=sent["files"] + cur["files"],
                           total_missing=sent["missing"] + cur["missing"], resend=x["unsure"])
        try:
            await asyncio.wait_for(app.bot.send_document(
                chat_id=job["user_id"], document=FSInputFile(dest, filename=cur["name"]), caption=cap,
                disable_notification=True, request_timeout=send_timeout), timeout=send_timeout + BACKSTOP_SECONDS)
        except TelegramRetryAfter as e:                   # row 2: a 429; whether it was delivered is unverified
            cur["inflight"], x["unsure"] = False, True
            app.save_job(job)
            log.warning("export part %s: flood control, retry_after=%s", cur["n"], e.retry_after)
            raise Defer(float(e.retry_after) + 1) from e
        except TelegramForbiddenError:                    # row 4
            return done(job, FAIL, plan.E_DM_CLOSED)
        except TelegramEntityTooLarge:                    # row 5
            return await after_too_large(job, x, cur)
        except TelegramBadRequest as e:
            msg = str(e)
            if has(msg, "file is too big", "too big", "too large"):
                return await after_too_large(job, x, cur)
            if is_owner_unreachable(msg) or has(msg, "chat not found", "bot can't initiate"):
                return done(job, FAIL, plan.E_DM_CLOSED)
            log.warning("export refused: %s", redact(msg))
            return done(job, FAIL, plan.E_REFUSED)
        except TelegramUnauthorizedError as e:
            log.error("export: unauthorized: %s", redact(str(e)))
            return done(job, FAIL, plan.E_REFUSED)
        except (TelegramNetworkError, TelegramServerError, ClientDecodeError, asyncio.TimeoutError) as e:  # row 3
            tries["noanswer"] += 1
            cur["inflight"], x["unsure"] = False, True
            app.save_job(job)
            log.warning("export part %s: no usable answer (%s)", cur["n"], type(e).__name__)
            raise Defer(min(600.0, 15.0 * 2 ** (tries["sends"] - 1))) from e
        except TelegramAPIError as e:                     # any other refusal: nothing was sent
            log.warning("export refused: %s", redact(str(e)))
            return done(job, FAIL, plan.E_REFUSED)
        # S6: an answer. (Anything else, e.g. cancellation or a bug, leaves inflight=True for the next run.)
        sent["parts"] = cur["n"]
        sent["files"] += cur["files"]
        sent["missing"] += cur["missing"]
        sent["bytes"] += cur["bytes"]
        x["pi"], x["oi"] = cur["end"]
        last = cur["last"]
        x["cur"] = None
        x["tries"] = {"sends": 0, "noanswer": 0}
        x["unsure"] = False
        app.save_job(job)
        dest.unlink(missing_ok=True)
        if last:
            return done(job, OK, x["label"])
        raise Defer(pause)

    async def after_too_large(job: dict, x: dict, cur: dict) -> tuple[str, str]:
        cur["inflight"] = False
        x["tries"]["sends"] -= 1                          # a refusal is a definite answer, not a lost send
        res = await too_large(job, x, cur["bytes"])
        if res:
            return res
        raise Defer(0)

    app.op("export", run_export, PRIORITY)

    # ------------------------------------------------------------------ hooks
    async def on_outcome(job: dict, outcome: str, detail: str) -> None:
        if job.get("op") != "export":
            return
        rm(job)
        chat, mid = job.get("chat_id"), job.get("message_id")
        if outcome == OK:
            if chat and mid:
                await app.react(chat, mid, "👍")
            return
        if chat and mid:
            await app.react(chat, mid, "👎")
        code = detail if detail in plan.KNOWN_ERRORS else "internal"
        text = plan.failure_text(code, job.get("_state", {}).get("export"), app.hoover.bot_username or "")
        if job.get("private"):
            await app.say_plain(chat, text)
        else:
            await app.explain_job(job, chat, text)

    async def on_startup() -> None:
        await app.resolve("export-too-large")
        if work_root.is_dir():
            live = {str(r["id"]) for r in store.db.execute("SELECT id FROM jobs WHERE op='export'")}
            for d in work_root.glob("export-*"):
                if d.name[len("export-"):] not in live:
                    shutil.rmtree(d, ignore_errors=True)

    app.hooks.on("outcome", on_outcome)
    app.hooks.on("startup", on_startup)
