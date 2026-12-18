"""Plain-words requests. The model is a fake: these tests cover what the bot does with its choice."""
from types import SimpleNamespace as NS

from helpers import FRIEND, GROUP, OWNER, RANDO, H, photo, run, sticker
from stickerbot.features import talk
from test_groups_albums import count, jpg


class Model:
    """Stands in for the Anthropic client: `next` is the reply, `calls` what was sent."""

    def __init__(self):
        self.calls, self.next = [], self.say("hi")
        self.beta = NS(messages=NS(create=self.create))

    @staticmethod
    def say(text):
        return NS(stop_reason="end_turn", content=[NS(type="text", text=text)])

    @staticmethod
    def tool(name, **args):
        return NS(stop_reason="tool_use", content=[NS(type="text", text="sure!"),
                                                   NS(type="tool_use", name=name, input=args)])

    async def create(self, **kw):
        self.calls.append(kw)
        return self.next

    async def close(self):
        pass

    def offered(self):
        return {t["name"] for t in self.calls[-1].get("tools", [])}


def make(tmp_path, **env):
    t = H(tmp_path, features=[("talk", talk.setup)], environ={"ANTHROPIC_API_KEY": "sk-ant-test-key", **env})
    model = Model()
    t.app.services["talk"].client = model
    return t, model


def post(t, i, user=FRIEND, chat=GROUP):
    t.fake.files[f"A{i}"] = jpg(i)
    return t.msg(user=user, chat=chat, **photo(f"A{i}", f"al{i}"))


def recent(who="sender", count_=0, minutes=15):
    return Model.tool("sticker_recent_media", whose=who, minutes=minutes, count=count_, captions=False, background="default")


def ask(t, user=FRIEND, chat=GROUP, words="@hooverbot make those stickers", **kw):
    return t.send(t.msg(user=user, chat=chat, text=words, **kw))


def said(t):
    return [m.text for n, m in t.bot.sent if n == "SendMessage"]


def test_off_without_a_key(tmp_path):
    t = H(tmp_path, features=[("talk", talk.setup)], environ={})
    assert "talk" not in t.app.services


def test_only_answers_when_addressed(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, text="make those stickers"))          # not addressed
        await ask(t, chat=-999)                                               # unbound group
        await t.dm(RANDO, "hello")                                            # stranger in DM
        await ask(t, words="@hooverbotx hello")
        assert model.calls == []
        await ask(t, words="yo @HooverBot what's up")
        await t.dm(OWNER, "hello")
        assert len(model.calls) == 2 and said(t)[-2:] == ["hi", "hi"]

    run(go())


