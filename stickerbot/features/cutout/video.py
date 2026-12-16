"""Background removal for GIFs and videos: a small clip goes to ComfyUI, the cut frames come back as PNGs.

The model takes about 2-3 s per frame on a Maxwell card, so the clip is cut down to what a video sticker can
show (3 s) at FPS frames a second before it is sent.
"""
from __future__ import annotations

import io
import tempfile
from pathlib import Path

from PIL import Image

from stickerbot import media

from . import image

FPS = 10
SIDE = 512


class HasAlpha(Exception):
    """A VP9 source may carry transparency of its own; flattening it would lose that."""


async def prepare(data: bytes, suffix: str, start: float | None) -> bytes:
    """-> a short silent H.264 clip: the same 3 s window (or mild speed-up) `media.to_video` would have shown."""
    with tempfile.TemporaryDirectory(prefix="cutv") as td:
        src = Path(td) / f"in{suffix if suffix.startswith('.') else '.' + suffix}"
        src.write_bytes(data)
        try:
            dur, _, w, h = await media.probe(src)
            if not w or not h:
                raise image.Unreadable("no size")
            if await media.decoder_args(src):
                raise HasAlpha()
            start = max(0.0, float(start or 0.0))
            dur = max(0.1, dur - start)
            filters = []
            limit = media.VIDEO_MAX_SECONDS
            if limit < dur <= limit * media.SPEEDUP_LIMIT:
                filters.append(f"setpts=PTS*{limit / dur:.5f}")
            filters.append(f"fps={FPS}")
            filters.append(f"scale={SIDE}:{SIDE}:force_original_aspect_ratio=decrease:force_divisible_by=2")
            out = Path(td) / "small.mp4"
            rc, _, err = await media._run(
                "ffmpeg", "-y", "-v", "error", *(["-ss", f"{start:.3f}"] if start else []), "-i", str(src),
                "-vf", ",".join(filters), "-t", f"{limit}", "-frames:v", str(int(limit * FPS)), "-an",
                "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", str(out))
        except media.ConversionError as e:
            raise image.Unreadable("ffmpeg") from e
        if rc != 0:
            raise image.Unreadable("ffmpeg")
        return out.read_bytes()


def harden_frames(frames: list[bytes], folder: Path) -> None:
    """Same mask clean-up as photos on every frame, then ONE crop box for all of them so nothing jumps."""
    images, share, box = [], 0.0, None
    for raw in frames:
        try:
            im = Image.open(io.BytesIO(raw))
            im.load()
        except Exception as e:  # noqa: BLE001
            raise image.BadResult(type(e).__name__) from e
        if images and im.size != images[0].size:
            raise image.BadResult("frame size")
        rgba = im.convert("RGBA")
        a = image.harden(rgba.getchannel("A"))
        rgba.putalpha(a)
        images.append(rgba)
        share += sum(a.histogram()[image.ALPHA_FG:]) / (a.width * a.height)
        b = a.point(lambda v: 255 if v >= image.ALPHA_BOX else 0).getbbox()
        if b:
            box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
    share /= max(1, len(images))
    if box is None or not image.MASK_MIN <= share <= image.MASK_MAX:
        raise image.UselessMask()
    w, h = images[0].size
    m = max(image.MARGIN_MIN, round(image.MARGIN * max(box[2] - box[0], box[3] - box[1])))
    box = (max(0, box[0] - m), max(0, box[1] - m), min(w, box[2] + m), min(h, box[3] + m))
    for i, rgba in enumerate(images):
        rgba.crop(box).save(folder / f"f{i:04d}.png", compress_level=1)


async def assemble(frames: list[bytes], to_thread) -> bytes:
    """Cut frames -> a lossless clip with an alpha channel (PNG in MOV), which `media.to_video` then encodes."""
    with tempfile.TemporaryDirectory(prefix="cutv") as td:
        folder = Path(td)
        await to_thread(harden_frames, frames, folder)
        out = folder / "out.mov"
        rc, _, _ = await media._run("ffmpeg", "-y", "-v", "error", "-framerate", str(FPS), "-i",
                                    str(folder / "f%04d.png"), "-c:v", "png", "-f", "mov", str(out))
        if rc != 0:
            raise image.BadResult("assemble")
        return out.read_bytes()
