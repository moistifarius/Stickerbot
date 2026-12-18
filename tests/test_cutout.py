"""Dispatcher-level tests of the cutout feature against a fake ComfyUI."""
import io
import logging
import subprocess
import tempfile
from pathlib import Path

import pytest
from PIL import Image

import helpers as hp
from helpers import FRIEND, OWNER, RANDO, H, run
from stickerbot.features import cutout as cut_mod
from stickerbot.features.cutout import comfy
from stickerbot.hooks import Ctx
from support_cutout import FakeComfy

PACK = "stickies_1_by_hooverbot"


def jpg(size=(800, 600), color="green"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def png_alpha(size=(200, 200)):
    buf = io.BytesIO()
    im = Image.new("RGBA", size, (255, 0, 0, 255))
    im.putpixel((0, 0), (0, 0, 0, 0))
    im.save(buf, "PNG")
    return buf.getvalue()


class Rig:
    def __init__(self, tmp_path, mode="ok", env=None, url=True):
        self.tmp, self.mode, self.env, self.use_url = tmp_path, mode, env or {}, url

    async def __aenter__(self):
        self.fake = await FakeComfy(self.mode).start()
        env = dict(self.env)
        if self.use_url is True:
            env.setdefault("COMFYUI_URL", self.fake.url)
        elif self.use_url:
            env["COMFYUI_URL"] = self.use_url
        self.t = H(self.tmp, features=[("cutout", cut_mod.setup)], environ=env)
        self.c = self.t.app.services["cutout"]
        self.c.budget = 5
        await self.t.h.start()
        return self

    async def __aexit__(self, *a):
        await self.t.app.close() if False else None
        await self.c.close()
        await self.fake.stop()

    def photo(self, uid="ph1", data=None, user=FRIEND):
        self.t.fake.files["F_" + uid] = data or jpg()
        return self.t.send(self.t.msg(user=user, chat=user, **hp.photo("F_" + uid, uid)))

    async def steal(self, args="", uid="ph1", user=FRIEND, group=True, data=None):
        self.t.fake.files["F_" + uid] = data or self.t.fake.files.get("F_" + uid) or jpg()
        src = self.t.msg(user=RANDO, **hp.photo("F_" + uid, uid))
        text = "/steal" + (" " + args if args else "")
        if group:
            await self.t.send(self.t.msg(user=user, text=text, reply=src))
        else:
            src = self.t.msg(user=user, chat=user, **hp.photo("F_" + uid, uid))
            await self.t.send(self.t.msg(user=user, chat=user, text=text, reply=src))

    def row(self, uid):
        return self.t.store.sticker_for_uid(uid)

    def corner_alpha(self, uid):
        r = self.row(uid)
        im = Image.open(io.BytesIO((self.tmp / "archive" / r["archive"]).read_bytes())).convert("RGBA")
        return im.getpixel((0, 0))[3], im.size

    def texts(self, chat):
        return [x for c, x in self.t.fake.messages if c == chat]

    def hints(self, chat=FRIEND):
        return [x for x in self.texts(chat) if x.startswith(("Added without", "Not added"))]

    def contacted(self):
        return bool(self.fake.requests)


def go(tmp_path, body, **kw):
    async def main():
        async with Rig(tmp_path, **kw) as r:
            await body(r)
    run(main())


def test_dm_photo_is_cut_and_scrubbed(tmp_path):
    async def body(r):
        await r.photo()
        await r.t.drain(advance=True)
        a, size = r.corner_alpha("m:ph1")
        assert a == 0                                                      # background gone
        assert max(size) == 512
        (name, data), = r.fake.uploads[:1]
        img = Image.open(io.BytesIO(data))
        assert img.format == "PNG" and img.mode == "RGB" and not img.info.get("exif")
        assert r.c.counts["cut"] == 1
        # every file we put on the server was overwritten with the blank png, history entry deleted
        assert all(v == comfy.BLANK_PNG for v in r.fake.files.values())
        assert not r.fake.history
        assert not r.hints()                                         # no hint when it worked
        assert "/free" not in r.fake.paths()
    go(tmp_path, body)


def test_unset_url_adds_uncut_without_contact(tmp_path):
    async def body(r):
        await r.photo()
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:ph1")[0] == 255 and not r.contacted()
        assert not r.hints()                                         # no hint for "not set up"
        assert "off (COMFYUI_URL not set)" in r.c.status()
    go(tmp_path, body, url=False)


@pytest.mark.parametrize("mode,hint", [("busy", True), ("prompt_error", True), ("job_error", True),
                                       ("junk_png", True), ("http500", True), ("mask_none", False),
                                       ("mask_all", False), ("no_output", True), ("bad_name", True)])
def test_every_failure_adds_the_photo_uncut(tmp_path, mode, hint):
    async def body(r):
        await r.photo()
        await r.t.drain(advance=True)
        assert r.row("m:ph1")["status"] == "active"
        assert r.corner_alpha("m:ph1")[0] == 255                           # uncut
        hints = [x for x in r.texts(FRIEND) if x.startswith("Added without background removal")]
        assert bool(hints) == hint
        assert all(("<" not in x and "http" not in x) for x in hints)
        assert not r.fake.history and all(v == comfy.BLANK_PNG for n, v in r.fake.files.items() if n.startswith("sb_"))
    go(tmp_path, body, mode=mode)


def test_slow_server_adds_uncut_and_cancels(tmp_path, monkeypatch):
    monkeypatch.setattr(comfy, "POLL", 0.05)

    async def body(r):
        r.c.budget = 0.3
        await r.photo()
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:ph1")[0] == 255 and r.c.counts["uncut:timeout"] == 1
        assert any("took too long" in x for x in r.texts(FRIEND))
        assert "/interrupt" in r.fake.paths()
    go(tmp_path, body, mode="slow")


def test_server_down_adds_uncut(tmp_path):
    async def body(r):
        await r.photo()
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:ph1")[0] == 255 and r.c.counts["uncut:down"] == 1
        assert not r.fake.requests
    go(tmp_path, body, url="http://127.0.0.1:9")


def test_roles_nobody_untrusted_reaches_comfyui(tmp_path):
    async def body(r):
        await r.t.send(r.t.msg(user=RANDO, **hp.photo("G1", "g1")))        # a photo in the group, no /steal
        await r.photo("p2", user=7777)                                    # a stranger's DM
        await r.t.send(r.t.msg(user=hp.OTHER, chat=hp.OTHER, **hp.photo("O1", "o1")))
        await r.t.drain(advance=True)
        assert not r.contacted() and r.t.store.sticker_for_uid("m:p3#cut=1") is None
        assert r.t.store.sticker_for_uid("m:g1") is None
    go(tmp_path, body)


def test_steal_raw_never_contacts_and_is_a_new_sticker(tmp_path):
    async def body(r):
        await r.photo()
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:ph1")[0] == 0
        n = len(r.fake.requests)
        await r.steal("raw")
        await r.t.drain(advance=True)
        assert len(r.fake.requests) == n                                   # nothing sent for the raw variant
        assert r.corner_alpha("m:ph1#cut=0")[0] == 255 and r.row("m:ph1")["id"] != r.row("m:ph1#cut=0")["id"]
    go(tmp_path, body)


def test_steal_cut_retries_a_busy_photo_and_ignores_auto_off(tmp_path):
    async def body(r):
        await r.photo()
        await r.t.drain(advance=True)
        assert r.c.counts["uncut:manual"] == 1 and r.corner_alpha("m:ph1")[0] == 255
        assert not r.contacted()
        await r.steal("cut")
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:ph1#cut=1")[0] == 0
    go(tmp_path, body, env={"CUTOUT_AUTO": "0"})


def test_steal_cut_failure_adds_nothing_and_explains(tmp_path):
    async def body(r):
        await r.steal("cut", group=False)
        await r.t.drain(advance=True)
        assert r.t.store.sticker_for_uid("m:ph1#cut=1") is None
        txt = " ".join(r.texts(FRIEND))
        assert "Not added: the image server is busy." in txt and "/steal raw" in txt
        await r.steal("cut", group=True, uid="ph2")                       # group: the explanation goes to the DM
        await r.t.drain(advance=True)
        assert r.t.store.sticker_for_uid("m:ph2#cut=1") is None
        assert not [x for x in r.texts(hp.GROUP) if "Not added" in x]
        assert len([x for x in r.texts(FRIEND) if "Not added" in x]) == 2
    go(tmp_path, body, mode="busy")


def test_steal_cut_when_unset_is_refused_not_added(tmp_path):
    async def body(r):
        await r.steal("cut", group=False)
        await r.t.drain(advance=True)
        assert r.t.store.sticker_for_uid("m:ph1#cut=1") is None
        assert any("background removal is not set up" in x for x in r.texts(FRIEND))
    go(tmp_path, body, url=False)


def test_dm_caption_words(tmp_path):
    async def body(r):
        await r.photo("a1", data=jpg())
        await r.t.drain(advance=True)
        r.t.fake.files["F_c1"] = jpg()
        await r.t.send(r.t.msg(user=FRIEND, chat=FRIEND, caption="raw 😂 hi", **hp.photo("F_c1", "c1")))
        r.t.fake.files["F_c2"] = jpg()
        await r.t.send(r.t.msg(user=FRIEND, chat=FRIEND, caption="CUT", **hp.photo("F_c2", "c2")))
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:c1#cut=0")[0] == 255
        assert r.corner_alpha("m:c2#cut=1")[0] == 0
        assert r.row("m:c1#cut=0")["caption"] == "😂 hi"                   # the word is removed from the caption
    go(tmp_path, body)


def test_variant_words_are_refused_on_other_media(tmp_path):
    async def body(r):
        src = r.t.msg(user=RANDO, **r.t.sticker("s1"))
        await r.t.send(r.t.msg(user=FRIEND, text="/steal cut", reply=src))
        await r.t.drain(advance=True)
        assert r.t.store.sticker_for_uid("s1") is None and not r.contacted()
    go(tmp_path, body)


def test_transparent_image_is_not_cut_unless_forced(tmp_path):
    async def body(r):
        r.t.fake.files["D1"] = png_alpha()
        await r.t.send(r.t.msg(user=FRIEND, chat=FRIEND, document={
            "file_id": "D1", "file_unique_id": "d1", "mime_type": "image/png", "file_name": "a.png"}))
        await r.t.drain(advance=True)
        assert r.row("m:d1") and r.c.counts["uncut:alpha"] == 1 and not r.contacted()
    go(tmp_path, body)


def test_three_failures_alert_and_hold_but_steal_cut_still_tries(tmp_path):
    async def body(r):
        for i in range(3):
            await r.photo(f"x{i}")
            await r.t.drain(advance=True)
        assert r.c.fails == 3 and any("failed 3 times" in x for x in r.texts(OWNER))
        n = len(r.fake.requests)
        await r.photo("x4")
        await r.t.drain(advance=True)
        assert len(r.fake.requests) == n and r.c.counts["uncut:hold"] == 1           # held: not even a probe
        r.fake.mode = "ok"
        await r.steal("cut", uid="x5", group=False)
        await r.t.drain(advance=True)
        assert r.corner_alpha("m:x5#cut=1")[0] == 0 and r.c.fails == 0                # recovered
        r.fake.mode = "job_error"
    go(tmp_path, body, mode="job_error")


def test_leftovers_of_a_dead_run_are_scrubbed_first(tmp_path):
    async def body(r):
        t = comfy.Ticket.new(__import__("random").Random(9))
        r.fake.files[t.files[0]] = b"private picture"
        r.fake.history[t.id] = {"status": {"status_str": "success"}, "outputs": {}}
        job = {"kind": "media", "media": "photo", "_state": {"cutout_open": t.as_state()}}
        ctx = Ctx(job=job, kind="media", data=jpg())
        await r.c.transform(ctx)
        assert r.fake.files[t.files[0]] == comfy.BLANK_PNG and t.id not in r.fake.history
        assert "cutout_open" not in job["_state"] and ctx.notes["cutout"] == "cut"
    go(tmp_path, body)


def test_non_photo_and_garbage_are_skipped(tmp_path):
    async def body(r):
        ctx = Ctx(job={"kind": "media", "media": "gif"}, kind="media", fmt="video", data=b"x")
        await r.c.transform(ctx)
        assert "cutout" not in ctx.notes and not r.contacted()
        ctx = Ctx(job={"kind": "media", "media": "photo"}, kind="media", data=b"garbage")
        await r.c.transform(ctx)
        assert "cutout" not in ctx.notes and ctx.data == b"garbage" and not r.contacted()
    go(tmp_path, body)


def test_settings_are_validated(tmp_path):
    for k, v in (("COMFYUI_URL", "ftp://host"), ("COMFYUI_URL", "http://u:p@host"), ("BG_REMOVE_TIMEOUT", "2"),
                 ("CUTOUT_AUTO", "yes"), ("CUTOUT_MODEL", "../x")):
        with pytest.raises(SystemExit):
            H(tmp_path / k / v.replace("/", "_"), features=[("cutout", cut_mod.setup)], environ={k: v})
    assert cut_mod.parse_url("http://comfyui.example:8188/") == "http://comfyui.example:8188"
    assert cut_mod.parse_url("") == ""


def test_url_never_in_logs_and_feature_can_be_disabled(tmp_path, caplog):
    async def body(r):
        caplog.set_level(logging.DEBUG)
        await r.photo()
        await r.t.drain(advance=True)
        assert r.fake.url not in caplog.text
    go(tmp_path, body, mode="job_error")
    t = H(tmp_path / "off", features=[("cutout", cut_mod.setup)], features_disabled={"cutout"})
    assert "cutout" not in t.app.services


def test_forced_cut_deadline_fires_inside_the_hook_and_adds_nothing(tmp_path, monkeypatch):
    """A stalled server must end in HookAbort from the hook itself, not in the hooks layer's fail-open timeout."""
    monkeypatch.setattr(comfy, "POLL", 0.05)

    async def body(r):
        monkeypatch.setattr(cut_mod, "HOOK_LIMIT", 16.0)  # the cut gets about one second, the budget is 5
        r.c.budget = 5
        await r.steal("cut", group=False)
        await r.t.drain(advance=True)
        assert r.t.store.sticker_for_uid("m:ph1#cut=1") is None
        assert r.t.store.sticker_for_uid("m:ph1") is None
        assert r.c.counts["uncut:timeout"] == 1
        assert any("Not added: the image server took too long." in x for x in r.texts(FRIEND))
        assert "/interrupt" in r.fake.paths() and "/history" in r.fake.paths()    # the clean-up still ran
    go(tmp_path, body, mode="slow")


def test_clean_budget_and_margin_stay_below_the_hook_limit():
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        assert cut_mod.HOOK_MARGIN >= 45
        assert cut_mod.Cutout._clean_budget(loop, loop.time()) <= cut_mod.CLEAN_MAX
        assert cut_mod.Cutout._clean_budget(loop, loop.time() - 200) >= 1.0
    finally:
        loop.close()


# ------------------------------------------------------------------- GIFs and videos
def clip_mp4(seconds=1.0):
    with tempfile.TemporaryDirectory() as td:
        out = f"{td}/c.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=12",
                        "-t", str(seconds), "-pix_fmt", "yuv420p", out], check=True)
        return Path(out).read_bytes()


