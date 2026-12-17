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
from .errors import HookAbort
from .hooks import Ctx, Hooks
from .keywords import telegram_emoji_list
from .redact import redact
from .store import BULK, Store

log = logging.getLogger("stickerbot")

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


class Defer(Exception):
    """Raised by an op handler: run this job again after `delay` seconds, without counting an attempt.
    `job["_state"]` is kept."""

    def __init__(self, delay: float, why: str = ""):
        super().__init__(why or f"deferred {delay}s")
        self.delay = delay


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


@dataclass
class Added:
    """What `add_to_kind` / `replace_in` report. file_id / file_unique_id are the new sticker's ("" only when a
    `replace_in` swapped in an identical document, or a created pack could not be re-read)."""
    pack: str
    created: bool
    file_id: str
    file_unique_id: str
    count: int


@dataclass
class PackKind:
    """A kind of secondary pack a feature owns (bestof, emoji ...). Never part of the main stream.
    Names are `<infix>_<n>_by_<bot>`; `title(n)` gives the pack title; `cap` the stickers per pack;
    `sticker_type` is Telegram's ("regular" | "custom_emoji")."""
    kind: str
    infix: str
    title: Callable[[int], str]
    cap: int = 120
    sticker_type: str = "regular"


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
        self.op_owner: dict[str, str] = {}
        self.kinds: dict[str, PackKind] = {}
        self.register_op("backfill", self._op_backfill, BULK, owner="core")
        self.register_op("unlink", self._op_unlink, BULK, owner="core")
        self._busy: tuple[str, float] | None = None        # (op, started) while a job runs
        self._running_job: int | None = None
        self.last_done_at: float | None = None
        self._flood_until = 0.0
        self._bg_tasks: set = set()
        self._bulk_after = 0.0
        self._unsure_packs: set[str] = set()   # packs whose last post-add listing could not identify our sticker
        self._pack_locks: dict[str, asyncio.Lock] = {}   # one delete-from-pack decision at a time per pack
        # injection points the App replaces (silent sends, validated reactions, noise rule)
        self.guards: list[Callable[[dict, Any], Awaitable[str | None]]] = []
        self.react_fn: Callable[..., Awaitable] | None = None
        self.say_fn: Callable[..., Awaitable] | None = None
        self.explain_fn: Callable[..., Awaitable] | None = None
        self.alert_fn: Callable[..., Awaitable] | None = None

    def now(self) -> float:
        return self.store.now()

    def _pack_lock(self, pack: str) -> asyncio.Lock:
        """Serialises "look at the pack, then delete from it" so two removals can never both see 2 stickers and
        empty the pack between them (handlers, the worker and the periodic flush run concurrently)."""
        return self._pack_locks.setdefault(pack, asyncio.Lock())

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
                self._flood_until = max(self._flood_until, self.now() + wait)   # not "stuck": heartbeat keeps going
                log.warning("Flood control on %s: retry_after=%ss, waiting %.1fs (try %d)",
                            what, e.retry_after, wait, flood_tries)
                if flood_tries > 30:
                    raise Transient(f"flood control persisted on {what}") from e
                await self.sleep(wait)
                if not retry_net:   # a 429 may still have been applied (research 09 B2): the caller looks first
                    raise Ambiguous(f"{what}: flood control, waited {wait:.0f}s") from e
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
    def register_op(self, kind: str, handler: OpHandler, priority: int = 0, owner: str = "") -> None:
        """A job kind. A second registration of the same kind by a different owner raises (it would silently
        kill one of the two); the same owner may re-register."""
        if kind == "add":
            raise ValueError("'add' is the built-in sticker job")
        if kind in self.ops and self.op_owner.get(kind, "") != owner:
            raise ValueError(f"op {kind!r} is already registered by {self.op_owner.get(kind) or 'core'!r} "
                             f"(now {owner or 'core'!r})")
        self.ops[kind] = (handler, priority)
        self.op_owner[kind] = owner

    # -------------------------------------------------------------- startup
    async def start(self) -> None:
        me = await self.tg(lambda: self.bot.get_me(), "get_me")
        self.bot_username = me.username
        self.import_legacy()
        self.store.inflight_sweep()
        await self.discover()
        await self.discover_kinds()
        await self.flush_all_deletes()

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

    async def get_set(self, name: str):
        """getStickerSet with flood / network retry; None when the set does not exist. For our own packs the
        listing is remembered (the "before" of the next look-first)."""
        try:
            sset = await self.tg(lambda: self.bot.get_sticker_set(name=name), f"get_sticker_set {name}")
        except TelegramBadRequest as e:
            if is_missing_set_error(e.message):
                return None
            raise
        if sset is not None and self._is_own(name):   # what we last saw: the "before" of the next ambiguous send
            self.store.put(f"listing:{name}", [s.file_unique_id for s in sset.stickers])
        return sset


    _get_set = get_set   # old name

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
            sset = await self.get_set(name)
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
            sset = await self.get_set(name)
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
            sset = await self.get_set(name)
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
            sset = await self.get_set(set_name)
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
                body, fname = await asyncio.to_thread(media.to_static, data)
            elif fmt == "video":
                body, fname = await media.to_video(data, ".webm"), "sticker.webm"
            else:  # animated .tgs: upload as-is
                body, fname = data, "sticker.tgs"
            return InputSticker(sticker=BufferedInputFile(body, fname), format=fmt, emoji_list=ctx.emoji_list, **kw), body

        # media: photo / image / gif / video
        data = ctx.data if ctx.data is not None else await self._download(job["file_id"])
        try:
            if job["media"] in ("photo", "image"):
                body, fname = await asyncio.to_thread(media.to_static, data)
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

    # -- in-flight mutations (survive job retries and restarts) ---------------------------------------
    # One marker PER mutation (kv `inflight:<op>:<key>`), written BEFORE an add/create/replace is first sent
    # and cleared only on a definite result. A retry of the same job finds it and looks at the pack before
    # sending anything again. Other jobs running in between cannot overwrite it. Markers older than 7 days
    # are dropped at start-up.
    def _mark_inflight(self, op: str, key: str | None, pack: str, before: set[str] | None = None) -> None:
        if key:
            self.store.inflight_put(op, key, {"pack": pack, "before": sorted(before or ())})

    def _inflight(self, op: str, key: str | None) -> dict | None:
        return self.store.inflight_get(op, key) if key else None

    def _clear_inflight(self, op: str, key: str | None) -> None:
        if key:
            self.store.inflight_clear(op, key)

    async def _new_since(self, name: str, before: set[str]) -> list:
        """Stickers of the pack whose file_unique_id was not there before the send (in listing order).
        Raises Transient when the pack cannot be read: nothing is resent until it can."""
        sset = await self.get_set(name)
        if sset is None:
            return []
        extra = [s for s in sset.stickers if s.file_unique_id not in before]
        log.warning("Looked at %s: %d stickers, %d not known before the send -> %s",
                    name, len(sset.stickers), len(extra), "applied" if extra else "no trace")
        return extra

    async def _applied_since(self, name: str, before: set[str]) -> bool:
        return bool(await self._new_since(name, before))

    async def _create_pack(self, inp: InputSticker, uid: str | None = None) -> str:
        m = self._inflight("create", uid)
        if m:   # an earlier attempt of this job may have created it: look first
            mine = await self.get_set(m["pack"])
            self._clear_inflight("create", uid)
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
            existing = await self.get_set(name)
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
                    mine = await self.get_set(name)
                    if mine is not None and mine.stickers:  # the name is unique: it exists, so we made it
                        self._clear_inflight("create", uid)
                        self.store.upsert_pack(name, idx, mine.title, len(mine.stickers), False)
                        log.info("Created pack %s (confirmed by re-read)", name)
                        return name
                    await self.sleep(2 ** (send + 1))
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    self._clear_inflight("create", uid)   # a definite refusal: nothing was created
                    if errors.is_owner_unreachable(e.message):
                        raise OwnerUnreachable("the owner must open a DM with the bot and press Start first") from e
                    if isinstance(e, TelegramBadRequest) and errors.is_name_taken(e.message):
                        if ambiguous:  # our own earlier attempt may be what occupies the name
                            mine = await self.get_set(name)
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
            self._clear_inflight("create", uid)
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
                await self.get_set(name)
                self._unsure_packs.discard(name)
            before = set(self.store.get(f"listing:{name}", [])) | await self._known_uids(name)
            m = self._inflight("add", uid)
            if m and m["pack"] == name:   # an earlier attempt of this job may have been applied: look first
                applied = await self._applied_since(name, set(m["before"]))
                self._clear_inflight("add", uid)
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
                self._clear_inflight("add", uid)   # a definite refusal: nothing was added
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
            self._clear_inflight("add", uid)
            return Placed(name, False, row["count"] + 1)
        raise Permanent("could not find a pack with room")

    async def _refresh(self, placed: Placed) -> tuple[str, str]:
        """Best-effort: sync pack count from Telegram and return (file_id, file_unique_id)
        of the sticker just added, or ("", "") if it can't be identified with confidence.
        Never raises: the add already succeeded and must not be retried."""
        try:
            sset = await self.get_set(placed.pack)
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
        sent = job.get("msg_date")
        late = bool(sent) and (job.get("_queued") or self.now()) - sent > self.cfg.env("LATE_SECONDS", 300, float)
        return Ctx(
            job=job, kind=kind, fmt=fmt, caption=job.get("caption"), source_set=job.get("set_name"),
            adder_id=job.get("user_id"), chat_id=job.get("chat_id"), message_id=job.get("message_id"),
            force=bool(job.get("force")), clip_start=job.get("clip_start"), late=late)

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

        if revive and self.catalog.restore_in_place(revive):   # its Telegram delete never ran: it is still there
            return self._restored_in_place(revive, job)
        ctx = self._ctx(job)
        ctx.emoji_list = telegram_emoji_list(job.get("emoji") or self.cfg.default_emoji,
                                             default=self.cfg.default_emoji)
        ctx.source_title = await self.source_title(ctx.source_set)
        if job.get("render") and ctx.data is None:   # a picture made by a feature (quote): nothing to download
            ctx.data = await self.hooks.render(ctx)
            if ctx.data is None:
                raise Permanent(f"no renderer for {job['render']!r}")
        elif job.get("from_archive"):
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
                if revive and self.catalog.restore_in_place(revive):
                    return self._restored_in_place(revive, job)
        verdict = None if job.get("render") else await self.hooks.identify(ctx)   # a rendered picture is never a look-alike
        if verdict is not None:
            if verdict.kind == "same":
                if verdict.row_id and (r := self.store.sticker(verdict.row_id)):
                    await self._learn_alias(r, uid)
                return DUP, verdict.detail or "same sticker already in the packs"
            if verdict.kind == "blocked" and not force:
                return BLOCKED, verdict.detail or "blocked"
            if verdict.kind == "similar":
                ctx.notes["similar_to"] = verdict.row_id
        try:
            await self.hooks.prepare(ctx)
            if ctx.kind == "media":
                await self.hooks.transform(ctx)
        except HookAbort as e:   # the feature says adding the media unchanged would be wrong
            raise Permanent(str(e) or "aborted by a hook") from e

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
                    if revive and self.catalog.restore_in_place(revive):
                        return self._restored_in_place(revive, job)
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
            self._wake_unlinks(placed.pack)
            return OK, placed.pack
        raise Permanent(last_err or "gave up")

    def _restored_in_place(self, row_id: int, job: dict) -> tuple[str, str]:
        row = self.store.sticker(row_id)
        job["_pack"], job["_new_file_id"], job["_row_id"] = row["pack_name"], row["pack_file_id"], row_id
        log.info("#%d restored in place (its delete had not run yet)", row_id)
        return OK, row["pack_name"]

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
        row = self.store.sticker_for_uid(uid)
        if row is not None and row["status"] == "removed":   # removed after the plan was made: never copy it
            self.store.rb_mark_done(uid, "")
            return SKIPPED, "removed during rebuild"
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
    def enqueue(self, job: dict, priority: int = 0, dedup: str | None = None, op: str = "add",
                not_before: float = 0, batch: int | None = None) -> int:
        jid = self.store.enqueue(job, priority=priority, dedup=dedup, op=op, not_before=not_before, batch=batch)
        self.wake.set()
        return jid

    async def run_once(self) -> bool:
        """Process one due job. Returns False if the queue had nothing due.

        An op handler may use `job["_id"]`, `job["_attempts"]` and `job["_state"]` (a dict kept across retries:
        it is saved when the job is deferred by Transient / Ambiguous / Defer, and write-through by
        `save_job(job)`)."""
        row = self.store.next_job_row(bulk_ok=self.now() >= self._bulk_after)
        if row is None:
            return False
        job_id, attempts, op = row["id"], row["attempts"], row["op"]
        job = json.loads(row["payload"])
        job["_id"], job["_attempts"], job["_queued"] = job_id, attempts, row["created"]
        try:
            job["_state"] = json.loads(row["state"]) if row["state"] else {}
        except ValueError:
            job["_state"] = {}
        if op == "add":
            handler: Callable[[dict], Awaitable[tuple[str, str]]] = self.process
        elif op in self.ops:
            handler = self.ops[op][0]
        else:  # a feature that is switched off: keep the job for when it is back
            log.warning("No handler for job op %r (job %s); keeping it for later", op, job_id)
            self.store.defer_job(job_id, 3600, count_attempt=False)
            return True
        self._busy, self._running_job = (op, self.now()), job_id
        try:
            return await self._run_job(handler, job, job_id, attempts, op)
        finally:
            self._busy, self._running_job = None, None
            self.last_done_at = self.now()

    def save_job(self, job: dict) -> None:
        """Persist `job["_state"]` now (write-through), e.g. after each step of a multi-step op."""
        if job.get("_id") is not None:
            self.store.set_job_state(job["_id"], job.get("_state") or {})

    async def _run_job(self, handler, job: dict, job_id: int, attempts: int, op: str) -> bool:
        state = lambda: job.get("_state") or {}  # noqa: E731
        try:
            outcome, detail = await handler(job)
        except OwnerUnreachable as e:
            log.warning("Job %s waits: %s", job_id, e)
            self.store.defer_job(job_id, OWNER_RETRY, count_attempt=False, state=state())
            await self._alert("Owner has not started the bot", str(e), key="owner-unreachable")
            return True
        except Defer as e:
            self.store.defer_job(job_id, e.delay, count_attempt=False, state=state())
            return True
        except (Transient, Ambiguous) as e:
            if attempts < 8:
                delay = min(600, 15 * 2 ** attempts)
                log.warning("Job %s transient failure (%s); retry in %ss", job_id, redact(str(e)), delay)
                self.store.defer_job(job_id, delay, state=state())
                return True
            outcome, detail = FAIL, str(e)
        except Permanent as e:
            outcome, detail = FAIL, str(e)
        except Exception as e:  # noqa: BLE001 — unexpected bug: retry a couple of times
            log.exception("Job %s crashed", job_id)
            if attempts < 2:
                self.store.defer_job(job_id, 30, state=state())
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

    def progress(self) -> dict:
        """Is the worker making progress? last_done_at (None before the first job), running_op / running_since
        (None when idle), oldest_due_age (seconds the oldest due interactive job has waited, None if none),
        queued (interactive), bulk (background)."""
        now = self.now()
        r = self.store.db.execute(
            "SELECT MIN(MAX(created, not_before)) m FROM jobs WHERE not_before<=? AND priority<?", (now, BULK)).fetchone()
        busy = self._busy
        return {"last_done_at": self.last_done_at, "running_op": busy[0] if busy else None,
                "running_since": busy[1] if busy else None,
                "oldest_due_age": (now - r["m"]) if r["m"] is not None else None,
                "queued": self.store.queue_size(), "bulk": self.store.bulk_size()}

    def flood_until(self) -> float | None:
        """Time until which Telegram asked us to wait (flood control), or None when no wait is in force."""
        return self._flood_until if self._flood_until > self.now() else None

    def alert_soon(self, title: str, body: str, key: str | None = None) -> None:
        """Raise an alert from synchronous code (fire and forget on the running loop)."""
        try:
            task = asyncio.get_running_loop().create_task(self._alert(title, body, key))
        except RuntimeError:
            log.warning("alert (no loop): %s: %s", title, body)
            return
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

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
        """Write the liveness file, unless one job has been running longer than HEARTBEAT_STUCK seconds (600)
        and is not just waiting out a flood control: then the file goes stale and Docker reports unhealthy."""
        busy = self._busy
        if busy and self.now() >= self._flood_until \
                and self.now() - busy[1] > self.cfg.env("HEARTBEAT_STUCK", 600, float):
            return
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
                sset = await self.get_set(row["pack_name"])
                match = [s for s in (sset.stickers if sset else []) if s.file_unique_id == row["pack_uid"]]
                if not match:
                    return give_up("sticker is not in its pack listing")
                file_id = match[0].file_id
                self.catalog.update(rid, pack_file_id=file_id)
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
            self.catalog.update(rid, dup_of=twin["id"])
        await self.hooks.fire("archived", self.store.sticker(rid), data)
        return OK, rel

    # ----------------------------------------------------------------- removal
    async def remove_row(self, row_id: int, by: str = "owner", reason: str = "manual") -> tuple[str, bool]:
        """Remove a catalogue sticker. The removal is recorded at once (and lasts), with who and why; the
        `removed(row, by, reason)` hook fires; its copies in kind packs are dropped; then the Telegram delete
        happens now, or LATER (a `pending_deletes` row) when it is the pack's last sticker or Telegram cannot be
        reached. Never raises for network trouble. Returns (pack name, deferred)."""
        row = self.store.sticker(row_id)
        if row is None or row["status"] != "active":
            return "", False
        self.catalog.mark_removed(row_id, by, reason)
        await self.hooks.fire("removed", self.store.sticker(row_id), by, reason)
        for c in self.catalog.copies(row_id):
            self.catalog.drop_copy(c["id"])
        pack = row["pack_name"]
        try:
            async with self._pack_lock(pack):
                sset = await self.get_set(pack)
                if sset is None:
                    return pack, False
                if len(sset.stickers) <= 1:
                    self._defer_delete(row_id, pack)
                    log.info("#%d is the last sticker of %s: Telegram delete deferred until the next add", row_id, pack)
                    return pack, True
                await self._delete_from_listing(row, sset)
        except (Transient, Ambiguous, TelegramNetworkError, TelegramServerError) as e:
            self._defer_delete(row_id, pack)
            log.warning("#%d: Telegram delete failed (%s); recorded, will retry", row_id, redact(str(e)))
            return pack, True
        return pack, False

    def _defer_delete(self, row_id: int, pack: str) -> None:
        self.store.db.execute("INSERT OR IGNORE INTO pending_deletes(sticker_id, pack_name) VALUES(?,?)", (row_id, pack))

    def queue_unlink(self, pack: str, file_id: str | None, uid: str | None) -> None:
        """Queue the BULK `unlink` op that deletes one sticker (matched by file id, else uid) from a pack: used for
        dropped copies and for the old copy left behind by a move. Never deletes a pack's last sticker."""
        self.store.enqueue({"pack": pack, "file_id": file_id or "", "uid": uid or ""}, priority=BULK,
                           dedup=f"unlink:{pack}:{file_id or uid}", op="unlink")
        self.wake.set()

    def _wake_unlinks(self, pack: str) -> None:
        """The pack got another sticker: unlinks that waited for it may run now."""
        self.store.db.execute("UPDATE jobs SET not_before=0 WHERE op='unlink' AND json_extract(payload, '$.pack')=?",
                              (pack,))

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

    async def flush_all_deletes(self) -> None:
        """Retry every deferred delete (start-up and the periodic `flush-deletes` task)."""
        for r in self.store.db.execute("SELECT DISTINCT pack_name FROM pending_deletes").fetchall():
            await self._flush_deletes(r["pack_name"])

    async def _flush_deletes(self, pack: str) -> None:
        """Deferred deletes of a pack's last sticker, now that the pack has another one."""
        pend = self.store.db.execute("SELECT sticker_id FROM pending_deletes WHERE pack_name=?", (pack,)).fetchall()
        if not pend:
            return
        try:
            async with self._pack_lock(pack):
                sset = await self.get_set(pack)
                for p in pend:
                    row = self.store.sticker(p["sticker_id"])
                    if row is None or row["status"] != "removed":
                        # row gone, or restored / revived meanwhile: this delete must NOT run
                        self.store.db.execute("DELETE FROM pending_deletes WHERE sticker_id=?", (p["sticker_id"],))
                        continue
                    if sset is not None:
                        if len(sset.stickers) <= 1:
                            return   # still the pack's only sticker: wait for another add
                        await self._delete_from_listing(row, sset)
                        sset = await self.get_set(pack)
                    self.store.db.execute("DELETE FROM pending_deletes WHERE sticker_id=?", (p["sticker_id"],))
        except Exception as e:  # noqa: BLE001 - try again after the next add
            log.warning("Deferred delete in %s failed: %s", pack, redact(str(e)))


    # ------------------------------------------------------- kind packs (bestof, emoji ...)
    # A feature registers a PackKind (`app.pack_kind`). Its packs live in `kind_packs`, NOT in `packs`, so the
    # main stream, /packs, /rebuild and discover() never see them. Everything below follows the same
    # look-first rule as the main stream: a mutation that may have been applied is never blindly resent.
    def register_kind(self, pk: PackKind) -> None:
        pat = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
        if not pat.match(pk.infix) or pk.infix != clean(pk.infix):
            raise ValueError(f"bad pack infix {pk.infix!r} (lowercase letters, digits, single underscores)")
        if pk.sticker_type not in ("regular", "custom_emoji"):
            raise ValueError(f"bad sticker_type {pk.sticker_type!r}")
        if pk.kind in self.kinds:
            raise ValueError(f"pack kind {pk.kind!r} is already registered")
        if pk.infix == clean(self.cfg.pack_basename) or any(k.infix == pk.infix for k in self.kinds.values()):
            raise ValueError(f"pack infix {pk.infix!r} is already used")
        self.kinds[pk.kind] = pk

    def _kind(self, kind: str) -> PackKind:
        try:
            return self.kinds[kind]
        except KeyError:
            raise ValueError(f"unknown pack kind {kind!r}") from None

    async def discover_kinds(self) -> None:
        """Re-read every kind pack we know (a vanished one is forgotten and its name burned) and adopt packs
        of our naming that exist on Telegram but not in the database."""
        for kind, pk in self.kinds.items():
            try:
                for r in self.store.kind_packs(kind):
                    sset = await self.get_set(r["name"])
                    if sset is None:
                        log.warning("Kind pack %s no longer exists; forgetting it", r["name"])
                        self.store.drop_kind_pack(r["name"])
                    else:
                        self.store.upsert_kind_pack(kind, r["name"], r["idx"], sset.title, len(sset.stickers),
                                                    len(sset.stickers) >= pk.cap)
                misses, i = 0, 1
                while misses < 3 and i < 200:
                    name = pack_name(pk.infix, i, self.bot_username)
                    i += 1
                    if self.store.kind_pack(name) or self.store.burned(name):
                        continue
                    sset = await self.get_set(name)
                    if sset is None:
                        misses += 1
                        continue
                    misses = 0
                    self.store.upsert_kind_pack(kind, name, i - 1, sset.title, len(sset.stickers),
                                                len(sset.stickers) >= pk.cap)
                    log.info("Adopted existing %s pack %s", kind, name)
            except Exception:  # noqa: BLE001 - kinds are secondary; hoovering must still start
                log.exception("Discovery of %s packs failed", kind)

    def _owner_check(self, e: Exception) -> None:
        if errors.is_owner_unreachable(getattr(e, "message", "") or str(e)):
            raise OwnerUnreachable("the owner must open a DM with the bot and press Start first") from e

    async def add_into_pack(self, name: str, inp: InputSticker, op: str, key: str) -> list:
        """Add to a named pack, look-first, marker `inflight:<op>:<key>`. Returns the stickers that were not in
        the pack before the send, in order (never empty: a listing that does not show the sticker yet raises
        Transient with the marker kept, so the retry looks first and never sends twice). Definite refusals
        (BadRequest / Forbidden) raise after the marker is cleared; Transient keeps the marker so the retry
        looks before it sends."""
        m = self._inflight(op, key)
        if m and m["pack"] == name:     # an earlier attempt of this job may have been applied: look first
            new = await self._new_since(name, set(m["before"]))
            if new:
                self._clear_inflight(op, key)
                return new
            if m.get("sent"):           # the send itself succeeded earlier: it IS applied, the listing just lags
                raise Transient(f"add to {name} not visible in the listing yet")
            self._clear_inflight(op, key)
        sset = await self.get_set(name)
        if sset is None:
            raise TelegramBadRequest(_METHOD, "Bad Request: STICKERSET_INVALID")
        before = {s.file_unique_id for s in sset.stickers}
        self._mark_inflight(op, key, name, before)
        new: list | None = None
        try:
            for send in range(4):
                try:
                    await self.tg(lambda: self.bot.add_sticker_to_set(
                        user_id=self.cfg.owner_id, name=name, sticker=inp), f"add to {name}", retry_net=False)
                    # a definite success: from here on it is never sent again, whatever the listing shows
                    self.store.inflight_put(op, key, {"pack": name, "before": sorted(before), "sent": True})
                    break
                except Ambiguous as e:
                    log.warning("%s; looking before resending", e)
                    new = await self._new_since(name, before)
                    if new:
                        break
                    new = None
                    await self.sleep(2 ** (send + 1))
            else:
                raise Transient(f"add to {name} kept failing")
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            self._clear_inflight(op, key)
            self._owner_check(e)
            raise
        if new is None:
            new = await self._new_since(name, before)   # a Transient here keeps the marker: the retry looks first
        if not new:   # the send succeeded but the listing does not show it yet: keep the marker (sent), retry later
            raise Transient(f"add to {name} not visible in the listing yet")
        self._clear_inflight(op, key)
        return new

    async def _create_kind_pack(self, pk: PackKind, inp: InputSticker, key: str) -> tuple[str, list]:
        m = self._inflight("kcreate", key)
        if m:   # an earlier attempt of this job may have created it: look first
            mine = await self.get_set(m["pack"])
            self._clear_inflight("kcreate", key)
            if mine is not None and mine.stickers:
                self.store.upsert_kind_pack(pk.kind, m["pack"], self._index_of(m["pack"]) or 1, mine.title,
                                            len(mine.stickers), len(mine.stickers) >= pk.cap)
                return m["pack"], list(mine.stickers)
        idx = self.store.next_kind_index(pk.infix, pk.kind)
        for _ in range(200):
            name = pack_name(pk.infix, idx, self.bot_username)
            if self.store.burned(name):
                idx += 1
                continue
            existing = await self.get_set(name)
            if existing is not None:
                n = len(existing.stickers)   # a pack of ours we did not know about: adopt it
                self.store.upsert_kind_pack(pk.kind, name, idx, existing.title, n, n >= pk.cap)
                if n < pk.cap:
                    raise _Adopted(name)
                idx += 1
                continue
            title = pk.title(idx)
            ambiguous = taken = False
            self._mark_inflight("kcreate", key, name)
            for send in range(4):
                try:
                    await self.tg(lambda: self.bot.create_new_sticker_set(
                        user_id=self.cfg.owner_id, name=name, title=title, stickers=[inp],
                        sticker_type=pk.sticker_type), f"create {name}", retry_net=False)
                    break
                except Ambiguous as e:
                    ambiguous = True
                    log.warning("%s; looking before resending", e)
                    mine = await self.get_set(name)
                    if mine is not None and mine.stickers:
                        self._clear_inflight("kcreate", key)
                        self.store.upsert_kind_pack(pk.kind, name, idx, mine.title, len(mine.stickers), False)
                        return name, list(mine.stickers)
                    await self.sleep(2 ** (send + 1))
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    self._clear_inflight("kcreate", key)
                    self._owner_check(e)
                    if isinstance(e, TelegramBadRequest) and errors.is_name_taken(e.message):
                        if ambiguous:
                            mine = await self.get_set(name)
                            if mine is not None and mine.stickers:
                                self.store.upsert_kind_pack(pk.kind, name, idx, mine.title, len(mine.stickers), False)
                                return name, list(mine.stickers)
                        taken = True
                        self.store.db.execute("INSERT OR IGNORE INTO burned_names(name, idx) VALUES(?,NULL)", (name,))
                        log.warning("Pack name %s is occupied (maybe a deleted pack); never reusing it", name)
                        break
                    raise
            else:
                raise Transient(f"create {name} kept failing")
            if taken:
                idx += 1
                continue
            mine = await self.get_set(name)   # a Transient here keeps the marker: the retry finds the pack
            self._clear_inflight("kcreate", key)
            stickers = list(mine.stickers) if mine is not None else []
            self.store.upsert_kind_pack(pk.kind, name, idx, pk.title(idx), max(1, len(stickers)), False)
            log.info("Created %s pack %s", pk.kind, name)
            return name, stickers
        raise Permanent("no free pack name")

    async def add_to_kind(self, kind: str, inp: InputSticker, key: str) -> Added:
        """Add a sticker to the current pack of a registered kind (creating or rolling over as needed).
        `key` names this mutation (e.g. "bestof:12:2"): it keys the look-first marker, so a retry of the same
        job never adds twice. Upload copies from archive bytes (`BufferedInputFile`), not by the main sticker's
        file_id. Raises OwnerUnreachable / Transient / Permanent like the main stream."""
        pk = self._kind(kind)
        for _ in range(6):
            row = self.store.current_kind_pack(kind, pk.cap)
            if row is None:
                try:
                    name, stickers = await self._create_kind_pack(pk, inp, key)
                except _Adopted:
                    continue
                last = stickers[-1] if stickers else None
                return Added(name, True, last.file_id if last else "", last.file_unique_id if last else "",
                             max(1, len(stickers)))
            name = row["name"]
            try:
                new = await self.add_into_pack(name, inp, "kadd", key)
            except TelegramBadRequest as e:
                if is_full_error(e.message):
                    log.info("Pack %s is full according to Telegram; rolling over", name)
                    self.store.mark_kind_full(name)
                    continue
                if is_missing_set_error(e.message):
                    log.warning("Pack %s vanished; forgetting it", name)
                    self.store.drop_kind_pack(name)
                    continue
                raise
            sset = self.store.get(f"listing:{name}", [])
            count = len(sset) or row["count"] + 1
            self.store.set_kind_count(name, count, pk.cap)
            last = new[-1] if new else None
            self._wake_unlinks(name)
            return Added(name, False, last.file_id if last else "", last.file_unique_id if last else "", count)
        raise Permanent("could not find a pack with room")

    async def replace_in(self, pack: str, old_file_id: str, inp: InputSticker, key: str) -> Added:
        """replaceStickerInSet, look-first. "Applied" means the pack's uid set differs from the set before the
        send, so replacing a sticker with an identical document is a no-op that is simply resent (harmless).
        Returns the new sticker's ids ("" if the listing lags). A definite refusal raises after the marker is
        cleared."""
        m = self._inflight("krepl", key)
        cur = await self.get_set(pack)
        if cur is None:
            raise TelegramBadRequest(_METHOD, "Bad Request: STICKERSET_INVALID")
        uids = {s.file_unique_id for s in cur.stickers}
        if m and m["pack"] == pack:
            self._clear_inflight("krepl", key)
            if uids != set(m["before"]):          # an earlier attempt was applied
                return self._replaced(pack, cur, set(m["before"]))
        self._mark_inflight("krepl", key, pack, uids)
        applied: Any = None
        try:
            for send in range(4):
                try:
                    await self.tg(lambda: self.bot.replace_sticker_in_set(
                        user_id=self.cfg.owner_id, name=pack, old_sticker=old_file_id, sticker=inp),
                        f"replace in {pack}", retry_net=False)
                    break
                except Ambiguous as e:
                    log.warning("%s; looking before resending", e)
                    now = await self.get_set(pack)
                    if now is not None and {s.file_unique_id for s in now.stickers} != uids:
                        applied = now
                        break
                    await self.sleep(2 ** (send + 1))
            else:
                raise Transient(f"replace in {pack} kept failing")
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            self._clear_inflight("krepl", key)
            self._owner_check(e)
            raise
        if applied is None:
            applied = await self.get_set(pack)   # a Transient here keeps the marker: the retry looks first
        self._clear_inflight("krepl", key)
        return self._replaced(pack, applied, uids)

    def _replaced(self, pack: str, sset: Any, before: set[str]) -> Added:
        new = [s for s in (sset.stickers if sset else []) if s.file_unique_id not in before]
        last = new[-1] if new else None
        n = len(sset.stickers) if sset else 0
        return Added(pack, False, last.file_id if last else "", last.file_unique_id if last else "", n)

    async def _drop(self, pack: str, file_id: str | None, uid: str | None = None) -> str:
        async with self._pack_lock(pack):
            return await self._drop_locked(pack, file_id, uid)

    async def _drop_locked(self, pack: str, file_id: str | None, uid: str | None) -> str:
        sset = await self.get_set(pack)
        match = [s for s in (sset.stickers if sset else []) if (file_id and s.file_id == file_id)] or \
                [s for s in (sset.stickers if sset else []) if uid and s.file_unique_id == uid]
        if not match:
            return "gone"
        if len(sset.stickers) <= 1:
            return "last"      # never delete a pack's last sticker
        await self.tg(lambda: self.bot.delete_sticker_from_set(sticker=match[0].file_id), "delete")
        n = len(sset.stickers) - 1
        kp = self.store.kind_pack(pack)
        if kp is not None:
            self.store.set_kind_count(pack, n, self.kinds[kp["kind"]].cap if kp["kind"] in self.kinds else self.cfg.pack_limit)
        elif self.store.pack(pack) is not None:
            self.store.set_pack_count(pack, n, self.cfg.pack_limit)
        return "deleted"

    async def drop_from(self, pack: str, file_id: str) -> bool:
        """Delete one sticker from a pack (idempotent; retried on network errors). False when it was already
        gone or is the pack's only sticker (never deleted)."""
        return await self._drop(pack, file_id) == "deleted"

    async def _op_unlink(self, payload: dict) -> tuple[str, str]:
        """Delete a dropped copy from its kind pack. The pack's last sticker waits (up to 14 days)."""
        res = await self._drop(payload["pack"], payload.get("file_id"), payload.get("uid"))
        if res == "last":
            st = payload.setdefault("_state", {})
            st.setdefault("first", self.now())
            if self.now() - st["first"] > 14 * 86400:
                return SKIPPED, "last sticker of its pack: left in place"
            raise Defer(6 * 3600, "last sticker of its pack")
        return (OK, "deleted") if res == "deleted" else (SKIPPED, "already gone")


class _Adopted(Exception):
    """Internal: _create_pack found an existing pack with room; retry placement."""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


from aiogram.methods import GetMe as _GetMe  # noqa: E402

_METHOD = _GetMe()   # a method object for building TelegramBadRequest by hand
