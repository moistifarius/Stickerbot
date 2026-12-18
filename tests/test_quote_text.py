"""/text at dispatcher level."""
import io

import pytest
from PIL import Image

import helpers as hp
import support_quote as sq
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run
from stickerbot import media
from stickerbot.features import quote as qf
from stickerbot.features.quote import caption

PACK = "stickies_1_by_hooverbot"


def make(tmp_path, *extra, features=("quote",), **cfg):
    return H(tmp_path, features=[*features, *extra], **cfg)


def photo_src(t, fid="PHT", uid="pht", **extra):
    t.fake.files[fid] = sq.jpeg("green", (800, 600))
    return sq.mk(None, user=RANDO, **hp.photo(fid, uid), **extra)


def reacts_on(t, msg):
    return [r[2] for r in t.fake.reactions if r[1] == msg["message_id"]]


def plain_conversion(data):
    return media.to_static(data)[0]


def test_text_on_photo_adds_captioned_sticker(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        return await sq.text(t, src, "hello world")
    cmd = run(go())
    (up,) = sq.uploads(t)
    assert up != plain_conversion(t.fake.files["PHT"])
    (row,) = sq.rows(t)
    h12 = __import__("hashlib").sha256(b"HELLO WORLD").hexdigest()[:12]
    assert row["source_uid"] == f"m:pht#text=bottom:{h12}" and row["caption"] == "HELLO WORLD"
    assert reacts_on(t, cmd) == ["👀", "👍"] and sq.sent_stickers(t) == []
    img = Image.open(io.BytesIO(up))
    assert max(img.size) == 512


def test_text_payload_matches_contract(tmp_path):
    t = make(tmp_path)
    src = photo_src(t, caption="😂 look")

    async def go():
        await t.h.start()
        await t.send(src)
        return await sq.text(t, src, "top: Hello  there", drain=False)
    cmd = run(go())
    (p,) = sq.payloads(t)
    h12 = __import__("hashlib").sha256(b"HELLO THERE").hexdigest()[:12]
    assert p == {
        "kind": "media", "media": "photo", "uid": f"m:pht#text=top:{h12}", "origin": "command", "command": "text",
        "chat_id": GROUP, "message_id": cmd["message_id"], "msg_date": p["msg_date"], "user_id": FRIEND,
        "private": False, "acked": True, "emoji": "😂", "caption": "HELLO THERE", "file_id": "PHT",
        "suffix": ".jpg", "variant": f"text=top:{h12}", "clip_start": None,
        "text": {"text": "HELLO THERE", "pos": "top"}, "cutout": "auto", "target_message_id": src["message_id"]}


def test_text_on_static_sticker_is_never_cut_and_on_own_pack_sticker_makes_new_one(tmp_path):
    seen = []

    def spy(app):
        async def tr(ctx):
            seen.append((ctx.job.get("cutout"), ctx.job.get("text") is not None))
        app.hooks.on("transform", tr, order=20)

    t = make(tmp_path, ("spy", spy))
    t.fake.files["Fst1"] = hp.webp_bytes("blue", (512, 400))

    async def go():
        await t.h.start()
        s = await sq.say(t, None, **hp.sticker("st1"))                     # hoovered: now one of ours
        await t.drain()
        assert len(sq.rows(t)) == 1
        await sq.text(t, s, "wow")
    run(go())
    assert seen == [("off", True)] and len(sq.rows(t)) == 2
    assert sq.rows(t)[1]["source_uid"].startswith("m:st1#text=bottom:") and t.h.stats["dup"] == 0


def test_text_raw_option_sets_cutout_off_and_cut0(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)
    t.fake.files["Fst2"] = hp.webp_bytes()

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "raw: center: hi", drain=False)
        t.store.mark_seen("st2")
        st = sq.mk(None, user=RANDO, **hp.sticker("st2"))
        await t.send(st)
        await sq.text(t, st, "raw: hi", drain=False)
    run(go())
    a, b = sq.payloads(t)
    assert a["cutout"] == "off" and a["variant"].endswith(";cut=0") and a["text"]["pos"] == "center"
    assert b["cutout"] == "off" and ";cut=0" not in b["variant"]


