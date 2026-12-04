"""Offline rich text for Pillow: per-run font fallback (text fonts + colour emoji).

Shared by quote.py (feature 10) and caption.py (feature 11b). No network, no
third-party packages besides Pillow.

Why this exists: Pillow (13.0.0) draws a string with exactly ONE font. Raqm
shapes the string (ligatures, Arabic joining, emoji ZWJ sequences) but does not
substitute another font for glyphs the font lacks -- those come out as tofu
boxes. So we split the text into runs ourselves:

  1. `clusters()`     cut the string into user-visible characters (emoji
                      sequences, base + combining marks),
  2. `FontChain.pick` choose a font per cluster from an ordered chain by
                      reading each font's cmap table (`coverage()`),
  3. `wrap()`         greedy word wrap on those clusters, measuring with Raqm,
  4. `draw_line()`    draw every run with its own font; colour emoji are drawn
                      at the font's only bitmap size (109 px) and scaled down.

Fonts are found by file name under /usr/share/fonts (plus the directories given to `configure()`), so the Debian packages named in FONT_FILES just work.
"""
from __future__ import annotations

import functools
import io
import os
import struct
import threading
import unicodedata
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont, features

from ... import media

SIDE = media.SIDE
STATIC_MAX_BYTES = media.STATIC_MAX_BYTES

# Pillow font objects are not thread-safe: every render (run in a worker thread) takes this lock.
RENDER_LOCK = threading.Lock()
_extra_dirs: list[str] = []
_on_configure: list = []   # cache-clearing callbacks of the modules that keep font chains

EMOJI = -1  # font id of the colour emoji font inside a FontChain
EMOJI_STRIKE = 109  # the only pixel size NotoColorEmoji.ttf (CBDT bitmaps) can be opened at
EMOJI_SCALE = 1.0  # emoji size relative to the text size (1.0 = what a browser does)

# Optional extra scripts (fonts-noto-ui-core, 4.9 MB): used when installed, ignored when not.
_INDIC = [f"NotoSans{s}UI-Regular.ttf" for s in ("Thai", "Devanagari", "Bengali", "Tamil", "Telugu", "Kannada",
                                                  "Malayalam", "Gujarati", "Gurmukhi", "Khmer", "Lao", "Myanmar")]

# Debian package -> files we look for (first existing file of each list wins).
FONT_FILES = {
    "regular": ["Roboto-Regular.ttf", "DejaVuSans.ttf"],  # fonts-roboto-unhinted / fonts-dejavu-core
    "medium": ["Roboto-Medium.ttf", "DejaVuSans-Bold.ttf"],
    "bold": ["Roboto-Bold.ttf", "DejaVuSans-Bold.ttf"],
    "caption": ["RobotoCondensed-Bold.ttf", "DejaVuSansCondensed-Bold.ttf", "DejaVuSans-Bold.ttf"],
    # tried, in this order, for anything the first font lacks
    "fallback": ["DejaVuSans.ttf", "wqy-microhei.ttc", "DroidSansFallbackFull.ttf", "NotoSansCJK-Regular.ttc"] + _INDIC,
    "fallback_bold": ["DejaVuSans-Bold.ttf", "wqy-microhei.ttc", "DroidSansFallbackFull.ttf", "NotoSansCJK-Bold.ttc"] + _INDIC,
    "emoji": ["NotoColorEmoji.ttf"],  # fonts-noto-color-emoji
    "emoji_mono": ["Symbola_hint.ttf", "Symbola.ttf"],  # fonts-symbola, only used when there is no colour font
}

_LAYOUT = ImageFont.Layout.RAQM if features.check("raqm") else ImageFont.Layout.BASIC


# --------------------------------------------------------------------------- fonts on disk

def font_dirs() -> list[str]:
    return list(_extra_dirs) + ["/usr/share/fonts", "/usr/local/share/fonts"]


def configure(dirs: list[str]) -> None:
    """Set the extra font directories (searched first) and drop every font cache."""
    _extra_dirs[:] = [d for d in dirs if d]
    _font_index.cache_clear()
    load_font.cache_clear()
    coverage.cache_clear()
    _text_width.cache_clear()
    _emoji_advance.cache_clear()
    _emoji_bitmap.cache_clear()
    for fn in _on_configure:
        fn()


