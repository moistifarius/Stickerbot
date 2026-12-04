"""Hook registry for features. Every call is exception-isolated; `admit` fails CLOSED.

Hooks (all async except `changed`):
  admit(msg, job) -> reason | None     run at enqueue (msg given) AND in the worker right before the add
                                       (msg None). A raising hook refuses (fail closed).
  identify(ctx) -> Verdict | None      first non-None verdict wins (same | similar | blocked); verdicts only
  render(ctx) -> bytes | None          jobs with `job["render"]` (a picture made by a feature, no file to download): the
                                       first callback that returns bytes wins; its exceptions propagate (Permanent /
                                       Transient end or retry the job); `identify` is skipped for such jobs
  prepare(ctx)                         ALL callbacks run (by order), after identify and before transform, for
                                       both kinds: where keywords / emoji are set (ctx.keywords, ctx.emoji_list)
  transform(ctx)                       media jobs: may replace ctx.data / ctx.clip_start; ordered by `order`
  added(row, ctx)                      after the catalogue row is written
  archived(row, data)                  after the file is archived
  outcome(job, outcome, detail)        after every job finished
  removed(row, by, reason)             after a sticker is marked removed, before the Telegram delete
  startup()                            once, after the hoover started
  changed(sticker_id)                  SYNC, after any catalogue row change; no I/O
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import HookAbort

log = logging.getLogger("stickerbot")

NAMES = ("admit", "identify", "render", "prepare", "transform", "added", "archived", "outcome", "removed", "startup", "changed")

# Seconds a hook may take (None = no limit). A timeout is logged and treated like an exception:
# fail-open, except `admit`, which refuses. Override per hook with `on(..., timeout=...)`.
DEFAULT_TIMEOUTS: dict[str, float | None] = {
    "render": 60.0, "transform": 120.0, "startup": 30.0, "added": 15.0, "outcome": 15.0, "removed": 15.0,
}


@dataclass
class Verdict:
    kind: str                  # same | similar | blocked
    row_id: int | None = None  # the catalogue row it is the same/similar as
    detail: str = ""

    def __post_init__(self):
        if self.kind not in ("same", "similar", "blocked"):
            raise ValueError(f"bad verdict kind {self.kind!r}")


@dataclass
class Ctx:
    """Everything a hook may look at while one sticker is being added."""
    job: dict
    kind: str                  # sticker | media
    fmt: str = "static"        # static | animated | video (what will be uploaded)
    data: bytes | None = None  # original bytes (transform may replace; for media this is converted afterwards)
    sha256: str = ""
    emoji_list: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    caption: str | None = None
    source_set: str | None = None
    source_title: str | None = None
    adder_id: int | None = None
    chat_id: int | None = None
    message_id: int | None = None
    force: bool = False
    clip_start: float | None = None
    notes: dict = field(default_factory=dict)
    row: Any = None            # the catalogue row, set after the add
    late: bool = False         # the triggering message is older than LATE_SECONDS (backlog / downtime)

    @property
    def origin(self) -> str | None:
        """hoover | dm | steal | grab | command | gallery | rebuild"""
        return self.job.get("origin")


class Hooks:
    def __init__(self) -> None:
        self.fns: dict[str, list[tuple[int, str, Callable]]] = {n: [] for n in NAMES}
        self.timeouts: dict[tuple[str, Callable], float | None] = {}
        self.defaults: dict[str, float | None] = dict(DEFAULT_TIMEOUTS)

    # -- registration ---------------------------------------------------------
    def on(self, name: str, fn: Callable, order: int = 0, owner: str = "", timeout: float | None = None) -> Callable:
        """Register `fn` for hook `name`. Every list is sorted by `order` (stable: ties keep registration
        order). `timeout` overrides the hook's default time limit (see DEFAULT_TIMEOUTS)."""
        if name not in self.fns:
            raise ValueError(f"unknown hook {name!r}")
        if name == "changed" and inspect.iscoroutinefunction(fn):
            raise TypeError("the `changed` hook is synchronous")
        self.fns[name].append((order, owner, fn))
        self.fns[name].sort(key=lambda t: t[0])
        if timeout is not None:
            self.timeouts[(name, fn)] = timeout
        return fn

    def snapshot(self) -> dict[str, list]:
        return {n: list(v) for n, v in self.fns.items()}

    def restore(self, snap: dict[str, list]) -> None:
        for n, v in snap.items():
            self.fns[n][:] = v

    def _list(self, name: str) -> list[Callable]:
        return [fn for _, _, fn in self.fns[name]]

    # -- invocation -------------------------------------------------------------
    async def _call(self, name: str, fn: Callable, *args):
        res = fn(*args)
        if not inspect.isawaitable(res):
            return res
        limit = self.timeouts.get((name, fn), self.defaults.get(name))
        if limit is None:
            return await res
        try:
            return await asyncio.wait_for(res, limit)   # on timeout the hook is cancelled (its `finally` runs)
        except asyncio.TimeoutError:
            raise TimeoutError(f"{name} hook {getattr(fn, '__name__', fn)} timed out after {limit}s") from None

    async def admit(self, msg, job: dict) -> str | None:
        for fn in self._list("admit"):
            try:
                reason = await self._call("admit", fn, msg, job)
            except Exception as e:  # noqa: BLE001 - protective hook: fail closed
                log.exception("admit hook %s failed; refusing", getattr(fn, "__name__", fn))
                return f"admit hook error: {type(e).__name__}"
            if reason:
                return str(reason)
        return None

    async def identify(self, ctx: Ctx) -> Verdict | None:
        for fn in self._list("identify"):
            try:
                v = await self._call("identify", fn, ctx)
            except Exception:  # noqa: BLE001
                log.exception("identify hook %s failed", getattr(fn, "__name__", fn))
                continue
            if v is not None:
                return v
        return None

    async def render(self, ctx: Ctx) -> bytes | None:
        """First callback that returns bytes. NOT exception-isolated: Permanent / Transient must reach the worker."""
        for fn in self._list("render"):
            data = await self._call("render", fn, ctx)
            if data is not None:
                return data
        return None

    async def prepare(self, ctx: Ctx) -> None:
        """Every callback runs. HookAbort ends the job; any other exception is logged and skipped."""
        for fn in self._list("prepare"):
            try:
                await self._call("prepare", fn, ctx)
            except HookAbort:
                raise
            except Exception:  # noqa: BLE001
                log.exception("prepare hook %s failed", getattr(fn, "__name__", fn))

    async def transform(self, ctx: Ctx) -> None:
        """Fail-open (a broken transform leaves the media as it was), except HookAbort, which propagates."""
        for fn in self._list("transform"):
            try:
                await self._call("transform", fn, ctx)
            except HookAbort:
                raise
            except Exception:  # noqa: BLE001
                log.exception("transform hook %s failed", getattr(fn, "__name__", fn))

    async def fire(self, name: str, *args) -> None:
        for fn in self._list(name):
            try:
                await self._call(name, fn, *args)
            except Exception:  # noqa: BLE001
                log.exception("%s hook %s failed", name, getattr(fn, "__name__", fn))

    def changed(self, sticker_id: int) -> None:
        for fn in self._list("changed"):
            try:
                fn(sticker_id)
            except Exception:  # noqa: BLE001
                log.exception("changed hook %s failed", getattr(fn, "__name__", fn))
