"""The hoover: takes jobs off the persistent queue and puts stickers into packs.

Design notes
* Telegram is the source of truth for pack contents; local counts are refreshed
  from get_sticker_set after every add.
* Sticker sets may mix static/animated/video stickers (format is per sticker),
  up to `pack_limit` (120) stickers per set.
* One worker, strictly sequential: no races over "which pack is current".
* Flood control (RetryAfter) is waited out, network errors back off, and the job
  stays in SQLite until it has a definite outcome, so restarts lose nothing.
* Look-first: add/create are NEVER blindly resent after a network error/5xx/timeout (the request may
  have been applied). The pack is re-read first and the request is resent only if there is no trace of
  it. Edits (keywords, emoji, title, thumbnail, position) are idempotent and simply retried (`tg`).
* Jobs are rows with an `op`: "add" (a sticker, handled by `process`) or any op a feature registered
  with `Hoover.register_op` (payload -> (outcome, detail)). Background work (priority >= BULK) is paced.
"""
from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import BufferedInputFile, InputSticker, ReactionTypeEmoji, ReplyParameters

from . import errors, media
from .archive import Archive, sha256_of
from .catalog import Catalog, fmt_of
from .clock import Clock
from .config import Config
from .hooks import Ctx, Hooks
from .keywords import telegram_emoji_list
from .redact import redact
from .store import BULK, Store

log = logging.getLogger("stickerbot")

TROLLS = [
    "Yo <a href='tg://user?id={luke}'>Luke</a>, another one for you. 10‑second job, remember?",
    "Adding stickers so Luke doesn't have to. Classic.",
    "<a href='tg://user?id={luke}'>Luke</a> could've done this in his sleep by now 😂",
    "Luke, buddy, this is what procrastination looks like in JSON.",
]

OK, DUP, FAIL, BLOCKED, SKIPPED = "ok", "dup", "fail", "blocked", "skipped"
REACTIONS = {OK: "👍", DUP: "👌", FAIL: "👎", BLOCKED: "🙈"}
OUTCOMES = (OK, DUP, FAIL, BLOCKED, SKIPPED)

MAX_FILE_BYTES = 20 * 1024 * 1024  # Bot API download limit
BULK_PACE = 1.0                    # seconds between background jobs (backfill)
OWNER_RETRY = 300                  # seconds between retries while the owner has not pressed Start


class Transient(Exception):
    """Temporary failure (network / Telegram 5xx); retry the job later."""


class OwnerUnreachable(Transient):
    """The owner never pressed Start (or blocked the bot): jobs stay queued and retry slowly."""


class Permanent(Exception):
    """This job can never succeed; report and drop it."""


class Ambiguous(Exception):
    """A mutation got no answer: it may or may not have been applied."""


# kept as thin wrappers: the matching lives in errors.py
_has = errors.has
is_full_error = errors.is_full
is_missing_set_error = errors.is_missing_set
is_file_error = errors.is_file_error
is_emoji_error = errors.is_emoji_error


def clean(txt: str) -> str:
    """Letters/digits/single underscores, starting with a letter."""
    s = re.sub(r"[^a-z0-9_]", "", txt.lower())
    s = re.sub(r"_+", "_", s).strip("_")
    if not s or not s[0].isalpha():
        s = "s" + s
    return s


def pack_name(base: str, index: int, bot_username: str) -> str:
    """'{base}_{index}_by_{bot}', truncating the base (never the required suffix)."""
    suffix = f"_{index}_by_{bot_username.lower()}"
    head = clean(base)[: max(1, 64 - len(suffix))].rstrip("_") or "s"
    return f"{head}{suffix}"


def emoji_from_caption(caption: str | None) -> str | None:
    """If a caption starts with an emoji-ish token, use it as the sticker emoji."""
    if not caption:
        return None
    tok = caption.strip().split()[0] if caption.strip() else ""
    if tok and len(tok) <= 16 and not re.search(r"[A-Za-z0-9/@#]", tok):
        return tok
    return None


@dataclass
class Placed:
    pack: str
    created: bool
    count: int


OpHandler = Callable[[dict], Awaitable[tuple[str, str]]]


