"""Cover pictures: a static 100x100 WEBP made from a sticker (video: its first frame)."""
from __future__ import annotations

import asyncio
import io
import re
import tempfile
from pathlib import Path

from PIL import Image

COVER_SIDE = 100
COVER_MAX_BYTES = 128 * 1024          # Telegram's cap for a static thumbnail (our files are ~40 KB at worst)
WEBM_MAGIC = b"\x1a\x45\xdf\xa3"


def square_cover(img: Image.Image) -> bytes:
    """Fit into 100x100 (never crop), transparent padding, lossless WEBP."""
    img = img.convert("RGBA")
    img.thumbnail((COVER_SIDE, COVER_SIDE), Image.LANCZOS)
    canvas = Image.new("RGBA", (COVER_SIDE, COVER_SIDE), (0, 0, 0, 0))
    canvas.paste(img, ((COVER_SIDE - img.width) // 2, (COVER_SIDE - img.height) // 2), img)
    out = io.BytesIO()
    canvas.save(out, format="WEBP", lossless=True, method=6)
    data = out.getvalue()
    if len(data) > COVER_MAX_BYTES:
        raise ValueError("cover-too-big")
    return data


def cover_from_static(data: bytes) -> bytes:
    """First frame of a still (or animated) image. Raises ValueError (incl. Pillow's UnidentifiedImageError)."""
    try:
        img = Image.open(io.BytesIO(data))
        img.seek(0)
        return square_cover(img)
    except (OSError, SyntaxError) as e:      # UnidentifiedImageError is an OSError
        raise ValueError(f"unreadable image: {type(e).__name__}") from e


def check_cover(data: bytes) -> None:
    """ValueError unless the bytes are a WEBP of exactly 100x100 within the size cap."""
    if len(data) > COVER_MAX_BYTES:
        raise ValueError("cover-too-big")
    try:
        img = Image.open(io.BytesIO(data))
    except (OSError, SyntaxError) as e:
        raise ValueError(f"unreadable image: {type(e).__name__}") from e
    if img.format != "WEBP" or img.size != (COVER_SIDE, COVER_SIDE):
        raise ValueError(f"cover is {img.format} {img.size}, not WEBP {COVER_SIDE}x{COVER_SIDE}")


async def video_first_frame(data: bytes) -> Image.Image:
    """First frame of a video sticker with its alpha kept (the libvpx-vp9 decoder; ffmpeg's native VP9
    decoder drops transparency). Raises media.ConversionError."""
    from stickerbot import media
    with tempfile.TemporaryDirectory(prefix="pmc") as td:
        src, dst = Path(td) / "in.webm", Path(td) / "frame.png"
        src.write_bytes(data)
        rc, _, err = await media._run("ffmpeg", "-y", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(src),
                                      "-frames:v", "1", "-pix_fmt", "rgba", str(dst))
        if rc != 0 or not dst.exists():
            raise media.ConversionError(f"first frame failed: {err.decode(errors='replace')[-200:]}")
        img = Image.open(io.BytesIO(dst.read_bytes()))
        img.load()
        return img


async def build_cover(data: bytes, fmt: str) -> bytes:
    """The checked cover bytes for a sticker file. Static: Pillow in a thread. Video: first frame."""
    if fmt == "video":
        img = await video_first_frame(data)
        cover = await asyncio.to_thread(square_cover, img)
    else:
        cover = await asyncio.to_thread(cover_from_static, data)
    check_cover(cover)
    return cover


_CODE = re.compile(r"^[A-Z0-9_]{3,64}$")


def refusal_kind(description: str) -> str:
    """A short label from Telegram's description: its upper-case code (`STICKER_PNG_DIMENSIONS`) else `other`."""
    tail = (description or "").split(":")[-1].strip()
    return tail if _CODE.match(tail) else "other"
