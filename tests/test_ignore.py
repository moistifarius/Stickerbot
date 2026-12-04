"""ignore feature, end to end through the real dispatcher: commands, roles, admit (enqueue + worker), pause."""
import itertools
import json

from stickerbot.features import load_features

import helpers as hp
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run

PACK = "stickies_1_by_hooverbot"


def make(tmp_path, env=None, **cfg):
    t = H(tmp_path, features=(), **cfg)
    t.cfg.environ.update(env or {})
    load_features(t.app, ["ignore"])
    return t


def added(t) -> int:
    return sum(len(s["stickers"]) for n, s in t.fake.sets.items() if n.startswith("stickies_"))


def cmd(t, text, user=FRIEND, chat=GROUP, **kw):
    return t.send(t.msg(user=user, chat=chat, text=text, **kw))


async def post(t, uid, user=RANDO, set_name="theirs"):
    await t.send(t.msg(user=user, **t.sticker(uid, set_name)))
    await t.drain()


def rules(t):
    return [tuple(r) for r in t.store.db.execute("SELECT kind, value, label FROM ignore_rules ORDER BY id")]


def test_ignore_pack_by_reply_and_by_name_and_link_then_unignore(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", set_name="Memes")
        assert added(t) == 1
        await cmd(t, "/ignore", reply=t.msg(user=RANDO, **t.sticker("x", "Memes")))
        assert rules(t) == [("pack", "memes", "Memes")]
        await post(t, "b", set_name="memes")                      # case-insensitive
        await post(t, "c", set_name="other")
        assert added(t) == 2                                        # only "other" got in
        await cmd(t, "/ignore Cats")
        await cmd(t, "/ignore https://t.me/addstickers/Dogs?x=1")
        await cmd(t, "/ignore tg://addstickers?set=Birds")
        assert [r[1] for r in rules(t)] == ["memes", "cats", "dogs", "birds"]
        await cmd(t, "/unignore 1")
        await post(t, "d", set_name="Memes")
        assert added(t) == 3
        await cmd(t, "/unignore dogs")
        assert [r[1] for r in rules(t)] == ["cats", "birds"]

    run(go())
    assert "👎" not in t.bot.reacts()
    assert not [x for x in t.bot.texts() if "ignor" in x.lower() and "Usage" in x]


def test_ignore_person_by_reply_username_and_text_mention(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OTHER, text="hi"))
        t.app.catalog.touch_user(OTHER, "Zed Zedson", "zedz")
        await cmd(t, "/ignore user", reply=t.msg(user=RANDO, text="x"))
        await cmd(t, "/ignore @ZedZ")
        await cmd(t, "/ignore @zedz")                            # already there
        mention = t.msg(user=FRIEND, text="/ignore Someone",
                        entities=[{"type": "bot_command", "offset": 0, "length": 7},
                                  {"type": "text_mention", "offset": 8, "length": 7,
                                   "user": {"id": 777, "is_bot": False, "first_name": "Pat"}}])
        await t.send(mention)
        assert [(r[0], r[1]) for r in rules(t)] == [("user", str(RANDO)), ("user", str(OTHER)), ("user", "777")]
        await post(t, "a", user=RANDO)
        await post(t, "b", user=OTHER)
        await post(t, "c", user=FRIEND)
        assert added(t) == 1
        await cmd(t, f"/unignore @zedz")
        await post(t, "d", user=OTHER)
        assert added(t) == 2

    run(go())
    dms = [x for x in t.bot.texts() if "Already on the ignore list" in x]
    assert len(dms) == 1


