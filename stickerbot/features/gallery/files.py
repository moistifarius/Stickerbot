"""Static page, archived media and thumbnails. Media comes only from the archive, by sticker id; the request never
supplies a path, and the stored relative path is proven to stay inside the archive before it is opened."""
from __future__ import annotations

import asyncio
import io
import logging
import zlib
from pathlib import Path

from aiohttp import web

from .common import APP, ST, ApiError, ROLE

log = logging.getLogger("stickerbot.gallery")

STATIC_DIR = Path(__file__).parent / "static"
STATIC = {"app.js": "text/javascript; charset=utf-8", "app.css": "text/css; charset=utf-8",
          "lottie_light.min.js": "text/javascript; charset=utf-8"}
PAGE = "index.html"
MIME = {".webp": "image/webp", ".png": "image/png", ".webm": "video/webm", ".tgs": "application/x-tgsticker"}
THUMB_REV = "1"
THUMB_SIDE = 160
MAX_LOTTIE_JSON = 8 * 1024 * 1024
IMMUTABLE = "private, max-age=31536000, immutable"
_DECODERS = {"vp9": "libvpx-vp9", "vp8": "libvpx"}


def vtag(rel: str) -> str:
    return "%08x" % zlib.crc32((THUMB_REV + "|" + rel).encode())


def missing_static(password: bool = False) -> list[str]:
    return [n for n in [*STATIC, PAGE] if not (STATIC_DIR / n).is_file()]


class ThumbError(Exception):
    pass


def gunzip_capped(data: bytes, limit: int = MAX_LOTTIE_JSON) -> bytes:
    """Inflate a .tgs without trusting its size (decompression-bomb guard)."""
    if data[:2] != b"\x1f\x8b":
        raise ThumbError("not a gzip file")
    d = zlib.decompressobj(wbits=31)
    try:
        out = d.decompress(data, limit + 1)
    except zlib.error as e:
        raise ThumbError("bad gzip") from e
    if len(out) > limit or d.unconsumed_tail:
        raise ThumbError("tgs inflates beyond the limit")
    if not d.eof:
        raise ThumbError("truncated gzip")
    return out


def archive_file(app, rel: str | None) -> Path | None:
    """Resolve a DB-stored relative path and prove it is a file inside the archive; None otherwise."""
    if not rel or not isinstance(rel, str):
        return None
    try:
        root = Path(app.cfg.archive_dir).resolve()
        path = (root / rel).resolve()
    except (OSError, ValueError):
        return None
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return path


# --------------------------------------------------------------------------- thumbnails
def _encode(img, side: int = THUMB_SIDE) -> bytes:
    from PIL import Image  # noqa: PLC0415
    img = img.convert("RGBA")
    img.thumbnail((side, side), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=80, method=4)
    return out.getvalue()


def static_thumb(path: Path) -> bytes:
    from PIL import Image  # noqa: PLC0415
    try:
        with Image.open(path) as img:
            img.seek(0)
            return _encode(img)
    except Exception as e:  # noqa: BLE001 - Pillow raises many types
        raise ThumbError("cannot read image") from e


async def _run(*cmd: str, timeout: float = 20) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ThumbError(f"{cmd[0]} timed out") from None
    return proc.returncode, out


async def video_thumb(path: Path) -> bytes:
    """First frame, decoded with libvpx so the alpha plane survives (ffmpeg's native vp9 decoder drops it)."""
    from PIL import Image  # noqa: PLC0415
    try:
        rc, out = await _run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                             "stream=codec_name", "-of", "csv=p=0", str(path))
        decoder = _DECODERS.get(out.decode(errors="replace").strip().split("\n")[0]) if rc == 0 else None
        cmd = ["ffmpeg", "-v", "error", "-nostdin"] + (["-c:v", decoder] if decoder else []) + [
            "-i", str(path), "-an", "-frames:v", "1", "-pix_fmt", "rgba", "-c:v", "png", "-f", "image2pipe", "pipe:1"]
        rc, out = await _run(*cmd)
        if rc != 0 or not out:
            raise ThumbError("ffmpeg failed")
        img = Image.open(io.BytesIO(out))
        img.load()
        return _encode(img)
    except FileNotFoundError as e:
        raise ThumbError("ffmpeg missing") from e


