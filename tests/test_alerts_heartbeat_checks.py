"""Heartbeat pinger and start-up self-checks."""
import logging

import helpers as hp
from helpers import GROUP, OWNER, run
from stickerbot.features.alerts import net
from support_alerts import (PUSH_TOKEN, alert_dms, alive, env, make, owner_texts, running, servers, st)


def ticks(t, name="alerts-heartbeat"):
    return t.app.run_task_once(name)


# ---------------------------------------------------------------------------- heartbeat
def test_task_registered_only_with_a_usable_url_and_interval_floor(tmp_path):
    assert not any(n == "alerts-heartbeat" for n, _, _ in make(tmp_path).app._every)

    async def go():
        async with servers() as (_, push):
            (tmp_path / "a").mkdir()
            t = make(tmp_path / "a", env(None, push, HEARTBEAT_INTERVAL="1"))
            assert [(n, s) for n, s, _ in t.app._every if n == "alerts-heartbeat"] == [("alerts-heartbeat", 5)]
        (tmp_path / "b").mkdir()
        t = make(tmp_path / "b", {"HEARTBEAT_URL": "nope"})
        assert not any(n == "alerts-heartbeat" for n, _, _ in t.app._every)
        async with running(t):
            (dm,) = alert_dms(t)
            assert "setting HEARTBEAT_URL is invalid" in dm and "nope" not in dm.replace("alerts-config", "")
    run(go())


def test_pings_up_while_progress_is_ok_and_never_down(tmp_path):
    async def go():
        async with servers() as (_, push):
            t = make(tmp_path, env(None, push))
            async with running(t):
                alive(t)
                await ticks(t)
                assert push.requests == [{"token": PUSH_TOKEN, "query": [("status", "up"), ("msg", "ok queue 0 gates 0")]}]
                assert st(t).beat.ok_at is not None
                await t.send(t.msg(user=hp.FRIEND, chat=hp.FRIEND, **t.sticker("q1")))   # queued, not yet worked
                await ticks(t)
                assert push.requests[-1]["query"][1] == ("msg", "ok queue 1 gates 0")
    run(go())


def test_nothing_is_sent_when_polling_or_the_worker_is_stale(tmp_path):
    async def go():
        async with servers() as (_, push):
            t = make(tmp_path, env(None, push))
            async with running(t):
                await ticks(t)                                   # never polled
                alive(t)
                t.clock.advance(200)                             # polling and worker both stale
                await ticks(t)
                t.app.poll_ok_at = t.clock.now()                 # polling fine, worker file stale (stuck job)
                await ticks(t)
                t.h.heartbeat()
                t.app.poll_ok_at = t.clock.now() - 200           # worker fine, poller stuck
                await ticks(t)
                assert push.requests == []
    run(go())


def test_a_pasted_monitor_url_has_its_query_replaced_not_duplicated():
    u = net.push_url("http://h/api/push/tok?status=up&msg=OK&ping=&x=1", 3, 1)
    assert sorted(u.query.items()) == [("msg", "ok queue 3 gates 1"), ("status", "up"), ("x", "1")]
    assert len(u.query.getall("status")) == 1


def test_a_failing_monitor_is_recorded_not_raised_not_alerted_and_recovers(tmp_path):
    async def go():
        async with servers() as (_, push):
            t = make(tmp_path, {"HEARTBEAT_URL": push.url_for("wrong")})
            async with running(t):
                alive(t)
                for _ in range(10):
                    await ticks(t)
                assert (st(t).beat.fails, st(t).beat.fail_code) == (10, "http-404")
                assert alert_dms(t) == []
                st(t).cfg = type(st(t).cfg)(**{**st(t).cfg.__dict__, "heartbeat_url": push.url_for()})
                await ticks(t)
                assert st(t).beat.fails == 0 and st(t).beat.ok_at is not None
    run(go())


def test_heartbeat_url_and_token_never_appear_in_logs_or_messages(tmp_path, caplog):
    async def go():
        async with servers() as (_, push):
            t = make(tmp_path, {"HEARTBEAT_URL": push.url_for("secretseg")})
            async with running(t):
                alive(t)
                for _ in range(3):
                    await ticks(t)
                await t.dm(OWNER, "/alerts")
                await t.dm(OWNER, "/alerts test")
                await t.dm(OWNER, "/status")
                everything = " ".join(owner_texts(t))
                assert "secretseg" not in everything and "/api/push" not in everything
    with caplog.at_level(logging.DEBUG):
        run(go())
    ours = [r for r in caplog.records if r.name != "aiohttp.access"]       # the loopback fake server logs its own requests
    assert ours and not any("secretseg" in r.getMessage() or "/api/push" in r.getMessage() for r in ours)