def test_refusals_give_a_thumbs_down_and_a_dm_hint_and_change_nothing(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.dm(FRIEND, "hi")                                  # FRIEND started the bot (DM works)
        t.app.catalog.touch_user(OTHER, "Zed", "zed")
        await post(t, "seed")                                     # creates our pack
        bad = ["/ignore", "/ignore a b", "/ignore 123abc", "/ignore @nobody", "/ignore x" * 40 + "y" * 300,
               f"/ignore {PACK}", "/ignore user", f"/unignore 99", "/unignore nothere",
               "/pause 0", "/pause -5", "/pause 1.5", "/pause 30m", "/pause 99999", "/pause 5 6"]
        for text in bad:
            await cmd(t, text)
        # the owner cannot be ignored by a friend; bots neither
        await cmd(t, "/ignore user", reply=t.msg(user=OWNER, text="x"))
        await cmd(t, "/ignore", reply=t.msg(user=OWNER, **{"sticker": {**hp.sticker("n")["sticker"], "set_name": None}}))
        botmsg = t.msg(user=RANDO, text="x")
        botmsg["from"]["is_bot"] = True
        await cmd(t, "/ignore user", reply=botmsg)
        # sender_chat (channel post) is not a person
        chan = t.msg(user=RANDO, text="x", sender_chat={"id": -5, "type": "channel", "title": "c"})
        await cmd(t, "/ignore user", reply=chan)
        return len(bad)

    n = run(go())
    assert rules(t) == [] and t.store.get("ignore:pause") is None
    assert t.bot.reacts().count("👎") == n + 4
    texts = t.bot.texts()
    for frag in ("Usage:", "not on the ignore list", "I have not seen @nobody", "my own packs",
                 "Usage: /pause",
                 "The owner cannot be ignored", "does not belong to a pack", "Bots are never hoovered",
                 "not sent by a person"):
        assert any(frag in x for x in texts), frag


def test_owner_may_ignore_himself_and_anyone_themselves(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/ignore user", user=OWNER, reply=t.msg(user=OWNER, text="x"))
        await cmd(t, "/ignore user", user=FRIEND, reply=t.msg(user=FRIEND, text="x"))

    run(go())
    assert [r[1] for r in rules(t)] == [str(OWNER), str(FRIEND)]


def test_user_form_in_a_private_chat_is_refused_but_at_name_works(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.dm(FRIEND, "hi")
        t.app.catalog.touch_user(OTHER, "Zed", "zed")
        await cmd(t, "/ignore user", chat=FRIEND, reply=t.msg(user=OTHER, chat=FRIEND, text="x"))
        assert rules(t) == []
        await cmd(t, "/ignore @zed", chat=FRIEND)
        assert [r[1] for r in rules(t)] == [str(OTHER)]

    run(go())
    assert any("works only in the group" in x for x in t.bot.texts())


def test_list_is_capped_at_500_and_existing_entry_still_answers_already(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        with t.store.tx():
            for i in range(500):
                t.store.db.execute("INSERT INTO ignore_rules(kind,value,label,added_by,added_at) VALUES('pack',?,?,1,0)",
                                   (f"p{i}", f"p{i}"))
        await cmd(t, "/ignore brandnew")
        await cmd(t, "/ignore p3")
        await cmd(t, "/unignore 1")
        await cmd(t, "/ignore brandnew")

    run(go())
    assert t.store.db.execute("SELECT COUNT(*) FROM ignore_rules").fetchone()[0] == 500
    assert any("list is full" in x for x in t.bot.texts())
    assert rules(t)[-1][1] == "brandnew"


def test_roles_only_trusted_may_use_the_commands(tmp_path):
    t = make(tmp_path, trust_members=False)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OTHER, text="hi"))                # a member
        strangers = itertools.count(6000)
        for text in ("/ignore Cats", "/unignore 1", "/ignored", "/pause", "/resume"):
            await cmd(t, text, user=OTHER)
            await cmd(t, text, user=next(strangers))
            await cmd(t, text, user=OTHER, chat=OTHER)
            await cmd(t, text, user=FRIEND, chat=-555)            # a foreign group
        assert rules(t) == [] and t.store.get("ignore:pause") is None
        await cmd(t, "/ignore Cats", user=FRIEND)
        await cmd(t, "/ignore Dogs", user=OWNER)
        assert len(rules(t)) == 2

    run(go())
    assert t.bot.texts() == [] or all("ignor" in x.lower() for x in t.bot.texts())


def test_trust_members_lets_every_member_use_them(tmp_path):
    t = make(tmp_path, trust_members=True)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OTHER, text="hi"))
        await cmd(t, "/ignore Cats", user=OTHER)

    run(go())
    assert len(rules(t)) == 1


