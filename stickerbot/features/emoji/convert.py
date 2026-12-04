"""Converters for custom emoji (no App, no database, no Telegram).

Telegram's rules for a custom emoji (core.telegram.org/stickers): 100x100 px, static WEBP <= 120 KB,
video WEBM/VP9 <= 64 KB (some documentation says 256 KB; we stay under the smaller number), <= 3 s,
<= 30 fps, no audio. Animated (.tgs) stickers are never rendered: they are either accepted unchanged or refused.
These functions are the only place the emoji dimensions and byte caps are enforced.
"""
from __future__ import annotations

import asyncio
import io
import json
import tempfile
from pathlib import Path

from PIL import Image

from stickerbot import media
from stickerbot.media import ConversionError

EMOJI_SIDE = 100
STATIC_CAP = 120 * 1024        # Telegram's limit for a static emoji
VIDEO_CAP = 64 * 1024          # Telegram's limit for a video emoji
ANIMATED_CAP = 64 * 1024
STATIC_TARGET = 120 * 1000     # what we aim for: under the cap with room to spare
VIDEO_TARGET = 60 * 1000
MAX_FRAMES = 88                # 88 frames at 30 fps = 2.93 s, under the 3 s limit
MAX_SOURCE_BYTES = 4 * 1024 * 1024   # a sticker is never this big; refuse absurd inputs early
# (crf, bitrate): the first step whose output fits the cap wins
VIDEO_LADDER = ((30, "160k"), (36, "110k"), (42, "70k"), (50, "40k"), (58, "24k"))

EXT = {"static": "webp", "video": "webm", "animated": "tgs"}
CAPS = {"static": STATIC_CAP, "video": VIDEO_CAP, "animated": ANIMATED_CAP}


def to_emoji_static(data: bytes) -> bytes:
    """Any still image -> a lossless WEBP, exactly 100x100 RGBA, the picture centred on a transparent canvas."""
    if len(data) > MAX_SOURCE_BYTES:
        raise ConversionError("source too large")
    try:
        img = Image.open(io.BytesIO(data))
        img.seek(0)
        img = img.convert("RGBA")
    except Exception as e:  # noqa: BLE001 - Pillow raises many kinds
        raise ConversionError(f"cannot read image: {e}") from e
    w, h = media.fit_size(img.width, img.height, EMOJI_SIDE)
    img = img.resize((w, h), Image.LANCZOS)
    canvas = Image.new("RGBA", (EMOJI_SIDE, EMOJI_SIDE), (0, 0, 0, 0))
    canvas.paste(img, ((EMOJI_SIDE - w) // 2, (EMOJI_SIDE - h) // 2))   # no mask: it would apply alpha twice
    buf = io.BytesIO()
    canvas.save(buf, format="WEBP", lossless=True, method=6)
    out = buf.getvalue()
    if len(out) > STATIC_TARGET:
        raise ConversionError(f"emoji is {len(out)} bytes")
    return out


async def _probe(path: Path) -> dict:
    rc, out, err = await media._run(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,duration,nb_frames:stream_tags",
        "-show_entries", "format=duration", "-of", "json", str(path))
    if rc != 0:
        raise ConversionError(f"ffprobe failed: {err.decode(errors='replace')[-200:]}")
    info = json.loads(out or b"{}")
    streams = info.get("streams") or []
    if not streams:
        raise ConversionError("no video stream")
    s = streams[0]

    def rate(v):
        try:
            n, d = (v or "0/1").split("/")
            return float(n) / float(d) if float(d) else 0.0
        except ValueError:
            return 0.0

    dur = 0.0
    for v in (s.get("duration"), (info.get("format") or {}).get("duration")):
        try:
            dur = float(v)
            if dur > 0:
                break
        except (TypeError, ValueError):
            pass
    tags = {str(k).lower(): str(v) for k, v in (s.get("tags") or {}).items()}
    return {"codec": s.get("codec_name"), "w": int(s.get("width") or 0), "h": int(s.get("height") or 0),
            "fps": rate(s.get("avg_frame_rate")) or rate(s.get("r_frame_rate")),
            "constant": rate(s.get("avg_frame_rate")) == rate(s.get("r_frame_rate")),
            "dur": dur, "alpha": tags.get("alpha_mode") == "1"}


async def to_emoji_video(data: bytes) -> bytes:
    """A video sticker (.webm, VP9 or VP8) -> a 100x100 VP9 WEBM with its transparency, at most 88 frames at 30 fps."""
    if len(data) > MAX_SOURCE_BYTES:
        raise ConversionError("source too large")
    with tempfile.TemporaryDirectory(prefix="emoji") as td:
        src, dst = Path(td) / "src.webm", Path(td) / "emoji.webm"
        src.write_bytes(data)
        p = await _probe(src)
        if not p["w"] or not p["h"]:
            raise ConversionError("video has no size")
        w, h = media.fit_size(p["w"], p["h"], EMOJI_SIDE)
        # ffmpeg's native VP8/VP9 decoders drop the alpha plane; libvpx keeps it
        pre = {"vp9": ["-c:v", "libvpx-vp9"], "vp8": ["-c:v", "libvpx"]}.get(p["codec"] or "", [])
        vf = (f"fps=30,setpts=PTS-STARTPTS,format=yuva420p,scale={w}:{h}:flags=lanczos,"
              f"pad={EMOJI_SIDE}:{EMOJI_SIDE}:(ow-iw)/2:(oh-ih)/2:color=black@0")
        last = 0
        for crf, rate in VIDEO_LADDER:
            rc, _, err = await media._run(
                "ffmpeg", "-y", "-v", "error", *pre, "-i", str(src), "-map_metadata", "-1", "-vf", vf,
                "-frames:v", str(MAX_FRAMES), "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                "-crf", str(crf), "-b:v", rate, "-maxrate", rate,
                "-deadline", "good", "-cpu-used", "4", "-row-mt", "1", "-auto-alt-ref", "0", "-f", "webm", str(dst))
            if rc != 0:
                raise ConversionError(f"ffmpeg failed: {err.decode(errors='replace')[-200:]}")
            last = dst.stat().st_size
            if last > VIDEO_TARGET:
                continue
            q = await _probe(dst)
            if (q["codec"] == "vp9" and q["w"] == q["h"] == EMOJI_SIDE and q["constant"] and 0 < q["fps"] <= 30
                    and 0 < q["dur"] < 3.0 and q["alpha"]):
                return dst.read_bytes()
            raise ConversionError("encoded emoji failed its own check")
        raise ConversionError(f"video still {last} bytes after maximum compression")


def check_tgs(data: bytes) -> bytes:
    """An animated sticker is never rendered: the file is passed on unchanged if it is small enough."""
    if len(data) > ANIMATED_CAP:
        raise ConversionError("animated sticker too large for an emoji")
    return data


async def convert(fmt: str, data: bytes) -> bytes:
    """Dispatch by sticker format; raises ConversionError."""
    if fmt == "static":
        return await asyncio.to_thread(to_emoji_static, data)
    if fmt == "video":
        return await to_emoji_video(data)
    if fmt == "animated":
        return check_tgs(data)
    raise ConversionError(f"unknown format {fmt!r}")
