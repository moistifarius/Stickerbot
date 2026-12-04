"""Quote sticker: a dark chat bubble with avatar, coloured sender name and text.

    png = render_quote("Ann", "hello", avatar_bytes_or_None, user_id=123456)

Output is a valid static Telegram sticker: RGBA, width exactly 512 px, height <= 512 px, transparent
background, <= 512,000 bytes (PNG; lossy WEBP only if a PNG would be too big).

Pure CPU, synchronous, deterministic: call it with `asyncio.to_thread`. Takes `richtext.RENDER_LOCK`.
Needs the fonts listed in richtext.FONT_FILES.
"""
from __future__ import annotations

import functools
import io
import zlib
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageOps

from . import richtext as rt

SIDE = rt.SIDE

# --- look (dark theme) -------------------------------------------------------
BUBBLE = (24, 37, 51, 255)  # #182533
TEXT = (255, 255, 255, 255)
# Telegram's 7 base peer colours (red, orange, violet, green, cyan, blue, pink), dark-theme shades.
NAME_COLORS = ("#FF8E86", "#FFA357", "#B18FFF", "#4DD6BF", "#45E8D1", "#7AC9FF", "#FF7FD5")
# Bot API "Accent colors" table, first dark colour of ids 7..20.
ACCENT_DARK = {7: "#FF9380", 8: "#ECB04E", 9: "#C697FF", 10: "#A7EB6E", 11: "#40D8D0", 12: "#52BFFF", 13: "#FF86A6",
               14: "#3FA2FE", 15: "#FF905E", 16: "#66D364", 17: "#22BCE2", 18: "#22BCE2", 19: "#9791FF", 20: "#3DA6EB"}
# Default-avatar gradients (top, bottom) for the same 7 colours.
AVATAR_GRADIENTS = (("#FF885E", "#FF516A"), ("#FFCD6A", "#FFA85C"), ("#E0A2F3", "#D669ED"), ("#A0DE7E", "#54CB68"),
                    ("#53EDD6", "#28C9B7"), ("#72D5FD", "#2A9EF1"), ("#FFA8A8", "#FF719A"))

# --- geometry, in units of the text font size --------------------------------
FS_MAX = 84  # short quotes are blown up to this text size
FS_WRAP_MAX = 40  # text that needs wrapping never gets a bigger font than this
FS_NAME_FLOOR = 40  # a long name shrinks the font only down to this; then the name is cut with an ellipsis
FS_BREAK_MAX = 32  # font cap when a word (URL) is too long for one line and must be cut
FS_MIN = 26  # below this a 512 px sticker is unreadable on a phone; truncate instead
AVATAR_EM = 2.3
GAP_EM = 0.38
PAD_X_EM = 0.72
PAD_Y_EM = 0.42
NAME_EM = 0.92
LINE_EM = 1.28
RADIUS_EM = 0.85
TAIL_EM = 0.42
SS = 4  # supersampling for the bubble and the avatar circle
MAX_TEXT_CHARS = 1500  # ~13 lines x 30-60 characters fit at FS_MIN; more input is never visible
MAX_NAME_CHARS = 80
MAX_AVATAR_PIXELS = 16_777_216  # a bigger profile photo is drawn as initials


@functools.lru_cache(maxsize=1)
def _chains() -> tuple[rt.FontChain, rt.FontChain, rt.FontChain]:
    return (rt.FontChain.build("regular", "fallback"),
            rt.FontChain.build("medium", "fallback_bold"),
            rt.FontChain.build("bold", "fallback_bold"))

rt._on_configure.append(_chains.cache_clear)


# --------------------------------------------------------------------------- colours

def peer_color_index(user_id: int) -> int:
    """Telegram's default colour slot (0..6) for a peer id; strips the Bot API -100 channel prefix."""
    n = abs(int(user_id))
    s = str(n)
    if user_id < 0 and len(s) >= 13 and s.startswith("100"):
        n = int(s[3:])
    return n % 7


def name_color_for(user_id: int | None = None, accent_color_id: int | None = None, name: str = "") -> str:
    """Name colour: the user's real accent colour if known, else the id-based default, else a hash of the name."""
    if accent_color_id is not None:
        if 0 <= accent_color_id < 7:
            return NAME_COLORS[accent_color_id]
        if accent_color_id in ACCENT_DARK:
            return ACCENT_DARK[accent_color_id]
    if user_id is not None:
        return NAME_COLORS[peer_color_index(user_id)]
    return NAME_COLORS[zlib.crc32(name.encode("utf-8")) % 7]


def _rgb(c) -> tuple[int, int, int]:
    if isinstance(c, str):
        c = c.lstrip("#")
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return tuple(c[:3])


def initials(name: str) -> str:
    """Up to two letters like Telegram's default avatar: first letter of the first and last word."""
    words = [w for w in rt.clean(name).split() if w]
    picks: list[str] = []
    for w in ([words[0], words[-1]] if len(words) > 1 else words[:1]):
        for cl in rt.clusters(w):
            if cl[0].isalnum():
                picks.append(cl.upper())
                break
    if picks:
        return "".join(picks)
    cls = rt.clusters("".join(words))
    return cls[0] if cls else "?"


