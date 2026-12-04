"""Best-of at dispatcher level: the refresh job, the pack copies, /bestof, roles, failures, abuse."""
import pytest
from aiogram.exceptions import TelegramNetworkError

import helpers as hp
from fakebot import M, bad
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, run
from support_bestof import OP, best_writes, calls, make, members, pack_uids, refresh, seed, sid, use

BEST = "best_1_by_hooverbot"


async def started(t):
    await t.h.start()


def three(t, uses=(5, 4, 3)):
    """a, b, c hoovered and used `uses` times (plus the one use of the post itself)."""
    async def go():
        await started(t)
        await seed(t, "a", "b", "c")
        for u, n in zip("abc", uses):
            use(t, u, n)
    run(go())


# ------------------------------------------------------------------ the refresh
def test_nothing_used_often_enough_makes_no_pack_and_no_telegram_call(tmp_path):
    t = make(tmp_path)

    async def go():
        await started(t)
        await seed(t, "a")                                  # one use: below BESTOF_MIN_USES=2
        before = len(t.fake.calls)
        await refresh(t)
        return before

    before = run(go())
    assert t.store.kind_packs("bestof") == [] and BEST not in t.fake.sets
    assert not t.store.db.execute("SELECT 1 FROM jobs").fetchone()
    assert len(t.fake.calls) == before                       # not even a read


def test_no_group_bound_means_no_refresh_job(tmp_path):
    t = make(tmp_path, group=None)

    async def go():
        await started(t)
        await t.app.run_task_once("bestof-refresh")

    run(go())
    assert not t.store.db.execute("SELECT 1 FROM jobs WHERE op=?", (OP,)).fetchone()


def test_first_refresh_builds_the_pack_posts_the_link_once_and_the_top_sticker_is_first(tmp_path):
    t = make(tmp_path)
    three(t)

    async def go():
        await refresh(t)
        await refresh(t)                                    # nothing changed: nothing is done, nothing re-announced

    run(go())
    ids = {sid(t, "a"), sid(t, "b"), sid(t, "c")}
    assert members(t) == ids and len(t.fake.sets[BEST]["stickers"]) == 3
    assert t.fake.sets[BEST]["title"] == "Best of" and t.fake.sets[BEST]["stickers"][0].source == "upload"
    links = [m for m in t.bot.texts() if "addstickers/best_" in m]
    assert links == ["Best-of pack: https://t.me/addstickers/" + BEST]
    assert [m for c, m in t.fake.messages if c == GROUP and "addstickers/best_" in m] == links
    # most used (a) is at position 0 through its copy
    first = t.store.db.execute("SELECT sticker_id FROM copies WHERE uid=?", (pack_uids(t)[0],)).fetchone()
    assert first["sticker_id"] == sid(t, "a")
    assert len(best_writes(t)) == 3
    assert not calls(t, "delete") and not calls(t, "replace")


def test_a_copy_that_is_used_counts_for_the_original_and_is_not_hoovered(tmp_path):
    t = make(tmp_path)
    three(t)

    async def go():
        await refresh(t)
        copy_uid = pack_uids(t)[1]
        before = t.store.sticker(sid(t, "b"))["use_count"] + t.store.sticker(sid(t, "c"))["use_count"]
        await t.send(t.msg(user=RANDO, **t.sticker(copy_uid)))
        await t.drain(advance=True)
        return before

    before = run(go())
    after = sum(t.store.sticker(sid(t, u))["use_count"] for u in "bc")
    assert after == before + 1 and t.store.db.execute("SELECT COUNT(*) n FROM stickers").fetchone()["n"] == 3


def test_replace_in_a_full_pack_swaps_membership_only(tmp_path):
    t = make(tmp_path, BESTOF_SIZE=2)
    three(t, uses=(5, 4, 1))                                # c (2 uses) misses the top 2... a:6 b:5 c:2

    async def go():
        await refresh(t)
        assert members(t) == {sid(t, "a"), sid(t, "b")}
        use(t, "c", 10)                                     # c: 12 uses, b falls to the bottom
        await refresh(t)

    run(go())
    assert members(t) == {sid(t, "a"), sid(t, "c")}
    assert len(calls(t, "replace")) == 1 and len(t.fake.sets[BEST]["stickers"]) == 2
    assert not calls(t, "delete") and not t.fake.delete_set_calls


