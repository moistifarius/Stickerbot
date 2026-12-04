"""Smarter video clips: pick the best 3 seconds, `/clip <start>`, optional silent loop detection.

A `transform` hook (order 10, before anything that edits the picture) looks at video/GIF jobs only:
  * an explicit start (the `/clip` command, or `/clip 4.5` in the caption of a trusted user's DM) is used as is;
  * otherwise, for a clip longer than the speed-up cap (about 4.4 s), the liveliest 2.95 s window of the first
    60 s is chosen by `clip_analysis`;
  * any failure or timeout of that analysis leaves the start at 0 (the add goes ahead, unchanged).
The speed-up-vs-cut rule itself lives in `media.to_video`: a clip up to 4.4 s is sped up at most 1.5x, a longer
one is cut at 2.95 s.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import tempfile
from pathlib import Path

from .. import clip_analysis as ca
from .. import media
from ..bot import media_job, with_origin
from ..errors import HookAbort

log = logging.getLogger("stickerbot")

ORDER = 10
MEDIA_KINDS = ("video", "gif")
MAX_START = 3600.0          # an explicit start beyond this is refused as a typo
MIN_PICK = 0.05             # a picked start below this is just "the beginning"
END_MARGIN = 0.25           # an explicit start closer than this to the end leaves nothing to show
CAPTION_RE = re.compile(r"(?:^|\s)/clip(?:@\w+)?\s+(\S+)", re.IGNORECASE)
START_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,4}(?:[.,]\d{1,3})?)s?$", re.IGNORECASE | re.ASCII)   # ASCII: no Arabic-Indic digits

USAGE = "Reply to a video or GIF with /clip 4.5 (start at 4.5 s; 1:05 works too). Plain /clip lets me pick."


def parse_start(text: str) -> float:
    """'4.5' | '4,5' | '4.5s' | '1:05.5' -> seconds. ValueError for anything else (negative, nan, inf, absurd)."""
    m = START_RE.match((text or "").strip())
    if not m:
        raise ValueError(f"not a start time: {text!r}")
    minutes, seconds = m.groups()
    value = float(seconds.replace(",", ".")) + (int(minutes) * 60 if minutes else 0)
    if minutes and float(seconds.replace(",", ".")) >= 60:
        raise ValueError("seconds must be below 60 after a colon")
    if not math.isfinite(value) or value < 0 or value > MAX_START:
        raise ValueError("start out of range")
    return round(value, 3)


def clean_start(value) -> float | None:
    """A start from a job payload, or None if it is not a usable number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or value > MAX_START:
        return None
    return round(float(value), 3)


