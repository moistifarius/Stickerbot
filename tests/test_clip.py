"""The clip feature through the real dispatcher: auto-pick, /clip, roles, abuse, fallbacks, loops."""
import asyncio
import io
import itertools
import math
import subprocess
import tempfile
from pathlib import Path

import pytest
from PIL import Image

from stickerbot import clip_analysis as ca
from stickerbot import media
from stickerbot.features import clip as clipmod
from stickerbot.hooks import Ctx

import helpers as hp
from helpers import FRIEND, OWNER, RANDO, H, run
from test_clip_analysis import X264, ff, make_burst

PACK = "stickies_1_by_hooverbot"
VIDEO = {"file_id": "V1", "file_unique_id": "v1", "width": 320, "height": 240, "duration": 15}
_n = itertools.count(1)


def video(uid="v1", duration=15):
    return {"video": {**VIDEO, "file_id": "F" + uid, "file_unique_id": uid, "duration": duration}}


def make(tmp_path, **cfg):
    environ = {k: str(v) for k, v in cfg.pop("env", {}).items()}
    return H(tmp_path, features=("clip",), environ=environ, **cfg)


@pytest.fixture
def seen(monkeypatch):
    """Replace the real conversion by a recorder: [(start, suffix)]; each result is unique bytes."""
    got = []

    async def fake_to_video(data, suffix=".mp4", start=None):
        got.append((start, suffix))
        return b"\x1a\x45\xdf\xa3webm%d" % next(_n)
    monkeypatch.setattr(media, "to_video", fake_to_video)
    return got


@pytest.fixture
def analysed(monkeypatch):
    """Counts calls to the ffmpeg analysis (the real one still runs)."""
    calls = []
    real = ca.analyse

    async def spy(*a, **kw):
        calls.append(kw)
        return await real(*a, **kw)
    monkeypatch.setattr(ca, "analyse", spy)
    return calls


def dm_video(t, data, uid="v1", user=FRIEND, caption=None, duration=15):
    t.fake.files["F" + uid] = data
    extra = {"caption": caption} if caption else {}
    return t.send(t.msg(user=user, chat=user, **video(uid, duration), **extra))


# --------------------------------------------------------------------------- automatic pick
def test_a_long_video_starts_at_its_liveliest_stretch(tmp_path, seen, analysed):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)))
        await t.drain()

    run(go())
    assert len(seen) == 1 and 5.6 <= seen[0][0] <= 6.4 and len(analysed) == 1
    assert t.store.sticker_for_uid("m:v1") is not None


def test_a_still_video_is_added_from_the_beginning(tmp_path, seen):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(12, ((100, 101),)))
        await t.drain()

    run(go())
    assert seen == [(None, ".mp4")]


def test_a_clip_short_enough_to_be_sped_up_is_not_analysed(tmp_path, seen, analysed):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(4.2, ((1, 3),)), duration=4)     # <= 4.4 s: used whole, sped up
        await t.drain()

    run(go())
    assert seen == [(None, ".mp4")] and analysed == []


def test_a_clip_just_over_the_cap_is_analysed(tmp_path, seen, analysed):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(5.5, ((3, 5.5),)), duration=5)
        await t.drain()

    run(go())
    assert len(analysed) == 1 and len(seen) == 1


def test_a_gif_is_analysed_too_and_keeps_its_suffix(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["G1"] = make_burst(15, ((6, 9),), fmt="gif")

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, animation={"file_id": "G1", "file_unique_id": "g1", "width": 160,
                                                                "height": 120, "duration": 15, "mime_type": "image/gif"}))
        await t.drain()

    run(go())
    assert seen[0][1] == ".gif" and 5.4 <= seen[0][0] <= 6.4


def test_photos_and_stickers_are_left_alone(tmp_path, seen, analysed):
    t = make(tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), "red").save(buf, "PNG")
    t.fake.files["PH1"] = buf.getvalue()

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **hp.photo()))
        await t.send(t.msg(user=RANDO, **t.sticker("s1")))
        await t.drain()

    run(go())
    assert analysed == [] and seen == []


def test_clip_smart_off_disables_the_automatic_pick_only(tmp_path, seen, analysed):
    t = make(tmp_path, env={"CLIP_SMART": 0})

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)))
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 2", reply=t.msg(user=FRIEND, chat=FRIEND, **video("v2"))))
        t.fake.files["Fv2"] = make_burst(15, ((6, 9),))
        await t.drain()

    run(go())
    assert [s for s, _ in seen] == [None, 2.0] and analysed == []