class Hoover:
    def __init__(self, bot: Any, cfg: Config, store: Store, sleep: Callable[[float], Awaitable] = asyncio.sleep,
                 hooks: Hooks | None = None, clock: Clock | None = None):
        self.bot = bot
        self.cfg = cfg
        self.store = store
        if clock is not None:
            store.clock = clock
        self.sleep = sleep
        self.hooks = hooks or Hooks()
        self.wake = asyncio.Event()
        self.bot_username = ""
        self.stats = {"ok": 0, "dup": 0, "fail": 0, "blocked": 0, "skipped": 0,
                      "bg_ok": 0, "bg_fail": 0, "flood_waits": 0, "last_error": ""}
        self.started = self.now()
        self.archive = Archive(cfg.archive_dir)
        self.catalog = Catalog(self)
        self.ops: dict[str, tuple[OpHandler, int]] = {}
        self.register_op("backfill", self._op_backfill, BULK)
        self._bulk_after = 0.0
        self._unsure_packs: set[str] = set()   # packs whose last post-add listing could not identify our sticker
        # injection points the App replaces (silent sends, validated reactions, noise rule)
        self.guards: list[Callable[[dict, Any], Awaitable[str | None]]] = []
        self.react_fn: Callable[..., Awaitable] | None = None
        self.say_fn: Callable[..., Awaitable] | None = None
        self.explain_fn: Callable[..., Awaitable] | None = None
        self.alert_fn: Callable[..., Awaitable] | None = None

    def now(self) -> float:
        return self.store.now()

    # ------------------------------------------------------------------ calls
    async def tg(self, make: Callable[[], Awaitable], what: str = "call", *, retry_net: bool = True) -> Any:
        """Run a Telegram call, waiting out flood control.

        retry_net=True (default; reads and idempotent edits): network errors / 5xx / timeouts are
        retried with backoff. retry_net=False (add/create): such an error raises Ambiguous instead,
        because the request may have been applied; the caller looks before it resends.
        """
        net_tries = 0
        flood_tries = 0
        while True:
            try:
                return await make()
            except TelegramRetryAfter as e:
                flood_tries += 1
                self.stats["flood_waits"] += 1
                wait = float(e.retry_after) + 0.5
                log.warning("Flood control on %s: retry_after=%ss, waiting %.1fs (try %d)",
                            what, e.retry_after, wait, flood_tries)
                if flood_tries > 30:
                    raise Transient(f"flood control persisted on {what}") from e
                await self.sleep(wait)
            except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError) as e:
                if not retry_net:
                    raise Ambiguous(f"{what}: {e}") from e
                net_tries += 1
                if net_tries > 5:
                    raise Transient(f"{what}: {e}") from e
                wait = 2 ** net_tries
                log.warning("%s failed (%s); retry in %ss", what, e, wait)
                await self.sleep(wait)

    edit = tg  # edits are idempotent: same policy as reads

    # -------------------------------------------------------------- registry
    def register_op(self, kind: str, handler: OpHandler, priority: int = 0) -> None:
        if kind == "add":
            raise ValueError("'add' is the built-in sticker job")
        self.ops[kind] = (handler, priority)

    # -------------------------------------------------------------- startup
    async def start(self) -> None:
        me = await self.tg(lambda: self.bot.get_me(), "get_me")
        self.bot_username = me.username
        self.import_legacy()
        await self.discover()

    def import_legacy(self) -> None:
        """Import the v1 pack_state.json once (seen ids + current pack)."""
        path = self.cfg.legacy_state
        if not path or self.store.get("legacy_imported") or not Path(path).exists():
            return
        try:
            raw = json.loads(Path(path).read_text())
        except (OSError, ValueError) as e:
            log.warning("Could not read legacy state %s: %s", path, e)
            return
        self.store.mark_seen(*raw.get("seen", []))
        legacy_packs = [p for p in [raw.get("current_pack")] if p]
        self.store.put("legacy_packs", legacy_packs)
        self.store.put("legacy_imported", True)
        log.info("Imported legacy state: %d seen ids, packs %s", len(raw.get("seen", [])), legacy_packs)

    def _is_own(self, name: str) -> bool:
        return bool(self.bot_username) and name.lower().endswith(f"_by_{self.bot_username.lower()}")

    async def _get_set(self, name: str):
        try:
            sset = await self.tg(lambda: self.bot.get_sticker_set(name=name), f"get_sticker_set {name}")
        except TelegramBadRequest as e:
            if is_missing_set_error(e.message):
                return None
            raise
        if sset is not None and self._is_own(name):   # what we last saw: the "before" of the next ambiguous send
            self.store.put(f"listing:{name}", [s.file_unique_id for s in sset.stickers])
        return sset


    def _index_of(self, name: str) -> int | None:
        m = re.search(r"_(\d+)_by_", name)
        return int(m.group(1)) if m else None

    async def discover(self) -> None:
        """Find our existing packs on Telegram, load their stickers into dedup and import the catalogue."""
        found: dict[str, Any] = {}
        misses, i = 0, 1
        # probe sequential names; tolerate gaps
        while misses < 25 and i < 1000:
            name = pack_name(self.cfg.pack_basename, i, self.bot_username)
            sset = await self._get_set(name)
            if sset is None:
                misses += 1
            else:
                misses = 0
                found[name] = sset
            i += 1
        # plus anything we already knew about (legacy, db) that the probe missed
        known = set(self.store.get("legacy_packs", [])) | self.store.pack_names()
        for name in known - set(found):
            if not name.lower().endswith(f"_by_{self.bot_username.lower()}"):
                continue
            sset = await self._get_set(name)
            if sset is None:
                log.warning("Pack %s no longer exists; forgetting it", name)
                self.store.drop_pack(name)
            else:
                found[name] = sset

        for name, sset in found.items():
            idx = self._index_of(name) or self.store.next_pack_index()
            n = len(sset.stickers)
            self.store.upsert_pack(name, idx, sset.title, n, n >= self.cfg.pack_limit)
            self.store.mark_seen(*(s.file_unique_id for s in sset.stickers))
        log.info("Discovered %d own packs: %s", len(found),
                 ", ".join(f"{n}({len(s.stickers)})" for n, s in sorted(found.items())) or "none")
        try:
            self.catalog.import_packs(found)
        except Exception:  # noqa: BLE001 - the catalogue is secondary; hoovering must still start
            log.exception("Catalogue import failed")

        for name in self.cfg.extra_packs:
            sset = await self._get_set(name)
            if sset is None:
                log.warning("Reference pack %s not found – skipping", name)
                continue
            self.store.mark_seen(*(s.file_unique_id for s in sset.stickers))
            log.info("Loaded %d stickers from reference pack %s", len(sset.stickers), name)

    # ---------------------------------------------------------------- inputs
    async def _download(self, file_id: str) -> bytes:
        f = await self.tg(lambda: self.bot.get_file(file_id), "get_file")
        if f.file_size and f.file_size > MAX_FILE_BYTES:
            raise Permanent("file is bigger than the 20 MB bot download limit")
        buf = io.BytesIO()
        await self.tg(lambda: self.bot.download_file(f.file_path, destination=buf), "download")
        return buf.getvalue()

    async def source_title(self, set_name: str | None) -> str | None:
        """Title of the pack a sticker came from; one lookup per pack (cached, failures ignored)."""
        if not set_name or set_name in self.store.pack_names():
            return None
        row = self.store.db.execute("SELECT * FROM set_titles WHERE name=?", (set_name,)).fetchone()
        if row and (row["title"] is not None or self.now() - row["fetched"] < 86400):
            return row["title"]
        try:
            sset = await self._get_set(set_name)
        except Exception as e:  # noqa: BLE001
            log.debug("source title lookup failed for %s: %s", set_name, e)
            return None
        title = sset.title if sset else None
        self.store.db.execute("INSERT OR REPLACE INTO set_titles(name,title,fetched) VALUES(?,?,?)",
                              (set_name, title, self.now()))
        return title

    async def _prepare(self, ctx: Ctx, upload: bool) -> tuple[InputSticker, bytes | None]:
        """The InputSticker to send and the bytes as added (for the archive; None if unknown)."""
        job = ctx.job
        kw = {"keywords": ctx.keywords} if ctx.keywords else {}
        if ctx.kind == "sticker":
            fmt = ctx.fmt
            if not upload:
                return InputSticker(sticker=job["file_id"], format=fmt, emoji_list=ctx.emoji_list, **kw), ctx.data
            data = ctx.data if ctx.data is not None else await self._download(job["file_id"])
            if fmt == "static":
                body, fname = media.to_static(data)
            elif fmt == "video":
                body, fname = await media.to_video(data, ".webm"), "sticker.webm"
            else:  # animated .tgs: upload as-is
                body, fname = data, "sticker.tgs"
            return InputSticker(sticker=BufferedInputFile(body, fname), format=fmt, emoji_list=ctx.emoji_list, **kw), body

        # media: photo / image / gif / video
        data = ctx.data if ctx.data is not None else await self._download(job["file_id"])
        try:
            if job["media"] in ("photo", "image"):
                body, fname = media.to_static(data)
            else:
                body = await media.to_video(data, job.get("suffix") or ".mp4", start=ctx.clip_start)
                fname = "sticker.webm"
        except media.ConversionError as e:
            raise Permanent(f"conversion failed: {e}") from e
        return InputSticker(sticker=BufferedInputFile(body, fname), format=ctx.fmt, emoji_list=ctx.emoji_list, **kw), body

    async def build_input(self, job: dict, upload: bool, emoji: str) -> InputSticker:
        """Compatibility helper (rebuild): an InputSticker for a plain job."""
        ctx = self._ctx(job)
        ctx.emoji_list = telegram_emoji_list(emoji, default=self.cfg.default_emoji)
        inp, _ = await self._prepare(ctx, upload)
        return inp

    # ------------------------------------------------------------- placement
    async def _known_uids(self, pack: str) -> set[str]:
        return {r[0] for r in self.store.db.execute(
            "SELECT pack_uid FROM stickers WHERE pack_name=? AND pack_uid<>''", (pack,))}

    # -- the one in-flight mutation (survives job retries and restarts) ---------------------------
    # Written BEFORE an add/create is first sent, cleared only on a definite result. A retry of the
    # same job finds it and looks at the pack before sending anything again.
    def _mark_inflight(self, op: str, uid: str | None, pack: str, before: set[str] | None = None) -> None:
        if uid:
            self.store.put("inflight", {"op": op, "uid": uid, "pack": pack, "before": sorted(before or ())})

    def _inflight(self, op: str, uid: str | None) -> dict | None:
        m = self.store.get("inflight") if uid else None
        return m if m and m.get("op") == op and m.get("uid") == uid else None

    def _clear_inflight(self) -> None:
        self.store.delete("inflight")

    async def _applied_since(self, name: str, before: set[str]) -> bool:
        """Is there a sticker in the pack that was not there before the send (by file_unique_id)?
        Raises Transient when the pack cannot be read: nothing is resent until it can."""
        sset = await self._get_set(name)
        if sset is None:
            return False
        extra = [s for s in sset.stickers if s.file_unique_id not in before]
        log.warning("Looked at %s: %d stickers, %d not known before the send -> %s",
                    name, len(sset.stickers), len(extra), "applied" if extra else "no trace")
        return bool(extra)

    async def _create_pack(self, inp: InputSticker, uid: str | None = None) -> str:
        m = self._inflight("create", uid)
        if m:   # an earlier attempt of this job may have created it: look first
            mine = await self._get_set(m["pack"])
            self._clear_inflight()
            if mine is not None and mine.stickers:
                self.store.upsert_pack(m["pack"], self._index_of(m["pack"]) or self.store.next_pack_index(),
                                       mine.title, len(mine.stickers), len(mine.stickers) >= self.cfg.pack_limit)
                log.info("Created pack %s (found after an interrupted attempt)", m["pack"])
                return m["pack"]
        idx = self.store.next_pack_index()
        for _ in range(200):
            name = pack_name(self.cfg.pack_basename, idx, self.bot_username)
            if self.store.burned(name):
                idx += 1
                continue
            existing = await self._get_set(name)
            if existing is not None:
                # a pack of ours we didn't know about: adopt it
                n = len(existing.stickers)
                self.store.upsert_pack(name, idx, existing.title, n, n >= self.cfg.pack_limit)
                self.store.mark_seen(*(s.file_unique_id for s in existing.stickers))
                if n < self.cfg.pack_limit:
                    raise _Adopted(name)
                idx += 1
                continue
            title = self.cfg.title_for(idx)
            ambiguous = taken = False
            self._mark_inflight("create", uid, name)
            for send in range(4):
                try:
                    await self.tg(lambda: self.bot.create_new_sticker_set(
                        user_id=self.cfg.owner_id, name=name, title=title, stickers=[inp]
                    ), f"create {name}", retry_net=False)
                    break
                except Ambiguous as e:
                    ambiguous = True
                    log.warning("%s; looking before resending", e)
                    mine = await self._get_set(name)
                    if mine is not None and mine.stickers:  # the name is unique: it exists, so we made it
                        self._clear_inflight()
                        self.store.upsert_pack(name, idx, mine.title, len(mine.stickers), False)
                        log.info("Created pack %s (confirmed by re-read)", name)
                        return name
                    await self.sleep(2 ** (send + 1))
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    self._clear_inflight()   # a definite refusal: nothing was created
                    if errors.is_owner_unreachable(e.message):
                        raise OwnerUnreachable("the owner must open a DM with the bot and press Start first") from e
                    if isinstance(e, TelegramBadRequest) and errors.is_name_taken(e.message):
                        if ambiguous:  # our own earlier attempt may be what occupies the name
                            mine = await self._get_set(name)
                            if mine is not None and mine.stickers:
                                self.store.upsert_pack(name, idx, mine.title, len(mine.stickers), False)
                                return name
                        taken = True
                        self.store.db.execute("INSERT OR IGNORE INTO burned_names(name, idx) VALUES(?,?)", (name, idx))
                        log.warning("Pack name %s is occupied (maybe a deleted pack); never reusing it", name)
                        break
                    raise
            else:
                raise Transient(f"create {name} kept failing")
            if taken:
                idx += 1
                continue
            self._clear_inflight()
            self.store.upsert_pack(name, idx, title, 1, False)
            log.info("Created pack %s", name)
            return name
        raise Permanent("no free pack name")

    async def place(self, inp: InputSticker, uid: str | None = None) -> Placed:
        """Add to the current pack, or create a new one with this sticker."""
        for _ in range(5):
            row = self.store.current_pack(self.cfg.pack_limit)
            if row is None:
                try:
                    name = await self._create_pack(inp, uid)
                except _Adopted:
                    continue
                return Placed(name, True, 1)
            name = row["name"]
            if name in self._unsure_packs:   # our last add there could not be identified: take a fresh look first
                await self._get_set(name)
                self._unsure_packs.discard(name)
            before = set(self.store.get(f"listing:{name}", [])) | await self._known_uids(name)
            m = self._inflight("add", uid)
            if m and m["pack"] == name:   # an earlier attempt of this job may have been applied: look first
                applied = await self._applied_since(name, set(m["before"]))
                self._clear_inflight()
                if applied:
                    return Placed(name, False, row["count"] + 1)
            self._mark_inflight("add", uid, name, before)
            try:
                for send in range(4):
                    try:
                        await self.tg(lambda: self.bot.add_sticker_to_set(
                            user_id=self.cfg.owner_id, name=name, sticker=inp
                        ), f"add to {name}", retry_net=False)
                        break
                    except Ambiguous as e:
                        log.warning("%s; looking before resending", e)
                        if await self._applied_since(name, before):
                            break
                        await self.sleep(2 ** (send + 1))
                else:
                    raise Transient(f"add to {name} kept failing")
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                self._clear_inflight()   # a definite refusal: nothing was added
                if errors.is_owner_unreachable(e.message):
                    raise OwnerUnreachable("the owner must open a DM with the bot and press Start first") from e
                if isinstance(e, TelegramBadRequest):
                    if is_full_error(e.message):
                        log.info("Pack %s is full according to Telegram; rolling over", name)
                        self.store.mark_full(name)
                        continue
                    if is_missing_set_error(e.message):
                        log.warning("Pack %s vanished; forgetting it", name)
                        self.store.drop_pack(name)
                        continue
                raise
            self._clear_inflight()
            return Placed(name, False, row["count"] + 1)
        raise Permanent("could not find a pack with room")

    async def _refresh(self, placed: Placed) -> tuple[str, str]:
        """Best-effort: sync pack count from Telegram and return (file_id, file_unique_id)
        of the sticker just added, or ("", "") if it can't be identified with confidence.
        Never raises: the add already succeeded and must not be retried."""
        try:
            sset = await self._get_set(placed.pack)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not refresh %s after add: %s", placed.pack, redact(str(e)))
            self.store.set_pack_count(placed.pack, placed.count, self.cfg.pack_limit)
            self._unsure_packs.add(placed.pack)
            return "", ""
        if sset is None or not sset.stickers:
            self._unsure_packs.add(placed.pack)
            return "", ""
        self.store.set_pack_count(placed.pack, len(sset.stickers), self.cfg.pack_limit)
        last = sset.stickers[-1]
        # if the listing lags, the last entry is an older sticker we already recorded
        if self.store.sticker_by_pack_uid(last.file_unique_id) or len(sset.stickers) < placed.count:
            log.warning("Pack %s listing looks stale; not recording file id for undo", placed.pack)
            self._unsure_packs.add(placed.pack)
            return "", ""
        self._unsure_packs.discard(placed.pack)
        return last.file_id, last.file_unique_id

    # --------------------------------------------------------------- process
    def _ctx(self, job: dict) -> Ctx:
        kind = job["kind"]
        if kind == "sticker":
            fmt = job.get("format", "static")
        else:
            fmt = "static" if job.get("media") in ("photo", "image") else "video"
        return Ctx(
            job=job, kind=kind, fmt=fmt, caption=job.get("caption"), source_set=job.get("set_name"),
            adder_id=job.get("user_id"), chat_id=job.get("chat_id"), message_id=job.get("message_id"),
            force=bool(job.get("force")), clip_start=job.get("clip_start"))

    async def admit(self, job: dict, msg: Any = None) -> str | None:
        """Refusal reason or None. Built-in guards (group binding, roles) first, then the features' hooks.
        Fails closed: a guard that raises refuses."""
        for g in self.guards:
            try:
                reason = await g(job, msg)
            except Exception as e:  # noqa: BLE001
                log.exception("guard failed; refusing")
                return f"guard error: {type(e).__name__}"
            if reason:
                return reason
        return await self.hooks.admit(msg, job)

    async def _learn_alias(self, row, uid: str) -> None:
        self.store.link_uids(row["id"], aliases=[uid])
        self.store.mark_seen(uid)

    def _sha_row(self, sha: str):
        return self.store.db.execute(
            "SELECT * FROM stickers WHERE sha256=? ORDER BY (status='active') DESC, id LIMIT 1", (sha,)).fetchone()

    async def process(self, job: dict) -> tuple[str, str]:
        """Return (outcome, detail). Raises Transient for retry-later."""
        uid = job["uid"]
        if job.get("rebuild"):
            return await self._process_rebuild(job)
        force = bool(job.get("force"))
        reason = await self.admit(job)
        if reason:
            return SKIPPED, reason
        revive = None
        row = self.store.sticker_for_uid(uid)
        if row is not None and row["status"] == "removed":
            if not force:
                return BLOCKED, "removed earlier (use /steal to bring it back)"
            revive = row["id"]
        elif self.store.is_seen(uid):
            return DUP, "already hoovered"

        ctx = self._ctx(job)
        ctx.emoji_list = telegram_emoji_list(job.get("emoji") or self.cfg.default_emoji,
                                             default=self.cfg.default_emoji)
        ctx.source_title = await self.source_title(ctx.source_set)
        if job.get("from_archive"):
            ctx.data = self.archive.read(job["from_archive"])
        if ctx.data is None:
            try:
                ctx.data = await self._download(job["file_id"])
            except (Permanent, TelegramBadRequest) as e:
                if ctx.kind != "sticker":
                    raise Permanent(getattr(e, "message", None) or str(e)) from e
                log.info("could not download %s for the archive (%s); adding by file id", uid, e)
        if ctx.data is not None:
            ctx.sha256 = sha256_of(ctx.data)
            if ctx.kind == "sticker":
                v, again = self._sha_verdict(ctx.sha256, uid, force)
                if v:
                    return v
                revive = revive or again
        verdict = await self.hooks.identify(ctx)
        if verdict is not None:
            if verdict.kind == "same":
                if verdict.row_id and (r := self.store.sticker(verdict.row_id)):
                    await self._learn_alias(r, uid)
                return DUP, verdict.detail or "same sticker already in the packs"
            if verdict.kind == "blocked" and not force:
                return BLOCKED, verdict.detail or "blocked"
            if verdict.kind == "similar":
                ctx.notes["similar_to"] = verdict.row_id
        if ctx.kind == "media":
            await self.hooks.transform(ctx)

        upload = ctx.kind != "sticker"
        last_err = ""
        for _ in range(4):
            try:
                inp, final = await self._prepare(ctx, upload)
                if ctx.kind == "media" and final is not None:
                    v, again = self._sha_verdict(sha256_of(final), uid, force)
                    if v:
                        return v
                    revive = revive or again
                placed = await self.place(inp, uid)
            except media.ConversionError as e:
                raise Permanent(f"conversion failed: {e}") from e
            except TelegramBadRequest as e:
                last_err = e.message
                if is_file_error(e.message) and not upload:
                    log.info("file_id reuse rejected (%s); re-uploading %s", e.message, uid)
                    upload = True
                    continue
                if is_emoji_error(e.message) and ctx.emoji_list != [self.cfg.default_emoji]:
                    ctx.emoji_list = [self.cfg.default_emoji]
                    continue
                raise Permanent(e.message) from e
            except TelegramForbiddenError as e:
                if errors.is_owner_unreachable(e.message):
                    raise OwnerUnreachable("the owner must open a DM with the bot and press Start first") from e
                raise Permanent(e.message) from e

            self.store.mark_seen(uid)  # before anything else can fail: never add twice
            file_id, pack_uid = await self._refresh(placed)
            self.store.mark_seen(pack_uid)
            rid = self.catalog.record_add(ctx, placed, file_id, pack_uid, revive_id=revive)
            ctx.row = self.store.sticker(rid)
            await self._archive(rid, final, ctx)
            if placed.created:
                await self._announce_pack(placed.pack, job)
            job["_pack"] = placed.pack
            job["_new_file_id"] = file_id
            job["_row_id"] = rid
            await self.hooks.fire("added", self.store.sticker(rid), ctx)
            await self._flush_deletes(placed.pack)
            return OK, placed.pack
        raise Permanent(last_err or "gave up")

    def _sha_verdict(self, sha: str, uid: str, force: bool) -> tuple[tuple[str, str] | None, int | None]:
        """(outcome to stop with | None, removed row to revive | None) for a file we already hold."""
        r = self._sha_row(sha)
        if r is None:
            return None, None
        if r["status"] == "active":
            self.store.link_uids(r["id"], aliases=[uid])
            self.store.mark_seen(uid)
            return (DUP, f"same file as #{r['id']}"), None
        if not force:
            return (BLOCKED, "the same file was removed earlier (use /steal to bring it back)"), None
        return None, r["id"]   # forced: bring that removed row back instead of making a twin

    async def _archive(self, rid: int, data: bytes | None, ctx: Ctx) -> None:
        """Write the sticker as added to the archive (best effort: the add already happened)."""
        if data is None:
            self.store.enqueue({"sticker_id": rid}, priority=BULK, dedup=f"backfill:{rid}", op="backfill")
            return
        try:
            sha, rel = self.archive.put(data)
        except OSError as e:
            log.error("Could not archive sticker #%d: %s", rid, e)
            self.store.enqueue({"sticker_id": rid}, priority=BULK, dedup=f"backfill:{rid}", op="backfill")
            return
        self.catalog.attach_file(rid, sha, rel, ctx.fmt)
        await self.hooks.fire("archived", self.store.sticker(rid), data)

    async def _process_rebuild(self, job: dict) -> tuple[str, str]:
        """Copy one sticker of an old pack into the new packs (by file id; the catalogue row moves)."""
        uid = job["uid"]
        if self.store.rb_is_done(uid):
            return DUP, "already copied"
        ctx = self._ctx(job)
        ctx.emoji_list = telegram_emoji_list(job.get("emoji") or self.cfg.default_emoji,
                                             default=self.cfg.default_emoji)
        upload = False
        last_err = ""
        for _ in range(4):
            try:
                inp, _ = await self._prepare(ctx, upload)
                placed = await self.place(inp, uid)
            except media.ConversionError as e:
                raise Permanent(f"conversion failed: {e}") from e
            except TelegramBadRequest as e:
                last_err = e.message
                if is_file_error(e.message) and not upload:
                    upload = True
                    continue
                if is_emoji_error(e.message) and ctx.emoji_list != [self.cfg.default_emoji]:
                    ctx.emoji_list = [self.cfg.default_emoji]
                    continue
                raise Permanent(e.message) from e
            except TelegramForbiddenError as e:
                if errors.is_owner_unreachable(e.message):
                    raise OwnerUnreachable("the owner must open a DM with the bot and press Start first") from e
                raise Permanent(e.message) from e
            self.store.mark_seen(uid)
            file_id, pack_uid = await self._refresh(placed)
            self.store.mark_seen(pack_uid)
            self.catalog.repoint(uid, placed, file_id, pack_uid, ctx.fmt, job.get("emoji"))
            if placed.created:
                await self._announce_pack(placed.pack, job)
            job["_pack"] = placed.pack
            job["_new_file_id"] = file_id
            self.store.rb_mark_done(uid, placed.pack)
            await self.sleep(1.0)  # gentle pace for bulk copying
            return OK, placed.pack
        raise Permanent(last_err or "gave up")

    async def _announce_pack(self, name: str, job: dict) -> None:
        chat = job.get("chat_id") or self.cfg.owner_id
        await self._say(chat, f"New pack created 👉 https://t.me/addstickers/{name}", quiet=True)

    # ----------------------------------------------------------------- worker
    def enqueue(self, job: dict, priority: int = 0, dedup: str | None = None, op: str = "add") -> int:
        jid = self.store.enqueue(job, priority=priority, dedup=dedup, op=op)
        self.wake.set()
        return jid

    async def run_once(self) -> bool:
        """Process one due job. Returns False if the queue had nothing due."""
        row = self.store.next_job_row(bulk_ok=self.now() >= self._bulk_after)
        if row is None:
            return False
        job_id, attempts, op = row["id"], row["attempts"], row["op"]
        job = json.loads(row["payload"])
        if op == "add":
            handler: Callable[[dict], Awaitable[tuple[str, str]]] = self.process
        elif op in self.ops:
            handler = self.ops[op][0]
        else:  # a feature that is switched off: keep the job for when it is back
            log.warning("No handler for job op %r (job %s); keeping it for later", op, job_id)
            self.store.defer_job(job_id, 3600, count_attempt=False)
            return True
        try:
            outcome, detail = await handler(job)
        except OwnerUnreachable as e:
            log.warning("Job %s waits: %s", job_id, e)
            self.store.defer_job(job_id, OWNER_RETRY, count_attempt=False)
            await self._alert("Owner has not started the bot", str(e), key="owner-unreachable")
            return True
        except Transient as e:
            if attempts < 8:
                delay = min(600, 15 * 2 ** attempts)
                log.warning("Job %s transient failure (%s); retry in %ss", job_id, redact(str(e)), delay)
                self.store.defer_job(job_id, delay)
                return True
            outcome, detail = FAIL, str(e)
        except Permanent as e:
            outcome, detail = FAIL, str(e)
        except Exception as e:  # noqa: BLE001 — unexpected bug: retry a couple of times
            log.exception("Job %s crashed", job_id)
            if attempts < 2:
                self.store.defer_job(job_id, 30)
                return True
            outcome, detail = FAIL, f"internal error: {e}"

        detail = redact(detail)
        self.store.finish_job(job_id)
        if op != "add":
            if self.ops[op][1] >= BULK:
                self._bulk_after = self.now() + BULK_PACE
            self.stats["bg_ok" if outcome != FAIL else "bg_fail"] += 1
            if outcome == FAIL:
                log.warning("Background job %s (%s) failed: %s", job_id, op, detail)
            await self.hooks.fire("outcome", {**job, "op": op}, outcome, detail)
            return True
        self.stats[outcome] += 1
        if outcome == FAIL:
            self.stats["last_error"] = f"{job.get('uid')}: {detail}"
            log.error("Sticker %s failed: %s", job.get("uid"), detail)
        else:
            log.info("Sticker %s: %s (%s)", job.get("uid"), outcome, detail)
        await self._feedback(job, outcome, detail)
        await self.hooks.fire("outcome", job, outcome, detail)
        return True

    # ------------------------------------------------------------ chat side
    async def _alert(self, title: str, body: str, key: str | None = None) -> None:
        if self.alert_fn:
            try:
                await self.alert_fn(title, body, key)
            except Exception:  # noqa: BLE001
                log.exception("alert failed")

    async def _react(self, chat: int, msg_id: int, emoji: str) -> None:
        if self.react_fn:
            await self.react_fn(chat, msg_id, emoji)
            return
        try:
            await self.tg(lambda: self.bot.set_message_reaction(
                chat_id=chat, message_id=msg_id, reaction=[ReactionTypeEmoji(emoji=emoji)]
            ), "react")
        except Exception as e:  # noqa: BLE001 — message deleted, reactions off, etc.
            log.debug("Reaction failed: %s", e)

    async def _say(self, chat: int, text: str, quiet: bool = False) -> None:
        if self.say_fn:
            await self.say_fn(chat, text)
            return
        try:
            await self.tg(lambda: self.bot.send_message(chat, text), "send")
        except Exception as e:  # noqa: BLE001
            log.warning("send_message failed: %s", redact(str(e)))

    async def _feedback(self, job: dict, outcome: str, detail: str) -> None:
        chat, msg_id = job.get("chat_id"), job.get("message_id")
        if chat and msg_id and outcome in REACTIONS and (outcome != DUP or job.get("react_dup", True)):
            await self._react(chat, msg_id, REACTIONS[outcome])
        if chat and outcome == OK and job.get("send_result"):
            await self._send_result(chat, job)
        if chat and outcome == FAIL and (job.get("private") or job.get("send_result")):
            text = f"Couldn't add that one: <code>{html.escape(detail[:300])}</code>"
            if self.explain_fn and not job.get("private"):
                await self.explain_fn(job, chat, text)
            else:
                await self._say(chat, text)
        if chat and outcome == OK and job.get("troll") and self.cfg.luke_id \
                and random.random() < self.cfg.troll_chance:
            await self._say(chat, random.choice(TROLLS).format(luke=self.cfg.luke_id))
        if job.get("batch"):
            await self._batch_progress(job["batch"], outcome)

    async def _send_result(self, chat: int, job: dict) -> None:
        """Send the freshly added sticker back (used by /steal)."""
        fid, pack = job.get("_new_file_id"), job.get("_pack", "")
        reply = ReplyParameters(message_id=job["reply_to"], allow_sending_without_reply=True) \
            if job.get("reply_to") else None
        if fid:
            try:
                await self.tg(lambda: self.bot.send_sticker(chat, sticker=fid, reply_parameters=reply), "send_sticker")
                return
            except Exception as e:  # noqa: BLE001
                log.warning("send_sticker failed: %s", redact(str(e)))
        await self._say(chat, f"Added 👉 https://t.me/addstickers/{pack}")

    # ------------------------------------------------------------ grab batches
    def start_batch(self, chat_id: int, label: str, total: int) -> str:
        key = f"batch:{int(self.now() * 1000)}:{random.randint(0, 9999)}"
        self.store.put(key, {"chat": chat_id, "label": label, "total": total, OK: 0, DUP: 0, FAIL: 0})
        return key

    async def _batch_progress(self, key: str, outcome: str) -> None:
        b = self.store.get(key)
        if not b:
            return
        b[outcome if outcome in (OK, DUP, FAIL) else DUP] += 1   # blocked/skipped count as "already had"
        if b[OK] + b[DUP] + b[FAIL] >= b["total"]:
            self.store.delete(key)
            await self._say(b["chat"], (
                f"Done with <b>{html.escape(b['label'])}</b>: {b[OK]} added, "
                f"{b[DUP]} already had, {b[FAIL]} failed."
            ))
        else:
            self.store.put(key, b)

    async def worker(self) -> None:
        log.info("Worker started (%d jobs pending)", self.store.queue_size() + self.store.bulk_size())
        hb = asyncio.create_task(self._heartbeat_loop())
        try:
            await self._work_loop()
        finally:
            hb.cancel()

    async def _heartbeat_loop(self) -> None:
        # separate task so long flood waits / ffmpeg runs don't look like a hang
        while True:
            self.heartbeat()
            await asyncio.sleep(20)

    async def _work_loop(self) -> None:
        while True:
            try:
                did = await self.run_once()
            except Exception:  # noqa: BLE001 — never let the worker die
                log.exception("Worker loop error")
                did = False
                await self.sleep(5)
            if not did:
                self.wake.clear()
                timeout = 20.0
                if self.store.bulk_size() and self._bulk_after > self.now():
                    timeout = max(0.05, min(timeout, self._bulk_after - self.now()))
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass

    def heartbeat(self) -> None:
        try:
            self.cfg.heartbeat_path.write_text(str(int(self.now())))
        except OSError:
            pass

    # --------------------------------------------------------- background ops
    async def _op_backfill(self, payload: dict) -> tuple[str, str]:
        """Archive one imported sticker: getFile + download, sha256, content-addressed file."""
        rid = payload["sticker_id"]
        row = self.store.sticker(rid)
        if row is None or row["status"] != "active" or row["sha256"]:
            return SKIPPED, "nothing to do"

        def give_up(why: str) -> tuple[str, str]:
            failed = self.store.get("backfill_failed", [])
            if rid not in failed:
                self.store.put("backfill_failed", failed + [rid])
            return FAIL, why

        file_id = row["pack_file_id"]
        for attempt in range(2):
            if not file_id:
                sset = await self._get_set(row["pack_name"])
                match = [s for s in (sset.stickers if sset else []) if s.file_unique_id == row["pack_uid"]]
                if not match:
                    return give_up("sticker is not in its pack listing")
                file_id = match[0].file_id
                self.store.update_sticker(rid, pack_file_id=file_id)
            try:
                data = await self._download(file_id)
                break
            except Permanent as e:
                return give_up(str(e))
            except TelegramBadRequest as e:
                if attempt == 0:
                    file_id = ""   # stale id: take a fresh one from the listing and try once more
                    continue
                return give_up(e.message)
        try:
            sha, rel = self.archive.put(data)
        except OSError as e:
            raise Transient(f"archive write failed: {e}") from e
        twin = self.store.db.execute(
            "SELECT id FROM stickers WHERE sha256=? AND id<>? AND status='active' ORDER BY id LIMIT 1",
            (sha, rid)).fetchone()
        self.catalog.attach_file(rid, sha, rel, self.archive.format_of(rel))
        if twin and twin["id"] < rid:
            self.store.update_sticker(rid, dup_of=twin["id"])
        await self.hooks.fire("archived", self.store.sticker(rid), data)
        return OK, rel

    # ----------------------------------------------------------------- removal
    async def remove_row(self, row_id: int) -> tuple[str, bool]:
        """Remove a catalogue sticker: the removal is recorded at once (and lasts); the Telegram delete
        happens now, or after the pack's next add when it is the pack's last sticker.
        Returns (pack name, deferred)."""
        row = self.store.sticker(row_id)
        if row is None or row["status"] != "active":
            return "", False
        self.catalog.mark_removed(row_id)
        pack = row["pack_name"]
        sset = await self._get_set(pack)
        if sset is None:
            return pack, False
        if len(sset.stickers) <= 1:
            self.store.db.execute("INSERT OR IGNORE INTO pending_deletes(sticker_id, pack_name) VALUES(?,?)",
                                  (row_id, pack))
            log.info("#%d is the last sticker of %s: Telegram delete deferred until the next add", row_id, pack)
            return pack, True
        await self._delete_from_listing(row, sset)
        return pack, False

    async def remove(self, pack_file_id: str, pack_uid: str) -> str:
        """Remove by pack ids (a lasting removal: the catalogue row stays, status removed)."""
        row = self.store.sticker_by_pack_uid(pack_uid, active_only=True) if pack_uid else None
        if row is not None:
            return (await self.remove_row(row["id"]))[0]
        await self.tg(lambda: self.bot.delete_sticker_from_set(sticker=pack_file_id), "delete")
        return ""

    async def _delete_from_listing(self, row, sset) -> None:
        match = [s for s in sset.stickers if row["pack_uid"] and s.file_unique_id == row["pack_uid"]] or \
                [s for s in sset.stickers if row["pack_file_id"] and s.file_id == row["pack_file_id"]]
        if not match:
            return  # already gone from the pack
        await self.tg(lambda: self.bot.delete_sticker_from_set(sticker=match[0].file_id), "delete")
        self.store.set_pack_count(row["pack_name"], len(sset.stickers) - 1, self.cfg.pack_limit)

    async def _flush_deletes(self, pack: str) -> None:
        """Deferred deletes of a pack's last sticker, now that the pack has another one."""
        pend = self.store.db.execute("SELECT sticker_id FROM pending_deletes WHERE pack_name=?", (pack,)).fetchall()
        if not pend:
            return
        try:
            sset = await self._get_set(pack)
            for p in pend:
                row = self.store.sticker(p["sticker_id"])
                if row is not None and sset is not None:
                    if len(sset.stickers) <= 1:
                        return   # still the pack's only sticker: wait for another add
                    await self._delete_from_listing(row, sset)
                    sset = await self._get_set(pack)
                self.store.db.execute("DELETE FROM pending_deletes WHERE sticker_id=?", (p["sticker_id"],))
        except Exception as e:  # noqa: BLE001 - try again after the next add
            log.warning("Deferred delete in %s failed: %s", pack, redact(str(e)))


class _Adopted(Exception):
    """Internal: _create_pack found an existing pack with room; retry placement."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name
