"""Pure converter checks for stickerbot.features.emoji.convert (Pillow + ffmpeg, no Telegram)."""
import io
import subprocess

import pytest
from PIL import Image

from helpers import run, tgs_bytes
from stickerbot.features.emoji import convert
from stickerbot.media import ConversionError


def png(size, color=(255, 0, 0, 128)):
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def webm(tmp_path, size="512x288", rate=30, secs=3.0, alpha=True, codec="libvpx-vp9"):
    out = tmp_path / "in.webm"
    src = f"color=c=red@0.5:s={size}:r={rate}:d={secs},format=yuva420p"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-c:v", codec,
                    "-pix_fmt", "yuva420p" if alpha else "yuv420p", "-auto-alt-ref", "0", "-b:v", "200k", str(out)], check=True)
    return out.read_bytes()


def probe(tmp_path, data):
    p = tmp_path / "out.webm"
    p.write_bytes(data)
    return run(convert._probe(p))


def size_of(data):
    return Image.open(io.BytesIO(data)).size


def test_static_is_exactly_100_square_centred_and_keeps_alpha_once():
    out = convert.to_emoji_static(png((512, 256)))
    img = Image.open(io.BytesIO(out)).convert("RGBA")
    assert img.size == (100, 100) and out[:4] == b"RIFF"
    assert img.getpixel((50, 50)) [3] == 128                    # alpha applied once, not twice
    assert img.getpixel((50, 5))[3] == 0 and img.getpixel((50, 95))[3] == 0   # transparent padding above and below
    assert img.getpixel((2, 50))[3] == 128                      # the long side fills the canvas


@pytest.mark.parametrize("size", [(8, 8), (1, 400), (400, 1), (100, 100), (2000, 1500)])
def test_static_up_and_down_scaling_always_lands_on_100(size):
    assert size_of(convert.to_emoji_static(png(size))) == (100, 100)


def test_static_worst_case_noise_stays_under_the_cap():
    import os
    img = Image.frombytes("RGBA", (512, 512), os.urandom(512 * 512 * 4))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    out = convert.to_emoji_static(buf.getvalue())
    assert len(out) <= convert.STATIC_CAP


@pytest.mark.parametrize("junk", [b"", b"not an image", b"\x89PNG\r\n\x1a\n" + b"x" * 20])
def test_static_garbage_is_a_conversion_error(junk):
    with pytest.raises(ConversionError):
        convert.to_emoji_static(junk)


def test_static_refuses_absurd_sources():
    with pytest.raises(ConversionError):
        convert.to_emoji_static(b"0" * (convert.MAX_SOURCE_BYTES + 1))


def test_video_alpha_clip_becomes_a_100_vp9_with_alpha_under_the_cap(tmp_path):
    out = run(convert.to_emoji_video(webm(tmp_path)))
    p = probe(tmp_path, out)
    assert (p["codec"], p["w"], p["h"]) == ("vp9", 100, 100)
    assert p["alpha"] and p["constant"] and p["fps"] <= 30 and p["dur"] < 3.0
    assert len(out) <= convert.VIDEO_CAP


def test_video_60fps_and_vp8_sources_are_handled(tmp_path):
    for data in (webm(tmp_path, rate=60, secs=2), webm(tmp_path, codec="libvpx", secs=1)):
        out = run(convert.to_emoji_video(data))
        p = probe(tmp_path, out)
        assert (p["w"], p["h"], p["fps"] <= 30) == (100, 100, True)


def test_video_very_thin_source_keeps_a_side_of_at_least_one_pixel(tmp_path):
    out = run(convert.to_emoji_video(webm(tmp_path, size="512x16", secs=1)))
    assert probe(tmp_path, out)["w"] == 100


def test_video_garbage_is_a_conversion_error():
    for junk in (b"", b"nope" * 50):
        with pytest.raises(ConversionError):
            run(convert.to_emoji_video(junk))


def test_tgs_passes_through_unchanged_or_is_refused_when_too_big():
    d = tgs_bytes()
    assert convert.check_tgs(d) is d
    with pytest.raises(ConversionError):
        convert.check_tgs(b"0" * (convert.ANIMATED_CAP + 1))


def test_dispatch_rejects_unknown_formats():
    with pytest.raises(ConversionError):
        run(convert.convert("gif", b"x"))