@functools.lru_cache(maxsize=1)
def _font_index() -> dict[str, str]:
    idx: dict[str, str] = {}
    for root in font_dirs():
        for dirpath, _dirs, files in os.walk(root):
            for fn in sorted(files):
                if fn.lower().endswith((".ttf", ".otf", ".ttc")):
                    idx.setdefault(fn.lower(), os.path.join(dirpath, fn))
    return idx


def find_font(names: list[str]) -> str | None:
    idx = _font_index()
    for n in names:
        p = idx.get(n.lower())
        if p:
            return p
    return None


def find_fonts(names: list[str]) -> list[str]:
    idx = _font_index()
    return [idx[n.lower()] for n in names if n.lower() in idx]


@functools.lru_cache(maxsize=None)
def coverage(path: str, index: int = 0) -> frozenset[int]:
    """Code points a font file has a glyph for (reads only the cmap table; formats 4 and 12)."""
    with open(path, "rb") as f:
        head = f.read(12)
        if head[:4] == b"ttcf":  # TrueType collection: jump to face `index`
            n = struct.unpack(">I", head[8:12])[0]
            offs = struct.unpack(f">{n}I", f.read(4 * n))
            f.seek(offs[min(index, n - 1)])
            head = f.read(12)
        ntab = struct.unpack(">H", head[4:6])[0]
        cmap = None
        for _ in range(ntab):
            tag, _sum, off, ln = struct.unpack(">4sIII", f.read(16))
            if tag == b"cmap":
                cmap = (off, ln)
        if cmap is None:
            return frozenset()
        f.seek(cmap[0])
        t = f.read(cmap[1])
    cps: set[int] = set()
    seen: set[int] = set()
    for i in range(struct.unpack(">H", t[2:4])[0]):
        plat, enc, off = struct.unpack(">HHI", t[4 + 8 * i: 12 + 8 * i])
        if not (plat == 0 or (plat == 3 and enc in (1, 10))) or off in seen:
            continue
        seen.add(off)
        fmt = struct.unpack(">H", t[off: off + 2])[0]
        if fmt == 4:
            segx2 = struct.unpack(">H", t[off + 6: off + 8])[0]
            seg = segx2 // 2
            p_end = off + 14
            p_start = p_end + segx2 + 2
            p_delta = p_start + segx2
            p_ro = p_delta + segx2
            ends = struct.unpack(f">{seg}H", t[p_end: p_end + segx2])
            starts = struct.unpack(f">{seg}H", t[p_start: p_start + segx2])
            deltas = struct.unpack(f">{seg}H", t[p_delta: p_delta + segx2])
            ros = struct.unpack(f">{seg}H", t[p_ro: p_ro + segx2])
            for k in range(seg):
                s, e, d, ro = starts[k], ends[k], deltas[k], ros[k]
                if s > e or s == 0xFFFF:
                    continue
                if ro == 0:
                    cps.update(c for c in range(s, min(e, 0xFFFE) + 1) if (c + d) & 0xFFFF)
                else:
                    base = p_ro + 2 * k + ro
                    for c in range(s, min(e, 0xFFFE) + 1):
                        q = base + 2 * (c - s)
                        if q + 2 <= len(t) and struct.unpack(">H", t[q: q + 2])[0]:
                            cps.add(c)
        elif fmt == 12:
            ngroups = struct.unpack(">I", t[off + 12: off + 16])[0]
            for g in range(ngroups):
                s, e, gid = struct.unpack(">III", t[off + 16 + 12 * g: off + 28 + 12 * g])
                if e < s or e > 0x10FFFF:
                    continue
                cps.update(range(s if gid else s + 1, e + 1))
    return frozenset(cps)


@functools.lru_cache(maxsize=256)
def load_font(path: str, size: int, basic: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.BASIC if basic else _LAYOUT)


# --------------------------------------------------------------------------- emoji / clusters