# ---------------------------------------------------------------------------- self-checks
def getme_calls(t):
    return [m for n, m in t.bot.sent if n == "GetMe"]


def member_calls(t):
    return [m for n, m in t.bot.sent if n == "GetChatMember"]


def test_all_good_is_silent_and_asks_nothing_about_the_group(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            assert alert_dms(t) == [] and member_calls(t) == []
    run(go())


def test_privacy_mode_on_alerts_high_with_the_fix_and_flag_missing_counts_as_on(tmp_path):
    async def go():
        for sub, flag in (("a", False), ("b", None)):
            (tmp_path / sub).mkdir()
            t = make(tmp_path / sub)
            if flag is None:
                t.fake.me_flags.pop("can_read_all_group_messages")
            else:
                t.fake.me_flags["can_read_all_group_messages"] = flag
            async with running(t):
                (dm,) = alert_dms(t)
                assert "/setprivacy" in dm and "add it again" in dm
                assert [m.chat_id for m in member_calls(t)] == [GROUP]
    run(go())


def test_privacy_on_but_bot_is_group_admin_is_silent_and_lookup_failure_alerts(tmp_path):
    async def go():
        t = make(tmp_path)
        t.fake.me_flags["can_read_all_group_messages"] = False
        t.fake.chat_members[(GROUP, 999)] = "administrator"
        async with running(t):
            assert alert_dms(t) == []
        (tmp_path / "b").mkdir()
        t = make(tmp_path / "b")
        t.fake.me_flags["can_read_all_group_messages"] = False
        async with running(t):                                    # lookup fails (fake: user not found)
            assert len(alert_dms(t)) == 1
        (tmp_path / "c").mkdir()
        t = make(tmp_path / "c", group=None)
        t.fake.me_flags["can_read_all_group_messages"] = False
        async with running(t):
            assert len(alert_dms(t)) == 1 and member_calls(t) == []
    run(go())


def test_privacy_alert_recovers_at_the_next_start_and_is_not_repeated_by_restarts(tmp_path):
    async def go():
        for _ in range(2):
            t = make(tmp_path)
            t.fake.me_flags["can_read_all_group_messages"] = False
            async with running(t):
                pass
        assert len(alert_dms(t)) == 0                              # second start: gate remembers
        t = make(tmp_path)
        async with running(t):
            assert [x[0] for x in alert_dms(t)] == ["✅"]           # fixed in BotFather: one recovery
            assert t.store.db.execute("SELECT COUNT(*) c FROM alerts_gate").fetchone()["c"] == 0
    run(go())


def test_inline_flag_only_matters_when_search_is_loaded(tmp_path):
    async def go():
        t = make(tmp_path)
        t.fake.me_flags["supports_inline_queries"] = False
        async with running(t):
            assert alert_dms(t) == []
        (tmp_path / "b").mkdir()
        t = make(tmp_path / "b")
        t.fake.me_flags["supports_inline_queries"] = False
        t.app.services["search"] = object()
        async with running(t):
            (dm,) = alert_dms(t)
            assert "/setinline" in dm
    run(go())


def test_one_failing_rule_does_not_skip_the_others_and_getme_failure_is_silent(tmp_path):
    from stickerbot.features.alerts import checks

    async def go():
        t = make(tmp_path, {"NTFY_URL": "foo", "NTFY_TOPIC": "x"})
        t.fake.me_flags["can_read_all_group_messages"] = False

        async def boom(*a):
            raise RuntimeError("secret detail")
        orig = checks.privacy
        checks.privacy = boom
        try:
            async with running(t):
                assert any("NTFY_URL" in x for x in alert_dms(t))      # rule 3 still ran
        finally:
            checks.privacy = orig
        (tmp_path / "b").mkdir()
        t = make(tmp_path / "b")

        async def nope():
            raise RuntimeError("down")
        t.app.bot.get_me = nope
        t.h.bot_username = "x"
        await t.app.hooks.fire("startup")
        assert alert_dms(t) == []
        await t.app.close()
    run(go())
