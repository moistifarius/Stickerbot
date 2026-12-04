"""Pure look-alike logic: signatures, the two-stage comparison and the thresholds (the ONLY place they live).

Only Pillow, ffmpeg/ffprobe and the standard library. No Telegram, no database.

Static stickers: `static_signature(bytes) -> Sig`, compared with `compare(a, b)`. Three stages: the
cheap candidate test (dHash, alpha mask, aspect ratio) finds candidates; only the pixel check
(`thumb_diff`, the worst block of a 64 px thumbnail difference) may decide that two are the same.
Video stickers: `video_signatures(bytes) -> [Sig, Sig, Sig]` (first, middle, last frame, full
canvas); the verdict on them is never used to skip (flag only). `.tgs`: `tgs_canonical_hash` (exact
match on the drawing; no perceptual stage).
"""
from __future__ import annotations

import functools
import hashlib
import io
import json
import os
import subprocess
import tempfile
import zlib
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFilter

LANCZOS = Image.Resampling.LANCZOS
BOX = Image.Resampling.BOX


# --------------------------------------------------------------------------- thresholds
@dataclass(frozen=True)
class Thresholds:
    """Every number that decides anything. Measured on 2,956 real stickers (see docs/features/lookalike.md)."""
    dhash: int = 12        # candidate stage: Hamming distance of the 64-bit dHash
    amask: int = 6         # candidate stage: Hamming distance of the 64-bit alpha mask
    aspect: float = 0.03   # candidate stage: relative difference of the bounding-box aspect ratios
    block: int = 12        # decision stage: worst block of the thumbnail difference. Do NOT raise (real
                           # copies reach 13-22 but the nearest different pair sits at 20 on synthetic art)
    # limits of what we will even try to decode (abuse / corrupt input)
    max_pixels: int = 25_000_000     # static image: width x height
    max_video_side: int = 2048
    max_video_frames: int = 3600
    max_tgs_bytes: int = 16 * 1024 * 1024   # decompressed Lottie JSON
    ffmpeg_timeout: float = 30.0


T = Thresholds()

BG = (128, 128, 128)    # background the cut-out is composited on before hashing
BBOX_ALPHA = 128        # the bounding box is taken at the half-transparent contour
TH = 64                 # side of the verification thumbnail
GRID = 16               # the pixel check looks at GRID x GRID blocks
EDGE_TOLERANCE = 0.25   # share of the local contrast the pixel check forgives
MASK64 = (1 << 64) - 1


class BadMedia(ValueError):
    """The bytes cannot be signed (unreadable, too big, empty). The caller fails open."""


def _lut(threshold: int) -> list[int]:
    return [0] * threshold + [255] * (256 - threshold)


_LUT_HALF, _LUT_ANY = _lut(BBOX_ALPHA), _lut(1)


@dataclass(frozen=True)
class Sig:
    dhash: int      # 64 bit: horizontal luminance gradient of the composite, 9x8
    amask: int      # 64 bit: alpha coverage, 8x8
    aspect: float   # width / height of the alpha bounding box
    thumb: bytes    # TH*TH*4 bytes RGBA (composite RGB + alpha), for the pixel check


def normalise(img: Image.Image, crop: bool = True) -> tuple[Image.Image, Image.Image]:
    """(RGB composite on BG, alpha L), cropped to the alpha bounding box (crop=True). Video frames keep the
    whole canvas: where the subject sits IS the animation."""
    img = img.convert("RGBA")
    alpha = img.getchannel("A")
    bbox = (alpha.point(_LUT_HALF).getbbox() or alpha.point(_LUT_ANY).getbbox()) if crop else (0, 0) + img.size
    if bbox is None:
        raise BadMedia("image is fully transparent")
    if bbox != (0, 0) + img.size:
        img = img.crop(bbox)
        alpha = img.getchannel("A")
    comp = Image.alpha_composite(Image.new("RGBA", img.size, BG + (255,)), img).convert("RGB")
    return comp, alpha


def _dhash(gray: Image.Image) -> int:
    px = gray.resize((9, 8), LANCZOS).tobytes()
    h = 0
    for y in range(8):
        row = y * 9
        for x in range(8):
            h = (h << 1) | (px[row + x] > px[row + x + 1])
    return h


def _amask(alpha: Image.Image) -> int:
    h = 0
    for v in alpha.resize((8, 8), LANCZOS).tobytes():
        h = (h << 1) | (v >= 128)
    return h