def setup(app) -> None:
    cfg = app.cfg
    smart = cfg.env("CLIP_SMART", 1, int) != 0
    loops = cfg.env("CLIP_LOOPS", 0, int) != 0
    timeout = max(1.0, cfg.env("CLIP_TIMEOUT", 25.0, float))
    analyse_seconds = min(max(5.0, cfg.env("CLIP_ANALYSE_SECONDS", ca.ANALYSE_SECONDS, float)), ca.ANALYSE_SECONDS)
    cap = media.VIDEO_MAX_SECONDS * media.SPEEDUP_LIMIT      # up to here the whole clip is used (sped up)
    want = media.VIDEO_MAX_SECONDS

    def explicit_start(ctx) -> float | None:
        """Start the user asked for, or None. Caption form only counts for a trusted user's own DM."""
        s = clean_start(ctx.clip_start)
        if s is not None:
            return s
        if ctx.origin == "dm" and app.can(ctx.job.get("user_id"), "trusted") and ctx.job.get("caption"):
            m = CAPTION_RE.search(ctx.job["caption"])
            if m:
                try:
                    return parse_start(m.group(1))
                except ValueError:
                    return None
        return None

    async def transform(ctx) -> None:
        if ctx.kind != "media" or ctx.job.get("media") not in MEDIA_KINDS or ctx.data is None:
            return
        start = explicit_start(ctx)
        ctx.clip_start = None      # what the payload carried is re-derived (garbage never reaches ffmpeg)
        if start is None and not smart:
            return
        with tempfile.TemporaryDirectory(prefix="clip") as td:
            src = Path(td) / "in.bin"
            src.write_bytes(ctx.data)
            try:
                dur, _fps, w, h = await media.probe(src)
            except media.ConversionError as e:
                log.info("clip: cannot probe (%s); leaving the clip to the converter", e)
                return
            if start is not None:
                if dur > 0 and start >= dur - END_MARGIN:
                    raise HookAbort(f"That video is only {dur:.1f} s long, so there is nothing to show from {start:g} s.")
                ctx.clip_start = start or None
                ctx.notes["clip"] = {"mode": "explicit", "start": start}
                return
            if 0 < dur <= cap:
                ctx.notes["clip"] = {"mode": "whole", "why": "short enough to be sped up whole"}
                return
            await auto(ctx, src, w, h)

    async def auto(ctx, src: Path, w: int, h: int) -> None:
        try:
            dec = await media.decoder_args(src)
            canvas = (w, h) if dec and w > 0 and h > 0 else None   # a VP9 source may carry alpha
            an = await ca.analyse(src, max_seconds=analyse_seconds, timeout=timeout, dec=dec, canvas=canvas)
            picked, why = await asyncio.to_thread(ca.pick_window_from, an, want)
            if picked < MIN_PICK:
                picked = 0.0
            ctx.notes["clip"] = {"mode": "auto", "start": picked, "why": why}
            log.info("clip: start %.3f s (%s)", picked, why)
            if loops and canvas is None:
                await try_loop(ctx, src, picked, dec)
                if ctx.notes["clip"].get("loop"):
                    return
            ctx.clip_start = picked or None
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - analysis is a nicety: fall back to the beginning
            reason = "timeout" if isinstance(e, asyncio.TimeoutError) else f"{type(e).__name__}: {e}"[:200]
            log.warning("clip: analysis failed (%s); starting at 0", reason)
            ctx.clip_start = None
            ctx.notes["clip"] = {"mode": "fallback", "start": 0.0, "why": reason}

    async def try_loop(ctx, src: Path, picked: float, dec: list[str]) -> None:
        try:
            loop = await ca.find_loop(src, picked, want, timeout=timeout / 2, dec=dec)
            if loop is None:
                return
            out = src.with_name("loop.mp4")
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", f"{loop.start:.4f}", "-i", str(src),
                "-vf", "fps=30", "-frames:v", str(loop.frames), "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-pix_fmt", "yuv420p", str(out),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            try:
                _, err = await asyncio.wait_for(proc.communicate(), timeout)
            except BaseException:
                if proc.returncode is None:
                    proc.kill()
                await asyncio.shield(proc.wait())
                raise
            if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
                log.info("clip: loop cut failed (%s); using the window", err.decode(errors="replace")[-120:])
                return
            ctx.data = out.read_bytes()
            ctx.clip_start = None
            ctx.notes["clip"].update(loop={"start": loop.start, "length": loop.length}, start=loop.start)
            log.info("clip: clean loop %.2f s from %.3f s", loop.length, loop.start)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("clip: loop search failed (%s); using the window", type(e).__name__)

    app.hooks.on("transform", transform, order=ORDER, owner="clip", timeout=timeout * 3 + 15)

    async def tell(msg, text: str) -> None:
        """A usage / refusal text: kept in a DM, self-deleting after 60 s in a group (the noise rule)."""
        if msg.chat.type == "private":
            await app.respond(msg, text)
        else:
            await app.explain(msg, text)

    @app.command("clip", "Reply to a video/GIF: /clip 4.5 starts the sticker at 4.5 s (plain /clip: I pick)", "trusted")
    async def clip_cmd(msg, command) -> None:
        src = msg.reply_to_message
        job = src and media_job(src)
        if not job or job["media"] not in MEDIA_KINDS:
            await tell(msg, USAGE)
            return
        start = None
        if command.args:
            try:
                start = parse_start(command.args.split()[0])
            except ValueError:
                await tell(msg, USAGE)
                return
        row = app.store.sticker_for_uid(job["uid"])
        if app.store.is_seen(job["uid"]) and (row is None or row["status"] != "removed"):
            await tell(msg, "That one is already in the packs. Remove it (/undo or /remove), then /clip again.")
            return
        user = msg.from_user.id if msg.from_user else None
        if await app.hoover.admit(with_origin(dict(job), msg, "command"), msg):
            return
        extra = {"clip_start": start} if start is not None else {}
        app.hoover.enqueue(with_origin(job, src, "command", user_id=user, private=msg.chat.type == "private",
                                       send_result=True, reply_to=msg.message_id, force=True,
                                       msg_date=msg.date.timestamp() if msg.date else None, **extra))
        await app.react(msg.chat.id, msg.message_id, "👀")
