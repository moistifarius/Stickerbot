"""Caption overlay (`/text`): meme-style white text with a black outline.

    png = add_caption(sticker_bytes, "when the bot adds your sticker", "bottom")

The image is first normalised to sticker size (long side exactly 512 px, RGBA), then the text is auto-sized
to the image width, wrapped to at most 3 lines (cut with an ellipsis if it still does not fit) and drawn
with Pillow's `stroke_width`. The text is drawn exactly as given (the handler upper-cases it).

Pure CPU, synchronous, deterministic: use `asyncio.to_thread`. Takes `richtext.RENDER_LOCK`.
"""
from __future__ import annotations

import functools
import io
import re
from dataclasses import dataclass

from PIL import Image, ImageOps

from . import richtext as rt
from ... import media

MAX_LINES = 3
FILL = (255, 255, 255, 255)
STROKE = (0, 0, 0, 255)
MARGIN = 0.035  # of the image width/height
FS_MAX = 0.20  # biggest font, as a share of the shorter image side
FS_MIN = 26  # px; below this the text is cut instead of shrunk
BLOCK_MAX = 0.36  # the text block may cover at most this share of the image height
LINE_EM = 1.10
STROKE_EM = 0.09
POSITIONS = ("top", "bottom", "center")
_OPT = re.compile(r"^(raw|top|center|bottom):\s*", re.IGNORECASE)
MAX_CHARS = 400  # 3 lines hold ~150 characters at FS_MIN; bound the work for silly inputs
MAX_SOURCE_PIXELS = 25_000_000


@functools.lru_cache(maxsize=1)
def _chain() -> rt.FontChain:
    return rt.FontChain.build("caption", "fallback_bold")

rt._on_configure.append(_chain.cache_clear)


@dataclass
class _Fit:
    fs: int
    stroke: int
    line_h: int
    lines: list
    ok: bool

    @property
    def block_h(self) -> int:
        return self.line_h * len(self.lines)


def _max_width(w: int, stroke: int) -> int:
    return w - 2 * round(w * MARGIN) - 2 * stroke


def _try(chain: rt.FontChain, text: str, w: int, h: int, fs: int, n: int) -> _Fit:
    stroke = max(2, round(fs * STROKE_EM))
    line_h = round(fs * LINE_EM)
    # wrap() stops after n lines and ends the last one with an ellipsis (`truncated` = "does not fit")
    lines, broke, truncated = rt.wrap(chain, text, fs, _max_width(w, stroke), n)
    ok = not broke and not truncated and line_h * len(lines) <= max(h * BLOCK_MAX, line_h)
    return _Fit(fs, stroke, line_h, lines, ok)


def _fit(chain: rt.FontChain, text: str, w: int, h: int) -> _Fit:
    """Pick font size and line count.

    For 1, 2 and 3 lines find the largest font that fits the width; take the
    fewest lines whose font is within 15 % of the best one (so a third line is
    only used when it really buys bigger text). If nothing fits even at the
    smallest font, use it anyway and cut the text with an ellipsis.
    """
    top = max(FS_MIN, round(min(w, h) * FS_MAX))
    best: list[_Fit | None] = []
    for n in range(1, MAX_LINES + 1):
        lo = _try(chain, text, w, h, FS_MIN, n)
        if not lo.ok:
            best.append(None)
            continue
        a, b, found = FS_MIN, top, lo
        while a < b:
            mid = (a + b + 1) // 2
            cand = _try(chain, text, w, h, mid, n)
            if cand.ok:
                a, found = mid, cand
            else:
                b = mid - 1
        best.append(found)
    fits = [f for f in best if f is not None]
    if not fits:
        return _try(chain, text, w, h, FS_MIN, MAX_LINES)  # cut words / text as needed
    biggest = max(f.fs for f in fits)
    fit = next(f for f in fits if f.fs >= 0.85 * biggest)
    if len(fit.lines) > 1:
        fit.lines = rt.wrap_balanced(chain, text, fit.fs, _max_width(w, fit.stroke))
    return fit


def caption_image(img: Image.Image, text: str, position: str = "bottom") -> Image.Image:
    """Draw the caption on an RGBA image of sticker size (modifies and returns it)."""
    if position not in POSITIONS:
        raise ValueError(f"position must be one of {POSITIONS}")
    lines = [" ".join(ln.split()) for ln in rt.clean(text or "", MAX_CHARS).split("\n")]
    text = "\n".join(ln for ln in lines if ln)
    if not text:
        return img
    chain = _chain()
    w, h = img.size
    fit = _fit(chain, text, w, h)
    margin = round(h * MARGIN) + fit.stroke
    if position == "top":
        y0 = margin
    elif position == "bottom":
        y0 = h - margin - fit.block_h
    else:
        y0 = (h - fit.block_h) // 2
    y0 = max(fit.stroke, min(y0, h - fit.block_h - fit.stroke))
    cap = chain.font(0, fit.fs).getbbox("X", anchor="ls")  # top/bottom of a capital, relative to the baseline
    cap_h = cap[3] - cap[1]
    for layer in ("stroke", "fill"):  # all outlines first, so no outline covers a neighbouring glyph
        for i, line in enumerate(fit.lines):
            baseline = y0 + i * fit.line_h + (fit.line_h + cap_h) / 2
            rt.draw_line(img, chain, line, (w - line.width) / 2, baseline, fit.fs, FILL,
                         stroke_width=fit.stroke, stroke_fill=STROKE, layer=layer)
    return img


def parse_args(args: str) -> tuple[str, bool, str]:
    """`/text [raw:] [top:|center:|bottom:] words` -> (position, raw, words). Leading option tokens are
    consumed while their class (cut: raw; position: top/center/bottom) is still unset."""
    rest = (args or "").strip()
    pos, raw = None, None
    while True:
        m = _OPT.match(rest)
        if not m:
            break
        word = m.group(1).lower()
        if word == "raw":
            if raw is not None:
                break
            raw = True
        else:
            if pos is not None:
                break
            pos = word
        rest = rest[m.end():]
    return pos or "bottom", bool(raw), rest.strip()


def normalize(text: str, *, upper: bool) -> str:
    """Clean, collapse whitespace per line, drop empty lines; upper-case when asked."""
    lines = [" ".join(ln.split()) for ln in rt.clean(text or "", MAX_CHARS).split("\n")]
    out = "\n".join(ln for ln in lines if ln)
    return out.upper() if upper else out


def add_caption(image_bytes: bytes, text: str, position: str = "bottom") -> bytes:
    """Sticker bytes (PNG/WEBP, long side 512 px) of the image with the caption drawn as given."""
    img = Image.open(io.BytesIO(image_bytes))
    if img.width * img.height > MAX_SOURCE_PIXELS:
        raise ValueError("image too large")
    img.seek(0)
    img = ImageOps.exif_transpose(img).convert("RGBA")
    target = media.fit_size(*img.size)
    if img.size != target:
        img = img.resize(target, Image.LANCZOS)
    with rt.RENDER_LOCK:
        return rt.encode_sticker(caption_image(img, text, position))
