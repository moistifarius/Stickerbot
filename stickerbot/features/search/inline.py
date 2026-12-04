"""Inline search: the member gate, paging, answers (ONE helper hard-codes is_personal), picks, rejected pages."""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import (ChosenInlineResult, InlineQuery, InlineQueryResultCachedSticker,
                           InlineQueryResultsButton)

from ...errors import has
from . import query as Q

log = logging.getLogger("stickerbot")

DENY_INTERVAL = 2.0
DENY_TRACK_MAX = 1000
MAX_SUSPECT_HOLD = 86400.0
SUSPECT_MEMORY = 86400.0
_DIGITS = re.compile(r"[0-9]{1,4}")           # ASCII only: str.isdigit() would accept other scripts
_RESULT_ID = re.compile(r"[0-9]{1,12}")


def parse_offset(raw: str | None) -> int | None:
    """'' / None -> 0; 1 to 4 ASCII digits <= MAX_OFFSET -> the value; anything else -> None (an offset we
    never issued gets an EMPTY last page, never page 1 again)."""
    if not raw:
        return 0
    if not _DIGITS.fullmatch(raw):
        return None
    n = int(raw)
    return n if n <= Q.MAX_OFFSET else None


def allowed(app, user_id: int | None) -> bool:
    """The ONE access check of this feature: owner, ALLOWED_USERS, or seen in the BOUND group. Decided from
    primitives, not from role_of: TRUST_MEMBERS promotes a stale member row to `trusted`, and with no group
    bound a lingering row proves nothing (fail closed)."""
    if user_id is None:
        return False
    if user_id == app.cfg.owner_id or user_id in app.cfg.allowed_users:
        return True
    return app.group_id() is not None and app.members.is_member(user_id)


async def answer(bot, q: InlineQuery, results: list, *, cache: int = 0, next_offset: str = "",
                 button: InlineQueryResultsButton | None = None) -> bool:
    """THE only call site of answerInlineQuery. is_personal is ALWAYS True: the answer depends on who asks
    (membership, recents), so Telegram must never show one user's page to another.

    Returns False only for a DEFINITE refusal of a non-empty page (HTTP 400/403 other than "query is too old").
    A late query, a flood wait, a network error and a refused empty answer return True: nothing to blame."""
    try:
        await bot.answer_inline_query(inline_query_id=q.id, results=results, cache_time=cache,
                                      is_personal=True, next_offset=next_offset or None, button=button)
        return True
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        text = getattr(e, "message", None) or str(e)
        late = has(text, "query is too old", "QUERY_ID_INVALID", "response timeout")
        log.warning("answerInlineQuery refused (%d results%s): %s", len(results),
                    ", late" if late else "", text[:120])
        return late or not results
    except TelegramAPIError as e:
        log.warning("answerInlineQuery failed: %s", str(e)[:120])
        return True