VS15, VS16, ZWNJ, ZWJ, KEYCAP = 0xFE0E, 0xFE0F, 0x200C, 0x200D, 0x20E3

# Emoji_Presentation=Yes, generated from https://unicode.org/Public/UCD/latest/ucd/emoji/emoji-data.txt
# (Emoji 18.0, 2026-01-30). These are emoji even without U+FE0F.
_EMOJI_PRESENTATION = (
    (0x231A, 0x231B), (0x23E9, 0x23EC), (0x23F0, 0x23F0), (0x23F3, 0x23F3), (0x25FD, 0x25FE),
    (0x2614, 0x2615), (0x2648, 0x2653), (0x267F, 0x267F), (0x2693, 0x2693), (0x26A1, 0x26A1),
    (0x26AA, 0x26AB), (0x26BD, 0x26BE), (0x26C4, 0x26C5), (0x26CE, 0x26CE), (0x26D4, 0x26D4),
    (0x26EA, 0x26EA), (0x26F2, 0x26F3), (0x26F5, 0x26F5), (0x26FA, 0x26FA), (0x26FD, 0x26FD),
    (0x2705, 0x2705), (0x270A, 0x270B), (0x2728, 0x2728), (0x274C, 0x274C), (0x274E, 0x274E),
    (0x2753, 0x2755), (0x2757, 0x2757), (0x2795, 0x2797), (0x27B0, 0x27B0), (0x27BF, 0x27BF),
    (0x2B1B, 0x2B1C), (0x2B50, 0x2B50), (0x2B55, 0x2B55), (0x1F004, 0x1F004), (0x1F0CF, 0x1F0CF),
    (0x1F18E, 0x1F18E), (0x1F191, 0x1F19A), (0x1F1E6, 0x1F1FF), (0x1F201, 0x1F201),
    (0x1F21A, 0x1F21A), (0x1F22F, 0x1F22F), (0x1F232, 0x1F236), (0x1F238, 0x1F23A),
    (0x1F250, 0x1F251), (0x1F300, 0x1F320), (0x1F32D, 0x1F335), (0x1F337, 0x1F37C),
    (0x1F37E, 0x1F393), (0x1F3A0, 0x1F3CA), (0x1F3CF, 0x1F3D3), (0x1F3E0, 0x1F3F0),
    (0x1F3F4, 0x1F3F4), (0x1F3F8, 0x1F43E), (0x1F440, 0x1F440), (0x1F442, 0x1F4FC),
    (0x1F4FF, 0x1F53D), (0x1F54B, 0x1F54E), (0x1F550, 0x1F567), (0x1F57A, 0x1F57A),
    (0x1F595, 0x1F596), (0x1F5A4, 0x1F5A4), (0x1F5FB, 0x1F64F), (0x1F680, 0x1F6C5),
    (0x1F6CC, 0x1F6CC), (0x1F6D0, 0x1F6D2), (0x1F6D5, 0x1F6D9), (0x1F6DC, 0x1F6DF),
    (0x1F6EB, 0x1F6EC), (0x1F6F4, 0x1F6FC), (0x1F7E0, 0x1F7EB), (0x1F7F0, 0x1F7F0),
    (0x1F90C, 0x1F93A), (0x1F93C, 0x1F945), (0x1F947, 0x1F9FF), (0x1FA70, 0x1FA7C),
    (0x1FA80, 0x1FAC6), (0x1FAC8, 0x1FAC8), (0x1FACC, 0x1FADD), (0x1FADF, 0x1FAEB),
    (0x1FAEF, 0x1FAFA),
)


def emoji_presentation(cp: int) -> bool:
    if cp < 0x231A:
        return False
    for a, b in _EMOJI_PRESENTATION:
        if cp < a:
            return False
        if cp <= b:
            return True
    return False


def _is_ri(cp: int) -> bool:  # regional indicators: two of them make a flag
    return 0x1F1E6 <= cp <= 0x1F1FF


def _is_extender(ch: str) -> bool:
    cp = ord(ch)
    return (
        cp in (VS15, VS16, ZWNJ, KEYCAP)
        or 0x1F3FB <= cp <= 0x1F3FF  # skin tones
        or 0xE0020 <= cp <= 0xE007F  # tag characters (England/Scotland/Wales flags)
        or unicodedata.category(ch) in ("Mn", "Me", "Mc")
    )


