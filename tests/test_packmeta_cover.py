"""packmeta: /cover (trusted), the cover picture, and what happens on every refusal."""
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramNetworkError
from PIL import Image

from fakebot import M, bad, flood
from helpers import FRIEND, GROUP, OWNER, OTHER, RANDO, message, run, tgs_bytes, webp_bytes

from stickerbot.features.packmeta import cover as pc
from stickerbot.features.packmeta import texts
from support_packmeta import PACK, add, cover, packmeta_app, thumbs_called, titles_called


def noise(w=512, h=300):
    return Image.frombytes("RGB", (w, h), os.urandom(w * h * 3)).convert("RGBA")


def dm_texts(t, user=FRIEND):
    return [x for c, x in t.fake.messages if c == user]


def group_texts(t):
    return [x for c, x in t.fake.messages if c == GROUP]


def reactions(t, msg):
    return [e for c, m, e in t.fake.reactions if (c, m) == (msg["chat"]["id"], msg["message_id"])]


# ------------------------------------------------------------------------------ pure
def test_cover_file_is_100x100_webp_with_transparent_padding():
    buf = io.BytesIO()
    noise().save(buf, "PNG")
    out = pc.cover_from_static(buf.getvalue())
    img = Image.open(io.BytesIO(out))
    assert img.format == "WEBP" and img.size == (100, 100) and len(out) < 131072
    assert img.convert("RGBA").getpixel((50, 2))[3] == 0 and img.convert("RGBA").getpixel((50, 50))[3] == 255
    pc.check_cover(out)


def test_cover_from_animated_webp_uses_the_first_frame():
    frames = [Image.new("RGBA", (64, 64), c) for c in ("red", "blue")]
    buf = io.BytesIO()
    frames[0].save(buf, "WEBP", save_all=True, append_images=frames[1:], duration=100, lossless=True)
    img = Image.open(io.BytesIO(pc.cover_from_static(buf.getvalue()))).convert("RGBA")
    assert img.getpixel((50, 50))[:3] == (255, 0, 0)


def test_garbage_and_wrong_files_are_refused_locally():
    with pytest.raises(ValueError):
        pc.cover_from_static(os.urandom(500))
    for fmt, size in (("WEBP", (99, 100)), ("PNG", (100, 100))):
        buf = io.BytesIO()
        Image.new("RGBA", size).save(buf, fmt)
        with pytest.raises(ValueError):
            pc.check_cover(buf.getvalue())


def test_refusal_kind_is_the_telegram_code_or_other():
    assert pc.refusal_kind("Bad Request: STICKER_THUMB_PNG_NOPNG") == "STICKER_THUMB_PNG_NOPNG"
    assert pc.refusal_kind("Bad Request: some long <b>text</b> here") == "other"


# ------------------------------------------------------------------------------ set
def test_cover_by_reply_sets_a_static_100x100_upload_and_tells_in_dm_only(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row)
        assert reactions(t, m) == ["👀"]
        before = len(group_texts(t))
        await t.drain()
        assert reactions(t, m) == ["👀", "👍"]
        calls = thumbs_called(t)
        assert len(calls) == 1 and calls[0].format == "static" and calls[0].name == PACK
        assert calls[0].user_id == OWNER
        pc.check_cover(calls[0].thumbnail.data)
        assert Image.open(io.BytesIO(calls[0].thumbnail.data)).size == (100, 100)
        r = t.store.db.execute("SELECT * FROM packmeta_cover").fetchone()
        assert r["pack"] == PACK and r["sticker_id"] == row["id"] and r["set_by"] == f"tg:{FRIEND}"
        assert dm_texts(t) == [texts.DONE_SET.format(title="Stickies 1")] and len(group_texts(t)) == before
        assert not [c for c in t.fake.calls if c[0] == "set_position"]
        assert [s.file_unique_id for s in t.fake.sets[PACK]["stickers"]] == [row["pack_uid"]]

    run(go())


