"""Veto feature, dispatcher level: the real Dispatcher + the fake Telegram."""
import asyncio

import pytest

import helpers as hp
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, run
from support_veto import (add, bad, buttons, edits, flat, flood, mk, offers, panel, panel_msg, panels, removes,
                          sends_with_markup, tap, tick)

PACK = "stickies_1_by_hooverbot"


async def started(h):
    await h.h.start()
    return h


def go(tmp_path, body, **env):
    h = mk(tmp_path, **env)

    async def main():
        await h.h.start()
        await body(h)
    run(main())
    return h


# ----------------------------------------------------------------------------- panel
def test_hoovered_sticker_gets_one_silent_panel(tmp_path):
    async def body(h):
        await add(h, "a")
        p = sends_with_markup(h)
        assert len(p) == 1 and p[0].disable_notification is True and p[0].reply_parameters is None
        assert "Tap" in p[0].text
        o = offers(h)
        assert len(o) == 1 and o[0]["deadline"] == o[0]["created_at"] + 60 and o[0]["shown_at"] is not None
        assert flat(h) == [f"v:{o[0]['id']}"]
        assert panel(h)[1]["markup"]["inline_keyboard"][0][0]["text"] == "❌ \U0001F602"
        pid = panel(h)[0]
        ad = h.store.db.execute("SELECT * FROM autodelete WHERE message_id=?", (pid,)).fetchone()
        assert ad["delete_at"] == pytest.approx(h.clock.now() + 60 + 60 + 60, abs=1)
    go(tmp_path, body)


def test_reply_setting_anchors_panel(tmp_path):
    async def body(h):
        m = await add(h, "a")
        assert sends_with_markup(h)[0].reply_parameters.message_id == m["message_id"]
    go(tmp_path, body, VETO_REPLY=1)


def test_button_style_setting_is_passed(tmp_path):
    async def body(h):
        await add(h, "a")
        assert panel(h)[1]["markup"]["inline_keyboard"][0][0]["style"] == "danger"
    go(tmp_path, body, VETO_BUTTON_STYLE="danger")

    async def body2(h):
        await add(h, "a")
        assert "style" not in panel(h)[1]["markup"]["inline_keyboard"][0][0]
    (tmp_path / "x").mkdir()
    go(tmp_path / "x", body2)


# ----------------------------------------------------------------------------- tapping
def test_tap_by_plain_member_removes_and_reacts(tmp_path):
    async def body(h):
        m = await add(h, "a")
        await add(h, "keep")                       # a second sticker so the pack is not emptied
        oid = offers(h)[0]["id"]
        a = await tap(h, f"v:{oid}", user=RANDO)
        assert a.text == "Removed \U0001F648" and not a.show_alert
        jobs = removes(h)
        assert len(jobs) == 1 and jobs[0]["priority"] == 0
        import json
        pl = json.loads(jobs[0]["payload"])
        assert pl["by"] == f"tg:{RANDO}" and pl["reason"] == "veto" and pl["sticker_id"] == offers(h)[0]["sticker_id"]
        assert (GROUP, m["message_id"], "\U0001F648") in h.fake.reactions
        await h.drain()
        row = h.store.sticker(pl["sticker_id"])
        assert row["status"] == "removed" and row["removed_reason"] == "veto" and row["removed_by"] == f"tg:{RANDO}"
        h.clock.advance(61)
        await tick(h)
        assert panel(h) is None and h.store.get("veto:panel") is None
        assert h.bot.of("DeleteMessage")
    go(tmp_path, body)


