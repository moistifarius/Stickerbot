"""Before and after ComfyUI: shrink the upload, check and crop the result. Pillow only, synchronous."""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFilter, ImageOps

MAX_SIDE = 1024
MAX_PIXELS = 64_000_000
MASK_MIN, MASK_MAX = 0.02, 0.98     # foreground share outside this range = useless mask
ALPHA_FG, ALPHA_BOX = 128, 16
HARDEN_LO, HARDEN_HI = 70, 185      # alpha below LO becomes clear, above HI opaque, a short ramp between
TRIM_FRINGE = True                  # drop a 1 px ring at the edge (the halo of leftover background)
MARGIN, MARGIN_MIN = 0.02, 4


class TooBig(Exception):
    pass


class Unreadable(Exception):
    pass


class UselessMask(Exception):
    pass


class BadResult(Exception):
    pass


@dataclass(frozen=True)
class Prepared:
    png: bytes                 # what is uploaded: RGB PNG, long side <= MAX_SIDE, no metadata
    size: tuple[int, int]
    had_alpha: bool            # the source has transparent pixels


def prepare(data: bytes) -> Prepared:
    try:
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        if im.width * im.height > MAX_PIXELS:
            raise TooBig()
        im = ImageOps.exif_transpose(im)
        had_alpha = False
        if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
            rgba = im.convert("RGBA")
            had_alpha = rgba.getchannel("A").getextrema()[0] < 255
            rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, (255, 255, 255, 255)), rgba).convert("RGB")
        else:
            rgb = im.convert("RGB")
        rgb.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        rgb.info = {}                      # no EXIF / ICC profile / dpi goes to the server
        buf = io.BytesIO()
        rgb.save(buf, "PNG", compress_level=1)
        return Prepared(buf.getvalue(), rgb.size, had_alpha)
    except TooBig:
        raise
    except Exception as e:  # noqa: BLE001
        raise Unreadable(type(e).__name__) from e


def harden(a: Image.Image) -> Image.Image:
    """The model's mask is soft: low values leave a haze of background, a wide ramp leaves a halo.
    Squeeze it with a levels curve, trim a 1 px fringe, then soften the edge by a hair so it is not jagged."""
    span = HARDEN_HI - HARDEN_LO
    lut = [0 if v <= HARDEN_LO else 255 if v >= HARDEN_HI else round(255 * (v - HARDEN_LO) / span) for v in range(256)]
    a = a.point(lut)
    if TRIM_FRINGE:
        a = a.filter(ImageFilter.MinFilter(3))
    return a.filter(ImageFilter.GaussianBlur(0.7))


def finish(result: bytes, size: tuple[int, int]) -> bytes:
    """The server's RGBA PNG -> checked, cropped to the subject (with a small margin), re-encoded without metadata."""
    try:
        im = Image.open(io.BytesIO(result))
        im.load()
    except Exception as e:  # noqa: BLE001
        raise BadResult(type(e).__name__) from e
    if im.format != "PNG" or im.size != size:
        raise BadResult("format or size")
    rgba = im.convert("RGBA")
    w, h = rgba.size
    a = rgba.getchannel("A")
    a = harden(a)
    rgba.putalpha(a)
    fg = sum(a.histogram()[ALPHA_FG:]) / (w * h)
    if fg < MASK_MIN or fg > MASK_MAX:
        raise UselessMask()
    box = a.point(lambda v: 255 if v >= ALPHA_BOX else 0).getbbox()
    if box is None:
        raise UselessMask()
    m = max(MARGIN_MIN, round(MARGIN * max(box[2] - box[0], box[3] - box[1])))
    box = (max(0, box[0] - m), max(0, box[1] - m), min(w, box[2] + m), min(h, box[3] + m))
    out = rgba.crop(box)
    out.info = {}
    buf = io.BytesIO()
    out.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def regions(size: tuple[int, int], look: str) -> list[tuple[int, int, int, int]]:
    """Parts of the picture to look at again: the named half, or both halves and the middle."""
    w, h = size
    spans = {"left": [(0, .5)], "right": [(.5, 1)]}.get(look, [(0, .5), (.5, 1), (.25, .75)])
    return [(round(a * w), 0, round(b * w), h) for a, b in spans]


def part(png: bytes, box: tuple[int, int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.open(io.BytesIO(png)).convert("RGB").crop(box).save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def merge(png: bytes, whole: bytes, parts: list[tuple[tuple[int, int, int, int], bytes]]) -> bytes:
    """The original picture with everything that was cut out in the whole or in any part of it."""
    try:
        src = Image.open(io.BytesIO(png)).convert("RGB")
        alpha = Image.open(io.BytesIO(whole)).convert("RGBA").getchannel("A")
        if alpha.size != src.size:
            raise BadResult("size")
        for box, data in parts:
            a = Image.open(io.BytesIO(data)).convert("RGBA").getchannel("A")
            if a.size != (box[2] - box[0], box[3] - box[1]):
                raise BadResult("part size")
            if sum(a.histogram()[ALPHA_FG:]) / (a.width * a.height) > MASK_MAX:
                continue                         # "everything" means it found no subject there
            alpha.paste(ImageChops.lighter(alpha.crop(box), a), box)
    except BadResult:
        raise
    except Exception as e:  # noqa: BLE001
        raise BadResult(type(e).__name__) from e
    src.putalpha(alpha)
    buf = io.BytesIO()
    src.save(buf, "PNG", compress_level=1)
    return buf.getvalue()