_NEWLINES = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def clean(text: str, max_chars: int | None = None) -> str:
    """Normalise a chat message for rendering: NFC, no control or invisible format characters.

    `max_chars` bounds the work for huge inputs (a 4096-character message can never fit a
    sticker anyway); text cut here ends in an ellipsis.
    """
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars] + "\u2026"
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\t", "    "))
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        cp = ord(ch)
        if ch in _NEWLINES:  # incl. U+2028/U+2029: raqm_layout() fails on a paragraph separator inside a string
            out.append("\n")
        elif cat not in ("Cc", "Cf", "Cs", "Co", "Cn"):
            out.append(ch)
        elif cp in (ZWNJ, ZWJ) or 0xE0020 <= cp <= 0xE007F:
            out.append(ch)  # needed for emoji sequences and Persian; everything else (RLO, BOM, ZWSP...) is dropped
    return "".join(out)


def clusters(text: str) -> list[str]:
    """Approximate grapheme clusters: emoji sequences stay whole, marks stay with their base."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        j = i + 1
        if _is_ri(ord(text[i])) and j < n and _is_ri(ord(text[j])):
            j += 1
        while j < n:
            if _is_extender(text[j]):
                j += 1
            elif ord(text[j]) == ZWJ and j + 1 < n and text[j + 1] != "\n":
                j += 2
            else:
                break
        out.append(text[i:j])
        i = j
    return out


# --------------------------------------------------------------------------- font chain

@dataclass(eq=False)
class FontChain:
    """An ordered list of text fonts plus an optional colour emoji font."""

    paths: list[str]
    emoji_path: str | None = None
    _cov: list[frozenset[int]] = field(default_factory=list, repr=False)
    _ecov: frozenset[int] = field(default_factory=frozenset, repr=False)

    def __post_init__(self) -> None:
        if not self.paths:
            raise RuntimeError(f"no text font found in {font_dirs()}; install fonts-roboto-unhinted / fonts-dejavu-core")
        self._cov = [coverage(p) for p in self.paths]
        self._ecov = coverage(self.emoji_path) if self.emoji_path else frozenset()

    @classmethod
    def build(cls, primary: str, fallback: str = "fallback") -> "FontChain":
        paths: list[str] = []
        for p in ([find_font(FONT_FILES[primary])] + find_fonts(FONT_FILES[fallback])):
            if p and p not in paths:
                paths.append(p)
        emoji = find_font(FONT_FILES["emoji"])
        if emoji is None:  # no colour font: a monochrome symbol font is just one more text font
            mono = find_font(FONT_FILES["emoji_mono"])
            if mono and mono not in paths:
                paths.append(mono)
        return cls(paths, emoji)

    # -- choosing a font ---------------------------------------------------
    def pick(self, cluster: str, current: int | None = None) -> int:
        cp = ord(cluster[0])
        if self.emoji_path and cp in self._ecov and chr(VS15) not in cluster:
            if len(cluster) > 1:
                tail = cluster[1:]
                if chr(KEYCAP) in tail or chr(ZWJ) in tail or (chr(VS16) in tail and cp > 0x7F):
                    return EMOJI
                if _is_ri(cp) or any(0x1F3FB <= ord(c) <= 0x1F3FF or 0xE0020 <= ord(c) <= 0xE007F for c in tail):
                    return EMOJI
            if cp >= 0x1F000 or emoji_presentation(cp):
                return EMOJI
        # spaces and punctuation stay in the font of the run they follow (keeps Arabic phrases in one run)
        if current is not None and current != EMOJI and cp in self._cov[current] \
                and unicodedata.category(cluster[0])[0] in "ZP":
            return current
        for i, cov in enumerate(self._cov):
            if cp in cov:
                return i
        if self.emoji_path and cp in self._ecov:
            return EMOJI
        return 0  # nobody has it: tofu from the primary font

    def missing(self, text: str) -> list[str]:
        """Clusters no font in the chain can draw (for logging / tests)."""
        return [c for c in clusters(clean(text))
                if not c.isspace() and ord(c[0]) not in self._ecov and not any(ord(c[0]) in cov for cov in self._cov)]

    # -- measuring ---------------------------------------------------------
    def font(self, fid: int, size: int) -> ImageFont.FreeTypeFont:
        return load_font(self.paths[fid], size)

    def width(self, fid: int, text: str, size: int) -> float:
        if fid == EMOJI:
            return _emoji_advance(self.emoji_path, text) * size / EMOJI_STRIKE * EMOJI_SCALE
        return _text_width(self.paths[fid], size, text)

    def metrics(self, size: int) -> tuple[int, int]:
        """(ascent, descent) of the primary font."""
        return self.font(0, size).getmetrics()


@functools.lru_cache(maxsize=20000)
def _text_width(path: str, size: int, text: str) -> float:
    try:
        return load_font(path, size).getlength(text)
    except RuntimeError:  # "raqm_layout() failed": measure without shaping rather than crash
        return load_font(path, size, True).getlength(text)


@functools.lru_cache(maxsize=4096)
def _emoji_advance(path: str, cluster: str) -> float:
    return load_font(path, EMOJI_STRIKE).getlength(cluster)


@functools.lru_cache(maxsize=1024)
def _emoji_bitmap(path: str, cluster: str, size: int) -> tuple[Image.Image, int]:
    """One emoji (sequence) as an RGBA bitmap scaled to text size `size`; returns (image, ascent)."""
    f = load_font(path, EMOJI_STRIKE)
    asc, desc = f.getmetrics()
    w = max(1, int(f.getlength(cluster) + 0.999))
    im = Image.new("RGBA", (w, asc + desc), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((0, asc), cluster, font=f, anchor="ls", embedded_color=True)
    k = size / EMOJI_STRIKE * EMOJI_SCALE
    out = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    return out, round(asc * k)


# --------------------------------------------------------------------------- tokens, wrapping

Run = tuple[int, str]  # (font id, text)


@dataclass
class Tok:
    parts: list[Run]  # one entry per cluster
    space: bool = False
    width: float = 0.0


@dataclass
class Line:
    runs: list[Run]
    width: float
    rtl: bool = False
    truncated: bool = False


def _merge(parts: list[Run]) -> list[Run]:
    runs: list[Run] = []
    for fid, s in parts:
        if runs and runs[-1][0] == fid and fid != EMOJI:
            runs[-1] = (fid, runs[-1][1] + s)
        else:
            runs.append((fid, s))
    return runs


def _width(chain: FontChain, parts: list[Run], size: int) -> float:
    return sum(chain.width(fid, s, size) for fid, s in _merge(parts))


@functools.lru_cache(maxsize=2048)
def tokenize(chain: FontChain, para: str, size: int) -> tuple[Tok, ...]:
    """Split a paragraph into tokens; a line may start at any token.

    Tokens are words, spaces, single emoji, and single CJK characters (a line
    may break between two CJK characters, but not inside "(ツ)" and not before
    CJK closing punctuation).
    """
    toks: list[Tok] = []
    word: list[Run] = []
    cur: int | None = None
    prev_wide = False

    def flush() -> None:
        if word:
            toks.append(Tok(list(word), False, _width(chain, word, size)))
            word.clear()

    for cl in clusters(para):
        if cl.isspace():
            flush()
            fid = chain.pick(" ", cur)
            toks.append(Tok([(fid, " ")], True, chain.width(fid, " ", size)))
            prev_wide = False
            continue
        fid = chain.pick(cl, cur)
        text = cl if fid == EMOJI else cl.replace("\ufe0f", "").replace("\ufe0e", "")
        if not text:
            continue
        cur = fid
        if fid == EMOJI:
            flush()
            toks.append(Tok([(fid, text)], False, chain.width(fid, text, size)))
            prev_wide = False
            continue
        wide = unicodedata.east_asian_width(cl[0]) in ("W", "F")
        closing = wide and unicodedata.category(cl[0]) in ("Po", "Pe", "Pf")
        if closing and not word and toks and not toks[-1].space:
            toks[-1].parts.append((fid, text))  # glue "。" to the character before it
            toks[-1].width = _width(chain, toks[-1].parts, size)
        elif wide and not closing and (prev_wide or not word):
            flush()
            toks.append(Tok([(fid, text)], False, chain.width(fid, text, size)))
        else:
            word.append((fid, text))
        prev_wide = wide
    flush()
    return tuple(toks)


def is_rtl(text: str) -> bool:
    """Base direction of a paragraph = its first strongly directional character."""
    for ch in text:
        b = unicodedata.bidirectional(ch)
        if b in ("R", "AL"):
            return True
        if b == "L":
            return False
    return False


def _line(chain: FontChain, toks: list[Tok], size: int, rtl: bool, truncated: bool = False) -> Line:
    while toks and toks[-1].space:
        toks = toks[:-1]
    runs = _merge([p for t in toks for p in t.parts])
    return Line(runs, sum(chain.width(fid, s, size) for fid, s in runs), rtl, truncated)


def wrap(chain: FontChain, text: str, size: int, max_width: float, max_lines: int | None = None
         ) -> tuple[list[Line], bool, bool]:
    """Greedy wrap of (already clean()ed) text.

    Returns (lines, broke_word, truncated). `broke_word` is True if a word wider
    than `max_width` had to be cut mid-word. With `max_lines`, extra text is
    dropped and the last line ends in an ellipsis (`truncated`).
    """
    rows: list[tuple[list[Tok], bool]] = []  # (tokens, paragraph is right-to-left)
    broke = False
    for para in text.split("\n"):
        rtl = is_rtl(para)
        cur: list[Tok] = []
        w = 0.0
        for tok in tokenize(chain, para, size):
            if max_lines is not None and len(rows) > max_lines:
                break  # already over budget: do not lay out text nobody will see
            if tok.space:
                if cur:  # no leading spaces on a line
                    cur.append(tok)
                    w += tok.width
                continue
            if w + tok.width <= max_width:
                cur.append(tok)
                w += tok.width
                continue
            if cur:
                rows.append((cur, rtl))
                cur, w = [], 0.0
            if tok.width <= max_width:
                cur, w = [tok], tok.width
                continue
            broke = True  # a single word wider than the line: cut it between clusters
            piece: list[Run] = []
            for part in tok.parts:
                if piece and _width(chain, piece + [part], size) > max_width:
                    rows.append(([Tok(piece, False, _width(chain, piece, size))], rtl))
                    piece = []
                    if max_lines is not None and len(rows) > max_lines:
                        break
                piece.append(part)
            w = _width(chain, piece, size)
            cur = [Tok(piece, False, w)]
        rows.append((cur, rtl))
        if max_lines is not None and len(rows) > max_lines:
            break
    if max_lines is None or len(rows) <= max_lines:
        return [_line(chain, t, size, rtl) for t, rtl in rows], broke, False
    rows = rows[:max_lines]
    out = [_line(chain, t, size, rtl) for t, rtl in rows[:-1]]
    out.append(ellipsize(chain, rows[-1][0], size, max_width, rows[-1][1], force=True))
    return out, broke, True


def wrap_balanced(chain: FontChain, text: str, size: int, max_width: float) -> list[Line]:
    """Like wrap(), but with the narrowest width that needs no extra line (no lonely last word)."""
    lines, broke, _ = wrap(chain, text, size, max_width)
    if broke or not 2 <= len(lines) <= 12 or len(lines) == text.count("\n") + 1:
        return lines
    lo, hi = max_width / 3, max_width
    for _ in range(7):
        mid = (lo + hi) / 2
        cand, b, _ = wrap(chain, text, size, mid)
        if not b and len(cand) == len(lines):
            hi, lines = mid, cand
        else:
            lo = mid
    return lines


def ellipsize(chain: FontChain, toks, size: int, max_width: float, rtl: bool = False, force: bool = False) -> Line:
    """Fit one line into max_width, ending it with an ellipsis if text had to go (or `force`)."""
    parts = [p for t in toks for p in t.parts]
    if not force and _width(chain, parts, size) <= max_width:
        return _line(chain, list(toks), size, rtl)
    dots: Run = (chain.pick("…"), "…")
    while parts and (parts[-1][1].isspace() or _width(chain, parts + [dots], size) > max_width):
        parts.pop()
    return _line(chain, [Tok(parts + [dots])], size, rtl, truncated=True)


def fit_line(chain: FontChain, text: str, size: int, max_width: float) -> Line:
    """A single line (e.g. a name), cut with an ellipsis when too wide."""
    text = clean(text).replace("\n", " ")
    return ellipsize(chain, tokenize(chain, text, size), size, max_width, is_rtl(text))


# --------------------------------------------------------------------------- drawing

def _paste(img: Image.Image, bmp: Image.Image, x: int, y: int) -> None:
    """alpha-composite bmp onto img at (x, y), clipping at the edges."""
    x0, y0 = max(x, 0), max(y, 0)
    x1, y1 = min(x + bmp.width, img.width), min(y + bmp.height, img.height)
    if x1 <= x0 or y1 <= y0:
        return
    img.alpha_composite(bmp.crop((x0 - x, y0 - y, x1 - x, y1 - y)), (x0, y0))


def draw_line(img: Image.Image, chain: FontChain, line: Line, x: float, baseline: float, size: int,
              fill, *, stroke_width: int = 0, stroke_fill=None, layer: str = "all") -> None:
    """Draw one wrapped line with its left edge at x (img must be RGBA).

    layer="stroke" draws only the outline pass, layer="fill" only glyphs and
    emoji; use both passes (stroke first) so outlines never cover a neighbour.
    Right-to-left lines are laid out run by run from the right, and each run is
    shaped by Raqm with direction="rtl".
    """
    draw = ImageDraw.Draw(img)
    runs = list(reversed(line.runs)) if line.rtl else line.runs
    kw = {"direction": "rtl"} if (line.rtl and _LAYOUT == ImageFont.Layout.RAQM) else {}
    for fid, text in runs:
        w = chain.width(fid, text, size)
        if fid == EMOJI:
            if layer != "stroke":
                bmp, asc = _emoji_bitmap(chain.emoji_path, text, size)
                _paste(img, bmp, round(x), round(baseline) - asc)
        else:
            if layer == "stroke":
                args = {"fill": stroke_fill, "stroke_width": stroke_width, "stroke_fill": stroke_fill}
            elif layer == "fill" or not stroke_width:
                args = {"fill": fill}
            else:
                args = {"fill": fill, "stroke_width": stroke_width, "stroke_fill": stroke_fill}
            try:
                draw.text((x, baseline), text, font=chain.font(fid, size), anchor="ls", **args, **kw)
            except RuntimeError:  # Raqm refused the string: draw it unshaped
                draw.text((x, baseline), text, font=load_font(chain.paths[fid], size, True), anchor="ls", **args)
        x += w


# --------------------------------------------------------------------------- sticker output

def encode_sticker(img: Image.Image) -> bytes:
    """Encode a sticker-sized RGBA image: PNG when it fits into the static limit, else a lossy WEBP ladder."""
    if max(img.size) != SIDE or min(img.size) > SIDE:
        raise ValueError(f"not sticker sized: {img.size}")
    out = io.BytesIO()
    img.save(out, format="PNG", compress_level=6)
    if out.tell() <= STATIC_MAX_BYTES:
        return out.getvalue()
    for q in (95, 88, 80, 70, 60, 45):
        out = io.BytesIO()
        img.save(out, format="WEBP", quality=q, method=6)
        if out.tell() <= STATIC_MAX_BYTES:
            return out.getvalue()
    raise ValueError("image too large even after compression")


def health() -> dict[str, int]:
    """What the renderer can use right now: Raqm shaping, the colour emoji font, the primary text font."""
    return {"raqm": int(bool(features.check("raqm"))),
            "emoji": int(find_font(FONT_FILES["emoji"]) is not None),
            "text": int(find_font(["Roboto-Regular.ttf"]) is not None)}
