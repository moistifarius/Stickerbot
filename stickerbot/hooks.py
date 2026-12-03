"""Hook registry for features. Every call is exception-isolated; `admit` fails CLOSED.

Hooks (all async except `changed`):
  admit(msg, job) -> reason | None     run at enqueue (msg given) AND in the worker right before the add
                                       (msg None). A raising hook refuses (fail closed).
  identify(ctx) -> Verdict | None      first non-None verdict wins (same | similar | blocked)
  transform(ctx)                       media jobs: may replace ctx.data / ctx.clip_start; ordered by `order`
  added(row, ctx)                      after the catalogue row is written
  archived(row, data)                  after the file is archived
  outcome(job, outcome, detail)        after every job finished
  startup()                            once, after the hoover started
  changed(sticker_id)                  SYNC, after any catalogue row change; no I/O
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("stickerbot")

NAMES = ("admit", "identify", "transform", "added", "archived", "outcome", "startup", "changed")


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


class Hooks:
    def __init__(self) -> None:
        self.fns: dict[str, list[tuple[int, str, Callable]]] = {n: [] for n in NAMES}

    # -- registration ---------------------------------------------------------
    def on(self, name: str, fn: Callable, order: int = 0, owner: str = "") -> Callable:
        if name not in self.fns:
            raise ValueError(f"unknown hook {name!r}")
        if name == "changed" and inspect.iscoroutinefunction(fn):
            raise TypeError("the `changed` hook is synchronous")
        self.fns[name].append((order, owner, fn))
        if name == "transform":
            self.fns[name].sort(key=lambda t: t[0])  # stable: same order = registration order
        return fn

    def snapshot(self) -> dict[str, list]:
        return {n: list(v) for n, v in self.fns.items()}

    def restore(self, snap: dict[str, list]) -> None:
        for n, v in snap.items():
            self.fns[n][:] = v

    def _list(self, name: str) -> list[Callable]:
        return [fn for _, _, fn in self.fns[name]]

    # -- invocation -------------------------------------------------------------
    async def _call(self, fn: Callable, *args):
        res = fn(*args)
        return await res if inspect.isawaitable(res) else res

    async def admit(self, msg, job: dict) -> str | None:
        for fn in self._list("admit"):
            try:
                reason = await self._call(fn, msg, job)
            except Exception as e:  # noqa: BLE001 - protective hook: fail closed
                log.exception("admit hook %s failed; refusing", getattr(fn, "__name__", fn))
                return f"admit hook error: {type(e).__name__}"
            if reason:
                return str(reason)
        return None

    async def identify(self, ctx: Ctx) -> Verdict | None:
        for fn in self._list("identify"):
            try:
                v = await self._call(fn, ctx)
            except Exception:  # noqa: BLE001
                log.exception("identify hook %s failed", getattr(fn, "__name__", fn))
                continue
            if v is not None:
                return v
        return None

    async def transform(self, ctx: Ctx) -> None:
        for fn in self._list("transform"):
            try:
                await self._call(fn, ctx)
            except Exception:  # noqa: BLE001 - a broken transform leaves the media as it was
                log.exception("transform hook %s failed", getattr(fn, "__name__", fn))

    async def fire(self, name: str, *args) -> None:
        for fn in self._list(name):
            try:
                await self._call(fn, *args)
            except Exception:  # noqa: BLE001
                log.exception("%s hook %s failed", name, getattr(fn, "__name__", fn))

    def changed(self, sticker_id: int) -> None:
        for fn in self._list("changed"):
            try:
                fn(sticker_id)
            except Exception:  # noqa: BLE001
                log.exception("changed hook %s failed", getattr(fn, "__name__", fn))
