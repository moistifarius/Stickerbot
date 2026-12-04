"""media.to_video rules the clip feature relies on: speed-up vs cut, and keeping alpha from a VP9 WebM."""
import asyncio
import subprocess
import tempfile
from pathlib import Path

from stickerbot import media


def ff(*args) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / ("o" + args[-1])
        subprocess.run(["ffmpeg", "-y", "-v", "error", *args[:-1], str(out)], check=True)
        return out.read_bytes()


def two_colour(seconds: float) -> bytes:
    """red for the first 3 s, blue for the rest."""
    half = 3
    return ff("-f", "lavfi", "-i", f"color=c=red:s=160x160:r=25:d={half}",
              "-f", "lavfi", "-i", f"color=c=blue:s=160x160:r=25:d={seconds - half}",
              "-filter_complex", "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", ".mp4")


def pixel_at(webm: bytes, t: float) -> tuple[int, int, int, int]:
    """RGBA of the centre pixel at time t of a (possibly alpha) webm."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.webm"
        p.write_bytes(webm)
        r = subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-ss", str(t), "-i", str(p), "-frames:v", "1",
                            "-vf", "crop=2:2", "-f", "rawvideo", "-pix_fmt", "rgba", "-"],
                           capture_output=True, check=True)
    return tuple(r.stdout[:4])


def duration(webm: bytes) -> float:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.webm"
        p.write_bytes(webm)
        return asyncio.run(media.probe(p))[0]


def test_a_clip_up_to_4_4_seconds_is_sped_up_so_all_of_it_fits():
    out = asyncio.run(media.to_video(two_colour(4.4), ".mp4"))
    assert duration(out) <= 3.0
    r, g, b, a = pixel_at(out, 2.5)
    assert b > 150 and r < 100            # the END of the source (blue) is inside the sticker: nothing was cut


def test_a_clip_over_4_4_seconds_is_cut_not_sped_up():
    out = asyncio.run(media.to_video(two_colour(4.8), ".mp4"))
    assert duration(out) <= 3.0
    r, g, b, a = pixel_at(out, 2.5)
    assert r > 150 and b < 100            # only the first 2.95 s (red) is kept, at normal speed


def test_speedup_limit_is_one_and_a_half():
    assert media.SPEEDUP_LIMIT == 1.5
    assert media.VIDEO_MAX_SECONDS * media.SPEEDUP_LIMIT >= 4.4


def test_alpha_of_a_vp9_webm_survives_the_conversion():
    src = ff("-f", "lavfi", "-i", "color=c=red:s=64x64:r=25:d=2,format=rgba,colorchannelmixer=aa=0.5",
             "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", ".webm")
    out = asyncio.run(media.to_video(src, ".webm"))
    assert pixel_at(out, 0.5)[3] < 200    # still translucent (the built-in vp9 decoder would give 255)


def test_decoder_args_only_for_vp9(tmp_path):
    mp4 = tmp_path / "a.mp4"
    mp4.write_bytes(two_colour(3.5))
    webm = tmp_path / "a.webm"
    webm.write_bytes(ff("-f", "lavfi", "-i", "color=c=red:s=64x64:r=25:d=1", "-c:v", "libvpx-vp9", ".webm"))
    assert asyncio.run(media.decoder_args(mp4)) == []
    assert asyncio.run(media.decoder_args(webm)) == ["-c:v", "libvpx-vp9"]
