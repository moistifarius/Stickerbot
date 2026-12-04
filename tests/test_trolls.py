"""trolls feature: capped teasing lines after automatic adds (moved out of the engine)."""
import logging
import time

import pytest

from stickerbot.features import trolls as tr

import helpers as hp
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run

ENV = {"TROLL_USER_ID": "777", "TROLL_NAME": "Zed", "TROLL_CHANCE": "1", "TROLL_MIN_GAP": "0"}


def make(tmp_path, env=None, **cfg):
    t = H(tmp_path, features=(), **cfg)
    t.cfg.environ.update(ENV if env is None else env)
    from stickerbot.features import load_features
    load_features(t.app, ["trolls"])
    return t


def lines(t):
    return [m for m in t.bot.of("SendMessage") if m.chat_id == GROUP and ("Zed" in m.text)]


async def post(t, uid, user=RANDO, chat=GROUP):
    await t.send(t.msg(user=user, chat=chat, ts=int(t.clock.now()), **t.sticker(uid)))
    await t.drain()


def test_pure_lines_are_safe_and_distinct():
    assert len(tr.LINES) == 16 and len(set(tr.LINES)) == 16
    for i, ln in enumerate(tr.LINES):
        assert not any(c in ln for c in "<>&"), i
        out = tr.render(i, name="A<b>&", user_id=9, mention=True)
        assert "A&lt;b&gt;&amp;" in out and "{" not in out
    assert tr.render(0, name="Zed", user_id=9, mention=True).count('href="tg://user?id=9"') == 1
    assert "href" not in tr.render(0, name="Zed", user_id=9, mention=False)


def test_day_key_uses_the_container_tz(monkeypatch):
    monkeypatch.setenv("TZ", "UTC"); time.tzset()
    assert tr.day_key(1_700_000_000) == "2023-11-14"
    monkeypatch.setenv("TZ", "Pacific/Kiritimati"); time.tzset()
    assert tr.day_key(1_700_000_000) == "2023-11-15"
    monkeypatch.undo(); time.tzset()


def test_daily_cap_is_hard_and_resets_next_day(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC"); time.tzset()
    t = make(tmp_path, {**ENV, "TROLL_DAILY_CAP": "2"})

    async def go():
        await t.h.start()
        for i in range(6):
            await post(t, f"a{i}")
        assert len(lines(t)) == 2
        t.clock.advance(86400)
        for i in range(6):
            await post(t, f"b{i}")
        assert len(lines(t)) == 4

    run(go())
    assert all(m.disable_notification for m in lines(t))
    assert all(m.reply_parameters is None for m in lines(t))      # a plain message, not a reply


def test_the_cap_survives_a_restart(tmp_path):
    t = make(tmp_path, {**ENV, "TROLL_DAILY_CAP": "1"})
    run(post_n(t, 3))
    t2 = make(tmp_path, {**ENV, "TROLL_DAILY_CAP": "1"})
    run(post_n(t2, 3, "z"))
    assert len(lines(t)) == 1 and len(lines(t2)) == 0


async def post_n(t, n, p="a"):
    await t.h.start()
    for i in range(n):
        await post(t, f"{p}{i}")


def test_min_gap_and_never_the_same_line_twice_in_a_row(tmp_path):
    t = make(tmp_path, {**ENV, "TROLL_DAILY_CAP": "50", "TROLL_MIN_GAP": "100"})

    async def go():
        await t.h.start()
        picks = []
        for i in range(12):
            await post(t, f"a{i}")
            picks.append(t.store.get("trolls:state")["last_line"])
            t.clock.advance(50)
        return picks

    picks = run(go())
    assert len(lines(t)) == 6                                       # every second add: 100 s apart
    sent = [m.text for m in lines(t)]
    assert all(a != b for a, b in zip(sent, sent[1:]))


def test_chance_uses_the_seeded_rng(tmp_path):
    t = make(tmp_path, {**ENV, "TROLL_CHANCE": "0.5", "TROLL_DAILY_CAP": "1000"})
    t.app.rng.seed(1)

    async def go():
        await t.h.start()
        for i in range(60):
            await post(t, f"a{i}")

    run(go())
    assert 15 < len(lines(t)) < 45
    t0 = make(tmp_path / "x", {**ENV, "TROLL_CHANCE": "0"})
    run(post_n(t0, 5))
    assert lines(t0) == []


def test_only_automatic_fresh_group_adds_get_a_line(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **t.sticker("dm")))             # private
        await t.send(t.msg(user=OWNER, text="/steal", reply=t.msg(user=RANDO, **t.sticker("st"))))
        await t.drain()
        old = t.msg(user=RANDO, ts=int(t.clock.now()) - 3600, **t.sticker("old"))     # a backlog message
        await t.send(old)
        await t.drain()
        await t.send(t.msg(user=RANDO, **t.sticker("dup1")))
        await t.drain()
        before = len(lines(t))
        await t.send(t.msg(user=RANDO, **t.sticker("dup1")))                          # duplicate: not added
        await t.drain()
        assert len(lines(t)) == before == 1                                           # only dup1's first add

    run(go())


