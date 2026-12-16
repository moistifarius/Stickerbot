"""The veto panel: ONE silent message in the group with a cross button per open offer."""
from __future__ import annotations

import asyncio
import html
import logging
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from stickerbot import errors
from stickerbot.redact import redact

from .offers import Offer, Offers

if TYPE_CHECKING:  # pragma: no cover
    from stickerbot.app import App

log = logging.getLogger("stickerbot")

SEND_RETRY = 15.0


def per_row(n: int, max_per_row: int) -> int:
    """1..12 offers: 4 per row; 13..24: 5..8 (always 3 rows at most, within max_per_row)."""
    return max(1, min(max_per_row, max(4, -(-n // 3))))


def keyboard(offers: list[Offer], max_per_row: int, style: str = "") -> InlineKeyboardMarkup:
    offers = sorted(offers, key=lambda o: o.id)
    extra = {"style": style} if style else {}
    btns = [InlineKeyboardButton(text=("❌ " + o.label).strip(), callback_data=f"v:{o.id}", **extra) for o in offers]
    n = per_row(len(btns), max_per_row)
    return InlineKeyboardMarkup(inline_keyboard=[btns[i:i + n] for i in range(0, len(btns), n)])


def is_gone(msg: str) -> bool:
    return errors.has(msg, "message to edit not found", "message_id_invalid", "message can't be edited")


class Panel:
    def __init__(self, app: "App", offers: Offers, kv, *, text: str, reply: bool, per_row: int, style: str,
                 panel_seconds: int, ttl: float) -> None:
        self.app, self.offers = app, offers
        self.text, self.reply, self.per_row, self.style = text, reply, per_row, style
        self.panel_seconds, self.ttl = panel_seconds, ttl
        self.kv = kv
        self._lock = asyncio.Lock()
        self._hold_until = 0.0            # no Telegram call before this (failed send, flood)

    def _kb(self, open_: list[Offer]) -> InlineKeyboardMarkup:
        return keyboard(open_, self.per_row, self.style)

    def _key(self, chat: int) -> str:
        return "panel" if chat == self.app.group_id() else f"panel:{chat}"

    async def render(self, *, first_only: bool = False) -> None:
        """One panel per bound group that has open offers."""
        async with self._lock:
            open_ = self.offers.open()
            for chat in sorted(self.app.groups() | {o.chat_id for o in open_}):
                await self._render_chat(chat, [o for o in open_ if o.chat_id == chat], first_only)

    async def _render_chat(self, chat: int, open_: list[Offer], first_only: bool) -> None:
        now = self.app.clock.now()
        panel = self.kv.get(self._key(chat))
        if panel is None:
            if open_ and now >= self._hold_until:
                await self._send(chat, open_)
            return
        if first_only:
            return
        if not open_:
            await self._delete(panel)
            return
        shown = list(panel.get("shown", []))
        new = [o for o in open_ if o.id not in shown]
        stale = self.offers.stale_in(shown)
        if not new and not stale:
            return
        if now < self._hold_until:
            return
        if new and now - panel["sent_at"] >= self.panel_seconds:
            await self._repost(panel, open_)
            return
        await self._edit(panel, open_)

    # ---- primitives
    async def _call(self, make):
        """One Telegram call, never waiting out a flood: returns (result, error)."""
        try:
            return await make(), None
        except TelegramRetryAfter as e:
            self._hold_until = self.app.clock.now() + float(e.retry_after) + 0.5
            log.warning("veto panel: flood control, holding calls for %ss", e.retry_after)
            return None, e
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - best effort, the add never depends on the panel
            log.warning("veto panel call failed: %s", redact(str(e)))
            return None, e

    async def _send(self, chat: int, open_: list[Offer]) -> bool:
        app, now = self.app, self.app.clock.now()
        rp = ReplyParameters(message_id=open_[-1].message_id, allow_sending_without_reply=True) if self.reply else None
        m, err = await self._call(lambda: app.bot.send_message(
            chat, html.escape(self.text), disable_notification=True, reply_parameters=rp,
            reply_markup=self._kb(open_)))
        mid = getattr(m, "message_id", None)
        if mid is None:
            if err is not None and not isinstance(err, TelegramRetryAfter):
                self._hold_until = max(self._hold_until, now + SEND_RETRY)
            return False
        ids = [o.id for o in open_]
        with app.store.tx():
            self.kv.put(self._key(chat), {"chat_id": chat, "message_id": mid, "sent_at": now, "shown": ids})
            self.offers.mark_shown(ids)
            app.store.schedule_delete(chat, mid, self.ttl)      # safety net if we never delete it ourselves
        await app.resolve("veto-unseen")
        return True

    async def _edit(self, panel: dict, open_: list[Offer]) -> None:
        app = self.app
        _, err = await self._call(lambda: app.bot.edit_message_reply_markup(
            chat_id=panel["chat_id"], message_id=panel["message_id"], reply_markup=self._kb(open_)))
        msg = str(getattr(err, "message", err)) if err is not None else ""
        if err is None or (isinstance(err, TelegramBadRequest) and errors.is_not_modified(msg)):
            ids = [o.id for o in open_]
            with app.store.tx():
                self.kv.put(self._key(panel["chat_id"]), {**panel, "shown": ids})
                self.offers.mark_shown(ids)
            await app.resolve("veto-unseen")
        elif isinstance(err, TelegramBadRequest) and is_gone(msg):
            self.kv.delete(self._key(panel["chat_id"]))
            app.store.clear_delete(panel["chat_id"], panel["message_id"])
            if self.app.clock.now() >= self._hold_until:
                await self._send(panel["chat_id"], open_)
        # anything else: unknown, change nothing, the next tick tries again

    async def _repost(self, panel: dict, open_: list[Offer]) -> None:
        if await self._send(panel["chat_id"], open_):
            await self._drop_message(panel)

    async def _delete(self, panel: dict) -> None:
        await self._drop_message(panel)
        self.kv.delete(self._key(panel["chat_id"]))

    async def _drop_message(self, panel: dict) -> None:
        app = self.app
        _, err = await self._call(lambda: app.bot.delete_message(panel["chat_id"], panel["message_id"]))
        if err is None or (isinstance(err, TelegramBadRequest) and "not found" in str(err).casefold()):
            app.store.clear_delete(panel["chat_id"], panel["message_id"])   # else the autodelete row retries