# --------------------------------------------------------------------------- fallbacks
def test_a_failing_analysis_falls_back_to_the_beginning(tmp_path, seen, monkeypatch):
    async def boom(*a, **kw):
        raise ca.AnalysisError("ffmpeg failed: boom")
    monkeypatch.setattr(ca, "analyse", boom)
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)))
        await t.drain()

    run(go())
    assert seen == [(None, ".mp4")] and t.store.sticker_for_uid("m:v1") is not None


def test_an_analysis_timeout_falls_back_to_the_beginning(tmp_path, seen, monkeypatch):
    async def slow(*a, **kw):
        raise asyncio.TimeoutError
    monkeypatch.setattr(ca, "analyse", slow)
    t = make(tmp_path)
    notes = []

    async def go():
        await t.h.start()

        async def spy(ctx):
            notes.append(ctx.notes.get("clip"))
        t.app.hooks.on("transform", spy, order=99)
        await dm_video(t, make_burst(15, ((6, 9),)))
        await t.drain()

    run(go())
    assert seen == [(None, ".mp4")] and notes[0]["mode"] == "fallback" and notes[0]["why"] == "timeout"


def test_a_real_hang_is_cut_off_by_clip_timeout(tmp_path, seen, monkeypatch):
    """ffmpeg that never answers: the real runner times out (CLIP_TIMEOUT floor 1 s) and the add goes ahead."""
    monkeypatch.setattr(ca, "analyse_cmd", lambda *a, **kw: ["sleep", "61.37"])
    t = make(tmp_path, env={"CLIP_TIMEOUT": 1})

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)))
        await t.drain()

    run(go())
    assert seen == [(None, ".mp4")] and t.store.sticker_for_uid("m:v1") is not None


def test_an_unreadable_video_is_left_to_the_converter(tmp_path, monkeypatch):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, b"this is not a video")
        await t.drain()

    run(go())
    assert t.store.sticker_for_uid("m:v1") is None          # the converter said no, as before; the hook did not crash it
    assert any("Couldn't add" in x for x in t.bot.texts())


# --------------------------------------------------------------------------- /clip
def test_clip_command_by_a_trusted_user_sets_the_start(tmp_path, seen, analysed):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        src = t.msg(user=RANDO, **video("v1"))
        await t.send(t.msg(user=FRIEND, text="/clip 4.5", reply=src))
        await t.drain()

    run(go())
    assert seen == [(4.5, ".mp4")] and analysed == []        # explicit: no analysis
    assert t.store.sticker_for_uid("m:v1")["status"] == "active"
    assert "👀" in t.bot.reacts()


def test_clip_accepts_comma_decimals_minutes_and_a_trailing_s(tmp_path, seen):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        for i, arg in enumerate(("4,5", "1:02.5", "3s")):
            t.fake.files[f"Fx{i}"] = make_burst(15, ((6, 9),))
            await t.send(t.msg(user=FRIEND, text=f"/clip {arg}", reply=t.msg(user=RANDO, **video(f"x{i}"))))
            await t.drain()

    run(go())
    # 62.5 s is past the end of this 15 s video, so that one is refused; the others pass through
    assert [s for s, _ in seen] == [4.5, 3.0]


def test_clip_past_the_end_explains_and_adds_nothing(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 40", reply=t.msg(user=FRIEND, chat=FRIEND, **video("v1"))))
        await t.drain()

    run(go())
    assert seen == [] and t.store.sticker_for_uid("m:v1") is None
    assert any("only" in x and "s long" in x for x in t.bot.texts())


def test_plain_clip_lets_the_bot_pick(tmp_path, seen, analysed):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, text="/clip", reply=t.msg(user=RANDO, **video("v1"))))
        await t.drain()

    run(go())
    assert len(analysed) == 1 and 5.6 <= seen[0][0] <= 6.4


def test_roles_a_member_or_stranger_cannot_use_clip(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        src = t.msg(user=OWNER, **video("v1"))
        await t.send(t.msg(user=RANDO, text="/clip 3", reply=src))                          # a member, in the group
        await t.send(t.msg(user=9999, chat=9999, text="/clip 3", reply=t.msg(user=9999, chat=9999, **video("v1"))))   # a stranger, DM
        await t.send(t.msg(user=9999, text="/clip 3", reply=src))                           # a stranger in the group
        await t.drain()

    run(go())
    assert seen == [] and t.store.sticker_for_uid("m:v1") is None
    assert t.bot.texts() == []                      # not even a refusal text (strangers get nothing)
    assert "/clip" not in t.app.help_text("member") and "/clip" in t.app.help_text("trusted")


def test_clip_in_an_unbound_foreign_group_does_nothing(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=-999, text="/clip 3", reply=t.msg(user=FRIEND, chat=-999, **video("v1"))))
        await t.drain()

    run(go())
    assert seen == []


