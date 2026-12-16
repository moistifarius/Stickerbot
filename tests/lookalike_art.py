"""Synthetic sticker art and clips for the look-alike tests (no real artwork)."""
import io
import shutil
import subprocess

from PIL import Image, ImageDraw


def art(face="smile", colour=(250, 200, 40), size=512, pad=0.0) -> Image.Image:
    """A cut-out 'character' on transparency."""
    if pad:
        inner = art(face, colour, int(size * (1 - 2 * pad)))
        canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        canvas.paste(inner, ((size - inner.width) // 2, (size - inner.height) // 2))
        return canvas
    s = size
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    m = int(s * 0.1)
    d.ellipse((m, m, s - m, s - m), fill=(255, 255, 255, 255))
    d.ellipse((m + s // 40, m + s // 40, s - m - s // 40, s - m - s // 40), fill=colour + (255,))
    dark = (40, 30, 30, 255)
    d.ellipse((s * 0.34, s * 0.35, s * 0.43, s * 0.47), fill=dark)
    d.ellipse((s * 0.57, s * 0.35, s * 0.66, s * 0.47), fill=dark)
    if face == "smile":
        d.arc((s * 0.35, s * 0.45, s * 0.65, s * 0.72), 20, 160, fill=dark, width=s // 25)
    elif face == "frown":
        d.arc((s * 0.35, s * 0.6, s * 0.65, s * 0.85), 200, 340, fill=dark, width=s // 25)
    elif face == "open":
        d.ellipse((s * 0.43, s * 0.58, s * 0.57, s * 0.75), fill=dark)
    return im


def enc(im: Image.Image, fmt="WEBP", **kw) -> bytes:
    b = io.BytesIO()
    im.save(b, fmt, **kw)
    return b.getvalue()


def make_webm(tmp_path, colour="red", w=64, h=64, frames=6, crf=30) -> bytes | None:
    if not shutil.which("ffmpeg"):
        return None
    out = tmp_path / f"{colour}{w}{crf}.webm"
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
           f"color=c={colour}@0.8:s={w}x{h}:r=6:d={frames / 6},format=yuva420p,drawbox=x=min(max(t*20\\,0)\\,40):y=10:w=20:h=20:c=blue:t=fill",
           "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-crf", str(crf), "-b:v", "0", str(out)]
    p = subprocess.run(cmd, capture_output=True)
    return out.read_bytes() if p.returncode == 0 and out.exists() else None


