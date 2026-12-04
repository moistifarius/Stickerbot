"""Pure logic of the cutout image helpers."""
import io

import pytest
from PIL import Image, ImageDraw

from stickerbot.features.cutout import image
from support_cutout import subject_png


def jpg(size=(800, 600), exif_orientation=None):
    buf = io.BytesIO()
    im = Image.new("RGB", size, "green")
    if exif_orientation:
        ex = Image.Exif()
        ex[274] = exif_orientation
        im.save(buf, "JPEG", exif=ex)
    else:
        im.save(buf, "JPEG")
    return buf.getvalue()


def test_prepare_shrinks_and_strips_metadata():
    p = image.prepare(jpg((3000, 2000), exif_orientation=1))
    assert max(p.size) == 1024 and not p.had_alpha
    im = Image.open(io.BytesIO(p.png))
    assert im.format == "PNG" and im.mode == "RGB" and not im.info.get("exif") and "icc_profile" not in im.info


def test_prepare_applies_exif_rotation():
    w, h = image.prepare(jpg((800, 400), exif_orientation=6)).size
    assert w < h


def test_prepare_detects_alpha_and_flattens_on_white():
    buf = io.BytesIO()
    Image.new("RGBA", (50, 50), (255, 0, 0, 0)).save(buf, "PNG")
    p = image.prepare(buf.getvalue())
    assert p.had_alpha
    assert Image.open(io.BytesIO(p.png)).getpixel((1, 1)) == (255, 255, 255)
    buf = io.BytesIO()
    Image.new("RGBA", (50, 50), (255, 0, 0, 255)).save(buf, "PNG")
    assert not image.prepare(buf.getvalue()).had_alpha


def test_prepare_refuses_garbage_and_huge(monkeypatch):
    with pytest.raises(image.Unreadable):
        image.prepare(b"not an image")
    monkeypatch.setattr(image, "MAX_PIXELS", 100)
    with pytest.raises(image.TooBig):
        image.prepare(jpg((80, 80)))


def test_finish_crops_to_the_subject_with_margin():
    out = Image.open(io.BytesIO(image.finish(subject_png((400, 400)), (400, 400))))
    assert out.mode == "RGBA" and 200 < out.width < 230 and 200 < out.height < 230     # 200 px block + margin


@pytest.mark.parametrize("share", ["none", "all"])
def test_finish_rejects_useless_masks(share):
    with pytest.raises(image.UselessMask):
        image.finish(subject_png((100, 100), share), (100, 100))


def test_finish_rejects_bad_results():
    with pytest.raises(image.BadResult):
        image.finish(b"junk", (100, 100))
    with pytest.raises(image.BadResult):
        image.finish(subject_png((100, 100)), (50, 50))
    buf = io.BytesIO()
    Image.new("RGBA", (10, 10)).save(buf, "WEBP")
    with pytest.raises(image.BadResult):
        image.finish(buf.getvalue(), (10, 10))


def test_harden_removes_haze_and_halo_keeps_the_subject():
    a = Image.new("L", (100, 100), 0)
    ImageDraw.Draw(a).rectangle((10, 10, 29, 29), fill=60)            # faint haze: background the model half believed in
    ImageDraw.Draw(a).rectangle((50, 50, 89, 89), fill=255)           # the subject
    ImageDraw.Draw(a).rectangle((46, 46, 93, 93), outline=130, width=2)   # a soft halo ring around it
    h = image.harden(a)
    assert h.getpixel((20, 20)) == 0                                  # haze gone
    assert h.getpixel((70, 70)) == 255                                # subject untouched
    assert h.getpixel((46, 70)) < 40                                  # halo ring mostly gone
    assert h.getpixel((52, 70)) > 200                                 # the subject's own edge survives