class Inline:
    def __init__(self, app, settings: Any, ew_getter):
        self.app = app
        self.s = settings
        self.ew = ew_getter
        self.deny_last: dict[int, float] = {}

    # ------------------------------------------------------------------ inline queries
    async def on_inline(self, q: InlineQuery) -> None:
        app = self.app
        uid = q.from_user.id
        now = app.clock.now()
        if not allowed(app, uid):
            if now - self.deny_last.get(uid, float("-inf")) < DENY_INTERVAL:
                return
            if len(self.deny_last) >= DENY_TRACK_MAX:
                self.deny_last.clear()
            self.deny_last[uid] = now
            button = (InlineQueryResultsButton(text=self.s.deny_text, start_parameter="denied")
                      if self.s.deny_text else None)
            await answer(app.bot, q, [], cache=0, button=button)
            return
        offset = parse_offset(q.offset)
        if offset is None:
            await answer(app.bot, q, [])
            return
        t0 = time.monotonic()
        try:
            page = Q.run(app.store, self.ew(), q.query, limit=Q.PAGE, offset=offset, user_id=uid,
                         recents=self.s.recents > 0, formats=self.s.formats, now=now)
            results = [InlineQueryResultCachedSticker(id=str(h.id), sticker_file_id=h.file_id) for h in page.hits]
        except Exception:  # noqa: BLE001 - a corrupt index must still get an answer; never log the query
            log.exception("inline search failed")
            await answer(app.bot, q, [])
            return
        nxt = str(offset + Q.PAGE) if page.more and offset + Q.PAGE <= Q.MAX_OFFSET else ""
        cache = self.s.cache_seconds if results else 0
        ok = await answer(app.bot, q, results, cache=cache, next_offset=nxt)
        log.debug("inline: user query_len=%d offset=%d results=%d %.1f ms", len(q.query or ""), offset,
                  len(results), (time.monotonic() - t0) * 1000)
        if not ok and results:
            await self.bad_page(page.hits)

    # ------------------------------------------------------------------ chosen results
    async def on_chosen(self, c: ChosenInlineResult) -> None:
        keep = self.s.recents
        if keep <= 0 or not _RESULT_ID.fullmatch(c.result_id or ""):
            return
        app = self.app
        if not allowed(app, c.from_user.id):
            return
        sid, uid = int(c.result_id), c.from_user.id
        db = app.store.db
        with app.store.tx():
            if db.execute("SELECT 1 FROM search_live WHERE id=?", (sid,)).fetchone() is None:
                return
            db.execute("INSERT INTO search_picks(user_id, sticker_id, ts) VALUES (?,?,?) "
                       "ON CONFLICT(user_id, sticker_id) DO UPDATE SET ts = excluded.ts",
                       (uid, sid, app.clock.now()))
            db.execute("DELETE FROM search_picks WHERE user_id = ? AND sticker_id NOT IN ("
                       "SELECT sticker_id FROM search_picks WHERE user_id = ? "
                       "ORDER BY ts DESC, sticker_id DESC LIMIT ?)", (uid, uid, keep))

    # ------------------------------------------------------------------ rejected pages
    async def bad_page(self, hits: list[Q.Hit]) -> None:
        """One unusable file_id makes Telegram refuse the WHOLE page and it does not say which. Hide every
        sticker of the page for `INLINE_SUSPECT_SECONDS` (doubling on each repeat, at most a day). Bounded by
        the clock alone: nothing waits for a job. The owner is alerted with numbers only."""
        app, s = self.app, self.s
        now = app.clock.now()
        with app.store.tx():
            for h in hits:
                app.store.db.execute(
                    "INSERT INTO search_suspect(sticker_id, pack, file_id, strikes, marked_at, until) "
                    "VALUES (?,?,?,1,?,?) ON CONFLICT(sticker_id) DO UPDATE SET "
                    "strikes = strikes + 1, pack = excluded.pack, file_id = excluded.file_id, "
                    "marked_at = excluded.marked_at, "
                    "until = excluded.marked_at + min(?, ? * (1 << min(strikes - 1, 20)))",
                    (h.id, h.pack_name, h.file_id, now, now + s.suspect_seconds, MAX_SUSPECT_HOLD, s.suspect_seconds))
        packs = len({h.pack_name for h in hits})
        for pack, strikes in app.store.db.execute(
                "SELECT pack, MAX(strikes) FROM search_suspect WHERE sticker_id IN (%s) GROUP BY pack" % ",".join("?" * len(hits)),
                [h.id for h in hits]).fetchall():
            hold = 0.0 if strikes <= 1 else max(0.0, min(MAX_SUSPECT_HOLD, s.suspect_seconds * (1 << (strikes - 2))) - 60)
            app.enqueue("search-resync", {"pack": pack}, priority=0, dedup=f"search-resync:{pack}", delay=hold)
        log.warning("inline search: Telegram refused a page of %d stickers from %d packs (ids %s)",
                    len(hits), packs, [h.id for h in hits][:60])
        await app.alert("Inline search", f"Telegram refused a result page ({len(hits)} stickers, {packs} packs). "
                        "They are hidden for a while.", key="search-bad-page")