def test_second_tap_answers_already_removed_one_job(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        oid = offers(h)[0]["id"]
        assert (await tap(h, f"v:{oid}", user=RANDO)).text == "Removed \U0001F648"
        assert (await tap(h, f"v:{oid}", user=OTHER)).text == "Already removed \U0001F648"
        assert len(removes(h)) == 1
    go(tmp_path, body)


def test_tap_after_deadline_is_too_late(tmp_path):
    async def body(h):
        await add(h, "a")
        oid = offers(h)[0]["id"]
        h.clock.advance(61)
        a = await tap(h, f"v:{oid}")
        assert a.text == "Too late ⏱" and not removes(h)
        assert h.store.sticker(offers(h)[0]["sticker_id"])["status"] == "active"
    go(tmp_path, body)


def test_tap_from_other_chat_private_or_no_message_is_refused(tmp_path):
    async def body(h):
        await add(h, "a")
        oid = offers(h)[0]["id"]
        other = {"message_id": 7, "date": 1_700_000_000, "chat": hp.chat(-999)}
        priv = {"message_id": 7, "date": 1_700_000_000, "chat": hp.chat(RANDO)}
        for msg in (other, priv, None):
            assert (await tap(h, f"v:{oid}", message=msg)).text == "Too late ⏱"
        assert not removes(h) and offers(h)[0]["state"] == "open"
    go(tmp_path, body)


def test_unknown_malformed_or_sticker_id_is_refused(tmp_path):
    async def body(h):
        await add(h, "a")
        sid = offers(h)[0]["sticker_id"]
        old = h.store.sticker(sid)
        for data in ("v:999999", "v:abc", "v:", "v:-1", "v:" + "9" * 30, f"v:{sid + 500}"):
            assert (await tap(h, data)).text == "Too late ⏱"
        assert not removes(h) and old["status"] == "active"
    go(tmp_path, body)


def test_tap_with_inaccessible_message_works(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        oid = offers(h)[0]["id"]
        msg = {"message_id": 7, "date": 0, "chat": hp.chat(GROUP)}
        assert (await tap(h, f"v:{oid}", message=msg)).text == "Removed \U0001F648"
    go(tmp_path, body)


def test_no_group_bound_creates_no_offer_and_refuses_taps(tmp_path):
    h = mk(tmp_path, group=None)

    async def main():
        await h.h.start()
        await h.send(h.msg(user=RANDO, **h.sticker("a")))
        await h.drain()
        assert offers(h) == [] and not sends_with_markup(h)
        a = await h.feed(callback_query=hp.callback_query(RANDO, "v:1", {"message_id": 1, "date": 1, "chat": hp.chat(GROUP)}))
        assert h.bot.of("AnswerCallbackQuery")[-1].text == "Too late ⏱" and not removes(h)
    run(main())


def test_answer_too_old_is_swallowed_and_veto_counts(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        oid = offers(h)[0]["id"]

        async def old(*a, **k):
            raise bad("query is too old and response timeout expired or query ID is invalid")
        h.fake.answer_callback_query = old
        await h.feed(callback_query=hp.callback_query(RANDO, f"v:{oid}", panel_msg(h)))
        assert len(removes(h)) == 1 and offers(h)[0]["state"] == "vetoed"
    go(tmp_path, body)


def test_reaction_refused_changes_nothing_else(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")

        async def refuse(*a, **k):
            raise bad("REACTION_INVALID")
        h.fake.set_message_reaction = refuse
        oid = offers(h)[0]["id"]
        assert (await tap(h, f"v:{oid}")).text == "Removed \U0001F648" and len(removes(h)) == 1
    go(tmp_path, body)


def test_two_taps_in_parallel_one_winner(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        oid = offers(h)[0]["id"]
        msg = panel_msg(h)
        await asyncio.gather(
            h.feed(callback_query=hp.callback_query(RANDO, f"v:{oid}", msg, id="c1")),
            h.feed(callback_query=hp.callback_query(OTHER, f"v:{oid}", msg, id="c2")))
        texts = sorted(m.text for m in h.bot.of("AnswerCallbackQuery"))
        assert texts == ["Already removed \U0001F648", "Removed \U0001F648"] and len(removes(h)) == 1
    go(tmp_path, body)


# ----------------------------------------------------------------------------- panel mechanics
def test_burst_first_add_sends_then_one_edit_per_tick(tmp_path):
    async def body(h):
        for u in "abcd":
            await add(h, u)
        assert len(sends_with_markup(h)) == 1 and not edits(h) and len(offers(h)) == 4
        assert len(flat(h)) == 1
        await tick(h)
        assert len(edits(h)) == 1 and len(flat(h)) == 4
        await tick(h)
        assert len(edits(h)) == 1                       # nothing changed: no call
    go(tmp_path, body)


def test_25_offers_drop_the_oldest(tmp_path):
    async def body(h):
        for i in range(25):
            await add(h, f"s{i}")
        await tick(h)
        assert [len(r) for r in buttons(h)] == [8, 8, 8]
        first = offers(h)[0]
        assert first["state"] == "dropped" and len(offers(h, "open")) == 24
        assert (await tap(h, f"v:{first['id']}")).text == "Too late ⏱" and not removes(h)
    go(tmp_path, body)


def test_expiry_alone_never_edits_and_empty_panel_is_deleted(tmp_path):
    async def body(h):
        await add(h, "a")
        h.clock.advance(30)
        await add(h, "b")
        await tick(h)                                   # t=30: edit adds b
        n = len(edits(h))
        h.clock.advance(31)                             # t=61: a over, b open
        await tick(h)
        assert len(edits(h)) == n and len(flat(h)) == 2
        assert (await tap(h, flat(h)[0])).text == "Too late ⏱"
        h.clock.advance(30)                             # t=91: nothing open
        await tick(h)
        assert panel(h) is None and h.store.get("veto:panel") is None
    go(tmp_path, body)


def test_vetoed_button_goes_at_next_tick_others_stay(tmp_path):
    async def body(h):
        await add(h, "a"); await tick(h); await add(h, "b"); await tick(h)
        ids = flat(h)
        await tap(h, ids[0])
        assert flat(h) == ids                            # still on screen until the tick
        await tick(h)
        assert flat(h) == ids[1:]
    go(tmp_path, body)


def test_old_panel_is_reposted_with_all_open_offers(tmp_path):
    async def body(h):
        await add(h, "a")
        h.clock.advance(40); await add(h, "b"); await tick(h)      # edit
        h.clock.advance(30); await add(h, "c"); await tick(h)      # panel is 70 s old: repost
        assert len(sends_with_markup(h)) == 2
        assert len(panels(h)) == 1 and len(flat(h)) == 2             # b (t=40) and c (t=70); a is over
        assert h.store.get("veto:panel")["message_id"] == panel(h)[0]
    go(tmp_path, body)


def test_panel_deleted_by_a_person_is_resent_on_next_change(tmp_path):
    async def body(h):
        await add(h, "a")
        pid = panel(h)[0]
        h.fake.chat[(GROUP, pid)]["deleted"] = True
        assert panel(h) is None
        await tick(h)                                    # no change: no resend
        assert panel(h) is None
        await add(h, "b")
        await tick(h)
        assert panel(h) is not None and len(flat(h)) == 2
    go(tmp_path, body)


def test_send_failure_keeps_add_retries_and_alerts_unseen(tmp_path):
    async def body(h):
        h.fake.fail_next["send_message"] = [bad("Forbidden: no rights")] * 2
        m = await add(h, "a")
        assert (GROUP, m["message_id"], "\U0001F44D") in h.fake.reactions       # added and acknowledged anyway
        assert panel(h) is None and offers(h)[0]["shown_at"] is None
        await tick(h)                                    # within 15 s: no second try
        n = len([x for x in h.bot.of("SendMessage") if x.reply_markup is not None])
        assert n == 1
        h.clock.advance(20)
        await tick(h)
        assert panel(h) is not None                      # failures ran out: panel shown
    go(tmp_path, body)


def test_offers_never_shown_alert_unseen_once_and_resolve(tmp_path):
    async def body(h):
        h.fake.fail_next["send_message"] = [bad("Forbidden: no rights")] * 50
        await add(h, "a")
        h.clock.advance(61)
        await tick(h)
        assert [a for a in h.alerts if a[2] == "veto-unseen"] and offers(h)[0]["state"] == "expired"
        h.fake.fail_next["send_message"] = []
        h.clock.advance(1000)
        await add(h, "b")
        assert "veto-unseen" in h.resolved
    go(tmp_path, body)


def test_chat_flood_never_blocks_the_worker(tmp_path):
    async def body(h):
        await add(h, "first")
        h.clock.advance(61)
        await tick(h)                                   # panel deleted
        assert panel(h) is None
        h.fake.fail_next["send_message"] = [flood(30)]
        t0 = h.clock.now()
        await add(h, "a")
        assert h.h.stats["ok"] == 2 and h.clock.now() - t0 < 5   # nothing slept for the flood
        assert panel(h) is None
        h.clock.advance(31)
        await tick(h)
        assert panel(h) is not None
    go(tmp_path, body)


# ----------------------------------------------------------------------------- limits
def veto_removed(h):
    return h.store.db.execute("SELECT COUNT(*) FROM stickers WHERE removed_reason='veto'").fetchone()[0]


def vetoes(h, n, user):
    async def run_():
        res = []
        for i in range(n):
            await add(h, f"{user}-{i}")
            oid = offers(h, "open")[-1]["id"]
            res.append(await tap(h, f"v:{oid}", user=user))
        return res
    return run_()


def test_member_limited_to_5_owner_alerted_once_and_offer_stays_open(tmp_path):
    async def body(h):
        await add(h, "keep")
        res = await vetoes(h, 5, RANDO)
        assert all(r.text == "Removed \U0001F648" for r in res)
        await add(h, "x6"); await add(h, "x7")
        o6, o7 = offers(h, "open")[-2:]
        for o in (o6, o7):
            a = await tap(h, f"v:{o['id']}", user=RANDO)
            assert a.show_alert and a.text.startswith("Limit reached: 5 removals per 10 min")
        assert veto_removed(h) == 5
        assert [x["state"] for x in offers(h, "open")][-2:] == ["open", "open"]
        assert (await tap(h, f"v:{o6['id']}", user=OTHER)).text == "Removed \U0001F648"
        assert len([a for a in h.alerts if a[2] == "veto-limit"]) == 2   # sink sees each call; DM sink dedups
    go(tmp_path, body)


def test_limit_not_for_owner_and_trusted(tmp_path):
    async def body(h):
        await add(h, "keep")
        for u in (OWNER, FRIEND):
            assert all(r.text == "Removed \U0001F648" for r in await vetoes(h, 7, u))
        assert not [a for a in h.alerts if a[2] == "veto-limit"]
    go(tmp_path, body)


def test_limit_off_with_trust_members_or_zero(tmp_path):
    async def body(h):
        await add(h, "keep")
        assert all(r.text == "Removed \U0001F648" for r in await vetoes(h, 7, RANDO))
    go(tmp_path, body, VETO_LIMIT=0)
    sub = tmp_path / "t"; sub.mkdir()
    h = mk(sub)
    h.cfg.trust_members = True

    async def main():
        await h.h.start()
        await body(h)
    run(main())


def test_limit_window_slides_and_alert_resolves(tmp_path):
    async def body(h):
        await add(h, "keep")
        await vetoes(h, 5, RANDO)
        await add(h, "x")
        o = offers(h, "open")[-1]
        assert (await tap(h, f"v:{o['id']}", user=RANDO)).show_alert
        assert h.store.get("veto:limit_until") is not None
        h.clock.advance(601)
        await tick(h)
        assert h.store.get("veto:limit_until") is None and "veto-limit" in h.resolved
        await add(h, "y")
        o = offers(h, "open")[-1]
        assert (await tap(h, f"v:{o['id']}", user=RANDO)).text == "Removed \U0001F648"
    go(tmp_path, body)


def test_unknown_tapper_becomes_member_and_is_limited(tmp_path):
    async def body(h):
        await add(h, "keep")
        await vetoes(h, 5, 777)
        assert h.app.members.is_member(777)
        await add(h, "z")
        o = offers(h, "open")[-1]
        assert (await tap(h, f"v:{o['id']}", user=777)).show_alert
    go(tmp_path, body)


# ----------------------------------------------------------------------------- eligibility
def test_no_offer_for_dm_or_late_add(tmp_path):
    async def body(h):
        await h.dm(OWNER, "hi")
        await h.send(h.msg(user=OWNER, chat=OWNER, **h.sticker("dm1")))
        await h.drain()
        assert offers(h) == []
        await h.send(h.msg(user=RANDO, ts=1_700_000_000 - 3600, **h.sticker("old")))
        await h.drain()
        assert offers(h) == [] and not sends_with_markup(h)
    go(tmp_path, body)


def test_origin_matrix_on_added_hook(tmp_path):
    from stickerbot.hooks import Ctx

    async def body(h):
        await add(h, "base")
        row = h.store.sticker(offers(h)[0]["sticker_id"])
        h.store.db.execute("DELETE FROM veto_offers")
        fn = [f for _, o, f in h.app.hooks.fns["added"] if f.__name__ == "on_added"][0]
        for origin, expect in (("hoover", 1), ("steal", 1), ("command", 1), ("dm", 0), ("grab", 0), ("gallery", 0),
                               ("rebuild", 0), ("import", 0)):
            h.store.db.execute("DELETE FROM veto_offers")
            ctx = Ctx(job={"origin": origin}, kind="sticker", chat_id=GROUP, message_id=5)
            await fn(row, ctx)
            assert len(offers(h)) == expect, origin
        h.store.db.execute("DELETE FROM veto_offers")
        await fn(row, Ctx(job={"origin": "hoover"}, kind="sticker", chat_id=-5, message_id=5))
        await fn(row, Ctx(job={"origin": "hoover"}, kind="sticker", chat_id=GROUP, message_id=None))
        await fn(row, Ctx(job={"origin": "hoover"}, kind="sticker", chat_id=GROUP, message_id=5, late=True))
        assert offers(h) == []
    go(tmp_path, body)


def test_offer_for_steal_is_on_the_command_message(tmp_path):
    async def body(h):
        await add(h, "base")
        src = h.msg(user=RANDO, **h.sticker("zz"))
        cmd = await h.send(h.msg(user=FRIEND, text="/steal", reply=src))
        await h.drain()
        o = offers(h)[-1]
        assert o["message_id"] == cmd["message_id"]
        await tap(h, f"v:{o['id']}", user=RANDO)
        assert (GROUP, cmd["message_id"], "\U0001F648") in h.fake.reactions
    go(tmp_path, body)


def test_no_offer_for_dup_or_blocked(tmp_path):
    async def body(h):
        await add(h, "a")
        n = len(offers(h))
        await add(h, "a")                                 # exact duplicate
        assert len(offers(h)) == n
        await add(h, "keep")
        await h.send(h.msg(text="/undo"))                 # removes "keep"
        n = len(offers(h))
        await add(h, "keep")                              # blocked
        assert len(offers(h)) == n
    go(tmp_path, body)


# ----------------------------------------------------------------------------- interplay with removal
def test_removed_by_undo_closes_offer_and_button(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        await tick(h)
        await h.send(h.msg(text="/undo"))
        assert offers(h)[-1]["state"] == "closed"
        await tick(h)
        assert len(flat(h)) == 1
        oid = offers(h)[-1]["id"]
        assert (await tap(h, f"v:{oid}")).text == "Already removed \U0001F648" and not removes(h)
    go(tmp_path, body)


def test_tap_while_row_pending_is_requested_by_a_later_tick(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        o = offers(h)[0]
        batch = h.app.request("retag", [o["sticker_id"]], by="t", args={"add_tags": ["x"]})
        assert (await tap(h, f"v:{o['id']}")).text == "Removed \U0001F648"
        assert offers(h)[0]["requested"] == 0 and not removes(h)
        await tick(h)
        assert offers(h)[0]["requested"] == 0            # still busy
        await h.drain()                                  # retag finished
        await tick(h)
        assert offers(h)[0]["requested"] == 1 and len(removes(h)) == 1
    go(tmp_path, body)


def test_pending_remove_cancelled_is_requested_again(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        o = offers(h)[0]
        batch = h.app.request("remove", [o["sticker_id"]], by="t", delay=100)
        await tap(h, f"v:{o['id']}")
        assert offers(h)[0]["requested"] == 0
        h.app.cancel_batch(batch)
        await tick(h)
        assert offers(h)[0]["requested"] == 1 and len(removes(h)) == 1
    go(tmp_path, body)


def test_first_sticker_of_new_pack_never_empties_it(tmp_path):
    async def body(h):
        await add(h, "only")
        oid = offers(h)[0]["id"]
        await tap(h, f"v:{oid}")
        await h.drain()
        assert h.store.sticker(offers(h)[0]["sticker_id"])["status"] == "removed"
        assert [c for c in h.fake.calls if c[0] == "delete"] == [] and len(h.fake.sets[PACK]["stickers"]) == 1
        await add(h, "next")
        assert len([c for c in h.fake.calls if c[0] == "delete"]) == 1
    go(tmp_path, body)


def test_veto_blocks_rehoover_and_steal_revives_with_new_offer(tmp_path):
    async def body(h):
        await add(h, "a"); await add(h, "b")
        o = offers(h)[0]
        await tap(h, f"v:{o['id']}")
        await h.drain()
        await add(h, "a")
        assert h.store.sticker(o["sticker_id"])["status"] == "removed"
        await h.send(h.msg(user=FRIEND, text="/steal", reply=h.msg(user=RANDO, **h.sticker("a"))))
        await h.drain()
        assert h.store.sticker(o["sticker_id"])["status"] == "active"
        new = offers(h)[-1]
        assert new["id"] != o["id"] and new["sticker_id"] == o["sticker_id"] and new["state"] == "open"
        assert (await tap(h, f"v:{o['id']}", user=OTHER)).text == "Already removed \U0001F648"
    go(tmp_path, body)


def test_reaction_wins_over_default_thumbs_up(tmp_path):
    async def body(h):
        m = await add(h, "a"); await add(h, "b")
        o = offers(h)[0]
        await tap(h, f"v:{o['id']}")
        fn = [f for _, _, f in h.app.hooks.fns["outcome"] if f.__name__ == "on_outcome"][0]
        h.fake.reactions.clear()
        await fn({"_row_id": o["sticker_id"], "op": "add"}, "ok", "pack")
        assert h.fake.reactions == [(GROUP, m["message_id"], "\U0001F648")]
        h.fake.reactions.clear()
        await fn({"_row_id": offers(h)[1]["sticker_id"], "op": "add"}, "ok", "pack")   # not vetoed
        assert h.fake.reactions == []
    go(tmp_path, body)


def test_backward_clock_step_closes_offers(tmp_path):
    async def body(h):
        await add(h, "a")
        oid = offers(h)[0]["id"]
        h.clock.advance(-3600)
        assert (await tap(h, f"v:{oid}")).text == "Too late ⏱" and not removes(h)
        await tick(h)
        assert offers(h)[0]["state"] == "expired"
        h.clock.advance(3600)
        msg = {"message_id": 1, "date": 1, "chat": hp.chat(GROUP)}
        assert (await tap(h, f"v:{oid}", message=msg)).text == "Too late ⏱"
    go(tmp_path, body)


def test_add_hook_and_tick_race_send_one_panel(tmp_path):
    async def body(h):
        fn = [f for _, _, f in h.app.hooks.fns["added"] if f.__name__ == "on_added"][0]
        await add(h, "base")
        h.fake.chat.clear()
        h.store.delete("veto:panel")
        h.bot.sent.clear()
        from stickerbot.hooks import Ctx
        row = h.store.sticker(offers(h)[0]["sticker_id"])
        await asyncio.gather(tick(h), tick(h))
        assert len(sends_with_markup(h)) == 1
    go(tmp_path, body)


# ----------------------------------------------------------------------------- restart / disabled / status
def test_deadline_survives_restart_and_startup_tick_cleans(tmp_path):
    h = mk(tmp_path)

    async def first():
        await h.h.start()
        await add(h, "a"); await add(h, "b")
    run(first())
    oid = offers(h)[0]["id"]
    t0 = h.clock.now()
    h.store.db.close()

    h2 = mk(tmp_path)
    h2.clock.t = t0 + 20
    h2.fake.chat[(GROUP, h2.store.get("veto:panel")["message_id"])] = {"text": "x", "deleted": False, "edits": [], "kw": {}}

    async def second():
        await h2.h.start()
        await h2.app.hooks.fire("startup")
        a = await tap(h2, f"v:{oid}", message={"message_id": 1, "date": 1_700_000_000, "chat": hp.chat(GROUP)})
        assert a.text == "Removed \U0001F648" and len(removes(h2)) == 1
    run(second())
    h2.store.db.close()

    h3 = mk(tmp_path)
    h3.clock.t = t0 + 500

    async def third():
        await h3.h.start()
        await h3.app.hooks.fire("startup")
        assert [o["state"] for o in offers(h3)][1] == "expired"
        assert h3.store.get("veto:panel") is None
        assert not [a for a in h3.alerts if a[2] == "veto-unseen"]
        a = await tap(h3, "v:2", message={"message_id": 1, "date": 1, "chat": hp.chat(GROUP)})
        assert a.text == "Too late ⏱"
    run(third())


def test_disabled_feature_no_panel_hoovering_on_fallback_answers(tmp_path):
    h2 = hp.H(tmp_path, features=("veto",), features_disabled={"veto"})

    async def main():
        await h2.h.start()
        await h2.send(h2.msg(user=RANDO, **h2.sticker("a")))
        await h2.drain()
        assert h2.h.stats["ok"] == 1 and not [m for m in h2.bot.of("SendMessage") if m.reply_markup]
        await h2.feed(callback_query=hp.callback_query(RANDO, "v:1", {"message_id": 1, "date": 1, "chat": hp.chat(GROUP)}))
        assert len(h2.bot.of("AnswerCallbackQuery")) == 1
    run(main())


def test_status_line_and_alert_text_has_no_names(tmp_path):
    async def body(h):
        await add(h, "a")
        assert any(l.startswith("veto: 1 open, panel yes, 0 vetoed in 24 h, 0 waiting") for l in h.app.status_lines())
        await add(h, "keep")
        await vetoes(h, 6, RANDO)
        bodies = [a[1] for a in h.alerts if a[2] == "veto-limit"]
        assert bodies
        assert "5 in 600 s" in bodies[0] and str(RANDO) not in bodies[0]
    go(tmp_path, body)


def test_bad_settings_stop_the_feature_naming_the_variable(tmp_path):
    for var, val in (("VETO_SECONDS", 5), ("VETO_PER_ROW", 9), ("VETO_BUTTON_STYLE", "red"), ("VETO_REPLY", 2),
                     ("VETO_MAX_OFFERS", 0), ("VETO_LIMIT_WINDOW", 10)):
        d = tmp_path / var
        d.mkdir()
        h = mk(d, **{var: val})
        assert h.app.features["failed"] == ["veto"], var
