"""Background removal for photos, done by a ComfyUI instance (core nodes only).

One `transform` hook. The photo is added UNCUT whenever ComfyUI is unset, down, busy, slow, failing,
or gives a useless mask. Only `/steal cut` (job["cutout"] == "force") refuses to add an uncut picture.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import re
import urllib.parse

import aiohttp

from ...errors import HookAbort
from . import image, video
from .comfy import MODEL_DEFAULT, NAME_RE, Comfy, Ticket, Uncut

log = logging.getLogger("stickerbot")

FAIL_LIMIT = 3          # consecutive real failures before the alert and the hold
HOLD_SECONDS = 300
DOWN_ALERT_AFTER = 1800
HOOK_MARGIN = 45        # seconds kept free below the transform hook limit for polling overruns and the clean-up
CLEAN_RESERVE = 15.0    # the hard deadline of the cut ends this long before the hook limit; the clean-up lives there
CLEAN_MAX = 10.0
MIN_BUDGET = 10
HOOK_LIMIT = 120.0      # hooks.DEFAULT_TIMEOUTS["transform"]
VIDEO_HOOK_LIMIT = 300.0    # a clip is up to 30 frames through the model, one after another
VIDEO_BUDGET = 240.0

WHY = {
    "busy": "the image server is busy", "down": "the image server is not reachable",
    "timeout": "the image server took too long", "failed": "the image server reported an error",
    "model": "the image server reported an error", "hold": "the image server reported an error",
    "unset": "background removal is not set up", "mask": "no clear subject was found",
    "big": "the picture is too large", "media": "only photos, GIFs and videos can be cut out",
    "input": "the picture could not be read", "manual": "background removal is not set up",
}
HINT_REASONS = {"busy", "down", "timeout", "failed", "model", "hold"}   # the server side: H1 applies


def why(reason: str) -> str:
    return WHY.get(reason, "background removal is not available")


def parse_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    p = urllib.parse.urlsplit(raw)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("bad COMFYUI_URL")
    return raw.rstrip("/")


def _timeout(raw: str) -> float:
    v = float(raw)
    if not 10 <= v <= 600:
        raise ValueError("BG_REMOVE_TIMEOUT out of range")
    return v


def _flag(raw: str) -> bool:
    if raw.strip() not in ("0", "1"):
        raise ValueError("flag")
    return raw.strip() == "1"


def _model(raw: str) -> str:
    if not NAME_RE.match(raw):
        raise ValueError("model")
    return raw


class Cutout:
    def __init__(self, app) -> None:
        self.app = app
        cfg = app.cfg
        url = cfg.env("COMFYUI_URL", "", parse_url)
        self.auto = cfg.env("CUTOUT_AUTO", True, _flag)
        model = cfg.env("CUTOUT_MODEL", MODEL_DEFAULT, _model)
        self.budget = min(cfg.env("BG_REMOVE_TIMEOUT", 90.0, _timeout), HOOK_LIMIT - HOOK_MARGIN)
        self.session: aiohttp.ClientSession | None = None
        self.comfy: Comfy | None = None
        self.off_why = "COMFYUI_URL not set"
        if url and self.budget < MIN_BUDGET:
            self.off_why = "no time budget"
        elif url:
            self.comfy, self.off_why = Comfy(self._http, app.clock, url, model), ""
        self.fails = 0
        self.hold_until = 0.0
        self.down_since: float | None = None
        self.counts: collections.Counter = collections.Counter()
        self.last_seconds: float | None = None

    def _http(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    async def close(self) -> None:
        if self.session is not None and not self.session.closed:
            await self.session.close()

    # -------------------------------------------------------------- book-keeping
    def _ok(self) -> None:
        self.fails, self.hold_until, self.down_since = 0, 0.0, None

    async def _book(self, note: str, reason: str = "") -> None:
        app, now = self.app, self.app.clock.now()
        self.counts[note] += 1
        if note in ("cut", "uncut:mask"):
            self._ok()
            await app.resolve("cutout")
            await app.resolve("cutout-down")
        elif note == "uncut:busy":
            self.down_since = None
            await app.resolve("cutout-down")
        elif note == "uncut:down":
            if self.down_since is None:
                self.down_since = now
            elif now - self.down_since >= DOWN_ALERT_AFTER:
                await app.alert("cutout-down", f"ComfyUI unreachable for {int((now - self.down_since) // 60)} min; "
                                "photos are added uncut", key="cutout-down")
        elif note in ("uncut:model", "uncut:failed", "uncut:timeout"):
            self.down_since = None
            await app.resolve("cutout-down")
            self.fails = max(self.fails + 1, FAIL_LIMIT) if note == "uncut:model" else self.fails + 1
            if self.fails >= FAIL_LIMIT:
                self.hold_until = now + HOLD_SECONDS
                await app.alert("cutout", f"background removal failed {self.fails} times in a row "
                                f"(last: {reason}); photos are added uncut", key="cutout")

    # --------------------------------------------------------------------- hooks
    async def transform(self, ctx) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        job = ctx.job
        force = job.get("cutout") == "force"

        def skip(note: str | None, reason: str):
            if note:
                ctx.notes["cutout"] = note
            self.counts[note or "skip:" + reason] += 1
            if force:
                raise HookAbort(self._refusal(reason))

        state = job.setdefault("_state", {})
        if "cutout_open" in state:                      # a run that died mid-cut left files on the server
            old = Ticket.from_state(state["cutout_open"])
            if self.comfy and old:
                await self.comfy.cleanup(old, budget=10.0)
            state.pop("cutout_open", None)
            self.app.save_job(job)
        if ctx.job.get("media") in ("gif", "video") and ctx.fmt == "video":
            return await self.video_transform(ctx, skip, started)
        if ctx.job.get("media") not in ("photo", "image") or ctx.fmt != "static":
            return skip(None, "media")
        if job.get("cutout") == "off":
            ctx.notes["cutout"] = "raw"
            return
        if self.comfy is None:
            return skip("uncut:unset", "unset")
        if not force and not self.auto:
            return skip("uncut:manual", "manual")
        try:
            prep = await asyncio.to_thread(image.prepare, ctx.data)
        except image.TooBig:
            return skip("uncut:big", "big")
        except image.Unreadable:
            return skip(None, "input")
        if prep.had_alpha and not force:
            return skip("uncut:alpha", "alpha")
        if not force and self.app.clock.now() < self.hold_until:
            return skip("uncut:hold", "hold")

        t, t0 = Ticket.new(self.app.rng), self.app.clock.now()

        def opened() -> None:
            state["cutout_open"] = t.as_state()
            self.app.save_job(job)
        note, out, reason = "cut", None, ""
        try:
            hard = max(1.0, HOOK_LIMIT - CLEAN_RESERVE - (loop.time() - started))
            out = await asyncio.wait_for(self._run(prep, t, opened, job.get("look")), hard)   # the hook-level timeout must never fire
        except Uncut as e:
            note, reason = "uncut:" + e.reason, e.reason
            log.info("cutout job=%s %s (%s)", job.get("_id"), note, e.detail)
        except asyncio.TimeoutError:
            note, reason = "uncut:timeout", "timeout"
            log.info("cutout job=%s %s (deadline)", job.get("_id"), note)
        except image.UselessMask:
            note, reason = "uncut:mask", "mask"
        except image.BadResult:
            note, reason = "uncut:failed", "failed"
        finally:                                        # also on cancellation (the bot stopping)
            if "cutout_open" in state and await self.comfy.cleanup(t, budget=self._clean_budget(loop, started)):
                state.pop("cutout_open", None)
                self.app.save_job(job)
        if note == "cut":
            ctx.data = out
            self.last_seconds = self.app.clock.now() - t0
        ctx.notes["cutout"] = note
        await self._book(note, reason)
        log.info("cutout job=%s %s", job.get("_id"), note)
        if force and note != "cut":
            raise HookAbort(self._refusal(reason))

    async def video_transform(self, ctx, skip, started: float) -> None:
        """The same rules as for photos, on the frames of a GIF or video."""
        loop = asyncio.get_running_loop()
        job, state = ctx.job, ctx.job["_state"]
        force = job.get("cutout") == "force"
        if job.get("cutout") == "off":
            ctx.notes["cutout"] = "raw"
            return
        if self.comfy is None:
            return skip("uncut:unset", "unset")
        if not force and not self.auto:
            return skip("uncut:manual", "manual")
        if not force and self.app.clock.now() < self.hold_until:
            return skip("uncut:hold", "hold")
        t, t0 = Ticket.new(self.app.rng), self.app.clock.now()

        def opened() -> None:
            state["cutout_open"] = t.as_state()
            self.app.save_job(job)

        async def run() -> bytes:
            mp4 = await video.prepare(ctx.data, job.get("suffix") or ".mp4", ctx.clip_start)
            frames = await self.comfy.cut_video(mp4, t, budget=VIDEO_BUDGET - 30.0, opened=opened)
            return await video.assemble(frames, asyncio.to_thread)

        note, out, reason = "cut", None, ""
        try:
            out = await asyncio.wait_for(run(), max(1.0, VIDEO_BUDGET - (loop.time() - started)))
        except Uncut as e:
            note, reason = "uncut:" + e.reason, e.reason
            log.info("cutout job=%s %s (%s)", job.get("_id"), note, e.detail)
        except asyncio.TimeoutError:
            note, reason = "uncut:timeout", "timeout"
        except video.HasAlpha:
            return skip("uncut:alpha", "alpha")
        except image.Unreadable:
            return skip(None, "input")
        except image.UselessMask:
            note, reason = "uncut:mask", "mask"
        except image.BadResult:
            note, reason = "uncut:failed", "failed"
        finally:
            if "cutout_open" in state and await self.comfy.cleanup(t, budget=CLEAN_MAX):
                state.pop("cutout_open", None)
                self.app.save_job(job)
        if note == "cut":
            ctx.data = out
            ctx.clip_start = None       # the window is already applied; applying it again would cut twice
            self.last_seconds = self.app.clock.now() - t0
        ctx.notes["cutout"] = note
        await self._book(note, reason)
        log.info("cutout job=%s %s (video)", job.get("_id"), note)
        if force and note != "cut":
            raise HookAbort(self._refusal(reason))

    async def _run(self, prep, t, opened, look: str | None = None) -> bytes:
        raw = await self.comfy.cut(prep.png, t, budget=self.budget, opened=opened)
        if look:
            # The model picks the main subject. Shown only a part of the picture it picks whoever is there.
            parts = []
            for box in image.regions(prep.size, look):
                if not await self.comfy.cleanup(t, budget=10.0):
                    raise Uncut("failed", "cleanup between parts")
                new = Ticket.new(self.app.rng)
                t.id, t.files = new.id, new.files
                png = await asyncio.to_thread(image.part, prep.png, box)
                parts.append((box, await self.comfy.cut(png, t, budget=self.budget, opened=opened)))
            raw = await asyncio.to_thread(image.merge, prep.png, raw, parts)
        return await asyncio.to_thread(image.finish, raw, prep.size)

    @staticmethod
    def _clean_budget(loop, started) -> float:
        return min(CLEAN_MAX, max(1.0, HOOK_LIMIT - 2.0 - (loop.time() - started)))

    @staticmethod
    def _refusal(reason: str) -> str:
        text = f"Not added: {why(reason)}."
        return text if reason in ("media", "input") else text + " Reply /steal raw to add the picture as it is."

    async def added(self, row, ctx) -> None:
        """H1: the picture went in uncut because of the server side. Private message to the sender only."""
        note = ctx.notes.get("cutout", "")
        if (ctx.kind != "media" or ctx.origin not in ("dm", "steal") or ctx.late
                or not note.startswith("uncut:") or note[6:] not in HINT_REASONS):
            return
        user = ctx.job.get("user_id")
        if user:
            await self.app.dm(user, f"Added without background removal: {why(note[6:])}. "
                                    "Reply /steal cut to the picture to try again.")

    async def outcome(self, job, outcome, detail) -> None:
        """Last chance to scrub when a job ended with files still recorded."""
        st = job.get("_state") or {}
        if "cutout_open" in st and self.comfy:
            old = Ticket.from_state(st["cutout_open"])
            if old:
                await self.comfy.cleanup(old, budget=10.0)
            st.pop("cutout_open", None)

    async def startup(self) -> None:
        if not self.comfy:
            return
        try:
            self.comfy.model_ok = await self.comfy.model_listed()
            log.info("cutout: %s", "ready" if self.comfy.model_ok else "model missing")
        except Uncut:
            self.comfy.model_ok = None
            log.info("cutout: unreachable at start-up")
        except Exception:  # noqa: BLE001
            log.exception("cutout start-up probe failed")

    def status(self) -> str:
        if not self.comfy:
            return f"cutout: off ({self.off_why})"
        ok = {True: "model ready", False: "model missing", None: "not probed"}[self.comfy.model_ok]
        bits = [f"cutout: {'auto' if self.auto else 'on request'}, {ok}"]
        if self.counts:
            bits.append(", ".join(f"{k} {v}" for k, v in sorted(self.counts.items())))
        if self.fails:
            bits.append(f"{self.fails} failures in a row")
        return "; ".join(bits)


def setup(app) -> None:
    c = Cutout(app)
    app.hooks.on("transform", c.transform, order=20, owner="cutout", timeout=VIDEO_HOOK_LIMIT)
    app.hooks.on("added", c.added, owner="cutout")
    app.hooks.on("outcome", c.outcome, owner="cutout")
    app.hooks.on("startup", c.startup, owner="cutout")
    app.shutdown(c.close)
    app.status(c.status)
    app.services["cutout"] = c