@pytest.mark.parametrize("arg", ["abc", "-3", "nan", "inf", "1e9", "99999", "1:75", "4.5.6", "0x10", "  ", "٣"])
def test_bad_start_values_are_refused_with_usage(tmp_path, seen, arg):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text=f"/clip {arg}", reply=t.msg(user=FRIEND, chat=FRIEND, **video("v1"))))
        await t.drain()

    run(go())
    if arg.strip():       # "  " is a plain /clip: the bot picks
        assert seen == [] and any("Reply to a video" in x for x in t.bot.texts())


def test_clip_without_a_reply_or_on_a_photo_gives_usage(tmp_path, seen):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 3"))
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 3", reply=t.msg(user=FRIEND, chat=FRIEND, **hp.photo())))
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 3", reply=t.msg(user=FRIEND, chat=FRIEND, **t.sticker("s9"))))
        await t.drain()

    run(go())
    assert seen == [] and len([x for x in t.bot.texts() if "Reply to a video" in x]) == 3


def test_clip_on_something_already_added_says_so_and_adds_nothing(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await dm_video(t, t.fake.files["Fv1"])
        await t.drain()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 2", reply=t.msg(user=FRIEND, chat=FRIEND, **video("v1"))))
        await t.drain()

    run(go())
    assert len(seen) == 1 and any("already in the packs" in x for x in t.bot.texts())


def test_clip_after_a_removal_adds_it_again_from_the_new_start(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))              # a pack that keeps another sticker
        await dm_video(t, t.fake.files["Fv1"])
        await t.drain()
        await t.send(t.msg(text="/undo", user=OWNER))                      # owner removes the last add
        assert t.store.sticker_for_uid("m:v1")["status"] == "removed"
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 2", reply=t.msg(user=FRIEND, chat=FRIEND, **video("v1"))))
        await t.drain()

    run(go())
    assert [s for s, _ in seen][-1] == 2.0 and t.store.sticker_for_uid("m:v1")["status"] == "active"


def test_clip_in_the_group_answers_with_a_reaction_not_text(tmp_path, seen):
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, text="/clip 3", reply=t.msg(user=RANDO, **video("v1"))))
        await t.drain()

    run(go())
    assert seen == [(3.0, ".mp4")]
    assert all("New pack" in x for x in t.bot.texts()) and "👀" in t.bot.reacts()    # only the pack-link message


# --------------------------------------------------------------------------- the caption form
def test_caption_clip_start_from_a_trusted_dm_counts(tmp_path, seen, analysed):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)), caption="😂 /clip 2.5")
        await t.drain()

    run(go())
    assert seen == [(2.5, ".mp4")] and analysed == []


def test_caption_clip_in_a_stolen_message_is_ignored(tmp_path, seen, analysed):
    """Someone else's caption must not steer the trusted user's /steal."""
    t = make(tmp_path)
    t.fake.files["Fv1"] = make_burst(15, ((6, 9),))

    async def go():
        await t.h.start()
        src = t.msg(user=RANDO, caption="/clip 1", **video("v1"))
        await t.send(t.msg(user=FRIEND, text="/steal", reply=src))
        await t.drain()

    run(go())
    assert len(analysed) == 1 and 5.6 <= seen[0][0] <= 6.4


# --------------------------------------------------------------------------- the hook, called directly
def run_hook(t, data, job=None, **ctx_kw):
    ctx = Ctx(job={"kind": "media", "media": "video", "uid": "m:x", "origin": "dm", "user_id": FRIEND, **(job or {})},
              kind="media", fmt="video", data=data, **ctx_kw)
    run(t.app.hooks.transform(ctx))
    return ctx


def test_hook_directly_untrusted_caption_is_ignored(tmp_path):
    t = make(tmp_path, env={"CLIP_SMART": 0})
    data = make_burst(15, ((6, 9),))
    ok = run_hook(t, data, job={"caption": "/clip 5"})
    bad = run_hook(t, data, job={"caption": "/clip 5", "user_id": RANDO})
    steal = run_hook(t, data, job={"caption": "/clip 5", "origin": "steal"})
    assert ok.clip_start == 5.0 and bad.clip_start is None and steal.clip_start is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 1e9, "7", True, [3]])
