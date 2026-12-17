"""Filing from more than one group, and /steal on an album."""
from helpers import FRIEND, GROUP, OWNER, RANDO, H, photo, run, sticker
from stickerbot.features import veto

SECOND = -200
PACK = "stickies_1_by_hooverbot"


def count(t):
    return len(t.fake.sets[PACK]["stickers"]) if PACK in t.fake.sets else 0


def test_second_group_is_filed_only_after_bind_and_gets_its_own_undo_panel(tmp_path):
    t = H(tmp_path, features=[("veto", veto.setup)])

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, chat=SECOND, **sticker("before")))
        await t.drain()
        assert count(t) == 0
        await t.send(t.msg(user=RANDO, chat=SECOND, text="/bind"))           # not the owner: ignored
        assert SECOND not in t.app.groups()
        await t.send(t.msg(user=OWNER, chat=SECOND, text="/bind"))
        assert t.app.groups() == {GROUP, SECOND} and t.app.group_id() == GROUP
        await t.send(t.msg(user=RANDO, chat=SECOND, **sticker("after")))
        await t.drain()
        assert count(t) == 1
        panels = [m for n, m in t.bot.sent if n == "SendMessage" and m.reply_markup is not None]
        assert [m.chat_id for m in panels] == [SECOND]
        await t.send(t.msg(user=OWNER, chat=SECOND, text="/unbind"))
        await t.send(t.msg(user=RANDO, chat=SECOND, **sticker("later")))
        await t.drain()
        assert count(t) == 1

    run(go())


def album_item(t, i, user=RANDO, chat=GROUP):
    t.fake.files[f"A{i}"] = jpg(i)
    return t.msg(user=user, chat=chat, media_group_id="alb1", **photo(f"A{i}", f"al{i}"))


def jpg(i):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (300, 200), (i * 60 % 255, 40, 200 - i * 30)).save(buf, "JPEG")
    return buf.getvalue()


def test_steal_on_one_album_photo_takes_the_whole_album(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        items = [await t.send(album_item(t, i)) for i in (1, 2, 3)]
        assert count(t) == 0                                   # photos in a group are never filed by themselves
        await t.send(t.msg(user=FRIEND, text="/steal", reply=items[1]))
        await t.drain()
        assert count(t) == 3
        assert any("Album" in x and "3 added" in x for x in t.bot.texts())
        await t.send(t.msg(user=FRIEND, text="/steal", reply=items[0]))
        await t.drain()
        assert count(t) == 3          # nothing added twice (in a group "already got it" is a reaction, not a message)

    run(go())


def test_album_posted_before_tracking_takes_the_one_and_says_so(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        old = album_item(t, 4)                                  # never delivered to the bot
        await t.send(t.msg(user=FRIEND, text="/steal", reply=old))
        await t.drain()
        assert count(t) == 1 and any("only saw one item" in x for x in t.bot.texts())

    run(go())


def test_strangers_dm_albums_are_not_recorded(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(album_item(t, 5, user=RANDO, chat=RANDO))
        assert t.store.album(RANDO, "alb1") == []

    run(go())


def test_unbinding_a_group_forgets_its_people_and_being_removed_drops_it(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OWNER, chat=SECOND, text="/bind"))
        await t.send(t.msg(user=RANDO, chat=SECOND, text="hi"))
        assert t.app.role_of(RANDO) == "member"
        await t.send(t.msg(user=OWNER, chat=SECOND, text="/unbind"))
        assert t.app.role_of(RANDO) == "anyone"
        await t.dm(RANDO, "")
        await t.send(t.msg(user=RANDO, chat=RANDO, **sticker("dmx")))
        await t.drain()
        assert count(t) == 0
        await t.send(t.msg(user=OWNER, chat=SECOND, text="/bind"))
        from helpers import my_chat_member
        await t.feed(my_chat_member=my_chat_member(SECOND, "kicked"))
        assert t.app.groups() == {GROUP}

    run(go())


def test_album_adds_get_undo_buttons_and_an_acknowledgement(tmp_path):
    t = H(tmp_path, features=[("veto", veto.setup)])

    async def go():
        await t.h.start()
        items = [await t.send(album_item(t, i)) for i in (1, 2)]
        cmd = await t.send(t.msg(user=FRIEND, text="/steal", reply=items[0]))
        await t.drain()
        rows = t.store.db.execute("SELECT message_id FROM veto_offers").fetchall()
        assert [r["message_id"] for r in rows] == [cmd["message_id"]] * 2
        assert any(n == "SetMessageReaction" and m.reaction and m.reaction[0].emoji == "👀" for n, m in t.bot.sent)

    run(go())


def test_waiting_behind_slow_jobs_does_not_cost_a_sticker_its_undo_button(tmp_path):
    t = H(tmp_path, features=[("veto", veto.setup)])

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, ts=int(t.clock.now()), **sticker("waits")))
        t.clock.advance(900)                      # the queue was busy for 15 minutes
        await t.drain()
        assert t.store.db.execute("SELECT COUNT(*) FROM veto_offers").fetchone()[0] == 1

    run(go())