def test_just_sent_photos_become_stickers_only_the_senders(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        for i, who in ((1, FRIEND), (2, RANDO), (3, FRIEND)):
            await t.send(post(t, i, user=who))
        model.next = recent()
        await ask(t)
        await t.drain()
        assert count(t) == 2
        assert model.offered() >= {"sticker_recent_media", "sticker_replied_media", "run_command"}
        assert "sure!" not in said(t)                      # the reaction and summary speak for the action
        model.next = recent("anyone")
        await ask(t)
        await t.drain()
        assert count(t) == 3

    run(go())


def test_count_takes_the_newest_and_old_ones_are_left(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(post(t, 1))
        t.clock.advance(3600)
        await t.send(post(t, 2))
        await t.send(post(t, 3))
        model.next = recent(count_=1)
        await ask(t)
        await t.drain()
        assert count(t) == 1
        model.next = recent()
        await ask(t)
        await t.drain()
        assert count(t) == 2                              # the hour-old one stays out
        t.clock.advance(3600)
        await ask(t)
        assert "don't see any" in said(t)[-1]

    run(go())


def test_replied_photo(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        p = await t.send(post(t, 1, user=RANDO))
        model.next = Model.tool("sticker_replied_media", background="keep")
        await ask(t, reply=p)
        await t.drain()
        assert count(t) == 1

    run(go())


def test_a_member_can_sticker_but_not_bring_back_removed_ones_or_run_owner_things(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        first = await t.send(post(t, 1, user=RANDO))
        await t.send(post(t, 2, user=RANDO))
        model.next = recent()
        await ask(t, user=RANDO)
        await t.drain()
        assert count(t) == 2 and "sticker_recent_media" in model.offered()
        await t.send(t.msg(user=OWNER, text="/undo"))
        await t.drain()
        assert count(t) == 1
        for words in ("/steal",):
            await t.send(t.msg(user=RANDO, text=words, reply=first))
            await t.send(t.msg(user=RANDO, text=words, reply=t.msg(user=RANDO, **photo("A2", "al2"))))
        await t.drain()
        assert count(t) == 1
        model.next = Model.tool("run_command", command="unbind")
        await ask(t, user=RANDO)
        assert GROUP in t.app.groups() and "can't do that" in said(t)[-1]

    run(go())


def test_run_command(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, **sticker("x1")))
        await t.send(t.msg(user=FRIEND, **sticker("x2")))       # /undo will not empty a pack at once
        await t.drain()
        assert count(t) == 2
        model.next = Model.tool("run_command", command="undo")
        await ask(t, user=OWNER, words="@hooverbot take that back")
        await t.drain()
        assert count(t) == 1

    run(go())


def test_only_the_words_and_counts_leave(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        await ask(t, words="@hooverbot hi " + "x" * 5000)
        sent = model.calls[-1]["messages"][0]["content"]
        assert len(sent) < 1500 and str(FRIEND) not in sent and str(GROUP) not in sent

    run(go())


def test_daily_cap_and_failures(tmp_path):
    t, model = make(tmp_path, CHAT_USER_DAILY_CAP="2")

    async def go():
        await t.h.start()
        model.next = NS(stop_reason="refusal", content=[])
        await ask(t)
        assert said(t) == []
        model.next = Model.say("<b>ok</b>")
        await ask(t)
        assert said(t) == ["&lt;b&gt;ok&lt;/b&gt;"]
        await ask(t)
        assert len(model.calls) == 2
        t.clock.advance(86400)
        await ask(t)
        assert len(model.calls) == 3

    run(go())


def test_an_album_just_sent_and_a_removed_one_stays_removed(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        for i in (1, 2, 3):
            t.fake.files[f"A{i}"] = jpg(i)
            await t.send(t.msg(user=FRIEND, media_group_id="alb", **photo(f"A{i}", f"al{i}")))
        model.next = recent()
        await ask(t)
        await t.drain()
        assert count(t) == 3
        await t.send(t.msg(user=OWNER, text="/undo"))
        await t.drain()
        assert count(t) == 2
        model.next = recent("anyone", minutes=1440)
        await ask(t)
        await t.drain()
        assert count(t) == 2

    run(go())


def fix(how_many=1, add=True, words="", background="default"):
    return Model.tool("fix_sticker", how_many=how_many, add_caption=add, caption=words, background=background)


def all_features():
    import importlib, pkgutil
    import stickerbot.features as pkg
    return [(m.name, importlib.import_module(f"stickerbot.features.{m.name}").setup)
            for m in pkgutil.iter_modules(pkg.__path__) if not m.name.startswith("_")]


def make_captions(tmp_path, **env):
    """Every feature loaded, as live."""
    t = H(tmp_path, features=all_features(), environ={"ANTHROPIC_API_KEY": "sk-ant-test-key", **env})
    model = Model()
    t.app.services["talk"].client = model
    return t, model


def active(t):
    return t.store.db.execute("SELECT * FROM stickers WHERE status='active' ORDER BY id").fetchall()


async def posted_with_caption(t, model, i=1, captions=False):
    t.fake.files[f"A{i}"] = jpg(i)
    p = await t.send(t.msg(user=FRIEND, caption="big mood", **photo(f"A{i}", f"al{i}")))
    model.next = Model.tool("sticker_recent_media", whose="sender", minutes=15, count=0, captions=captions,
                            background="default")
    await ask(t)
    await t.drain()
    return p


def test_missing_caption_is_fixed_by_replacing(tmp_path):
    t, model = make_captions(tmp_path)

    async def go():
        await t.h.start()
        await posted_with_caption(t, model)
        [old] = active(t)
        assert old["caption"] is None
        model.next = fix()
        await ask(t, words="@hooverbot you didnt include the caption")
        await t.drain()
        [new] = active(t)
        assert new["id"] != old["id"] and new["caption"].lower() == "big mood"
        assert count(t) == 1
        assert "big mood" not in model.calls[-1]["messages"][0]["content"].lower()   # the words stay here
        model.next = fix(words="other words")                # and again, with new words
        await ask(t)
        await t.drain()
        assert len(active(t)) == 1 and "other" in active(t)[0]["caption"].lower()

    run(go())


def test_captions_when_asked_up_front(tmp_path):
    t, model = make_captions(tmp_path)

    async def go():
        await t.h.start()
        await posted_with_caption(t, model, captions=True)
        [row] = active(t)
        assert "mood" in row["caption"].lower()

    run(go())


def test_fix_leaves_other_peoples_stickers_and_asks_for_words(tmp_path):
    t, model = make_captions(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **sticker("theirs1")))
        await t.drain()
        [row] = active(t)
        theirs = sticker(row["pack_uid"])
        theirs["sticker"]["file_unique_id"] = row["pack_uid"]
        replied = t.msg(user=RANDO, **theirs)
        model.next = fix()
        await ask(t, reply=replied)
        assert "yours" in said(t)[-1]
        model.next = fix()
        await ask(t, user=OWNER, reply=replied)
        assert "What should it say" in said(t)[-1] and len(active(t)) == 1

    run(go())


def test_fix_with_background_removal_on(tmp_path):
    from support_cutout import FakeComfy

    async def go():
        comfy = await FakeComfy("ok").start()
        t, model = make_captions(tmp_path, COMFYUI_URL=comfy.url)
        await t.h.start()
        await posted_with_caption(t, model)
        [old] = active(t)
        model.next = fix()
        await ask(t)
        await t.drain()
        [new] = active(t)
        assert new["id"] != old["id"] and new["caption"].lower() == "big mood"
        model.next = fix(add=False, background="keep")        # keeps the words, puts the background back
        await ask(t)
        await t.drain()
        [kept] = active(t)
        assert kept["id"] != new["id"] and kept["caption"].lower() == "big mood"
        await comfy.stop()

    run(go())


def test_fix_after_dm_when_the_note_is_gone_uses_the_recorded_caption(tmp_path):
    t, model = make_captions(tmp_path)

    async def go():
        await t.h.start()
        t.fake.files["A1"] = jpg(1)
        await t.send(t.msg(user=OWNER, chat=OWNER, caption="big mood", **photo("A1", "al1")))
        await t.drain()
        [old] = active(t)
        t.store.db.execute("DELETE FROM album_items")
        t.fake.files[old["pack_file_id"]] = jpg(1)            # real Telegram serves a pack sticker's file
        model.next = fix()
        await ask(t, user=OWNER, chat=OWNER)
        await t.drain()
        [new] = active(t)
        assert new["id"] != old["id"] and new["caption"].lower() == "big mood"

    run(go())


def test_replying_to_an_unknown_video_fixes_nothing(tmp_path):
    t, model = make_captions(tmp_path)

    async def go():
        await t.h.start()
        await posted_with_caption(t, model)
        video = t.msg(user=FRIEND, video={"file_id": "V", "file_unique_id": "nope", "width": 1, "height": 1,
                                          "duration": 1})
        model.next = fix()
        await ask(t, reply=video)
        assert "Which one" in said(t)[-1] and active(t)[0]["caption"] is None

    run(go())


def from_the_bot(chat_id=GROUP, **payload):
    """A message the bot itself sent (a sticker it posted), to be replied to."""
    m = H.msg(user=OWNER, chat=chat_id, **payload)
    m["from"] = {"id": 123456, "is_bot": True, "first_name": "bot", "username": "hooverbot"}
    return m


def test_a_reply_to_a_sticker_the_bot_sent_is_for_the_bot(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        sent = from_the_bot(**sticker("botmade"))
        await t.send(t.msg(user=FRIEND, text="you missed the other guy on the right", reply=sent))
        assert len(model.calls) == 1 and said(t) == ["hi"]
        # the same words as a reply to somebody else's sticker are nobody's business
        await t.send(t.msg(user=FRIEND, text="you missed the other guy on the right",
                           reply=t.msg(user=RANDO, **sticker("theirs"))))
        assert len(model.calls) == 1

    run(go())


def test_a_reply_to_one_of_our_stickers_posted_by_a_person_is_for_the_bot(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        ours = t.msg(user=RANDO, **sticker("fromourpack", set_name="stickies_1_by_hooverbot"))
        await t.send(t.msg(user=FRIEND, text="you missed the other guy on the right", reply=ours))
        assert len(model.calls) == 1
        inline = t.msg(user=RANDO, via_bot={"id": 123456, "is_bot": True, "first_name": "b"},
                       **sticker("viainline", set_name="someone_elses"))
        await t.send(t.msg(user=FRIEND, text="you missed the other guy on the right", reply=inline))
        assert len(model.calls) == 2
        theirs = t.msg(user=RANDO, **sticker("theirs2", set_name="other_by_otherbot"))
        await t.send(t.msg(user=FRIEND, text="you missed the other guy on the right", reply=theirs))
        assert len(model.calls) == 2

    run(go())


def test_an_empty_answer_is_not_silent(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        model.next = NS(stop_reason="end_turn", content=[])
        m = await ask(t)
        assert said(t) == [] and "🤷" in t.bot.reacts()

    run(go())


def test_somebody_missed_on_the_right_is_looked_for_and_survives_a_later_caption(tmp_path):
    from support_cutout import FakeComfy

    async def go():
        comfy = await FakeComfy("ok").start()
        t, model = make_captions(tmp_path, COMFYUI_URL=comfy.url)
        await t.h.start()
        await posted_with_caption(t, model)
        before = len(comfy.prompts)
        model.next = fix(add=False, background="cut_find_right")
        await ask(t, words="@hooverbot you missed the other guy on the right")
        await t.drain()
        jobs = t.store.db.execute("SELECT source_uid FROM stickers ORDER BY id").fetchall()
        assert len(comfy.prompts) == before + 2
        model.next = fix()
        await ask(t)
        await t.drain()
        assert len(comfy.prompts) == before + 4 and len(active(t)) == 1
        assert active(t)[0]["source_uid"].endswith(";cut=right") and jobs
        await comfy.stop()

    run(go())