def test_hook_directly_a_poisoned_payload_start_never_reaches_ffmpeg(tmp_path, bad):
    t = make(tmp_path, env={"CLIP_SMART": 0})
    ctx = run_hook(t, make_burst(15, ((6, 9),)), clip_start=bad)
    assert ctx.clip_start is None


def test_hook_directly_media_kinds_and_stickers_are_skipped(tmp_path):
    t = make(tmp_path)
    data = make_burst(15, ((6, 9),))
    assert run_hook(t, data, job={"media": "photo"}, clip_start=3.0).clip_start == 3.0     # untouched
    s = Ctx(job={"kind": "sticker"}, kind="sticker", data=data, clip_start=3.0)
    run(t.app.hooks.transform(s))
    assert s.clip_start == 3.0 and "clip" not in s.notes


def test_hook_runs_before_other_transforms(tmp_path):
    t = make(tmp_path)
    assert [o for o, owner, fn in t.app.hooks.fns["transform"]] == [clipmod.ORDER]
    assert clipmod.ORDER < 50


def _running(marker: str) -> bool:
    """Is a process with this argument alive? (the slim image has no ps: read /proc)"""
    for p in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if marker.encode() in p.read_bytes():
                return True
        except OSError:
            pass
    return False


def test_the_hook_survives_a_cancelled_analysis_without_leaking_ffmpeg(tmp_path, monkeypatch):
    t = make(tmp_path)
    monkeypatch.setattr(ca, "analyse_cmd", lambda *a, **kw: ["sleep", "61.37"])

    async def go():
        ctx = Ctx(job={"kind": "media", "media": "video", "uid": "m:x", "origin": "dm"}, kind="media", fmt="video",
                  data=make_burst(15, ((6, 9),)))
        task = asyncio.ensure_future(t.app.hooks.transform(ctx))
        await asyncio.sleep(0.5)
        assert _running("61.37")          # proves the check can see it
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(go())
    assert not _running("61.37")      # a unique marker: no leftover ffmpeg stand-in


# --------------------------------------------------------------------------- loops
def circling(period_s: float) -> bytes:
    fc = ("color=c=0x203040:s=320x320:r=30:d=11[bg];color=c=white:s=60x60:r=30:d=11[box];"
          f"[bg][box]overlay=x='if(gte(t,3),130+100*cos(2*PI*(t-3)/{period_s}),230)':"
          f"y='if(gte(t,3),130+100*sin(2*PI*(t-3)/{period_s}),130)',noise=alls=6:allf=t")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "c.mp4"
        ff(["-filter_complex", fc, "-t", "11", *X264, str(p)])
        return p.read_bytes()


def test_loops_are_off_by_default(tmp_path):
    t = make(tmp_path)
    data = circling(2.0)
    ctx = run_hook(t, data)
    assert ctx.data == data and "loop" not in ctx.notes["clip"]


def test_a_clean_loop_is_cut_when_loops_are_on(tmp_path):
    t = make(tmp_path, env={"CLIP_LOOPS": 1})
    data = circling(2.0)
    ctx = run_hook(t, data)
    assert ctx.data != data and ctx.clip_start is None
    loop = ctx.notes["clip"]["loop"]
    assert 1.9 <= loop["length"] <= 2.1
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "l.mp4"
        p.write_bytes(ctx.data)
        dur = run(media.probe(p))[0]
    assert abs(dur - loop["length"]) < 0.1


def test_loops_end_to_end_through_the_real_converter_for_a_gif(tmp_path):
    """The re-encoded loop is mp4 bytes while the job still says .gif: the converter must cope."""
    t = make(tmp_path, env={"CLIP_LOOPS": 1})
    notes = []
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "g.gif"
        ff(["-i", _write(td, circling(2.0)), "-vf", "fps=15,scale=200:-1", str(p)])
        t.fake.files["G1"] = p.read_bytes()

    async def go():
        await t.h.start()

        async def spy(ctx):
            notes.append(ctx.notes.get("clip"))
        t.app.hooks.on("transform", spy, order=99)
        await t.send(t.msg(user=FRIEND, chat=FRIEND, animation={"file_id": "G1", "file_unique_id": "g1", "width": 200,
                                                                "height": 200, "duration": 11, "mime_type": "image/gif"}))
        await t.drain()

    run(go())
    assert notes[0].get("loop"), notes        # a loop WAS found and cut, so the mp4-bytes-under-.gif path really ran
    assert t.store.sticker_for_uid("m:g1") is not None