async def make_thumb(app, st, row, src: Path) -> Path | None:
    """The cached 160 px WEBP for an archived file, made on first use (never on the event loop thread for Pillow,
    never more than two at once, ffmpeg under a timeout). None when it cannot be made; failures are remembered."""
    key = src.stem
    dest = Path(app.cfg.data_dir) / "gallery" / "thumbs" / key[:2] / f"{key}.webp"
    if dest.is_file():
        return dest
    if key in st.thumb_failed:
        return None
    async with st.thumb_sem:
        if dest.is_file():
            return dest
        try:
            if src.suffix.lower() == ".webm":
                data = await video_thumb(src)
            else:
                data = await asyncio.to_thread(static_thumb, src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(dest)
            return dest
        except (ThumbError, OSError) as e:
            log.warning("gallery: no thumbnail for #%s (%s)", row["id"], e)
            if len(st.thumb_failed) < 10000:
                st.thumb_failed.add(key)
            return None


# --------------------------------------------------------------------------- handlers
def _static_file(name: str, ctype: str) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / name, headers={"Content-Type": ctype, "Cache-Control": "no-cache"})


async def index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / PAGE, headers={"Content-Type": "text/html; charset=utf-8",
                                                        "Cache-Control": "no-cache, no-transform"})


async def static(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if name not in STATIC:                      # key lookup in a fixed dict, never a path
        raise ApiError(404, "not found")
    return _static_file(name, STATIC[name])


def _row(request: web.Request):
    from .api import visible  # noqa: PLC0415
    app = request.app[APP]
    row = app.store.sticker(int(request.match_info["id"]))
    if not visible(row, request[ROLE]):
        raise ApiError(404, "not found")
    return row


def _cache(row, request: web.Request, current: str) -> str:
    if row["status"] != "active":
        return "private, no-store"
    return IMMUTABLE if request.query.get("v") == current else "private, no-cache"


async def media(request: web.Request) -> web.StreamResponse:
    row = _row(request)
    path = archive_file(request.app[APP], row["archive"])
    ctype = MIME.get(path.suffix.lower()) if path else None
    if ctype is None:
        raise ApiError(404, "not found")
    return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": _cache(row, request, vtag(row["archive"]))})


async def lottie(request: web.Request) -> web.StreamResponse:
    """A .tgs IS gzip'ed Lottie JSON: send it as JSON with `Content-Encoding: gzip` and let the browser inflate it."""
    row = _row(request)
    path = archive_file(request.app[APP], row["archive"])
    if path is None or path.suffix.lower() != ".tgs":
        raise ApiError(404, "not found")
    headers = {"Content-Type": "application/json", "Vary": "Accept-Encoding",
               "Cache-Control": _cache(row, request, vtag(row["archive"]))}
    try:
        with path.open("rb") as fh:
            is_gzip = fh.read(2) == b"\x1f\x8b"
        if is_gzip and "gzip" in request.headers.get("Accept-Encoding", "").lower():
            return web.FileResponse(path, headers={**headers, "Content-Encoding": "gzip"})
        return web.Response(body=gunzip_capped(path.read_bytes()), headers=headers)
    except (ThumbError, OSError):
        raise ApiError(404, "not found") from None


async def thumb(request: web.Request) -> web.StreamResponse:
    row = _row(request)
    app = request.app[APP]
    src = archive_file(app, row["archive"])
    if src is None or src.suffix.lower() == ".tgs":
        raise ApiError(404, "not found")          # animated stickers: the page renders the lottie itself
    path = await make_thumb(app, request.app[ST], row, src)
    if path is None:
        raise ApiError(404, "not found")
    return web.FileResponse(path, headers={"Content-Type": "image/webp",
                                           "Cache-Control": _cache(row, request, vtag(row["archive"]))})
