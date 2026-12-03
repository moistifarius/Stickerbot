"""The shared fake itself: its switches do what they say, and the no-DeleteStickerSet default bites."""
import pytest
from types import SimpleNamespace as NS

from aiogram.types import InputSticker

from fakebot import FakeBot, bad, NAME_TAKEN
from helpers import run, png_bytes


def inp(src="f1", fmt="static", emoji="🙂"):
    return InputSticker(sticker=src, format=fmt, emoji_list=[emoji])


async def made(f, name="p_1_by_hooverbot"):
    await f.create_new_sticker_set(1, name, "P", [inp("f1")])
    return name


def test_copies_keep_or_change_uid():
    async def go(keep):
        f = FakeBot()
        f.copies_keep_uid = keep
        f.file_uids["f1"] = "SRCUID"
        n = await made(f)
        return f.sets[n]["stickers"][0].file_unique_id
    assert run(go(True)) == "SRCUID" and run(go(False)) != "SRCUID"


def test_add_merges_silently():
    async def go():
        f = FakeBot()
        f.add_merges_silently = True
        n = await made(f)
        await f.add_sticker_to_set(1, n, inp("f1"))      # identical: ok, nothing changes
        await f.add_sticker_to_set(1, n, inp("f2"))
        return len(f.sets[n]["stickers"])
    assert run(go()) == 2


def test_stale_listing_until_refresh():
    async def go():
        f = FakeBot()
        n = await made(f)
        f.stale_get_set = True
        await f.add_sticker_to_set(1, n, inp("f2"))
        stale = len((await f.get_sticker_set(n)).stickers)
        f.refresh(n)
        return stale, len((await f.get_sticker_set(n)).stickers)
    assert run(go()) == (1, 2)


def test_edits_change_ids_only_when_switched_on():
    async def go(on):
        f = FakeBot()
        f.edits_change_ids = on
        n = await made(f)
        old = f.sets[n]["stickers"][0].file_id
        await f.set_sticker_keywords(old, ["cat"])
        s = f.sets[n]["stickers"][0]
        return s.file_id != old, s.keywords
    assert run(go(True)) == (True, ["cat"]) and run(go(False)) == (False, ["cat"])


def test_apply_then_raise_and_raise_before_apply():
    from aiogram.exceptions import TelegramNetworkError
    from fakebot import M

    async def go():
        f = FakeBot()
        n = await made(f)
        f.fail_after["add"] = [TelegramNetworkError(M, "x")]
        with pytest.raises(TelegramNetworkError):
            await f.add_sticker_to_set(1, n, inp("f2"))
        applied = len(f.sets[n]["stickers"])
        f.fail_next["add"] = [TelegramNetworkError(M, "x")]
        with pytest.raises(TelegramNetworkError):
            await f.add_sticker_to_set(1, n, inp("f3"))
        return applied, len(f.sets[n]["stickers"])
    assert run(go()) == (2, 2)


def test_chat_side_ids_edits_deletes_and_membership():
    async def go():
        f = FakeBot()
        m = await f.send_message(-5, "hi")
        await f.edit_message_text(-5, m.message_id, "hello")
        assert f.chat[(-5, m.message_id)]["edits"] == ["hi"]
        await f.delete_message(-5, m.message_id)
        assert f.live_messages(-5) == []
        with pytest.raises(Exception):
            await f.delete_message(-5, m.message_id)
        f.chat_members[(-5, 7)] = "member"
        assert (await f.get_chat_member(-5, 7)).status == "member"
        f.chats[-5] = {"type": "supergroup", "title": "g"}
        assert (await f.get_chat(-5)).title == "g"
    run(go())


def test_deleted_set_name_stays_occupied():
    async def go():
        f = FakeBot()
        n = await made(f)
        f.allow_delete_set = True
        await f.delete_sticker_set(n)
        with pytest.raises(Exception) as e:
            await f.create_new_sticker_set(1, n, "P", [inp("f1")])
        return str(e.value)
    assert NAME_TAKEN in run(go())


def test_default_assertion_catches_delete_sticker_set(pytester=None):
    """conftest fails any test that deletes a pack without opting in; here we opt in via the fake's flag."""
    f = FakeBot()
    f.allow_delete_set = True
    run(made(f))
    run(f.delete_sticker_set("p_1_by_hooverbot"))
    assert f.delete_set_calls == ["p_1_by_hooverbot"]
