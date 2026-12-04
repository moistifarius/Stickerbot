"""Helpers for the alerts tests: loopback ntfy / push-monitor servers and an app with the feature loaded."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from aiohttp import web
from aiohttp.test_utils import TestServer

import helpers as hp
from helpers import OWNER, H

PUSH_TOKEN = "pushtokenabc123"
NTFY_TOKEN = "ntfy-secret-token-1"
TOPIC = "topic-q7w8e9r0t1y2"


class FakeNtfy:
    def __init__(self):
        self.requests: list[dict] = []
        self.status, self.delay = 200, 0.0
        self.server: TestServer | None = None

    async def _post(self, request: web.Request):
        self.requests.append({"headers": dict(request.headers), "json": await request.json()})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status in (301, 302):
            return web.Response(status=self.status, headers={"Location": "/elsewhere"})
        return web.json_response({"ok": True}, status=self.status)

    async def start(self):
        app = web.Application()
        app.router.add_post("/", self._post)
        self.server = TestServer(app)
        await self.server.start_server()
        return self

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    async def stop(self):
        await self.server.close()


class FakePush:
    def __init__(self):
        self.requests: list[dict] = []
        self.status: int | None = None
        self.server: TestServer | None = None

    async def _get(self, request: web.Request):
        self.requests.append({"token": request.match_info["token"], "query": list(request.query.items())})
        if self.status is not None:
            return web.json_response({"ok": False}, status=self.status)
        ok = request.match_info["token"] == PUSH_TOKEN
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def start(self):
        app = web.Application()
        app.router.add_get("/api/push/{token}", self._get)
        self.server = TestServer(app)
        await self.server.start_server()
        return self

    def url_for(self, token: str = PUSH_TOKEN, query: str = "") -> str:
        return str(self.server.make_url(f"/api/push/{token}")) + query

    async def stop(self):
        await self.server.close()


@asynccontextmanager
async def servers():
    n, p = await FakeNtfy().start(), await FakePush().start()
    try:
        yield n, p
    finally:
        await n.stop()
        await p.stop()


def env(ntfy: FakeNtfy | None = None, push: FakePush | None = None, **over: str) -> dict:
    e: dict = {}
    if ntfy is not None:
        e.update(NTFY_URL=ntfy.url, NTFY_TOPIC=TOPIC)
    if push is not None:
        e["HEARTBEAT_URL"] = push.url_for()
    e.update(over)
    return e


def make(tmp_path, environ: dict | None = None, **cfg) -> H:
    return H(tmp_path, features=("alerts",), environ=dict(environ or {}), **cfg)


@asynccontextmanager
async def running(t: H, start: bool = True):
    """The hoover started, the startup hooks fired; on exit the app is closed (removes the log observer)."""
    if start:
        await t.h.start()
        await t.app.hooks.fire("startup")
    try:
        yield t
    finally:
        await t.app.close()


def st(t: H):
    return t.app.services["alerts"]


def owner_texts(t: H) -> list[str]:
    return [text for chat, text in t.fake.messages if chat == OWNER]


def alert_dms(t: H) -> list[str]:
    return [x for x in owner_texts(t) if x.startswith(("⚠️", "✅"))]


def alive(t: H) -> None:
    """Polling answered just now and the worker wrote its liveness file."""
    t.app.poll_ok_at = t.clock.now()
    t.h.heartbeat()


async def fail_adds(t: H, n: int, start: int = 0, text: str = "SOMETHING_WEIRD") -> None:
    from fakebot import bad
    for i in range(start, start + n):
        t.fake.fail_next["add" if t.fake.sets else "create"] = [bad(text)]
        await t.send(t.msg(user=hp.FRIEND, chat=hp.FRIEND, **t.sticker(f"fa{i}")))
        await t.drain()


async def add_ok(t: H, uid: str) -> None:
    await t.send(t.msg(user=hp.FRIEND, chat=hp.FRIEND, **t.sticker(uid)))
    await t.drain()


def log_errors(n: int = 1, logger: str = "stickerbot.sample", text: str = "boom") -> None:
    for _ in range(n):
        logging.getLogger(logger).error("failure: %s", text)


def poll_failure(cls: str = "TelegramConflictError") -> None:
    logging.getLogger("aiogram.dispatcher").error("Failed to fetch updates - %s: %s", cls, "x")