# --------------------------------------------------------------------------- pieces

def _circle_mask(d: int) -> Image.Image:
    m = Image.new("L", (d * SS, d * SS), 0)
    ImageDraw.Draw(m).ellipse((0, 0, d * SS - 1, d * SS - 1), fill=255)
    return m.reduce(SS)


def _avatar(avatar: bytes | None, name: str, d: int, color_index: int) -> Image.Image:
    """Round avatar d x d: the photo, or a gradient disc with initials."""
    img = None
    if avatar:
        try:
            src = Image.open(io.BytesIO(avatar))
            if src.width * src.height > MAX_AVATAR_PIXELS:
                raise ValueError("avatar too large")
            src.seek(0)
            img = ImageOps.fit(ImageOps.exif_transpose(src).convert("RGB"), (d, d), Image.LANCZOS).convert("RGBA")
        except Exception:  # noqa: BLE001 - a broken avatar must not break the quote
            img = None
    if img is None:
        top, bottom = (_rgb(c) for c in AVATAR_GRADIENTS[color_index % 7])
        col = Image.new("RGB", (1, d))
        col.putdata([tuple(round(top[i] + (bottom[i] - top[i]) * y / max(1, d - 1)) for i in range(3)) for y in range(d)])
        img = col.resize((d, d)).convert("RGBA")
        bold = _chains()[2]
        text = initials(name)
        fs = max(8, round(d * (0.42 if len(rt.clusters(text)) > 1 else 0.5)))
        line = rt.fit_line(bold, text, fs, d * 0.9)
        cap = bold.font(0, fs).getbbox("X", anchor="ls")  # (l, t, r, b) relative to the baseline
        rt.draw_line(img, bold, line, (d - line.width) / 2, d / 2 - (cap[1] + cap[3]) / 2, fs, (255, 255, 255, 255))
    img.putalpha(_circle_mask(d))
    return img