def test_ignored_list_text_and_group_rule(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/ignored")
        t.app.catalog.touch_user(FRIEND, "Fri <b>", None)
        await cmd(t, "/ignore Cats")
        await cmd(t, "/ignore @x" if False else "/ignore user", reply=t.msg(user=OTHER, text="x"))
        await cmd(t, "/pause 10")
        await cmd(t, "/ignored", **{"from": hp.user(FRIEND, "Fri <b>")})
        await cmd(t, "/ignored", chat=FRIEND)

    run(go())
    out = [m for m in t.bot.of("SendMessage") if "Automatic hoovering" in (m.text or "") and "<b>" in m.text]
    first, second, third = out[0].text, out[1].text, out[2].text
    assert first.endswith("Nothing is ignored.") and ": on" in first
    assert "<b>Ignored packs</b> (1)" in second and "1. <code>Cats</code> (by Fri &lt;b&gt;)" in second
    assert "<b>Ignored people</b> (1)" in second and "2. u (by Fri &lt;b&gt;)" in second
    assert "paused, 10 min left (by Fri &lt;b&gt;)" in second and second.endswith("/unignore &lt;number&gt;")
    # the group answer is a silent reply to the command, never a reaction
    assert out[0].disable_notification is True and out[0].reply_parameters is not None


def test_ignored_list_is_cut_under_the_message_limit(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        with t.store.tx():
            for i in range(500):
                t.store.db.execute("INSERT INTO ignore_rules(kind,value,label,added_by,added_at) VALUES('pack',?,?,1,0)",
                                   (f"p{i}", "x" * 60))
        await cmd(t, "/ignored")

    run(go())
    text = [m.text for m in t.bot.of("SendMessage")][-1]
    assert len(text) <= 4000 and "... and " in text and text.count("<code>") < 500


def test_pause_stops_group_hoovering_only_and_resume_restores_it(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/pause")
        await post(t, "a")
        assert added(t) == 0 and t.bot.reacts().count("🙈") == 0
        # explicit requests and DMs are never gated
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **t.sticker("dm1")))
        await t.drain()
        await cmd(t, "/steal", reply=t.msg(user=RANDO, **t.sticker("st1")))
        await t.drain()
        assert added(t) == 2
        await cmd(t, "/resume")
        await post(t, "b")
        assert added(t) == 3
        await post(t, "a")                                          # was dropped, not queued: now added
        assert added(t) == 4

    run(go())
    texts = t.bot.texts()
    assert any("paused until /resume" in x for x in texts) and any("is on again" in x for x in texts)


def test_timed_pause_ends_by_itself_and_second_pause_replaces_the_first(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/pause 1")
        await cmd(t, "/pause 5")
        assert t.store.get("ignore:pause")["until"] == t.clock.now() + 300
        await post(t, "a")
        assert added(t) == 0
        t.clock.advance(299)
        await post(t, "b", )
        assert added(t) == 0
        t.clock.advance(2)
        await post(t, "c")
        assert added(t) == 1
        await cmd(t, "/resume")                                     # nothing in force any more

    run(go())
    assert any("was not paused" in x for x in t.bot.texts())


def test_worker_side_check_drops_a_job_queued_before_the_pause_and_keeps_waiting_ones_after_it_ends(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("q1")))
        await t.send(t.msg(user=RANDO, **t.sticker("q2")))
        assert t.store.queue_size() == 2
        await cmd(t, "/pause")                                      # after the enqueue, before the worker
        await t.drain()
        assert added(t) == 0 and t.store.queue_size() == 0           # both dropped by the worker call
        await cmd(t, "/resume")
        # a job waiting through a short pause is added once the pause is over
        await t.send(t.msg(user=RANDO, **t.sticker("q3")))
        await cmd(t, "/pause 1")
        t.clock.advance(61)
        await t.drain()
        assert added(t) == 1

    run(go())


def test_ignore_added_after_enqueue_drops_the_queued_job(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("q1", "Memes")))
        await t.send(t.msg(user=OTHER, **t.sticker("q2", "fine")))
        await cmd(t, "/ignore Memes")
        await t.drain()
        assert added(t) == 1

    run(go())
    assert "🙈" not in t.bot.reacts()


def test_dropped_stickers_cause_no_reaction_and_no_message(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/ignore Memes")
        await cmd(t, "/pause")
        base_reacts, base_texts = list(t.bot.reacts()), list(t.bot.texts())
        await post(t, "a", set_name="Memes")
        await post(t, "b")
        assert t.bot.reacts() == base_reacts and t.bot.texts() == base_texts

    run(go())


def test_ignoring_does_not_remove_or_block_anything_and_other_origins_pass(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", set_name="Memes")
        assert added(t) == 1
        await cmd(t, "/ignore Memes")
        await cmd(t, f"/ignore user", reply=t.msg(user=RANDO, text="x"))
        assert added(t) == 1
        # an ignored person's DM sticker and /steal and /grab still work
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **t.sticker("d1", "Memes")))
        await cmd(t, "/steal", reply=t.msg(user=RANDO, **t.sticker("s1", "Memes")))
        await t.drain()
        assert added(t) == 3
        # and the same sticker from a person and pack that are not ignored is hoovered
        await post(t, "z", user=OTHER, set_name="clean")
        assert added(t) == 4

    run(go())


