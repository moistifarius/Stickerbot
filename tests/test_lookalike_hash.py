"""Pure look-alike logic: signatures, thresholds, tgs hash, abuse inputs. No Telegram, no database."""
import gzip
import json
import zlib

import pytest
from PIL import Image

from stickerbot import lookalike_hash as lh
from stickerbot.features.lookalike import Match, decide

from lookalike_art import art, enc, make_webm


def test_reencoded_copy_is_the_same_and_other_faces_are_not():
    a = lh.static_signature(enc(art(), "PNG"))
    copy = lh.static_signature(enc(art(), "WEBP", quality=60))
    assert lh.compare(a, copy).same and lh.compare(a, copy).block <= 12
    for face in ("frown", "open"):
        other = lh.static_signature(enc(art(face)))
        c = lh.compare(a, other)
        assert not c.same, (face, c)
    other_colour = lh.static_signature(enc(art(colour=(40, 90, 250))))
    assert not lh.compare(a, other_colour).same


def test_padding_and_rescale_do_not_hide_a_copy():
    a = lh.static_signature(enc(art()))
    assert lh.compare(a, lh.static_signature(enc(art(pad=0.1)))).same          # more transparent padding
    assert lh.compare(a, lh.static_signature(enc(art(size=256)))).same         # half size


def test_thresholds_live_in_one_object():
    t = lh.Thresholds()
    assert t.block == 12 and (t.dhash, t.amask, t.aspect) == (12, 6, 0.03)
    a = lh.static_signature(enc(art()))
    b = lh.static_signature(enc(art("frown")))
    strict = lh.Thresholds(block=0, dhash=0, amask=0)
    assert lh.compare(a, b, strict).same is False


def test_sql_int_roundtrip_and_thumb_packing():
    for h in (0, 1, (1 << 63), (1 << 64) - 1, 0xDEADBEEFCAFEBABE):
        v = lh.to_sql_int(h)
        assert -(1 << 63) <= v < (1 << 63) and lh.from_sql_int(v) == h
    s = lh.static_signature(enc(art()))
    assert lh.unpack_thumb(lh.pack_thumb(s.thumb)) == s.thumb
    with pytest.raises(lh.BadMedia):
        lh.unpack_thumb(zlib.compress(b"short"))


def test_abuse_static_inputs_raise_badmedia_not_anything_else():
    with pytest.raises(lh.BadMedia):
        lh.static_signature(b"not an image at all")
    with pytest.raises(lh.BadMedia):
        lh.static_signature(b"")
    with pytest.raises(lh.BadMedia):
        lh.static_signature(enc(Image.new("RGBA", (64, 64), (0, 0, 0, 0)), "PNG"))        # fully transparent
    with pytest.raises(lh.BadMedia):
        lh.static_signature(enc(art())[:200])                                              # truncated
    with pytest.raises(lh.BadMedia):                                                       # over the pixel cap
        lh.static_signature(enc(Image.new("RGBA", (200, 200), "red"), "PNG"), lh.Thresholds(max_pixels=1000))


def test_tgs_canonical_hash_ignores_names_order_and_gzip_but_not_the_drawing():
    doc = {"v": "5.5.2", "nm": "one", "fr": 60, "layers": [{"nm": "a", "ks": {"o": {"k": 100.0}}, "ty": 4}]}
    same = {"layers": [{"ty": 4, "ks": {"o": {"k": 100}}, "nm": "renamed"}], "fr": 60, "nm": "two", "v": "5.7.0"}
    other = {"v": "5.5.2", "fr": 60, "layers": [{"nm": "a", "ks": {"o": {"k": 50}}, "ty": 4}]}

    def gz(d, level=9):
        return gzip.compress(json.dumps(d).encode(), compresslevel=level)

    assert lh.tgs_canonical_hash(gz(doc)) == lh.tgs_canonical_hash(gz(same, 1))
    assert lh.tgs_canonical_hash(gz(doc)) != lh.tgs_canonical_hash(gz(other))


def test_tgs_abuse():
    for bad in (b"", b"plain text", gzip.compress(b"not json"), gzip.compress(b"[" * 100000)):
        with pytest.raises(lh.BadMedia):
            lh.tgs_canonical_hash(bad)
    bomb = gzip.compress(b'{"a":"' + b"x" * 4_000_000 + b'"}')
    with pytest.raises(lh.BadMedia):
        lh.tgs_canonical_hash(bomb, lh.Thresholds(max_tgs_bytes=100_000))


# ----------------------------------------------------------------------------- decide(): the policy
def M(row, level="static", removed=False, block=3, same=True):
    return Match(row, removed, level, block, 0, 0, same)


def test_decide_policy_table():
    assert decide([], "auto", False) == (None, None)
    assert decide([M(1)], "auto", False)[0] == "same"
    assert decide([M(1)], "flag", False)[0] == "similar"                         # flag: never skip a look-alike
    assert decide([M(1, block=40, same=False)], "auto", False)[0] == "similar"   # candidate, failed pixel check
    assert decide([M(1, "exact", block=0)], "flag", False)[0] == "same"          # identical bytes skip in every mode
    assert decide([M(1, "tgs", block=0)], "auto", False)[0] == "same"
    assert decide([M(1, "tgs", block=0)], "flag", False)[0] == "similar"
    assert decide([M(1, "video")], "auto", False)[0] == "similar"                # video is flag-only
    # blocked wins over same, and a removed sticker's weak match never blocks
    assert decide([M(1), M(2, removed=True)], "auto", False) == ("blocked", M(2, removed=True))
    assert decide([M(2, removed=True, block=40, same=False)], "auto", False) == (None, None)
    assert decide([M(2, "video", removed=True)], "auto", False) == (None, None)
    assert decide([M(2, removed=True)], "flag", False) == (None, None)
    # /steal overrides blocked and same, but still links the similar active row
    assert decide([M(1), M(2, removed=True)], "auto", True) == ("similar", M(1))
    assert decide([M(2, removed=True)], "auto", True) == (None, None)
    # the closest active match is the one reported
    assert decide([M(5, block=9), M(6, block=2)], "auto", False)[1].row_id == 6


# ----------------------------------------------------------------------------- video (needs ffmpeg with vp9)
def test_video_signatures_three_frames_and_reencode_matches(tmp_path):
    a = make_webm(tmp_path)
    if a is None:
        pytest.skip("no ffmpeg/libvpx-vp9 here")
    sigs = lh.video_signatures(a)
    assert len(sigs) == 3
    again = lh.video_signatures(make_webm(tmp_path, crf=40))
    same, worst = lh.video_compare(sigs, again)
    assert same, worst
    other = lh.video_signatures(make_webm(tmp_path, colour="green"))
    assert lh.video_compare(sigs, other)[0] is False


def test_video_abuse(tmp_path):
    with pytest.raises(lh.BadMedia):
        lh.video_signatures(b"definitely not a webm")
    a = make_webm(tmp_path)
    if a is None:
        pytest.skip("no ffmpeg/libvpx-vp9 here")
    with pytest.raises(lh.BadMedia):                                            # canvas over the cap
        lh.video_signatures(a, lh.Thresholds(max_video_side=32))
    with pytest.raises(lh.BadMedia):
        lh.video_signatures(a, lh.Thresholds(max_video_frames=2))