def test_entrants_wait_for_the_archived_file_and_a_copy_failure_skips_them_after_two_tries(tmp_path):
    t = make(tmp_path, BESTOF_SIZE=3)
    three(t)

    async def go():
        await refresh(t)
        await seed(t, "d")
        use(t, "d", 30)
        row = t.store.sticker(sid(t, "d"))
        (tmp_path / "archive" / row["archive"]).unlink()      # the file went missing on disk
        await refresh(t)

    run(go())
    assert sid(t, "d") not in members(t) and len(members(t)) == 3
    assert t.store.get("bestof:skip") == {str(sid(t, "d")): pytest.approx(t.clock.now(), abs=8 * 86400)}
    assert any("1 sticker(s) could not be copied and are skipped for 7 days" in m for m in t.bot.texts())
    # skipped for 7 days: no second try now
    n = len(t.fake.calls)

    async def again():
        await refresh(t)
    run(again())
    assert sid(t, "d") not in members(t)
    assert not calls(t, "replace") and not any(c[0] in ("add", "create") for c in t.fake.calls[n:])


def test_removal_drops_the_copy_and_the_next_refresh_fills_the_hole(tmp_path):
    t = make(tmp_path, BESTOF_SIZE=3)
    three(t)

    async def go():
        await seed(t, "d")
        use(t, "d", 1)                                      # d: 2 uses, an eligible entrant waiting
        await refresh(t)
        assert sid(t, "d") not in members(t)                # pack of 3 is full of better stickers
        await t.h.remove_row(sid(t, "b"), by="veto", reason="veto")
        assert sid(t, "b") not in members(t)                # the copy is dropped at once
        await refresh(t)

    run(go())
    assert members(t) == {sid(t, "a"), sid(t, "c"), sid(t, "d")} and len(t.fake.sets[BEST]["stickers"]) == 3
    assert not t.fake.delete_set_calls


def test_lowering_the_size_removes_at_most_max_changes_per_run_and_never_the_last_sticker(tmp_path):
    t = make(tmp_path, BESTOF_SIZE=3, BESTOF_MAX_CHANGES=1)
    three(t)

    async def go():
        await refresh(t)
    run(go())
    # settings are read at start-up: a fresh app on the same data with size 1
    t2 = make(tmp_path, BESTOF_SIZE=1, BESTOF_MAX_CHANGES=1)
    t2.fake.sets, t2.fake.deleted_names, t2.fake.files = t.fake.sets, t.fake.deleted_names, t.fake.files

    async def go2():
        await t2.h.start()
        await refresh(t2)
    run(go2())
    assert len(members(t2)) == 1 and len(t.fake.sets[BEST]["stickers"]) == 1
    assert members(t2) == {sid(t2, "a")}
    assert not t.fake.delete_set_calls


def test_a_copy_deleted_by_hand_is_forgotten_and_added_again(tmp_path):
    t = make(tmp_path)
    three(t)

    async def go():
        await refresh(t)
        victim = t.fake.sets[BEST]["stickers"][2]
        t.fake.sets[BEST]["stickers"].remove(victim)
        t.clock.advance(3600)                               # old enough that a lagging listing cannot explain it
        await refresh(t)
        return victim

    victim = run(go())
    assert len(members(t)) == 3 and len(t.fake.sets[BEST]["stickers"]) == 3
    assert victim.file_unique_id not in pack_uids(t)


def test_a_sticker_added_to_the_pack_by_hand_is_left_alone(tmp_path):
    t = make(tmp_path)
    three(t)

    async def go():
        await refresh(t)
        from types import SimpleNamespace as NS
        t.fake.sets[BEST]["stickers"].append(NS(file_id="hand", file_unique_id="handuid", type="regular",
                                                is_animated=False, is_video=False, emoji="🙂", source="upload",
                                                format="static", key=("x", "y"), keywords=[]))
        t.clock.advance(3600)
        await refresh(t)

    run(go())
    assert "handuid" in pack_uids(t) and len(members(t)) == 3 and not calls(t, "delete")


def test_a_lost_reply_never_adds_twice(tmp_path):
    t = make(tmp_path)
    three(t)
    t.fake.fail_after["add"] = [TelegramNetworkError(M, "reset")]

    async def go():
        await refresh(t)

    run(go())
    assert len(t.fake.sets[BEST]["stickers"]) == 3 and len(members(t)) == 3
    assert len(set(pack_uids(t))) == 3


def test_a_transient_failure_resumes_without_repeating_finished_changes(tmp_path):
    t = make(tmp_path)
    three(t)
    t.fake.fail_next["add"] = [TelegramNetworkError(M, "reset")] * 1

    async def go():
        await refresh(t)
        await refresh(t)

    run(go())
    assert len(t.fake.sets[BEST]["stickers"]) == 3 and len(members(t)) == 3