def signature(img: Image.Image, crop: bool = True) -> Sig:
    comp, alpha = normalise(img, crop)
    thumb = comp.resize((TH, TH), LANCZOS)
    thumb.putalpha(alpha.resize((TH, TH), LANCZOS))
    return Sig(_dhash(comp.convert("L")), _amask(alpha), comp.width / comp.height, thumb.tobytes())


def static_signature(data: bytes, t: Thresholds = T) -> Sig:
    """Signature of a still image (WEBP / PNG / JPEG ...). Raises BadMedia."""
    try:
        img = Image.open(io.BytesIO(data))
        w, h = img.size
        if w < 1 or h < 1 or w * h > t.max_pixels:
            raise BadMedia(f"image size {w}x{h} out of range")
        img.load()
        return signature(img)
    except BadMedia:
        raise
    except Exception as e:  # noqa: BLE001 - Pillow raises many things for corrupt data (incl. bombs)
        raise BadMedia(f"unreadable image: {type(e).__name__}") from e


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


_ALLOW_LUT = [int(v * EDGE_TOLERANCE) for v in range(256)] * 4


@functools.lru_cache(maxsize=256)
def _thumb(thumb: bytes) -> tuple[Image.Image, Image.Image]:
    im = Image.frombytes("RGBA", (TH, TH), thumb)
    return im, ImageChops.subtract(im.filter(ImageFilter.MaxFilter(3)), im.filter(ImageFilter.MinFilter(3)))


def thumb_diff(a: Sig, b: Sig) -> int:
    """Worst block of the thumbnail difference, 0..255. This is the test that decides.

    Per pixel: the largest of the R, G, B and alpha differences, minus EDGE_TOLERANCE x the local contrast both
    pictures have there; a block is the mean over its 4x4 pixels; the result is the worst block (re-encoding
    spreads a small error everywhere, a new face or caption piles a large one into a few blocks)."""
    (ia, ra), (ib, rb) = _thumb(a.thumb), _thumb(b.thumb)
    allow = ImageChops.darker(ra, rb).point(_ALLOW_LUT)
    r, g, bl, al = ImageChops.subtract(ImageChops.difference(ia, ib), allow).split()
    m = ImageChops.lighter(ImageChops.lighter(r, g), ImageChops.lighter(bl, al))
    return max(m.resize((GRID, GRID), BOX).tobytes())


def is_candidate(a: Sig, b: Sig, t: Thresholds = T) -> bool:
    """Cheap, but NOT a verdict: different stickers of one character pass it."""
    return (abs(a.aspect / b.aspect - 1.0) <= t.aspect
            and hamming(a.dhash, b.dhash) <= t.dhash
            and hamming(a.amask, b.amask) <= t.amask)


@dataclass(frozen=True)
class Cmp:
    candidate: bool
    block: int | None    # None when it was not a candidate (the pixel check did not run)
    same: bool           # candidate AND block <= t.block


def compare(a: Sig, b: Sig, t: Thresholds = T) -> Cmp:
    if not is_candidate(a, b, t):
        return Cmp(False, None, False)
    block = thumb_diff(a, b)
    return Cmp(True, block, block <= t.block)


def video_compare(a: list[Sig], b: list[Sig], t: Thresholds = T) -> tuple[bool, int | None]:
    """(look-alike?, worst of the three blocks). Every sampled frame has to match: packs reuse one start pose."""
    if len(a) != len(b) or not a:
        return False, None
    worst = 0
    for x, y in zip(a, b):
        c = compare(x, y, t)
        if not c.candidate:
            return False, None
        worst = max(worst, c.block or 0)
    return worst <= t.block, worst


def to_sql_int(h: int) -> int:
    """Unsigned 64-bit -> the signed value an SQLite INTEGER can hold (same bits)."""
    return h - (1 << 64) if h >= (1 << 63) else h


def from_sql_int(v: int) -> int:
    return v & MASK64


def pack_thumb(thumb: bytes) -> bytes:
    return zlib.compress(thumb, 6)


def unpack_thumb(blob: bytes) -> bytes:
    out = zlib.decompress(blob)
    if len(out) != TH * TH * 4:
        raise BadMedia("stored thumbnail has the wrong size")
    return out


