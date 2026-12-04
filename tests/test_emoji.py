"""/emoji: dispatcher-level tests with the shared harness (real Dispatcher, fake Telegram, real converters)."""
import hashlib
import subprocess

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import InputSticker

import helpers as hp
from fakebot import M, bad
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, png_bytes, run, tgs_bytes
from stickerbot.features import emoji as E
from stickerbot.features.emoji import convert

PACK1 = "emoji_1_by_hooverbot"
PACK2 = "emoji_2_by_hooverbot"


def make(tmp_path, **cfg):
    return H(tmp_path, features=["emoji"], **cfg)


def webm_bytes(tmp_path):
    out = tmp_path / "v.webm"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "color=c=blue@0.5:s=320x240:r=30:d=1,format=yuva420p", "-c:v", "libvpx-vp9",
                    "-pix_fmt", "yuva420p", "-b:v", "150k", str(out)], check=True)
    return out.read_bytes()


async def have(t, uid="a", data=None, video=False, animated=False, emoji="😂"):
    """Hoover one sticker into the main pack as RANDO; return the group message that carries it."""
    t.fake.files["F" + uid] = data or png_bytes("red", (200, 100))
    m = await t.send(t.msg(user=RANDO, **hp.sticker(uid, video=video, animated=animated, emoji=emoji)))
    await t.drain(advance=True)
    return m


async def emoji_cmd(t, target, user=FRIEND, chat=GROUP, text="/emoji"):
    return await t.send(t.msg(user=user, chat=chat, text=text, reply=target))


def texts(t, chat):
    return [x for c, x in t.fake.messages if c == chat]


def gtexts(t):
    """Group messages about emoji (the main stream announces its own packs too)."""
    return [x for x in texts(t, GROUP) if "addstickers" not in x]


def reacts(t, mid):
    return [e for c, m, e in t.fake.reactions if m == mid]


def row_of(t, uid):
    return t.app.catalog.by_uid(uid)


def emoji_stickers(t, pack=PACK1):
    return t.fake.sets[pack]["stickers"]


def expected_key(data):
    return ("bytes", hashlib.sha256(data).hexdigest())