def test_replace_refused_because_the_copy_is_gone_forgets_it_and_adds_instead(tmp_path):
    t = make(tmp_path, BESTOF_SIZE=2)
    three(t, uses=(5, 4, 1))

    async def go():
        await refresh(t)
        use(t, "c", 20)
        # the copy of b vanishes right before the replace (listing still shows it: stale read)
        t.fake.fail_next["replace"] = [bad("STICKER_INVALID")]
        await refresh(t)

    run(go())
    assert members(t) == {sid(t, "a"), sid(t, "c")}
    assert len(t.fake.sets[BEST]["stickers"]) == 2 and len(calls(t, "replace")) == 1   # one refused replace, then an add


def test_edits_that_change_file_ids_are_followed(tmp_path):
    t = make(tmp_path)
    t.fake.edits_change_ids = True
    three(t, uses=(5, 1, 2))                               # a is the top and goes in first

    async def go():
        await refresh(t)
        use(t, "b", 20)                                    # now b is the top: it moves to position 0, its id changes
        await refresh(t)
        await refresh(t)

    run(go())
    for c in t.store.db.execute("SELECT * FROM copies WHERE kind='bestof'"):
        assert c["file_id"] in [s.file_id for s in t.fake.sets[BEST]["stickers"]]
    assert t.fake.sets[BEST]["stickers"][0].file_unique_id == t.store.db.execute(
        "SELECT uid FROM copies WHERE sticker_id=?", (sid(t, "b"),)).fetchone()["uid"]
    assert len(calls(t, "set_position")) == 1                # one edit, no reorder of the rest


def test_only_position_zero_is_ever_set_and_ties_do_not_flap(tmp_path):
    t = make(tmp_path)
    three(t, uses=(2, 2, 2))

    async def go():
        await refresh(t)
        await refresh(t)
        await refresh(t)

    run(go())
    assert all(c[2] == 0 for c in calls(t, "set_position")) and len(calls(t, "set_position")) <= 1


def test_pack_lost_waits_a_day_then_builds_a_new_one_with_a_new_name(tmp_path):
    t = make(tmp_path)
    three(t)

    async def go():
        await refresh(t)
        del t.fake.sets[BEST]
        t.fake.deleted_names.add(BEST)
        await refresh(t)                                    # absence seen: waiting, nothing changes
        assert members(t) and BEST not in t.fake.sets
        t.clock.advance(25 * 3600)
        await refresh(t)

    run(go())
    assert "best_2_by_hooverbot" in t.fake.sets and len(t.fake.sets["best_2_by_hooverbot"]["stickers"]) == 3
    assert any("Best-of pack best_1_by_hooverbot is gone on Telegram; a new one is being built" in m
               for m in t.bot.texts())
    assert any("best_2_by_hooverbot" in m for m in t.bot.texts() if "addstickers" in m)
    assert not t.fake.delete_set_calls


def test_same_document_pauses_with_an_alert_and_the_switch_resumes(tmp_path):
    t = make(tmp_path)
    # Telegram gives an upload of the same bytes the same sticker id as the original
    real = t.fake._mk

    def mk(inp, st="regular"):
        s = real(inp, st)
        if hasattr(inp.sticker, "data"):
            s.file_unique_id = "doc" + inp.format + str(len(inp.sticker.data))
        return s
    t.fake._mk = mk
    three(t)
    # the main stickers share the rule: give them the same uid as their copies will get
    for u in "abc":
        row = t.store.sticker_for_uid(u)
        data = t.h.archive.read(row["archive"])
        t.store.db.execute("UPDATE stickers SET pack_uid=? WHERE id=?", (f"docstatic{len(data)}", row["id"]))

    async def go():
        await refresh(t)

    run(go())
    assert t.store.get("bestof:paused") == "same-document"
    assert any("Best-of is paused: Telegram kept the sticker id of a copy. Set BESTOF_ALLOW_SAME_DOCUMENT=1 to resume."
               in m for m in t.bot.texts())
    n = len(best_writes(t))

    async def again():
        await refresh(t)
    run(again())
    assert len(best_writes(t)) == n            # paused: nothing more is sent
    assert "PAUSED (same document)" in "\n".join(t.app.status_lines())


def test_a_failed_refresh_alerts_the_owner_once_and_success_resolves(tmp_path):
    from stickerbot.engine import Permanent
    t = make(tmp_path)
    three(t)
    real = t.h.get_set
    broken = {"on": False}

    async def get_set(name):
        if broken["on"]:
            raise Permanent("boom")
        return await real(name)
    t.h.get_set = get_set

    def alerts():
        return [x for x in t.bot.texts() if "Best-of refresh failed" in x]

    async def go():
        await t.h.start()

        async def tick():
            await t.app.run_task_once("bestof-refresh")
            t.clock.advance(2)
            await t.drain(advance=True)
        await refresh(t)                                    # builds the pack
        broken["on"] = True
        await tick()
        await tick()
        assert len(alerts()) == 1                           # one DM per hour until resolved
        broken["on"] = False
        await refresh(t)                                    # ok: resolves the alert
        broken["on"] = True
        await tick()

    run(go())
    assert len(alerts()) == 2 and alerts()[0].startswith("⚠️")