def animation(uid):
    return {"animation": {"file_id": "F_" + uid, "file_unique_id": uid, "width": 160, "height": 120, "duration": 1,
                          "mime_type": "video/mp4"}}


def test_gif_in_dm_is_cut_and_stays_transparent(tmp_path):
    async def go():
        async with Rig(tmp_path) as rig:
            rig.t.fake.files["F_g1"] = clip_mp4()
            await rig.t.send(rig.t.msg(user=FRIEND, chat=FRIEND, **animation("g1")))
            await rig.t.drain()
            r = rig.row("m:g1")
            webm = tmp_path / "out.webm"
            webm.write_bytes((tmp_path / "archive" / r["archive"]).read_bytes())
            png = tmp_path / "f.png"
            subprocess.run(["ffmpeg", "-v", "error", "-c:v", "libvpx-vp9", "-i", str(webm), "-frames:v", "1",
                            "-pix_fmt", "rgba", str(png)], check=True)
            a = Image.open(png).getchannel("A")
            assert a.getpixel((1, 1)) == 0 and a.getpixel((a.width // 2, a.height // 2)) == 255
            assert rig.fake.prompts[0]["prompt"]["1"]["class_type"] == "LoadVideo"
            assert all(v == comfy.BLANK_PNG for v in rig.fake.files.values())       # every temp file scrubbed
    run(go())


def test_gif_captioned_raw_is_not_sent_to_the_image_server(tmp_path):
    async def go():
        async with Rig(tmp_path) as rig:
            rig.t.fake.files["F_g2"] = clip_mp4()
            await rig.t.send(rig.t.msg(user=FRIEND, chat=FRIEND, caption="raw", **animation("g2")))
            await rig.t.drain()
            assert rig.row("m:g2#cut=0") is not None and not rig.fake.prompts
    run(go())


def test_gif_goes_in_uncut_when_no_subject_is_found(tmp_path):
    async def go():
        async with Rig(tmp_path, mode="mask_all") as rig:
            rig.t.fake.files["F_g3"] = clip_mp4()
            await rig.t.send(rig.t.msg(user=FRIEND, chat=FRIEND, **animation("g3")))
            await rig.t.drain()
            assert rig.row("m:g3") is not None and rig.c.counts["uncut:mask"] == 1
    run(go())


def _png(size, boxes=(), mode="RGBA"):
    im = Image.new(mode, size, (200, 200, 200, 0) if mode == "RGBA" else (200, 200, 200))
    for b in boxes:
        im.paste((200, 200, 200, 255), b)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def test_merge_adds_what_a_part_found_and_skips_a_part_that_is_all_subject():
    from stickerbot.features.cutout import image
    src, whole = _png((100, 100), mode="RGB"), _png((100, 100), [(0, 20, 40, 100)])
    [right] = image.regions((100, 100), "right")
    found = image.merge(src, whole, [(right, _png((50, 100), [(20, 20, 40, 100)]))])
    a = Image.open(io.BytesIO(found)).getchannel("A")
    assert (a.getpixel((10, 50)), a.getpixel((80, 50)), a.getpixel((55, 50)), a.getpixel((10, 5))) == (255, 255, 0, 0)
    same = image.merge(src, whole, [(right, _png((50, 100), [(0, 0, 50, 100)]))])
    assert Image.open(io.BytesIO(same)).getchannel("A").getpixel((80, 50)) == 0
    assert len(image.regions((100, 100), "all")) == 3


def test_steal_right_looks_again_and_scrubs_every_part(tmp_path):
    async def body(r):
        await r.steal("right")
        await r.t.drain(advance=True)
        assert r.row("m:ph1#cut=right")["status"] == "active"
        assert len(r.fake.prompts) == 2
        assert all(v == comfy.BLANK_PNG for v in r.fake.files.values()) and not r.fake.history
    go(tmp_path, body)


def test_a_dm_caption_starting_with_right_is_just_a_caption():
    from stickerbot.bot import split_variant
    assert split_variant("right on brother") == (None, "right on brother")
    assert split_variant("cut this") == ("cut", "this")
