"""Alert gate (first / reminder / recovered, persisted), ntfy sink and the owner-DM fallback."""
import asyncio
import html
import logging

import pytest

from stickerbot.features.alerts import core

import helpers as hp
from helpers import OWNER, run
from support_alerts import (NTFY_TOKEN, TOPIC, FakeNtfy, alert_dms, env, make, owner_texts, running, servers, st)


def test_default_env_replaces_the_dm_sink_and_makes_no_http_request(tmp_path):
    t = make(tmp_path)
    assert len(t.app.alert_sinks) == 1 and t.app.alert_sinks[0] != t.app._owner_dm_sink
    assert st(t).cfg.ntfy_on is False and not any(n == "alerts-heartbeat" for n, _, _ in t.app._every)


def test_ntfy_posts_json_to_the_root_with_exact_body_and_no_auth_header(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, env(ntfy))
            async with running(t):
                await t.app.alert("stickerbot: disk", "10% left", key="disk")
                assert len(ntfy.requests) == 1
                r = ntfy.requests[0]
                assert r["json"] == {"topic": TOPIC, "title": "stickerbot: disk", "message": "10% left",
                                     "tags": ["warning"]}
                assert "Authorization" not in r["headers"]
                assert alert_dms(t) == []                       # delivered: the owner's DM stays empty
                assert st(t).ntfy.ok_at is not None
    run(go())


def test_ntfy_bearer_header_only_with_token_and_priority_words_map(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, env(ntfy, NTFY_TOKEN=NTFY_TOKEN))
            async with running(t):
                for i, prio in enumerate(["high", "urgent", "min", "bogus", "default"]):
                    await t.app.alert("t", "b", key=f"k{i}", priority=prio)
                assert all(r["headers"]["Authorization"] == f"Bearer {NTFY_TOKEN}" for r in ntfy.requests)
                assert [r["json"].get("priority") for r in ntfy.requests] == [4, 5, 1, None, None]
    run(go())


def test_resolved_delivery_has_check_tag_and_is_never_high(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, env(ntfy))
            async with running(t):
                await t.app.alert("stickerbot: x", "broken", key="x", priority="urgent")
                await t.app.resolve("x")
                a, b = [r["json"] for r in ntfy.requests]
                assert a["priority"] == 5 and b["tags"] == ["white_check_mark"]
                assert b.get("priority", 3) <= 3 and b["message"] == "recovered" and b["title"] == "stickerbot: x"
    run(go())


def test_title_and_message_are_cut(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, env(ntfy))
            async with running(t):
                await t.app.alert("T" * 300, "m" * 5000, key="long")
                j = ntfy.requests[0]["json"]
                assert len(j["title"]) == 200 and len(j["message"]) == 3500
    run(go())


def test_ntfy_failure_falls_back_to_the_owner_dm_with_a_code(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            ntfy.status = 500
            t = make(tmp_path, env(ntfy))
            async with running(t):
                await t.app.alert("stickerbot: x", "it broke <b>", key="x")
                assert len(alert_dms(t)) == 1 and "it broke &lt;b&gt;" in alert_dms(t)[0]
                assert (st(t).ntfy.fail_code, st(t).ntfy.fails) == ("http-500", 1)
    run(go())


def test_ntfy_unreachable_timeout_and_redirect_are_failures_not_exceptions(tmp_path, monkeypatch):
    async def go():
        dead = await FakeNtfy().start()
        url = dead.url
        await dead.stop()
        t = make(tmp_path, {"NTFY_URL": url, "NTFY_TOPIC": TOPIC})
        async with running(t):
            await t.app.alert("a", "b", key="a")
            assert st(t).ntfy.failing and st(t).ntfy.fail_code.isalpha() and len(alert_dms(t)) == 1
        async with servers() as (ntfy, _):
            monkeypatch.setattr(core, "HTTP_TIMEOUT", 0.2)
            ntfy.delay = 2.0
            (tmp_path / "b").mkdir()
            t = make(tmp_path / "b", env(ntfy))
            async with running(t):
                await t.app.alert("a", "b", key="a")
                assert st(t).ntfy.fail_code == "timeout" and len(alert_dms(t)) == 1
            ntfy.delay, ntfy.status = 0.0, 302
            (tmp_path / "c").mkdir()
            t = make(tmp_path / "c", env(ntfy))
            async with running(t):
                await t.app.alert("a", "b", key="a")
                assert st(t).ntfy.fail_code == "http-302" and len(ntfy.requests) == 2   # not followed
    run(go())


def test_bad_or_half_set_ntfy_settings_turn_it_off_and_alert_the_owner(tmp_path):
    async def go():
        for sub, e, name in (("a", {"NTFY_URL": "foo", "NTFY_TOPIC": TOPIC}, "NTFY_URL"),
                             ("b", {"NTFY_URL": "http://127.0.0.1:9"}, "NTFY_TOPIC"),
                             ("c", {"NTFY_TOPIC": TOPIC}, "NTFY_URL")):
            (tmp_path / sub).mkdir()
            t = make(tmp_path / sub, e)
            async with running(t):
                (dm,) = alert_dms(t)
                assert f"setting {name} is missing or invalid" in dm
                assert "foo" not in dm.replace("alerts-config", "") and TOPIC not in dm
                assert st(t).cfg.ntfy_on is False
    run(go())


def test_failure_logs_once_then_debug_then_recovery(tmp_path, caplog):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, env(ntfy))
            async with running(t):
                ntfy.status = 500
                for i in range(3):
                    await t.app.alert("a", "b", key=f"k{i}")
                ntfy.status = 200
                await t.app.alert("a", "b", key="k9")
    with caplog.at_level(logging.DEBUG, logger="stickerbot.alerts"):
        run(go())
    mine = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "stickerbot.alerts"
            and r.getMessage().startswith("ntfy publish")]
    assert [m for m in mine if m[0] == logging.WARNING] == [(logging.WARNING, "ntfy publish failed: http-500")]
    assert sum(1 for m in mine if m[0] == logging.DEBUG and "failed again" in m[1]) == 2
    assert [m[1] for m in mine if m[0] == logging.INFO] == ["ntfy publish works again"]