def _bubble_mask(w: int, h: int, r: int, tail: int) -> Image.Image:
    """Rounded rectangle with a small tail at the bottom-left; the mask is (tail + w) x h."""
    W, H = (w + tail) * SS, h * SS
    m = Image.new("L", (W, H), 0)
    d = ImageDraw.Draw(m)
    x0 = tail * SS
    rr = min(r * SS, H // 2, (W - x0) // 2)
    d.rounded_rectangle((x0, 0, W - 1, H - 1), radius=rr, fill=255, corners=(True, True, True, tail == 0))
    if tail:
        t = tail * SS
        # a hook: flat along the bottom edge, curving up into the bubble's left side
        d.polygon([(0, H - 1), (x0 + t, H - 1), (x0 + t, H - 1 - t), (x0, H - 1 - int(t * 1.6))], fill=255)
        d.pieslice((-t, H - 1 - 2 * int(t * 1.6), x0, H - 1), 0, 90, fill=0)
    return m.reduce(SS)


# --------------------------------------------------------------------------- layout

@dataclass
class _Layout:
    fs: int
    name_fs: int
    name: rt.Line
    lines: list
    avatar: int
    gap: int
    pad_x: int
    pad_y: int
    name_h: int
    line_h: int
    inner_max: int
    broke: bool  # a word had to be cut mid-word
    wrapped: bool  # some paragraph needed more than one line
    truncated: bool  # text was dropped (ellipsis)

    @property
    def bubble_w(self) -> int:
        inner = max([self.name.width] + [ln.width for ln in self.lines] + [self.fs * 2.0])
        return min(SIDE - self.avatar - self.gap, int(inner + 0.999) + 2 * self.pad_x)

    @property
    def bubble_h(self) -> int:
        return 2 * self.pad_y + self.name_h + len(self.lines) * self.line_h

    @property
    def width(self) -> int:
        return self.avatar + self.gap + self.bubble_w

    @property
    def height(self) -> int:
        return max(self.avatar, self.bubble_h)


def _layout(name: str, text: str, fs: int) -> _Layout:
    text_chain, name_chain, _ = _chains()
    avatar = round(fs * AVATAR_EM)
    gap = round(fs * GAP_EM)
    pad_x = round(fs * PAD_X_EM)
    pad_y = round(fs * PAD_Y_EM)
    name_fs = round(fs * NAME_EM)
    name_h = round(name_fs * LINE_EM)
    line_h = round(fs * LINE_EM)
    inner_max = SIDE - avatar - gap - 2 * pad_x
    name_line = rt.fit_line(name_chain, name, name_fs, inner_max)
    max_lines = max(1, (SIDE - 2 * pad_y - name_h) // line_h)
    # wrap() stops at max_lines and ends the last line with an ellipsis: `truncated` = "does not fit at this size"
    lines, broke, truncated = rt.wrap(text_chain, text, fs, inner_max, max_lines) if text else ([], False, False)
    wrapped = len(lines) > text.count("\n") + 1
    return _Layout(fs, name_fs, name_line, lines, avatar, gap, pad_x, pad_y, name_h, line_h, inner_max,
                   broke, wrapped, truncated)


def _best_layout(name: str, text: str) -> _Layout:
    """Largest text size at which everything fits into 512 x 512."""
    lo = _layout(name, text, FS_MIN)
    # a word that is too long for a line even at the smallest font gets cut at any size
    cut_words = lo.broke

    def ok(L: _Layout) -> bool:
        return (L.height <= SIDE and not L.truncated
                and (not L.wrapped or L.fs <= FS_WRAP_MAX)
                and (not L.name.truncated or L.fs <= FS_NAME_FLOOR)
                and (not L.broke or (cut_words and L.fs <= FS_BREAK_MAX)))

    if lo.truncated:  # too much text even at the smallest font: keep what fits, it already ends in an ellipsis
        return lo
    a, b, best = FS_MIN, FS_MAX, lo
    while a < b:  # the conditions above are monotonic in the font size
        mid = (a + b + 1) // 2
        cand = _layout(name, text, mid)
        if ok(cand):
            a, best = mid, cand
        else:
            b = mid - 1
    if best.wrapped and not best.broke:
        # Even out the line lengths, then keep those line breaks and zoom until the sticker is 512 wide/high.
        lines = rt.wrap_balanced(_chains()[0], text, best.fs, best.inner_max)
        best.lines = lines
        hard = "\n".join("".join(s for _fid, s in ln.runs) for ln in lines)
        a, b = best.fs, FS_MAX
        while a < b:
            mid = (a + b + 1) // 2
            cand = _layout(name, hard, mid)
            if (cand.height <= SIDE and len(cand.lines) == len(lines) and not cand.broke and not cand.truncated
                    and (not cand.name.truncated or mid <= FS_NAME_FLOOR)):
                for new, old in zip(cand.lines, lines, strict=True):
                    new.rtl = old.rtl  # direction belongs to the original paragraph
                a, best = mid, cand
            else:
                b = mid - 1
    return best


# --------------------------------------------------------------------------- public API

def render_quote_image(name: str, text: str, avatar: bytes | None, *, name_color=None,
                       user_id: int | None = None, accent_color_id: int | None = None,
                       min_height: int = 0) -> Image.Image:
    name = " ".join(rt.clean(name or "", MAX_NAME_CHARS).split()) or "?"
    text = "\n".join(ln.rstrip() for ln in rt.clean(text or "", MAX_TEXT_CHARS).split("\n")).strip("\n")
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    color = _rgb(name_color) if name_color is not None else _rgb(name_color_for(user_id, accent_color_id, name))
    if accent_color_id is not None and 0 <= accent_color_id < 7:
        slot = accent_color_id
    elif user_id is not None:
        slot = peer_color_index(user_id)
    else:
        slot = zlib.crc32(name.encode("utf-8")) % 7

    text_chain, name_chain, _ = _chains()
    L = _best_layout(name, text)
    img = Image.new("RGBA", (SIDE, L.height), (0, 0, 0, 0))
    x0 = (SIDE - L.width) // 2  # centre short quotes; long ones fill the width
    tail = min(round(L.fs * TAIL_EM), L.gap)

    bx, by = x0 + L.avatar + L.gap, L.height - L.bubble_h
    mask = _bubble_mask(L.bubble_w, L.bubble_h, round(L.fs * RADIUS_EM), tail)
    bubble = Image.new("RGBA", mask.size, BUBBLE)
    bubble.putalpha(mask)
    img.alpha_composite(bubble, (bx - tail, by))
    img.alpha_composite(_avatar(avatar, name, L.avatar, slot), (x0, L.height - L.avatar))

    inner_w = L.bubble_w - 2 * L.pad_x

    def put(chain, line, y_top, row_h, fs, fill):
        asc, desc = chain.metrics(fs)
        baseline = y_top + (row_h - (asc + desc)) / 2 + asc
        x = bx + L.pad_x + ((inner_w - line.width) if line.rtl else 0)
        rt.draw_line(img, chain, line, x, baseline, fs, fill)

    put(name_chain, L.name, by + L.pad_y, L.name_h, L.name_fs, color + (255,))
    y = by + L.pad_y + L.name_h
    for line in L.lines:
        put(text_chain, line, y, L.line_h, L.fs, TEXT)
        y += L.line_h
    min_height = max(0, min(SIDE, int(min_height or 0)))
    if img.height < min_height:   # pad with transparent rows above the content
        padded = Image.new("RGBA", (SIDE, min_height), (0, 0, 0, 0))
        padded.paste(img, (0, min_height - img.height))
        img = padded
    return img


def render_quote(name: str, text: str, avatar: bytes | None, *, user_id: int | None = None,
                 accent_color_id: int | None = None, min_height: int = 0) -> bytes:
    """PNG bytes of a quote sticker (width 512, height <= 512).

    The name colour is Telegram's for `accent_color_id` / `user_id`, or a stable hash of the name when
    neither is given. `min_height` pads the canvas with transparent rows above the content.
    """
    with rt.RENDER_LOCK:
        return rt.encode_sticker(render_quote_image(name, text, avatar, user_id=user_id,
                                                    accent_color_id=accent_color_id, min_height=min_height))
