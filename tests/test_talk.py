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
    return Model.tool("sticker_recent_media", whose=who, minutes=minutes, count=count_, background="default")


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


def test_a_member_gets_no_sticker_tools_and_a_made_up_call_does_nothing(tmp_path):
    t, model = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(post(t, 1, user=RANDO))
        model.next = recent()
        await ask(t, user=RANDO)
        await t.drain()
        assert count(t) == 0 and "can't do that" in said(t)[-1]
        assert "sticker_recent_media" not in model.offered()
        model.next = Model.tool("run_command", command="unbind")
        await ask(t, user=RANDO)
        assert GROUP in t.app.groups()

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
