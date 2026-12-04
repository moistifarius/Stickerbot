"""Helpers for the export tests: a bot that answers sendDocument, seeding, unzipping."""
from __future__ import annotations

import io
import json
import os
import zipfile
from types import SimpleNamespace

from aiogram.exceptions import (ClientDecodeError, TelegramBadRequest, TelegramEntityTooLarge,
                                TelegramForbiddenError)
from aiogram.methods import GetMe

from helpers import GROUP, RANDO, RecBot, run

M = GetMe()


def big_webp(i: int, kb: int = 40) -> bytes:
    """A file that is recognised as webp by its header, `kb` KiB long, distinct per `i`."""
    head = b"RIFF" + (kb * 1024 - 8).to_bytes(4, "little") + b"WEBP"
    return head + (str(i).encode() * 64 + os.urandom(0)).ljust(kb * 1024 - len(head), b"\x07")


class ExportBot(RecBot):
    """RecBot that also answers SendDocument: records what was sent, can fail on demand.

    faults: list of (when, exception) consumed one per send; when = "before" (not delivered) or "after"
    (delivered, then the exception). limit = (max_bytes, mode): a larger file is refused like Telegram might.
    hang: the call never answers."""

    docs: list
    attempts: list
    faults: list
    limit: tuple | None
    hang: bool

    def setup_export(self):
        self.docs, self.attempts, self.faults, self.limit, self.hang = [], [], [], None, False
        self.workdir_listing = []
        return self

    async def __call__(self, method, request_timeout=None):
        if type(method).__name__ != "SendDocument":
            return await super().__call__(method, request_timeout)
        self.sent.append(("SendDocument", method))
        doc = method.document
        path = doc.path
        data = open(path, "rb").read()
        rec = {"chat_id": method.chat_id, "name": doc.filename, "data": data, "caption": method.caption,
               "silent": method.disable_notification, "timeout": request_timeout}
        self.attempts.append(rec)
        self.workdir_listing.append(sorted(p.name for p in path.parent.iterdir()))
        if self.hang:
            import asyncio
            await asyncio.sleep(3600)
        when, exc = self.faults.pop(0) if self.faults else (None, None)
        if when == "before":
            raise exc
        if method.chat_id in self.fake.dm_closed:
            raise TelegramForbiddenError(M, "Forbidden: bot can't initiate conversation with a user")
        if self.limit and len(data) > self.limit[0]:
            mode = self.limit[1]
            if mode == "413json":
                raise TelegramEntityTooLarge(M, "Request Entity Too Large")
            if mode == "400":
                raise TelegramBadRequest(M, "Bad Request: file is too big")
            if mode == "413html":
                raise ClientDecodeError("bad json", ValueError("x"), "<html>413</html>")
        self.docs.append(rec)
        if when == "after":
            raise exc
        return SimpleNamespace(message_id=9000 + len(self.docs), chat=SimpleNamespace(id=method.chat_id))


def install(h) -> ExportBot:
    """Turn the harness bot into an ExportBot (same object, so the app keeps using it)."""
    h.bot.__class__ = ExportBot
    return h.bot.setup_export()


async def seed(h, n: int, *, start: int = 0, kb: int | None = None, user: int = RANDO) -> list[int]:
    """n distinct group stickers from `user`, drained; returns the catalogue ids in order."""
    for i in range(start, start + n):
        h.fake.files[f"Fs{i}"] = big_webp(i, kb) if kb else _small(i)
        await h.send(h.msg(user=user, chat=GROUP, **h.sticker(f"s{i}")))
    await h.drain()
    return [r["id"] for r in h.store.db.execute("SELECT id FROM stickers ORDER BY id")][start:start + n]


def _small(i: int) -> bytes:
    from helpers import webp_bytes
    return webp_bytes(((i * 67) % 256, (i * 131 + 40) % 256, (i * 29 + 200) % 256), size=(32 + i % 40, 32 + i // 40 % 40))


def unarchive(h, sticker_id: int, *, backfill: str = "pending") -> None:
    """Make a row look like one the backfill has not reached (pending) or gave up on (failed)."""
    h.store.update_sticker(sticker_id, archive=None)
    failed = [x for x in h.store.get("backfill_failed", []) if x != sticker_id]
    if backfill == "failed":
        failed.append(sticker_id)
    h.store.put("backfill_failed", failed)


def unzip(data: bytes) -> tuple[list[str], dict, zipfile.ZipFile]:
    zf = zipfile.ZipFile(io.BytesIO(data))
    return zf.namelist(), json.loads(zf.read("manifest.json")), zf