def test_text_caption_is_drawn_after_cutout(tmp_path):
    def cut(app):
        async def tr(ctx):
            img = Image.open(io.BytesIO(ctx.data)).convert("RGBA")
            for x in range(img.width // 2):
                for y in range(img.height):
                    img.putpixel((x, y), (0, 0, 0, 0))
            buf = io.BytesIO()
            img.save(buf, "PNG")
            ctx.data = buf.getvalue()
        app.hooks.on("transform", tr, order=20)

    t = make(tmp_path, ("cut", cut))
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "center: hello")
    run(go())
    img = sq.last_upload_image(t).convert("RGBA")
    assert img.getpixel((5, 5))[3] == 0                                    # the left half is still cut out
    left = [img.getpixel((x, img.height // 2)) for x in range(0, img.width // 2)]
    assert any(p[3] > 0 for p in left)                                    # the caption crosses the cut half


def test_text_same_words_twice_is_dup_and_other_words_or_position_are_new(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "Hello")
        await sq.text(t, src, "HELLO")
        assert len(sq.rows(t)) == 1 and t.h.stats["dup"] == 1
        await sq.text(t, src, "bye")
        await sq.text(t, src, "top: hello")
    run(go())
    assert len(sq.rows(t)) == 3


@pytest.mark.parametrize("kind", ["animated", "video", "gif", "text", "custom_emoji", "doc"])
def test_text_refuses_unsupported_targets(tmp_path, kind):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        if kind in ("animated", "video"):
            t.store.mark_seen("zz")
            src = sq.mk(None, user=RANDO, **hp.sticker("zz", animated=kind == "animated", video=kind == "video"))
        elif kind == "gif":
            src = sq.mk(None, user=RANDO, animation={"file_id": "G", "file_unique_id": "g", "width": 1, "height": 1,
                                                     "duration": 1, "mime_type": "video/mp4"})
        elif kind == "doc":
            src = sq.mk(None, user=RANDO, document={"file_id": "D", "file_unique_id": "d", "mime_type": "application/pdf"})
        elif kind == "custom_emoji":
            t.store.mark_seen("ce")
            s = hp.sticker("ce")
            s["sticker"]["type"] = "custom_emoji"
            src = sq.mk(None, user=RANDO, **s)
        else:
            src = sq.mk("just words", user=RANDO)
        await t.send(src)
        await sq.text(t, src, "hi")
    run(go())
    assert t.bot.texts()[-1] == qf.M7 and sq.jobs(t) == [] and t.fake.sets == {}


def test_text_refuses_spoilered_photo(tmp_path):
    t = make(tmp_path)
    src = photo_src(t, has_media_spoiler=True)

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "hi")
    run(go())
    assert t.bot.texts()[-1] == qf.M8 and sq.jobs(t) == []


def test_text_without_words_or_reply_explains(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        await t.send(sq.mk("/text", user=FRIEND, reply=src))                 # no words
        await t.send(sq.mk("/text raw: top:", user=FRIEND, reply=src))       # only options
        await t.send(sq.mk("/text hello", user=FRIEND))                      # no reply
    run(go())
    assert t.bot.texts() == [qf.M6] * 3 and sq.jobs(t) == []


def test_text_works_for_a_member_and_not_from_outside_the_group(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        outside = await sq.text(t, src, "hi", user=RANDO, chat=-999)
        assert sq.jobs(t) == [] and reacts_on(t, outside) == []
        await sq.text(t, src, "hi", user=RANDO)
        assert len(sq.uploads(t)) == 1
    run(go())


def test_text_caption_failure_fails_job_and_adds_nothing(tmp_path, monkeypatch):
    t = make(tmp_path)
    src = photo_src(t)

    def boom(*a, **k):
        raise ValueError("cannot draw")
    monkeypatch.setattr(caption, "add_caption", boom)

    async def go():
        await t.h.start()
        await t.send(src)
        return await sq.text(t, src, "hi")
    cmd = run(go())
    assert reacts_on(t, cmd) == ["👀", "👎"] and sq.uploads(t) == [] and sq.rows(t) == [] and t.h.stats["fail"] == 1


def test_text_oversized_image_is_refused(tmp_path, monkeypatch):
    t = make(tmp_path)
    src = photo_src(t)
    monkeypatch.setattr(caption, "MAX_SOURCE_PIXELS", 1000)

    async def go():
        await t.h.start()
        await t.send(src)
        return await sq.text(t, src, "hi")
    cmd = run(go())
    assert reacts_on(t, cmd) == ["👀", "👎"] and sq.rows(t) == []


def test_text_hook_leaves_other_media_jobs_alone(tmp_path):
    outs = []
    for i, feats in enumerate((("quote",), ())):
        (tmp_path / str(i)).mkdir()
        t = make(tmp_path / str(i), features=feats)
        t.fake.files["PHD"] = sq.jpeg("red", (300, 200))

        async def go():
            await t.h.start()
            await t.send(hp.message(FRIEND, FRIEND, None, **hp.photo("PHD", "phd")))
            await t.drain()
        run(go())
        outs.append(sq.uploads(t))
    assert len(outs[0]) == 1 and outs[0] == outs[1]


def test_text_archive_holds_captioned_bytes_only(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "hello")
    run(go())
    (row,) = sq.rows(t)
    assert t.h.archive.read(row["archive"]) == sq.uploads(t)[0]
    files = [p for p in t.cfg.archive_dir.rglob("*") if p.is_file()]
    assert len(files) == 1


def test_text_blocked_after_removal(tmp_path):
    t = make(tmp_path)
    src = photo_src(t)

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "hello")
        await t.h.remove_row(sq.rows(t)[0]["id"], by="owner", reason="manual")
        return await sq.text(t, src, "hello")
    cmd = run(go())
    assert reacts_on(t, cmd) == ["👀", "🙈"] and len(sq.uploads(t)) == 1


def test_text_survives_flood_without_second_caption(tmp_path, monkeypatch):
    import fakebot
    t = make(tmp_path)
    src = photo_src(t)
    calls = []
    real = caption.add_caption
    monkeypatch.setattr(caption, "add_caption", lambda *a, **k: calls.append(1) or real(*a, **k))
    t.fake.fail_next["create"] = [fakebot.flood(5)]

    async def go():
        await t.h.start()
        await t.send(src)
        await sq.text(t, src, "hello")
    run(go())
    assert calls == [1] and len(sq.rows(t)) == 1