def test_reply_to_a_sticker_sent_from_our_pack_or_an_alias_resolves_to_its_pack(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        t.store.link_uids(row["id"], aliases=["copyuid"])
        await cover(t, row, from_pack=True); await t.drain()
        assert len(thumbs_called(t)) == 1
        alias = t.msg(user=RANDO, **t.sticker("copyuid", set_name="best_1_by_hooverbot"))
        await t.send(t.msg(user=FRIEND, text="/cover", reply=alias)); await t.drain()
        assert len(thumbs_called(t)) == 2 and thumbs_called(t)[1].name == PACK

    run(go())


def test_cover_in_a_private_chat_answers_there(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row, user=FRIEND, chat=FRIEND)
        await t.drain()
        assert reactions(t, m) == ["👀", "👍"] and dm_texts(t) == [texts.DONE_SET.format(title="Stickies 1")]

    run(go())


def test_cover_from_a_video_sticker_uses_its_first_frame_and_keeps_alpha(tmp_path):
    t = packmeta_app(tmp_path)
    frame = Image.new("RGBA", (128, 64), (0, 0, 0, 0))
    frame.paste((255, 0, 0, 255), (64, 0, 128, 64))
    with tempfile.TemporaryDirectory() as td:
        png, out = Path(td) / "f.png", Path(td) / "a.webm"
        frame.save(png)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", "10", "-i", str(png), "-t", "1",
                        "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", str(out)], check=True)
        webm = out.read_bytes()

    async def go():
        await t.h.start()
        row = await add(t, "v", video=True, data=webm)
        assert row["fmt"] == "video"
        await cover(t, row); await t.drain()
        img = Image.open(io.BytesIO(thumbs_called(t)[0].thumbnail.data)).convert("RGBA")
        assert img.size == (100, 100) and img.getpixel((2, 50))[3] == 0 and img.getpixel((90, 50))[3] == 255

    run(go())


