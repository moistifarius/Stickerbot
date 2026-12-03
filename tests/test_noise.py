"""The noise rule: the group stays quiet."""
import helpers as hp
from helpers import FRIEND, GROUP, OWNER, RANDO, H, run
from fakebot import bad


def group_texts(t):
    return [x for x in t.fake.live_messages(GROUP)]


def test_owner_commands_typed_in_the_group_answer_in_the_owners_dm(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        m = await t.send(t.msg(user=OWNER, text="/status"))
        assert (GROUP, m["message_id"], "👍") in t.fake.reactions       # acknowledged by a reaction
        await t.send(t.msg(user=OWNER, text="/undo"))

    run(go())
    assert group_texts(t) == []                                       # nothing posted in the group
    dm = [m for m in t.fake.messages if m[0] == OWNER]
    assert any("Status" in m[1] for m in dm) and any("Nothing to undo" in m[1] for m in dm)


def test_owner_who_never_started_the_bot_gets_a_silent_self_deleting_reply(tmp_path):
    t = H(tmp_path)
    t.fake.dm_closed.add(OWNER)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OWNER, text="/undo"))
        live = group_texts(t)
        assert len(live) == 1 and live[0][1]["kw"]["reply_to"] is not None
        t.clock.advance(61)
        assert await t.app.sweep_autodelete() == 1

    run(go())
    assert group_texts(t) == []


def test_command_whose_output_is_text_gets_a_silent_reply_others_a_reaction(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        await t.send(t.msg(user=RANDO, text="/packs"))                # output IS text
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("a"))))   # already got it

    run(go())
    sent = [m for n, m in t.bot.sent if n == "SendMessage" and m.chat_id == GROUP]
    packs = [m for m in sent if "Packs" in m.text]
    assert len(packs) == 1 and packs[0].disable_notification is True
    assert [m for m in sent if "Already got" in m.text] == []         # a reaction instead of text
    assert "👌" not in t.bot.reacts() and "👍" in t.bot.reacts()


def test_failure_explanation_goes_to_the_users_dm_else_autodeletes(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("seed")))
        await t.drain()
        t.fake.fail_next["add"] = [bad("SOMETHING_WEIRD")]
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("b"))))
        await t.drain()
        dm = [m for m in t.fake.messages if m[0] == FRIEND and "Couldn't add" in m[1]]
        assert len(dm) == 1 and "SOMETHING_WEIRD" in dm[0][1]
        assert group_texts(t) == [] or all("Couldn't" not in v["text"] for _, v in group_texts(t))
        # a user who never started the bot: silent reply in the group that deletes itself after 60 s
        t.fake.dm_closed.add(FRIEND)
        t.fake.fail_next["add"] = [bad("SOMETHING_WEIRD")]
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("c"))))
        await t.drain()
        notes = [(k, v) for k, v in group_texts(t) if "Couldn't add" in v["text"]]
        assert len(notes) == 1 and notes[0][1]["kw"]["silent"] is True
        t.clock.advance(59)
        await t.app.sweep_autodelete()
        assert len([1 for _, v in group_texts(t) if "Couldn't add" in v["text"]]) == 1
        t.clock.advance(2)
        await t.app.sweep_autodelete()
        assert [1 for _, v in group_texts(t) if "Couldn't add" in v["text"]] == []

    run(go())


def test_group_hoovering_is_reactions_only_plus_new_pack_link(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        m = await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.send(t.msg(user=RANDO, **t.sticker("a", )))               # a duplicate: no reaction in groups
        await t.drain()
        return m

    m = run(go())
    texts = [v["text"] for _, v in group_texts(t)]
    assert len(texts) == 1 and "New pack created" in texts[0]          # the one allowed message
    assert next(v for _, v in group_texts(t))["kw"]["silent"] is True
    assert t.fake.reactions == [(GROUP, m["message_id"], "👍")]