# ---------------------------------------------------------------------------- the gate
def test_gate_first_suppresses_reminds_and_recovers(tmp_path):
    t = make(tmp_path, {"ALERT_REMIND_HOURS": "2"})

    async def go():
        async with running(t):
            await t.app.alert("Down", "one", key="k")
            await t.app.alert("Down", "two", key="k")
            t.clock.advance(3600)
            await t.app.alert("Down", "three", key="k")
            assert len(alert_dms(t)) == 1                        # inside the interval
            t.clock.advance(3601)
            await t.app.alert("Down", "four", key="k")
            assert len(alert_dms(t)) == 2 and "four" in alert_dms(t)[1]
            await t.app.resolve("k")
            assert len(alert_dms(t)) == 3 and alert_dms(t)[2].startswith("✅")
            await t.app.resolve("k")                              # nothing open: silent
            assert len(alert_dms(t)) == 3
            await t.app.alert("Down", "five", key="k")            # a new first
            assert len(alert_dms(t)) == 4
    run(go())


def test_gate_survives_a_restart_and_recovers_after_it(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await t.app.alert("Down", "one", key="k")
        t2 = make(tmp_path)                                       # same data dir: a restart
        async with running(t2):
            await t2.app.alert("Down", "again", key="k")
            assert alert_dms(t2) == []                            # no repeat after the restart
            await t2.app.resolve("k")
            assert len(alert_dms(t2)) == 1 and alert_dms(t2)[0].startswith("✅")
    run(go())


def test_undelivered_alert_is_retried_and_never_announced_as_recovered(tmp_path):
    async def go():
        t = make(tmp_path)
        t.fake.dm_closed.add(OWNER)                               # the owner never pressed Start
        async with running(t):
            await t.app.alert("Down", "x", key="k")
            await t.app.alert("Down", "x", key="k")               # not marked delivered: tried again
            assert alert_dms(t) == []
            await t.app.resolve("k")                              # nobody saw it, so nobody hears "recovered"
            t.fake.dm_closed.discard(OWNER)
            assert alert_dms(t) == []
            await t.app.alert("Down", "x", key="k2")
            assert len(alert_dms(t)) == 1
    run(go())


def test_dm_fallback_is_limited_to_a_burst_per_ten_minutes(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            for i in range(8):
                await t.app.alert("A", "b", key=f"k{i}")
            assert len(alert_dms(t)) == 5
            t.clock.advance(601)
            await t.app.alert("A", "b", key="k5")                 # undelivered earlier: goes now
            assert len(alert_dms(t)) == 6
    run(go())


def test_keyless_alerts_gate_on_the_title_and_stale_rows_are_forgotten(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await t.app.alert("Same title", "one")
            await t.app.alert("Same title", "two")
            assert len(alert_dms(t)) == 1
            t.clock.advance(core.STALE_DAYS * 86400 + 1)
            await t.app.alert("Same title", "three")
            assert len(alert_dms(t)) == 2
    run(go())


def test_sink_before_any_server_exists_and_secrets_stay_out_of_the_alert_text(tmp_path):
    async def go():
        t = make(tmp_path, {"NTFY_URL": "http://127.0.0.1:9", "NTFY_TOPIC": TOPIC, "NTFY_TOKEN": NTFY_TOKEN})
        async with running(t):
            await t.app.alert("x", f"token {hp.TOKEN} and {NTFY_TOKEN}", key="x")
            (dm,) = alert_dms(t)
            assert hp.TOKEN not in dm and NTFY_TOKEN not in dm and "&lt;token&gt;" in dm
    run(go())