# --------------------------------------------------------------------------- the happy path
def test_static_emoji_in_the_group_quiet_and_exact(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        cmd = await emoji_cmd(t, m)
        assert reacts(t, cmd["message_id"]) == ["👀"]                     # accepted, nothing else yet
        assert t.store.db.execute("SELECT COUNT(*) n FROM jobs WHERE op='emoji_copy'").fetchone()["n"] == 1
        await t.drain(advance=True)
        return cmd

    cmd = run(go())
    assert reacts(t, cmd["message_id"]) == ["👀", "👍"]
    st = emoji_stickers(t)
    assert len(st) == 1 and t.fake.sets[PACK1]["sticker_type"] == "custom_emoji"
    assert t.fake.sets[PACK1]["title"] == "Stickies Emoji 1"
    src = t.app.catalog.archive_path(row_of(t, "a")).read_bytes()
    assert st[0].key == expected_key(convert.to_emoji_static(src)) and st[0].format == "static"
    assert st[0].emoji == "😂" and st[0].keywords                             # emoji list and keywords carried over
    cp = t.app.catalog.copies(row_of(t, "a")["id"], "emoji")
    assert len(cp) == 1 and cp[0]["pack_name"] == PACK1
    link = "https://t.me/addemoji/" + PACK1
    assert texts(t, FRIEND) == [E.T_ADDED.format(link=link)]                 # the requester's DM
    assert gtexts(t) == [E.T_NEW_PACK.format(link=link)]               # one pack link, silent
    assert "Premium" in gtexts(t)[0]


def test_second_emoji_goes_in_the_same_pack_without_another_group_message(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        await emoji_cmd(t, ma)
        await t.drain(advance=True)
        await emoji_cmd(t, mb)
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 2
    assert len(gtexts(t)) == 1 and len(texts(t, FRIEND)) == 2


def test_dm_use_replies_in_the_chat_and_works_for_the_owner(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await have(t, "a")
        card = t.msg(user=RANDO, chat=OWNER, **hp.sticker("a"))
        await emoji_cmd(t, card, user=OWNER, chat=OWNER)
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 1
    assert texts(t, OWNER)[0].startswith("Emoji added")


def test_video_sticker_becomes_a_100x100_vp9_emoji(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "v", webm_bytes(tmp_path), video=True)
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    st = emoji_stickers(t)
    assert len(st) == 1 and st[0].format == "video" and st[0].is_video


def test_animated_sticker_accepted_unchanged_when_telegram_takes_it(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "g", tgs_bytes(), animated=True)
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    st = emoji_stickers(t)
    assert len(st) == 1 and st[0].format == "animated"
    assert st[0].key == expected_key(t.app.catalog.archive_path(row_of(t, "g")).read_bytes())   # not rendered
    assert t.store.get("emoji:tgs") == "ok"
    assert any("animated ok" in x for x in t.app.status_lines())


# --------------------------------------------------------------------------- roles and usage
def test_only_trusted_and_owner_may_use_it_everyone_else_is_ignored(tmp_path):
    t = make(tmp_path, trust_members=False)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await t.send(t.msg(user=OTHER, text="hello"))                     # OTHER is a member, not trusted
        for who, chat in ((OTHER, GROUP), (999, GROUP), (999, 999), (OTHER, OTHER), (RANDO, GROUP)):
            await emoji_cmd(t, m, user=who, chat=chat)
        await t.drain(advance=True)
        assert t.store.db.execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"] == 0
        assert not t.fake.sets.get(PACK1)
        assert not [x for c, x in t.fake.messages if c in (OTHER, 999, RANDO)]

    run(go())


def test_the_command_is_registered_for_trusted_and_listed_in_help(tmp_path):
    t = make(tmp_path)
    spec = t.app.commands["emoji"]
    assert spec.role == "trusted" and "Premium" in spec.desc
    assert "/emoji" in t.app.help_text("trusted") and "/emoji" not in t.app.help_text("member")


def test_usage_hint_for_no_reply_bad_args_and_non_sticker_replies(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, None)
        await emoji_cmd(t, m, text="/emoji please")
        await emoji_cmd(t, m, text="/emoji remove now")
        await emoji_cmd(t, t.msg(user=RANDO, text="just text"))
        await emoji_cmd(t, t.msg(user=RANDO, **hp.photo()))
        await t.drain(advance=True)

    run(go())
    assert texts(t, FRIEND) == [E.T_USAGE] * 5
    assert "Premium" in E.T_USAGE and not t.fake.sets.get(PACK1)


def test_usage_lists_the_emoji_packs_once_they_exist(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        await t.drain(advance=True)
        await emoji_cmd(t, None)

    run(go())
    assert texts(t, FRIEND)[-1].endswith(f"Emoji packs:\nhttps://t.me/addemoji/{PACK1} (1)")


def test_unknown_sticker_makes_no_job(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        stranger = t.msg(user=RANDO, **hp.sticker("zzz"))
        await emoji_cmd(t, stranger)
        await t.drain(advance=True)

    run(go())
    assert texts(t, FRIEND) == [E.T_UNKNOWN]
    assert t.store.db.execute("SELECT COUNT(*) n FROM jobs").fetchone()["n"] == 0


def test_a_request_for_an_already_queued_sticker_is_one_job(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        c1 = await emoji_cmd(t, m)
        c2 = await emoji_cmd(t, m)
        assert reacts(t, c2["message_id"]) == ["👌"]
        assert t.store.db.execute("SELECT COUNT(*) n FROM jobs WHERE op='emoji_copy'").fetchone()["n"] == 1
        await t.drain(advance=True)
        return c1

    run(go())
    assert len(emoji_stickers(t)) == 1


def test_a_sticker_that_already_is_an_emoji_gets_the_link_and_no_new_call(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        await t.drain(advance=True)
        n = len(t.fake.calls)
        c = await emoji_cmd(t, m)
        await t.drain(advance=True)
        assert len(t.fake.calls) == n
        return c

    c = run(go())
    assert texts(t, FRIEND)[-1] == E.T_ALREADY.format(link="https://t.me/addemoji/" + PACK1)
    assert reacts(t, c["message_id"]) == ["👍"]


def test_a_sent_copy_of_the_sticker_resolves_through_its_alias(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        await t.drain(advance=True)
        # somebody posts the sticker under another uid that the catalogue learned as an alias
        t.app.store.link_uids(row_of(t, "a")["id"], aliases=["alias1"])
        await emoji_cmd(t, t.msg(user=RANDO, **hp.sticker("alias1")))

    run(go())
    assert texts(t, FRIEND)[-1].startswith("Already an emoji")


def test_identical_twins_share_one_emoji_through_dup_of(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma = await have(t, "a")
        await have(t, "b", png_bytes("blue"))
        a, b = row_of(t, "a"), row_of(t, "b")
        t.app.catalog.update(b["id"], dup_of=a["id"])
        await emoji_cmd(t, t.msg(user=RANDO, **hp.sticker("b")))
        await t.drain(advance=True)
        return a, b, ma

    a, b, _ = run(go())
    assert t.app.catalog.copies(a["id"], "emoji") and not t.app.catalog.copies(b["id"], "emoji")


# --------------------------------------------------------------------------- remove
def test_remove_drops_the_copy_at_once_and_deletes_it_later_keeping_a_last_sticker(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        await emoji_cmd(t, ma)
        await t.drain(advance=True)
        c = await emoji_cmd(t, ma, text="/emoji remove")
        assert not t.app.catalog.copies(row_of(t, "a")["id"], "emoji")      # gone at once
        assert texts(t, FRIEND)[-1] == E.T_LAST                              # the pack's only emoji
        await t.bg()
        assert len(emoji_stickers(t)) == 1                                   # never deletes the last one
        await emoji_cmd(t, mb)
        await t.drain(advance=True)
        await t.bg()
        return c

    c = run(go())
    assert reacts(t, c["message_id"]) == ["👍"]
    st = emoji_stickers(t)
    assert len(st) == 1 and st[0].key == expected_key(
        convert.to_emoji_static(t.app.catalog.archive_path(row_of(t, "b")).read_bytes()))   # a's emoji deleted after b was added


def test_remove_with_two_emoji_in_the_pack_has_no_last_warning_and_deletes(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        for m in (ma, mb):
            await emoji_cmd(t, m)
            await t.drain(advance=True)
        await emoji_cmd(t, ma, text="/emoji remove")
        await t.bg()

    run(go())
    assert E.T_LAST not in texts(t, FRIEND) and len(emoji_stickers(t)) == 1


def test_remove_without_a_copy_says_so(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m, text="/emoji remove")

    run(go())
    assert texts(t, FRIEND) == [E.T_NO_COPY]


def test_a_removed_sticker_gets_no_emoji_and_removing_it_drops_its_emoji_copy(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        await emoji_cmd(t, ma)
        await emoji_cmd(t, mb)
        await t.drain(advance=True)
        await t.h.remove_row(row_of(t, "a")["id"], by="owner", reason="manual")
        assert not t.app.catalog.copies(row_of(t, "a")["id"], "emoji")       # the cascade is the foundation's
        await emoji_cmd(t, ma)
        await t.bg()

    run(go())
    assert texts(t, FRIEND)[-1] == E.T_REMOVED
    assert len(emoji_stickers(t)) == 1


# --------------------------------------------------------------------------- failure and abuse
def test_removed_while_queued_adds_nothing_and_clears_the_eyes(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        cmd = await emoji_cmd(t, m)
        t.app.catalog.update(row_of(t, "a")["id"], status="removed")
        await t.drain(advance=True)
        return cmd

    cmd = run(go())
    assert not t.fake.sets.get(PACK1) and not texts(t, FRIEND)
    cleared = [m for n, m in t.bot.sent if n == "SetMessageReaction" and m.message_id == cmd["message_id"] and not m.reaction]
    assert reacts(t, cmd["message_id"]) == ["👀", None] and len(cleared) == 1       # the 👀 was cleared (empty reaction list, recorded as None)


def test_removed_during_the_add_unlinks_the_orphan_instead_of_recording_it(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        await emoji_cmd(t, mb)
        await t.drain(advance=True)
        real = t.h.add_to_kind

        async def racing(kind, inp, key):
            added = await real(kind, inp, key)
            t.app.catalog.update(row_of(t, "a")["id"], status="removed")
            return added
        t.h.add_to_kind = racing
        await emoji_cmd(t, ma)
        await t.drain(advance=True)
        await t.bg()

    run(go())
    assert not t.app.catalog.copies(row_of(t, "a")["id"], "emoji")
    assert len(emoji_stickers(t)) == 1                                        # the orphan was unlinked


def test_unconvertible_source_fails_with_the_convert_text_and_adds_nothing(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        t.app.catalog.archive_path(row_of(t, "a")).write_bytes(b"not an image")
        c = await emoji_cmd(t, m)
        await t.drain(advance=True)
        return c

    c = run(go())
    assert reacts(t, c["message_id"])[-1] == "👎" and texts(t, FRIEND) == [E.T_CONVERT]
    assert not t.fake.sets.get(PACK1)


def test_an_oversized_result_is_never_sent_to_telegram(tmp_path, monkeypatch):
    t = make(tmp_path)

    async def huge(fmt, data):
        return b"0" * (convert.CAPS[fmt] + 1)
    monkeypatch.setattr(convert, "convert", huge)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    assert texts(t, FRIEND) == [E.T_CONVERT] and not t.fake.sets.get(PACK1)


def test_static_refused_by_telegram_alerts_the_owner_leaves_no_pack_and_recovers(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        t.fake.fail_next["create"] = [bad("STICKER_PNG_DIMENSIONS")]
        c = await emoji_cmd(t, ma)
        await t.drain(advance=True)
        assert reacts(t, c["message_id"])[-1] == "👎" and texts(t, FRIEND) == [E.T_REFUSED]
        assert any("Emoji refused" in x for x in texts(t, OWNER))
        assert not t.fake.sets.get(PACK1) and not t.store.kind_packs("emoji")
        assert not t.app.catalog.copies(row_of(t, "a")["id"])               # nothing recorded
        await emoji_cmd(t, mb)                                               # a later try works
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 1


def test_animated_refused_is_an_expected_outcome_without_an_alert(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "g", tgs_bytes(), animated=True)
        t.fake.fail_next["create"] = [bad("STICKER_TGS_NOT_ALLOWED")]
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    assert texts(t, FRIEND) == [E.T_TGS] and t.store.get("emoji:tgs") == "refused"
    assert not any("Emoji refused" in x for x in texts(t, OWNER))
    assert not t.store.kind_packs("emoji")


def test_an_emoji_error_retries_with_the_default_emoji(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a", emoji="😂")
        t.fake.fail_next["create"] = [bad("STICKER_EMOJI_INVALID")]
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 1 and emoji_stickers(t)[0].emoji == t.cfg.default_emoji


def test_a_keyword_refusal_retries_without_keywords(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        t.fake.fail_next["create"] = [bad("something odd about the keywords")]
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    st = emoji_stickers(t)
    assert len(st) == 1 and st[0].keywords == []


def test_the_owner_never_pressed_start_keeps_the_job_and_stays_silent(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        t.fake.owner_started = False
        await emoji_cmd(t, m)
        await t.drain()
        assert t.store.db.execute("SELECT COUNT(*) n FROM jobs WHERE op='emoji_copy'").fetchone()["n"] == 1
        assert not texts(t, FRIEND)
        t.fake.owner_started = True
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 1


def test_lost_reply_never_adds_twice(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        ma, mb = await have(t, "a"), await have(t, "b", png_bytes("blue"))
        await emoji_cmd(t, ma)
        await t.drain(advance=True)
        t.fake.fail_after["add"] = [TelegramNetworkError(M, "reset")]
        await emoji_cmd(t, mb)
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 2
    assert len(t.app.catalog.copies(row_of(t, "b")["id"], "emoji")) == 1


def test_a_retry_after_the_add_does_not_add_again(tmp_path):
    """The add is recorded in the job state before the catalogue row: a crash in between only repeats the row."""
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        real = t.app.catalog.add_copy
        boom = {"n": 0}

        def flaky(*a, **kw):
            boom["n"] += 1
            if boom["n"] == 1:
                raise RuntimeError("crash between the add and the row")
            return real(*a, **kw)
        t.app.catalog.add_copy = flaky
        await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t)) == 1 and t.app.catalog.copies(row_of(t, "a")["id"], "emoji")


def test_a_full_pack_rolls_over_and_the_second_pack_link_is_announced(tmp_path):
    t = make(tmp_path)
    t.fake.custom_limit = 2

    async def go():
        await t.h.start()
        msgs = [await have(t, u, png_bytes(c)) for u, c in (("a", "red"), ("b", "blue"), ("c", "green"))]
        for m in msgs:
            await emoji_cmd(t, m)
            await t.drain(advance=True)

    run(go())
    assert len(emoji_stickers(t, PACK1)) == 2 and len(emoji_stickers(t, PACK2)) == 1
    assert [x.split("\n")[0] for x in gtexts(t)] == [
        "New emoji pack: https://t.me/addemoji/" + PACK1, "New emoji pack: https://t.me/addemoji/" + PACK2]


def test_requester_without_a_dm_gets_a_silent_self_deleting_note_in_the_group(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        t.app.catalog.archive_path(row_of(t, "a")).write_bytes(b"junk")
        t.fake.dm_closed.add(FRIEND)
        await emoji_cmd(t, m)
        await t.drain(advance=True)

    run(go())
    assert E.T_CONVERT in gtexts(t)
    assert t.store.db.execute("SELECT COUNT(*) n FROM autodelete").fetchone()["n"] >= 1


def test_the_group_gets_no_text_for_an_accepted_emoji_when_the_dm_is_closed(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        await t.drain(advance=True)
        t.fake.dm_closed.add(FRIEND)
        mb = await have(t, "b", png_bytes("blue"))
        await emoji_cmd(t, mb)
        await t.drain(advance=True)

    run(go())
    assert len(gtexts(t)) == 1                                          # only the one pack link


def test_pack_link_goes_to_the_owner_when_no_group_is_bound(tmp_path):
    t = make(tmp_path, group=None)

    async def go():
        await t.h.start()
        t.fake.files["Fa"] = png_bytes()
        card = t.msg(user=OWNER, chat=OWNER, **hp.sticker("a"))
        await t.send(card)
        await t.drain(advance=True)
        await emoji_cmd(t, card, user=OWNER, chat=OWNER)
        await t.drain(advance=True)

    run(go())
    assert any(x.startswith("New emoji pack") for x in texts(t, OWNER))


# --------------------------------------------------------------------------- settings and loading
def test_pack_title_setting_and_truncation(tmp_path):
    t = make(tmp_path, environ={"EMOJI_PACK_TITLE": "Faves"})
    assert t.h.kinds["emoji"].title(7) == "Faves 7"
    (tmp_path / "x").mkdir()
    t2 = make(tmp_path / "x", environ={"EMOJI_PACK_TITLE": "x" * 100})
    title = t2.h.kinds["emoji"].title(12)
    assert len(title) == 64 and title.endswith(" 12")


def test_disabled_feature_registers_nothing(tmp_path):
    t = H(tmp_path, features=["emoji"], features_disabled={"emoji"})
    assert "emoji" not in t.app.commands and "emoji" not in t.h.kinds and OP not in t.h.ops


OP = "emoji_copy"


def test_registry_is_namespaced_and_clean(tmp_path):
    t = make(tmp_path)
    assert t.app.features["loaded"] == ["emoji"] and t.h.op_owner[OP] == "emoji"
    assert t.h.kinds["emoji"].cap == 200 and t.h.kinds["emoji"].sticker_type == "custom_emoji"


def test_no_pack_is_ever_deleted_and_no_token_in_logs(tmp_path, caplog):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        m = await have(t, "a")
        await emoji_cmd(t, m)
        await t.drain(advance=True)
        await emoji_cmd(t, m, text="/emoji remove")
        await t.bg()

    run(go())
    assert not t.fake.delete_set_calls
    assert hp.TOKEN.split(":")[1] not in caplog.text