def test_unreadable_pause_value_fails_closed_and_resume_repairs_it(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        for bad in ("garbage", {"until": "x", "by": 1, "at": 0}, {"until": None}, {"until": float("nan"), "by": 1, "at": 0},
                    {"until": True, "by": 1, "at": 0}):
            t.store.put("ignore:pause", bad)
            await post(t, "a" + str(abs(hash(json.dumps(bad, default=str)))))
            assert added(t) == 0, bad
        await cmd(t, "/ignored")
        assert any("state unreadable, send /resume" in x for x in t.bot.texts())
        await cmd(t, "/resume")
        assert t.store.get("ignore:pause") is None
        await post(t, "fresh")
        assert added(t) == 1

    run(go())
    assert any("is on again" in x for x in t.bot.texts())


def test_pause_overwrites_an_unreadable_value(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        t.store.put("ignore:pause", [1, 2])
        await cmd(t, "/pause 3")
        assert t.store.get("ignore:pause")["until"] == t.clock.now() + 180

    run(go())


def test_missing_table_makes_admit_refuse(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        t.store.db.execute("DROP TABLE ignore_rules")
        await post(t, "a")
        assert added(t) == 0
        # not group hoovering: DMs are not gated
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **t.sticker("dm")))
        await t.drain()
        assert added(t) == 1

    run(go())


def test_a_broken_table_makes_setup_fail_and_the_feature_is_skipped(tmp_path):
    t0 = make(tmp_path)
    t0.store.db.execute("DROP TABLE ignore_rules")
    t0.store.db.execute("CREATE TABLE ignore_rules(id INTEGER)")
    t = make(tmp_path)
    assert t.app.features["failed"] == ["ignore"] and "ignore" not in t.app.commands
    assert t.app.hooks.fns["admit"] == []


def test_disabled_feature_registers_nothing(tmp_path):
    t = H(tmp_path, features=("ignore",), features_disabled={"ignore"})
    assert "ignore" not in t.app.commands and t.app.hooks.fns["admit"] == []


def test_state_survives_a_restart(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/ignore Cats")
        await cmd(t, "/pause")

    run(go())
    t2 = make(tmp_path)

    async def go2():
        await t2.h.start()
        await post(t2, "a", set_name="other")
        assert added(t2) == 0
        await cmd(t2, "/resume")
        await post(t2, "b", set_name="cats")
        assert added(t2) == 0
        await post(t2, "c", set_name="other")
        assert added(t2) == 1

    run(go2())


def test_long_pause_alerts_the_owner_and_resume_clears_it(tmp_path):
    t = make(tmp_path, {"PAUSE_ALERT_HOURS": "2"})

    async def go():
        await t.h.start()
        await cmd(t, "/pause")
        await t.app.run_task_once("ignore-pause")
        assert not [x for x in t.bot.of("SendMessage") if x.chat_id == OWNER and "ignore-paused" in x.text]
        t.clock.advance(3 * 3600)
        await t.app.run_task_once("ignore-pause")
        await t.app.run_task_once("ignore-pause")                # rate limited: one DM
        alerts = [x for x in t.bot.of("SendMessage") if x.chat_id == OWNER and "ignore-paused" in x.text]
        assert len(alerts) == 1 and "3 hours" in alerts[0].text
        await cmd(t, "/resume")

    run(go())


def test_timed_pause_is_cleared_by_the_task_and_never_alerts(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/pause 1")
        t.clock.advance(100 * 3600)
        await t.app.run_task_once("ignore-pause")
        assert t.store.get("ignore:pause") is None

    run(go())
    assert not [x for x in t.bot.of("SendMessage") if x.chat_id == OWNER and "ignore-paused" in (x.text or "")]


def test_status_line_has_counts_only(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await cmd(t, "/ignore Cats")
        await cmd(t, "/pause 10")
        return t.app.status_lines()

    lines = run(go())
    assert "ignore: paused, 10 min left; 1 packs, 0 people ignored" in lines
    t.store.put("ignore:pause", "junk")
    assert "ignore: pause state unreadable; 1 packs, 0 people ignored" in t.app.status_lines()


def test_unignore_by_number_works_for_entries_the_checks_would_refuse(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        t.store.db.execute("INSERT INTO ignore_rules(kind,value,label,added_by,added_at) VALUES('user',?,'',1,0)", (str(OWNER),))
        t.store.db.execute("INSERT INTO ignore_rules(kind,value,label,added_by,added_at) VALUES('pack','mine_by_hooverbot','',1,0)")
        await cmd(t, "/unignore 1")
        await cmd(t, "/unignore mine_by_hooverbot")

    run(go())
    assert rules(t) == []