# --------------------------------------------------------------------------- video (.webm)
def _run(cmd: list[str], timeout: float) -> bytes:
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        raise BadMedia(f"{cmd[0]} failed: {type(e).__name__}") from e
    if p.returncode != 0:
        raise BadMedia(f"{cmd[0]} failed: {p.stderr.decode(errors='replace')[-200:]}")
    return p.stdout


def _video_info(path: str, t: Thresholds) -> tuple[int, int, int, str]:
    out = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                "-show_entries", "stream=width,height,nb_read_packets,codec_name", "-of", "json", path],
               t.ffmpeg_timeout)
    try:
        s = json.loads(out)["streams"][0]
        return int(s["width"]), int(s["height"]), int(s["nb_read_packets"]), s.get("codec_name", "")
    except (KeyError, IndexError, ValueError, TypeError) as e:
        raise BadMedia("no video stream") from e


def frame_extract_cmd(path: str, indexes: list[int], codec: str = "vp9") -> list[str]:
    """ffmpeg command writing the given frame numbers to stdout as raw RGBA. `-c:v libvpx-vp9` BEFORE `-i`
    selects the decoder that reads the WebM alpha plane (the built-in vp9 decoder drops it)."""
    dec = {"vp9": ["-c:v", "libvpx-vp9"], "vp8": ["-c:v", "libvpx"]}.get(codec, [])
    sel = "+".join(f"eq(n\\,{i})" for i in sorted(set(indexes)))
    return ["ffmpeg", "-v", "error", *dec, "-i", path, "-vf", f"select='{sel}'", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgba", "-"]


def video_signatures(data: bytes, t: Thresholds = T) -> list[Sig]:
    """First, middle and last frame, each hashed on the full canvas. Raises BadMedia."""
    with tempfile.TemporaryDirectory(prefix="lookalike-") as d:
        path = os.path.join(d, "in.webm")
        with open(path, "wb") as f:
            f.write(data)
        w, h, n, codec = _video_info(path, t)
        if not (1 <= w <= t.max_video_side and 1 <= h <= t.max_video_side) or not (1 <= n <= t.max_video_frames):
            raise BadMedia(f"video {w}x{h}, {n} frames out of range")
        idx = [min(n - 1, round(f * (n - 1))) for f in (0.0, 0.5, 1.0)]
        raw = _run(frame_extract_cmd(path, idx, codec), t.ffmpeg_timeout)
    size, uniq = w * h * 4, sorted(set(idx))
    if len(raw) != size * len(uniq):
        raise BadMedia(f"expected {len(uniq)} frames, got {len(raw) / size:.2f}")
    got = {i: Image.frombytes("RGBA", (w, h), raw[k * size:(k + 1) * size]) for k, i in enumerate(uniq)}
    return [signature(got[i], crop=False) for i in idx]


# --------------------------------------------------------------------------- animated (.tgs)
TGS_TOP_VOLATILE = {"v", "nm", "mn", "meta", "tgs", "markers", "props"}
TGS_ANY_VOLATILE = {"nm", "mn", "ln", "cl", "ix", "cix", "np"}
TGS_ROUND = 3


def _canon(node, top: bool = False):
    if isinstance(node, dict):
        drop = TGS_ANY_VOLATILE | (TGS_TOP_VOLATILE if top else set())
        return {k: _canon(v) for k, v in sorted(node.items()) if k not in drop}
    if isinstance(node, list):
        return [_canon(v) for v in node]
    if isinstance(node, bool):
        return node
    if isinstance(node, float):
        r = round(node, TGS_ROUND)
        return int(r) if r == int(r) else r
    return node


def tgs_canonical_hash(raw: bytes, t: Thresholds = T) -> str:
    """sha256 of the Lottie document with names, generator metadata, key order, whitespace, gzip settings and
    number formatting removed. Raises BadMedia on anything that is not gzip + JSON (or inflates too far)."""
    try:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        plain = d.decompress(raw, t.max_tgs_bytes + 1)
        if len(plain) > t.max_tgs_bytes:
            raise BadMedia("tgs inflates beyond the limit")
        doc = json.loads(plain)
        canon = json.dumps(_canon(doc, top=True), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except BadMedia:
        raise
    except (zlib.error, ValueError, RecursionError, TypeError, OSError, EOFError) as e:
        raise BadMedia(f"not a tgs: {type(e).__name__}") from e
    return hashlib.sha256(canon.encode()).hexdigest()


def raw_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