def _write(td, data):
    p = Path(td) / "src.mp4"
    p.write_bytes(data)
    return str(p)


def test_no_loop_means_the_plain_window(tmp_path):
    t = make(tmp_path, env={"CLIP_LOOPS": 1})
    data = make_burst(15, ((6, 9),))
    ctx = run_hook(t, data)
    assert ctx.data == data and 5.6 <= ctx.clip_start <= 6.4 and "loop" not in ctx.notes["clip"]


def test_a_failing_loop_search_keeps_the_window(tmp_path, monkeypatch):
    async def boom(*a, **kw):
        raise ca.AnalysisError("x")
    monkeypatch.setattr(ca, "find_loop", boom)
    t = make(tmp_path, env={"CLIP_LOOPS": 1})
    ctx = run_hook(t, make_burst(15, ((6, 9),)))
    assert 5.6 <= ctx.clip_start <= 6.4


# --------------------------------------------------------------------------- end to end with the real converter
def test_end_to_end_the_sticker_really_starts_at_the_motion(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)))
        await t.drain()

    run(go())
    row = t.store.sticker_for_uid("m:v1")
    assert row is not None
    webm = (tmp_path / "archive" / row["archive"]).read_bytes()
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "o.webm"
        p.write_bytes(webm)
        an = run(ca.analyse(p, dec=["-c:v", "libvpx-vp9"], canvas=(512, 384)))
    assert sum(an.energy[:8]) / 8 > 1.0      # lively right from the first second (the source's first 6 s are still)


def test_feature_disabled_means_no_command_and_no_hook(tmp_path):
    t = H(tmp_path, features=("clip",), features_disabled={"clip"})
    assert "clip" not in t.app.commands and t.app.hooks.fns["transform"] == []


# --------------------------------------------------------------------------- live-check fallbacks, the "no" outcomes
@pytest.mark.parametrize("libvpx", [True, False])
def test_live_check_6_vp9_source_with_and_without_the_libvpx_decoder(tmp_path, monkeypatch, libvpx, analysed, seen):
    """Yes: decoded with libvpx and composited. No: plain decode; the pick and the add still work."""
    monkeypatch.setattr(media, "_VPX_DECODER", libvpx)
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(10, ((5, 8),), fmt="webm"), duration=10)
        await t.drain()

    run(go())
    assert len(analysed) == 1 and 4.4 <= seen[0][0] <= 5.6
    assert analysed[0]["dec"] == (["-c:v", "libvpx-vp9"] if libvpx else []) and (analysed[0]["canvas"] is not None) == libvpx


def test_live_check_6_without_libvpx_the_real_converter_still_makes_a_valid_sticker(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "_VPX_DECODER", False)
    assert run(media.decoder_args(Path(_write(tmp_path, b"x")))) == []
    out = run(media.to_video(make_burst(10, ((5, 8),), fmt="webm"), ".webm", start=5.0))
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "o.webm"
        p.write_bytes(out)
        assert 2.0 < run(media.probe(p))[0] <= 3.1 and len(out) <= 256 * 1024


def test_live_check_1_a_file_that_cannot_be_downloaded_fails_cleanly(tmp_path, seen):
    t = make(tmp_path)
    reached = []

    async def go():
        await t.h.start()

        async def spy(ctx):
            reached.append(1)
        t.app.hooks.on("transform", spy, order=99)
        # /clip on a video whose bytes the bot cannot fetch (not in the fake file store)
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 3", reply=t.msg(user=FRIEND, chat=FRIEND, **video("gone"))))
        await t.drain()

    run(go())
    assert reached == [] and seen == [] and t.store.sticker_for_uid("m:gone") is None
    assert any("Couldn't add" in x for x in t.bot.texts())


def test_live_check_2_the_caption_form_may_not_work_but_the_reply_form_always_does(tmp_path, seen):
    """If captions never arrive with their text intact, the sticker is still added from the automatic pick."""
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await dm_video(t, make_burst(15, ((6, 9),)), caption=None)           # caption lost
        await t.drain()

    run(go())
    assert 5.6 <= seen[0][0] <= 6.4


def test_a_usage_text_in_a_dm_is_kept_not_scheduled_for_deletion(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, text="/clip 3"))
        assert t.store.db.execute("SELECT COUNT(*) FROM autodelete").fetchone()[0] == 0
    run(go())
    assert any("Reply to a video" in x for x in t.bot.texts())