def test_a_foreign_group_never_gets_a_line(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OWNER, chat=-555, text="/steal", reply=t.msg(user=RANDO, chat=-555, **t.sticker("x"))))
        await t.drain()

    run(go())
    assert not lines(t)


def test_off_without_user_name_or_cap(tmp_path):
    n = iter(range(99))
    for env in ({"TROLL_NAME": "Zed"}, {"TROLL_USER_ID": "777"}, {**ENV, "TROLL_DAILY_CAP": "0"},
                {**ENV, "TROLL_NAME": "   "}):
        t = make(tmp_path / f"off{next(n)}", env)
        assert t.app.hooks.fns["added"] == []
        run(post_n(t, 3))
        assert lines(t) == []


@pytest.mark.parametrize("env", [{"TROLL_CHANCE": "2"}, {"TROLL_CHANCE": "-1"}, {"TROLL_CHANCE": "nan"},
                                 {"TROLL_DAILY_CAP": "-1"}, {"TROLL_MIN_GAP": "x"}, {"TROLL_MENTION": "2"},
                                 {"TROLL_USER_ID": "abc"}])
def test_bad_settings_stop_start_up_with_the_name(tmp_path, env):
    with pytest.raises(SystemExit) as e:
        make(tmp_path, {**ENV, **env})
    # the loader catches Exception only: SystemExit would end the process, naming the variable
    assert next(iter(env)) in str(e.value)


def test_mention_setting(tmp_path):
    t = make(tmp_path, {**ENV, "TROLL_MENTION": "0"})
    run(post_n(t, 1))
    assert "tg://user" not in lines(t)[0].text
    t2 = make(tmp_path / "m", {**ENV, "TROLL_NAME": "A<b>"})
    run(post_n(t2, 1))
    assert "A&lt;b&gt;" in t2.bot.of("SendMessage")[-1].text


def test_a_corrupt_state_is_deleted_and_skips_one_line(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        t.store.put("trolls:state", {"day": 1})
        await post(t, "a")
        assert t.store.get("trolls:state") is None and lines(t) == []
        await post(t, "b")
        assert len(lines(t)) == 1

    run(go())


def test_a_failed_send_still_uses_the_slot_and_never_breaks_the_add(tmp_path):
    t = make(tmp_path, {**ENV, "TROLL_DAILY_CAP": "1"})
    orig = t.fake.send_message

    async def boom(*a, **k):
        raise RuntimeError("refused")
    t.fake.send_message = boom

    async def go():
        await t.h.start()
        await post(t, "a")
        t.fake.send_message = orig
        await post(t, "b")

    run(go())
    assert t.store.get("trolls:state")["n"] == 1 and len(lines(t)) == 1      # the one attempt; no resend, no second slot
    assert sum(len(s["stickers"]) for s in t.fake.sets.values()) == 2


def test_log_has_numbers_only(tmp_path, caplog):
    t = make(tmp_path)
    with caplog.at_level(logging.INFO, logger="stickerbot"):
        run(post_n(t, 1))
    rec = [r.getMessage() for r in caplog.records if "troll line" in r.getMessage()]
    assert rec == ["troll line sent (1 of 3 today)"]


def test_status_line(tmp_path):
    t = make(tmp_path)
    run(post_n(t, 1))
    assert "trolls: 1 of 3 lines today" in t.app.status_lines()


def test_ignored_stickers_never_get_a_line(tmp_path):
    t = H(tmp_path, features=())
    t.cfg.environ.update(ENV)
    from stickerbot.features import load_features
    load_features(t.app, ["ignore", "trolls"])

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OWNER, text="/pause"))
        await post(t, "a")
        assert lines(t) == []
        await t.send(t.msg(user=OWNER, text="/resume"))
        await post(t, "b")
        assert len(lines(t)) == 1

    run(go())