def test_usage_errors_explain_in_dm_and_thumbs_down_with_no_job(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        bad_cmds = [t.msg(user=FRIEND, text="/cover"),                                      # no reply
                    t.msg(user=FRIEND, text="/cover", reply=t.msg(user=RANDO, text="hi")),   # reply to text
                    t.msg(user=FRIEND, text="/cover x", reply=t.msg(user=RANDO, **t.sticker("a"))),
                    t.msg(user=FRIEND, text="/cover reset x"),
                    t.msg(user=FRIEND, text="/cover reset 1 2"),
                    t.msg(user=FRIEND, text="/cover reset 1234567"),
                    t.msg(user=FRIEND, text="/cover reset ١")]                               # non-ASCII digit
        for m in bad_cmds:
            await t.send(m)
            assert reactions(t, m) == ["👎"], m["text"]
        assert t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='packmeta_cover'").fetchone()[0] == 0
        assert not thumbs_called(t)
        assert dm_texts(t)[0] == texts.USAGE and dm_texts(t)[-1] == texts.USAGE

    run(go())


def test_foreign_unhoovered_and_removed_stickers_are_not_ours(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        unknown = t.msg(user=FRIEND, text="/cover", reply=t.msg(user=RANDO, **t.sticker("nope")))
        await t.send(unknown)
        assert reactions(t, unknown) == ["👎"] and texts.NOT_OURS in dm_texts(t)
        await t.h.remove_row(row["id"], by="owner")
        m = await cover(t, row)
        assert reactions(t, m) == ["👎"]
        assert t.store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    run(go())


def test_animated_sticker_is_refused_up_front(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        t.fake.files["Fan"] = tgs_bytes(3)
        await t.send(t.msg(user=RANDO, **t.sticker("an", animated=True)))
        await t.drain()
        row = t.app.catalog.by_uid("an")
        assert row["fmt"] == "animated"
        m = await cover(t, row)
        assert reactions(t, m) == ["👎"] and texts.ANIMATED in dm_texts(t) and not thumbs_called(t)

    run(go())


def test_frozen_pack_is_refused_and_a_second_request_while_queued_is_busy(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        t.store.freeze(PACK)
        m = await cover(t, row)
        assert reactions(t, m) == ["👎"] and texts.FROZEN in dm_texts(t)
        t.store.unfreeze(PACK)
        first = await cover(t, row)
        second = await cover(t, row)                                    # not drained: still queued
        assert reactions(t, first) == ["👀"] and reactions(t, second) == ["👎"] and texts.BUSY in dm_texts(t)
        assert t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='packmeta_cover'").fetchone()[0] == 1
        await t.drain()
        assert len(thumbs_called(t)) == 1

    run(go())


def test_job_queued_before_a_freeze_waits_then_runs(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row)
        t.store.freeze(PACK)
        await t.drain()
        assert not thumbs_called(t) and reactions(t, m) == ["👀"]
        t.store.unfreeze(PACK)
        await t.drain(advance=True)
        assert len(thumbs_called(t)) == 1 and reactions(t, m) == ["👀", "👍"]

    run(go())


# ------------------------------------------------------------------------------ roles
def test_cover_below_trusted_is_ignored_silently_everywhere(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await t.send(t.msg(user=FRIEND, text="hello"))
        base = list(t.fake.reactions)
        for who in (RANDO, OTHER):                                       # a member and a stranger
            for chat in (GROUP, who):
                m = await cover(t, row, user=who, chat=chat)
                await cover(t, row, args="reset 1", user=who, chat=chat)
                assert reactions(t, m) == []
        await t.drain()
        assert not thumbs_called(t) and t.fake.reactions == base and t.store.queue_size() == 0
        assert not [m for m in t.fake.messages if m[0] in (RANDO, OTHER)]

    run(go())


def test_member_may_cover_with_trust_members(tmp_path):
    t = packmeta_app(tmp_path, trust_members=True)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await cover(t, row, user=RANDO); await t.drain()
        assert len(thumbs_called(t)) == 1

    run(go())


def test_help_lists_cover_for_trusted_only(tmp_path):
    t = packmeta_app(tmp_path)
    assert "/cover" in t.app.help_text("trusted") and "/cover" not in t.app.help_text("member")


# ------------------------------------------------------------------------------ reset
def test_reset_by_reply_and_by_number_sends_no_thumbnail_and_clears_the_row(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await cover(t, row); await t.drain()
        assert t.store.db.execute("SELECT COUNT(*) FROM packmeta_cover").fetchone()[0] == 1
        m = await cover(t, row, "RESET"); await t.drain()
        reset = thumbs_called(t)[-1]
        assert reset.thumbnail is None and reset.format == "static" and reactions(t, m) == ["👀", "👍"]
        assert t.store.db.execute("SELECT COUNT(*) FROM packmeta_cover").fetchone()[0] == 0
        assert texts.DONE_RESET.format(title="Stickies 1") in dm_texts(t)
        n = await t.send(t.msg(user=FRIEND, text="/cover reset 1")); await t.drain()      # no row: sent anyway (E5)
        assert thumbs_called(t)[-1].thumbnail is None and reactions(t, n) == ["👀", "👍"]
        assert len(thumbs_called(t)) == 3

    run(go())


def test_reset_resolves_the_pack_by_set_name_when_the_uid_is_unknown_but_set_does_not(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        ours = t.msg(user=RANDO, **t.sticker("unlearned", set_name=PACK))
        await t.send(t.msg(user=FRIEND, text="/cover reset", reply=ours)); await t.drain()
        assert len(thumbs_called(t)) == 1 and thumbs_called(t)[0].thumbnail is None
        foreign = t.msg(user=RANDO, **t.sticker("unlearned", set_name="theirs"))
        m = await t.send(t.msg(user=FRIEND, text="/cover reset", reply=foreign))
        assert reactions(t, m) == ["👎"]
        m2 = await t.send(t.msg(user=FRIEND, text="/cover", reply=ours))
        assert reactions(t, m2) == ["👎"] and len(thumbs_called(t)) == 1

    run(go())


def test_reset_of_an_unknown_pack_number_and_not_modified_is_success(tmp_path):
    t = packmeta_app(tmp_path)
    t.fake.thumb_noop_reset = True

    async def go():
        await t.h.start()
        await add(t, "a")
        m = await t.send(t.msg(user=FRIEND, text="/cover reset 9"))
        assert reactions(t, m) == ["👎"] and texts.NO_PACK.format(n=9) in dm_texts(t)
        n = await t.send(t.msg(user=FRIEND, text="/cover reset 1")); await t.drain()
        assert reactions(t, n) == ["👀", "👍"]                         # STICKERSET_NOT_MODIFIED = success

    run(go())


# ------------------------------------------------------------------------------ refusals (both outcomes)
def mixed_pack(t):
    async def go():
        await t.h.start()
        t.fake.files["Fan"] = tgs_bytes(5)
        await t.send(t.msg(user=RANDO, **t.sticker("an", animated=True)))
        await t.drain()
        return await add(t, "a")
    return go


def test_cover_accepted_on_a_mixed_pack_is_recorded(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        row = await mixed_pack(t)()
        await cover(t, row); await t.drain()
        assert len(thumbs_called(t)) == 1
        assert json.loads(t.store.db.execute("SELECT value FROM kv WHERE key='packmeta:cover_mixed_pack'")
                          .fetchone()[0])["result"] == "ok"
        assert any("static cover on a mixed pack: ok" in x for x in t.app.status_lines())

    run(go())


def test_cover_refused_on_a_mixed_pack_is_shown_once_never_retried_and_keeps_the_old_cover(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        row = await mixed_pack(t)()
        await cover(t, row); await t.drain()                              # accepted first
        first = t.store.db.execute("SELECT * FROM packmeta_cover").fetchone()
        t.fake.thumb_on_mixed = "refuse"
        other = await add(t, "b")
        m = await cover(t, other)
        await t.drain(advance=True)
        assert len(thumbs_called(t)) == 2                                  # ONE more attempt, no retry, no reset
        assert reactions(t, m) == ["👀", "👎"]
        assert texts.REFUSED.format(kind="STICKER_THUMB_PNG_NOPNG") in dm_texts(t)
        assert t.store.db.execute("SELECT sticker_id FROM packmeta_cover").fetchone()[0] == first["sticker_id"]
        v = json.loads(t.store.db.execute("SELECT value FROM kv WHERE key='packmeta:cover_mixed_pack'").fetchone()[0])
        assert v["result"] == "refused" and v["kind"] == "STICKER_THUMB_PNG_NOPNG"
        assert t.store.queue_size() == 0 and not [c for c in t.fake.calls if c[0] == "set_position"]
        assert any("mixed pack: refused [STICKER_THUMB_PNG_NOPNG]" in x for x in t.app.status_lines())
        # every later /cover is again exactly one attempt
        await cover(t, other); await t.drain(advance=True)
        assert len(thumbs_called(t)) == 3

    run(go())


def test_refusal_text_goes_to_dm_else_a_group_note_gone_after_60s_and_success_is_never_in_the_group(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        row = await mixed_pack(t)()
        t.fake.thumb_on_mixed = "refuse"
        t.fake.dm_closed.add(FRIEND)
        await cover(t, row); await t.drain()
        notes = [(k, v) for k, v in t.fake.live_messages(GROUP) if "Telegram refused" in v["text"]]
        assert len(notes) == 1 and not dm_texts(t)
        t.clock.advance(61)
        await t.app.sweep_autodelete()
        assert not [1 for k, v in t.fake.live_messages(GROUP) if "Telegram refused" in v["text"]]
        t.fake.thumb_on_mixed = "accept"
        before = len(t.fake.messages)
        await cover(t, row); await t.drain()
        assert len(thumbs_called(t)) == 2 and len(t.fake.messages) == before      # success text dropped, not posted

    run(go())


def test_flood_wait_on_the_cover_is_waited_out(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        t.fake.fail_next["set_thumbnail"] = [flood(1800)]
        m = await cover(t, row); await t.drain()
        assert reactions(t, m) == ["👀", "👍"] and len(t.fake.thumb_calls) == 1 and t.h.stats["flood_waits"] == 1

    run(go())


def test_transient_errors_give_up_with_a_thumbs_down_and_no_text_or_row(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        t.fake.thumb_always = TelegramNetworkError(M, "boom")
        m = await cover(t, row); await t.drain(advance=True, limit=500)
        assert reactions(t, m) == ["👀", "👎"] and not dm_texts(t)
        assert not t.store.db.execute("SELECT * FROM packmeta_cover").fetchall() and t.store.queue_size() == 0

    run(go())


def test_owner_who_never_started_keeps_the_job_queued_until_they_do(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        t.fake.owner_started = False
        m = await cover(t, row); await t.drain()
        assert t.store.queue_size() == 1 and reactions(t, m) == ["👀"]
        t.fake.owner_started = True
        await t.drain(advance=True)
        assert reactions(t, m) == ["👀", "👍"] and len(t.fake.thumb_calls) == 1

    run(go())


def test_sticker_removed_before_the_job_runs_says_gone(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await add(t, "b")
        m = await cover(t, row)
        await t.h.remove_row(row["id"], by="owner")
        await t.drain()
        assert reactions(t, m) == ["👀", "👎"] and texts.GONE in dm_texts(t)
        assert not t.fake.thumb_calls and not t.store.db.execute("SELECT * FROM packmeta_cover").fetchall()

    run(go())


def test_pack_vanished_on_telegram_says_gone(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row)
        del t.fake.sets[PACK]
        await t.drain()
        assert reactions(t, m) == ["👀", "👎"] and texts.GONE in dm_texts(t)

    run(go())


def test_unreadable_source_reports_and_sends_nothing(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row)
        (t.h.archive.root / row["archive"]).write_bytes(os.urandom(300))
        await t.drain()
        assert reactions(t, m) == ["👀", "👎"] and texts.UNREADABLE in dm_texts(t) and not t.fake.thumb_calls

    run(go())


def test_the_archive_is_used_and_a_download_happens_only_without_it(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        gets = lambda: len([1 for n, _ in t.bot.sent if n == "GetFile"])      # noqa: E731
        base = gets()
        await cover(t, row); await t.drain()
        assert gets() == base and len(thumbs_called(t)) == 1
        (t.h.archive.root / row["archive"]).unlink()
        t.fake.files[row["pack_file_id"]] = webp_bytes("green")
        await cover(t, row); await t.drain()
        assert gets() == base + 1 and len(thumbs_called(t)) == 2

    run(go())


def test_cover_stays_when_its_sticker_is_removed_and_status_says_so(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await add(t, "b")
        await cover(t, row); await t.drain()
        await t.h.remove_row(row["id"], by="owner")
        await t.drain()
        assert len(thumbs_called(t)) == 1                                  # nothing automatic
        lines = t.app.status_lines()
        assert any("1 custom covers, 0 titles refused" in x for x in lines)
        assert any("no longer active (/cover reset 1)" in x for x in lines)

    run(go())


def test_handler_and_status_make_no_telegram_call(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        base = len([1 for n, _ in t.bot.sent if n in ("SetStickerSetThumbnail", "GetFile", "GetStickerSet")])
        await cover(t, row)                                                # no drain
        t.app.status_lines()
        now = len([1 for n, _ in t.bot.sent if n in ("SetStickerSetThumbnail", "GetFile", "GetStickerSet")])
        assert now == base

    run(go())


def test_a_lost_reply_after_the_edit_resends_the_same_edit_and_writes_the_row_and_text_once(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row)
        t.fake.fail_after["set_thumbnail"] = [RuntimeError("crash after the edit")]   # applied, then the op dies
        await t.drain(advance=True)
        assert reactions(t, m) == ["👀", "👍"]
        assert len(t.fake.thumb_calls) == 2                                         # the idempotent setter ran twice
        assert t.store.db.execute("SELECT COUNT(*) FROM packmeta_cover").fetchone()[0] == 1
        assert len([x for x in dm_texts(t) if "changed" in x]) == 1

    run(go())


def test_refusal_on_a_static_only_pack_and_the_static_probe_line(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await cover(t, row); await t.drain()
        assert any("static cover on a static-only pack: ok" in x for x in t.app.status_lines())
        assert not any("mixed pack" in x for x in t.app.status_lines())
        t.fake.fail_next["set_thumbnail"] = [bad("STICKER_PNG_DIMENSIONS")]
        m = await cover(t, row); await t.drain(advance=True)
        assert len(thumbs_called(t)) == 2 and reactions(t, m) == ["👀", "👎"]          # one attempt, no retry
        assert texts.REFUSED.format(kind="STICKER_PNG_DIMENSIONS") in dm_texts(t)
        assert any("static-only pack: refused [STICKER_PNG_DIMENSIONS]" in x for x in t.app.status_lines())

    run(go())


def test_any_other_telegram_api_error_is_one_attempt_too(tmp_path):
    from aiogram.exceptions import TelegramUnauthorizedError
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        t.fake.fail_next["set_thumbnail"] = [TelegramUnauthorizedError(M, "Unauthorized")]
        m = await cover(t, row); await t.drain(advance=True)
        assert len(thumbs_called(t)) == 1 and reactions(t, m) == ["👀", "👎"]
        assert texts.REFUSED.format(kind="other") in dm_texts(t)

    run(go())


def test_a_source_that_cannot_be_downloaded_says_unreadable_without_retries(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        row = await add(t, "a")
        m = await cover(t, row)
        (t.h.archive.root / row["archive"]).unlink()
        t.fake.files.pop(row["pack_file_id"], None)                     # an imported row not yet backfilled
        await t.drain(advance=True)
        assert reactions(t, m) == ["👀", "👎"] and texts.UNREADABLE in dm_texts(t) and not t.fake.thumb_calls

    run(go())


def test_title_and_cover_edits_that_change_file_ids_do_not_break_anything(tmp_path):
    t = packmeta_app(tmp_path)
    t.fake.edits_change_ids = True

    async def go():
        await t.h.start()
        row = await add(t, "a")
        await t.app.run_task_once("packmeta_titles"); await t.drain()
        await cover(t, row); await t.drain()
        assert t.fake.sets[PACK]["stickers"][0].file_id.endswith("ee")           # both edits changed the id
        assert len(t.fake.thumb_calls) == 1 and t.fake.sets[PACK]["title"].endswith("Nov 2023")
        again = await cover(t, t.app.catalog.by_uid("a"), from_pack=True)        # still resolves by uid
        await t.drain()
        assert len(t.fake.thumb_calls) == 2 and t.app.catalog.by_uid("a")["status"] == "active"

    run(go())
