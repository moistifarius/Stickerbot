"""Look-first: a mutation that may have been applied is never blindly resent."""
import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramServerError

from stickerbot import errors
from fakebot import M, bad, NAME_TAKEN, NOT_STARTED
from helpers import OWNER, RANDO, H, run

PACK = "stickies_1_by_hooverbot"


def net():
    return TelegramNetworkError(M, "connection reset")


def sticker_count(t, name=PACK):
    return len(t.fake.sets[name]["stickers"])


def calls(t, what):
    return [c for c in t.fake.calls if c[0] == what]


async def post(t, *uids):
    for u in uids:
        await t.send(t.msg(user=RANDO, **t.sticker(u)))
    await t.drain(advance=True)


def test_add_applied_but_reply_lost_is_not_added_twice(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        t.fake.fail_after["add"] = [net()]                         # applied, then the connection drops
        await post(t, "b")

    run(go())
    assert sticker_count(t) == 2 and len(calls(t, "add")) == 1     # exactly one add request
    assert t.store.sticker_for_uid("b")["status"] == "active" and t.store.is_seen("b")
    assert t.h.stats["ok"] == 2


def test_add_not_applied_is_resent_after_looking(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        t.fake.fail_next["add"] = [TelegramServerError(M, "502 bad gateway")]   # never applied
        await post(t, "b")

    run(go())
    assert sticker_count(t) == 2 and len(calls(t, "add")) == 2
    assert t.h.stats["ok"] == 2 and t.store.queue_size() == 0


def _stale_add(tmp_path, merges):
    t = H(tmp_path)
    t.fake.add_merges_silently = merges

    async def go():
        await t.h.start()
        await post(t, "a")
        t.fake.stale_get_set = True                                  # the re-read cannot show our add yet
        t.fake.fail_after["add"] = [net()]
        await post(t, "b")

    run(go())
    return t


def test_stale_listing_plus_merging_telegram_still_one_copy(tmp_path):
    t = _stale_add(tmp_path, merges=True)                            # the resend merges into the applied add
    assert sticker_count(t) == 2 and len(calls(t, "add")) == 2 and t.store.queue_size() == 0


def test_known_limit_stale_listing_without_merging_can_double_add(tmp_path):
    """Documented, not wanted: if a re-read is stale AND Telegram does not merge, the resend duplicates.
    docs/live-checks lists the two facts that decide this (does a read after our write lag; does add merge)."""
    t = _stale_add(tmp_path, merges=False)
    assert sticker_count(t) == 3


def test_create_applied_but_reply_lost_makes_one_pack_not_two(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        t.fake.fail_after["create"] = [net()]
        await post(t, "a")

    run(go())
    assert list(t.fake.sets) == [PACK] and sticker_count(t) == 1
    assert len(calls(t, "create")) == 1
    assert t.store.pack(PACK)["count"] >= 1 and t.store.is_seen("a")


def test_create_not_applied_is_retried_with_the_same_name(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        t.fake.fail_next["create"] = [net(), net()]
        await post(t, "a")

    run(go())
    assert list(t.fake.sets) == [PACK] and len(calls(t, "create")) == 3


def test_name_occupied_by_a_deleted_pack_moves_on_and_is_never_retried(tmp_path):
    t = H(tmp_path)
    t.fake.deleted_names.add("stickies_1_by_hooverbot")              # a pack we deleted long ago

    async def go():
        await t.h.start()
        await post(t, "a")

    run(go())
    assert list(t.fake.sets) == ["stickies_2_by_hooverbot"]
    assert t.store.burned("stickies_1_by_hooverbot")
    assert t.store.next_pack_index() == 3
    assert len(calls(t, "create")) == 2                             # tried 1 (occupied), made 2


@pytest.mark.allow_delete_set
def test_a_deleted_pack_name_is_never_reused_after_rebuild_delete(tmp_path):
    from types import SimpleNamespace as NS
    t = H(tmp_path)
    t.fake.sets["stickies_1_by_hooverbot"] = {"title": "S1", "stickers": [NS(
        file_id="o1", file_unique_id="ou1", type="regular", is_animated=False, is_video=False, emoji="🙂")]}

    async def go():
        await t.h.start()
        await t.dm(OWNER, "/rebuild start")
        await t.drain(advance=True)
        await t.dm(OWNER, "/rebuild delete yes")
        assert "stickies_1_by_hooverbot" not in t.fake.sets
        t.store.db.execute("DELETE FROM packs")                    # even if every pack row were gone
        t.fake.sets.clear()
        await post(t, "z")

    run(go())
    assert "stickies_1_by_hooverbot" not in t.fake.sets
    assert all(int(n.split("_")[1]) >= 2 for n in t.fake.sets)


def test_owner_who_never_pressed_start_keeps_jobs_queued_and_alerts_once(tmp_path):
    t = H(tmp_path)
    t.fake.owner_started = False

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.drain()
        assert t.store.queue_size() == 2 and t.fake.sets == {}     # nothing dropped, nothing failed
        t.clock.advance(400)
        await t.drain()
        alerts = [x for x in t.bot.texts() if "has not started" in x]
        assert len(alerts) == 1                                     # rate limited
        t.fake.owner_started = True
        t.clock.advance(400)
        await t.drain(advance=True)

    run(go())
    assert sticker_count(t) == 2 and t.h.stats["fail"] == 0
    assert (OWNER, ) == tuple({m[0] for m in t.fake.messages if "has not started" in m[1]})


def test_error_strings_classify():
    assert errors.is_name_taken("Bad Request: sticker set name is already occupied")
    assert errors.is_name_taken("Bad Request: SHORTNAME_OCCUPY_FAILED")
    for s in ("Bad Request: user not found", "Forbidden: bot can't have no access to the user",
              "Bad Request: have no access to the user", "Bad Request: PEER_ID_INVALID",
              "Bad Request: USER_ID_INVALID", "Forbidden: bot was blocked by the user"):
        assert errors.is_owner_unreachable(s), s
    assert not errors.is_owner_unreachable("Bad Request: STICKER_PNG_DIMENSIONS")
    assert errors.is_full("Bad Request: STICKERS_TOO_MUCH") and errors.is_missing_set("Bad Request: STICKERSET_INVALID")
    assert errors.is_file_error("Bad Request: STICKER_VIDEO_NOWEBM") and errors.is_emoji_error("invalid sticker emojis")
    assert errors.has("Already Occupied", "already occupied")      # case-insensitive both ways


def test_retry_after_is_logged_and_waited_out(tmp_path, caplog):
    from fakebot import flood
    t = H(tmp_path)

    async def go():
        await t.h.start()
        t.fake.fail_next["add"] = [flood(7)]
        await post(t, "a", "b")

    import logging
    with caplog.at_level(logging.WARNING, logger="stickerbot"):
        run(go())
    assert any("retry_after=7" in r.getMessage() for r in caplog.records)
    assert sticker_count(t) == 2
    assert calls(t, "get_sticker_set")                               # looked at the pack before resending


def test_edits_are_idempotent_and_simply_retried_on_network_errors(tmp_path):
    from aiogram.methods import SetStickerKeywords
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        sid = t.fake.sets[PACK]["stickers"][0].file_id
        t.fake.fail_next["set_keywords"] = [net(), net()]
        await t.h.edit(lambda: t.bot.set_sticker_keywords(sid, ["cat", "pet"]), "set keywords")
        return sid

    run(go())
    assert t.fake.sets[PACK]["stickers"][0].keywords == ["cat", "pet"]
    assert len(calls(t, "set_keywords")) == 3                      # two failures, then the retry that worked


def _reads_fail_after_a_send(t, kind, n=6):
    """get_sticker_set fails (network) once a `kind` request has been made: the usual picture in an outage."""
    real = t.fake.get_sticker_set
    left = {"n": n}

    async def flaky(name):
        if any(c[0] == kind for c in t.fake.calls) and left["n"] > 0:
            left["n"] -= 1
            raise net()
        return await real(name)
    t.fake.get_sticker_set = flaky


def test_add_applied_and_the_reread_also_fails_is_still_one_copy_after_the_retry(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        _reads_fail_after_a_send(t, "add")
        t.fake.fail_after["add"] = [net()]                           # applied, reply lost...
        await post(t, "b")                                           # ...and the look-first re-read keeps failing

    run(go())
    assert sticker_count(t) == 2 and len(calls(t, "add")) == 1        # a made the pack; b was sent ONCE, never blindly resent
    assert t.store.sticker_for_uid("b")["status"] == "active" and not t.store.db.execute("SELECT 1 FROM kv WHERE key LIKE 'inflight:%'").fetchone()
    assert t.h.stats["ok"] == 2 and t.store.queue_size() == 0


def test_create_applied_and_the_reread_also_fails_is_not_added_twice_after_the_retry(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        _reads_fail_after_a_send(t, "create")
        t.fake.fail_after["create"] = [net()]
        await post(t, "a")

    run(go())
    assert list(t.fake.sets) == [PACK] and sticker_count(t) == 1     # not adopted-and-added-again
    assert len(calls(t, "create")) == 1 and calls(t, "add") == []
    assert t.store.is_seen("a") and t.store.pack(PACK) is not None and not t.store.db.execute("SELECT 1 FROM kv WHERE key LIKE 'inflight:%'").fetchone()


def test_in_flight_marker_survives_a_restart(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        _reads_fail_after_a_send(t, "add", n=100)                    # reads never work in this "run"
        t.fake.fail_after["add"] = [net()]
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.h.run_once()                                         # deferred: marker written, nothing resent
        assert t.store.queue_size() == 1 and t.store.inflight_get("add", "b") is not None
        assert len(calls(t, "add")) == 1                            # b was sent once (a made the pack)

    run(go())
    t2 = H(tmp_path)                                                 # "restart": same database, reads work again
    t2.fake.sets = t.fake.sets
    t2.fake.deleted_names = t.fake.deleted_names

    async def go2():
        await t2.h.start()
        await t2.drain(advance=True)

    run(go2())
    assert sticker_count(t2) == 2 and len(calls(t2, "add")) == 0     # the retry only looked, never sent
    assert t2.store.inflight_get("add", "b") is None


def test_manual_addition_is_not_mistaken_for_our_add(tmp_path):
    from types import SimpleNamespace as NS
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        # the owner adds a sticker by hand; our next add reads the pack first (fresh `before`) ...
        t.fake.sets[PACK]["stickers"].append(NS(file_id="hand", file_unique_id="hand_uid", type="regular",
                                                is_animated=False, is_video=False, emoji="🙂", keywords=[]))
        await t.h.start()                                             # ... because discovery re-reads the packs
        t.fake.fail_next["add"] = [net()]                             # NOT applied
        await post(t, "b")

    run(go())
    assert sticker_count(t) == 3 and t.store.is_seen("b")            # b really landed (resent), hand sticker kept
    assert len(calls(t, "add")) == 2                                  # the failed attempt and the resend