# ------------------------------------------------------------------ /bestof
def say(t, user, text, chat=GROUP):
    async def go():
        await t.h.start()
        await t.send(t.msg(user=user, chat=chat, text=text))
    run(go())


def test_bestof_before_anything_is_built(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.dm(OWNER, "/bestof")

    run(go())
    assert t.bot.texts()[-1].splitlines() == ["Best-of pack: not built yet.",
                                              "No sticker has been used 2 times in the group yet."]


def test_bestof_shows_link_counts_age_and_top_ten_to_a_member_in_the_group(tmp_path):
    t = make(tmp_path)
    three(t)

    async def go():
        await refresh(t)
        t.clock.advance(7300)
        await t.send(t.msg(user=RANDO, text="/bestof extra words are ignored"))

    run(go())
    out = t.bot.texts()[-1]
    assert out.splitlines()[:2] == ["Best-of pack: https://t.me/addstickers/" + BEST,
                                    "3 of 120 stickers, refreshed 2 h ago."]
    assert out.splitlines()[2:] == ["Most used in the group:", "1. 😂 6×", "2. 😂 5×", "3. 😂 4×"]
    msg = [m for m in t.bot.of("SendMessage") if m.text == out][0]
    assert msg.disable_notification and msg.reply_parameters is not None      # one silent reply in the group


def test_bestof_in_the_group_has_a_cooldown_with_a_reaction(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, text="/bestof"))
        await t.send(t.msg(user=FRIEND, text="/bestof"))
        t.clock.advance(61)
        await t.send(t.msg(user=RANDO, text="/bestof"))
        await t.dm(RANDO, "/bestof")                        # private chats have no cooldown
        await t.dm(RANDO, "/bestof")

    run(go())
    texts = [x for x in t.bot.texts() if x.startswith("Best-of pack")]
    assert len(texts) == 4 and t.bot.reacts() == ["👌"]


def test_bestof_is_for_members_only(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await t.dm(OTHER, "/bestof")                            # a stranger in a DM: nothing
        await t.send(t.msg(user=RANDO, chat=-555, text="/bestof"))   # some other group: nothing
        n = len(t.bot.texts())
        await t.send(t.msg(user=OTHER, text="/bestof"))         # posting in the bound group makes a member
        return n

    n = run(go())
    assert n == 0 and len([x for x in t.bot.texts() if x.startswith("Best-of pack")]) == 1


def test_bestof_is_registered_with_the_member_role_and_absent_when_disabled(tmp_path):
    t = make(tmp_path)
    assert t.app.commands["bestof"].role == "member"
    t2 = hp.H(tmp_path / "x", features=["bestof"], features_disabled={"bestof"})
    assert "bestof" not in t2.app.commands and OP not in t2.h.ops


def test_status_line_before_and_after_a_refresh(tmp_path):
    t = make(tmp_path)
    three(t)
    assert "bestof: not refreshed yet" in t.app.status_lines()

    async def go():
        await refresh(t)
        t.clock.advance(120)

    run(go())
    line = [x for x in t.app.status_lines() if x.startswith("bestof:")][0]
    assert line == f"bestof: 3/120 in {BEST}, refreshed 2 min ago, last +3 -0, pending 0, skipped 0"


def test_the_pack_link_goes_to_the_owner_when_no_group_is_bound(tmp_path):
    t = make(tmp_path, group=None)

    async def go():
        await t.h.start()
        for i, u in enumerate("ab"):
            t.fake.files["F" + u] = hp.webp_bytes((i * 90, 0, 0))
            await t.send(t.msg(user=OWNER, chat=OWNER, **t.sticker(u)))
        await t.drain(advance=True)
        for u in "ab":
            use(t, u, 3)
        await t.app.run_task_once("bestof-refresh")         # no group: the timer queues nothing
        assert not t.store.db.execute("SELECT 1 FROM jobs WHERE op=?", (OP,)).fetchone()
        t.app.enqueue(OP, {}, dedup="manual")
        await refresh(t)

    run(go())
    assert len(members(t)) == 2
    assert [m for c, m in t.fake.messages if "addstickers/best_" in m] == ["Best-of pack: https://t.me/addstickers/" + BEST]
    assert all(c == OWNER for c, m in t.fake.messages if "addstickers/best_" in m)
    assert not t.fake.delete_set_calls
