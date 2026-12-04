"""Watchers (failed adds, ERROR lines, getUpdates, flood waits), the /alerts command, and the R27 content rules."""
import asyncio
import logging
import re
from pathlib import Path

import pytest

import helpers as hp
from helpers import FRIEND, GROUP, OWNER, RANDO, run
from stickerbot.features.alerts import watch
from support_alerts import (NTFY_TOKEN, PUSH_TOKEN, TOPIC, add_ok, alert_dms, alive, env, fail_adds, log_errors, make,
                            owner_texts, poll_failure, running, servers, st)

NO_ERR = {"ALERT_ERRORS_MIN": "0"}


async def task(t, name):
    await t.app.run_task_once(name)


# ----------------------------------------------------------------------- failed adds
def test_failed_adds_alert_at_the_threshold_with_a_kind_not_the_text(tmp_path):
    async def go():
        t = make(tmp_path, NO_ERR)
        async with running(t):
            await fail_adds(t, 4)
            assert alert_dms(t) == []
            await fail_adds(t, 1, start=4)
            (dm,) = alert_dms(t)
            assert "5 adds in a row have failed, last error kind rejected" in dm and "SOMETHING_WEIRD" not in dm
    run(go())


def test_a_success_resets_the_streak_and_closes_the_alert(tmp_path):
    async def go():
        t = make(tmp_path, NO_ERR)
        async with running(t):
            await fail_adds(t, 4)
            await add_ok(t, "good1")
            await fail_adds(t, 4, start=10)
            assert alert_dms(t) == []
            await fail_adds(t, 5, start=20)
            assert len(alert_dms(t)) == 1
            await add_ok(t, "good2")
            assert [x[0] for x in alert_dms(t)] == ["⚠", "✅"] or alert_dms(t)[-1].startswith("✅")
    run(go())


def test_the_alert_is_resolved_by_the_first_success_after_a_restart(tmp_path):
    async def go():
        t = make(tmp_path, NO_ERR)
        async with running(t):
            await fail_adds(t, 5)
        t2 = make(tmp_path, NO_ERR)
        async with running(t2):
            await add_ok(t2, "good")
            assert [x[0] for x in alert_dms(t2)] == ["✅"]
    run(go())


def test_batch_members_other_ops_and_neutral_outcomes_do_not_count(tmp_path):
    async def go():
        t = make(tmp_path, {"ALERT_FAILED_ADDS": "2", **NO_ERR})
        async with running(t):
            hook = next(f for _, owner, f in t.app.hooks.fns["outcome"] if owner == "alerts")
            for i in range(5):
                await hook({"_id": 100 + i, "batch": "b1"}, "fail", "x")
                await hook({"_id": 200 + i, "op": "other"}, "fail", "x")
            assert st(t).streak == 0
            await hook({"_id": 1}, "fail", "x")
            await hook({"_id": 2}, "dup", "")
            await hook({"_id": 3}, "blocked", "")
            assert st(t).streak == 1                              # neither grown nor reset
            await hook({"_id": 3}, "fail", "x")                   # the same job again: counted once
            assert st(t).streak == 1 and alert_dms(t) == []
            await hook({"_id": 4}, "fail", "x")
            assert len(alert_dms(t)) == 1
    run(go())


def test_failed_adds_watcher_is_off_with_zero(tmp_path):
    t = make(tmp_path, {"ALERT_FAILED_ADDS": "0", **NO_ERR})

    async def go():
        async with running(t):
            await fail_adds(t, 8)
            assert alert_dms(t) == [] and not any(o == "alerts" for _, o, _ in t.app.hooks.fns["outcome"])
    run(go())


# ------------------------------------------------------------------------ ERROR lines
def test_error_digest_carries_a_count_and_nothing_else(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            log_errors(3, text="caption SECRETCAP of SECRETNAME " + hp.TOKEN)
            await task(t, "alerts-errors")
            (dm,) = alert_dms(t)
            assert "3 errors in the last 10 minutes, see /logs" in dm
            assert "SECRET" not in dm and hp.TOKEN not in dm
    run(go())


def test_error_digest_thresholds_window_and_ignored_loggers(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            log_errors(2)
            logging.getLogger("stickerbot.sample").warning("warn")
            log_errors(5, logger="stickerbot.alerts")
            log_errors(5, logger="stickerbot.alerts.x")
            poll_failure()
            await task(t, "alerts-errors")
            assert alert_dms(t) == []                              # 2 counted, below 3
            log_errors(1)
            t.clock.advance(601)
            await task(t, "alerts-errors")
            assert alert_dms(t) == []                              # old lines fall out of the window
            log_errors(3)
            await task(t, "alerts-errors")
            assert len(alert_dms(t)) == 1
            t.clock.advance(601)
            await task(t, "alerts-errors")                         # a quiet window closes it
            assert alert_dms(t)[-1].startswith("✅")
            await task(t, "alerts-errors")
            assert len(alert_dms(t)) == 2
    run(go())


def test_error_record_from_a_worker_thread_is_counted_and_off_means_no_task(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await asyncio.to_thread(log_errors, 3)
            await task(t, "alerts-errors")
            assert len(alert_dms(t)) == 1
    run(go())
    (tmp_path / "x").mkdir()
    assert not any(n == "alerts-errors" for n, _, _ in make(tmp_path / "x", NO_ERR).app._every)


def test_the_observer_is_removed_at_shutdown(tmp_path):
    async def go():
        t = make(tmp_path)
        before = list(logging.getLogger().handlers)
        async with running(t):
            assert len(logging.getLogger().handlers) == len(before) + 1
        assert logging.getLogger().handlers == before
    run(go())


# ----------------------------------------------------------------------- getUpdates
def test_polling_failures_alert_after_the_limit_with_the_class_name_and_resolve(tmp_path):
    async def go():
        t = make(tmp_path, NO_ERR)
        async with running(t):
            t.app.poll_ok_at = t.clock.now() - 10
            for _ in range(4):
                poll_failure("TelegramConflictError")
                t.clock.advance(100)
            poll_failure("TelegramConflictError")
            await task(t, "alerts-polling")
            (dm,) = alert_dms(t)
            assert "getUpdates has been failing for 400 s (TelegramConflictError)" in dm
            t.app.poll_ok_at = t.clock.now()
            t.clock.advance(1)
            await task(t, "alerts-polling")
            assert alert_dms(t)[-1].startswith("✅")
    run(go())


def test_polling_blip_stale_without_failures_old_failures_and_odd_class_names(tmp_path):
    async def go():
        t = make(tmp_path, NO_ERR)
        async with running(t):
            t.app.poll_ok_at = t.clock.now() - 10
            poll_failure(); t.clock.advance(120); poll_failure()
            t.app.poll_ok_at = t.clock.now()                       # a good poll ends the blip
            await task(t, "alerts-polling")
            assert alert_dms(t) == []
            t.clock.advance(7200)                                  # silent for 2 h, no failure records
            await task(t, "alerts-polling")
            assert alert_dms(t) == []
            poll_failure(); t.clock.advance(400)                   # failures long ago, nothing since
            await task(t, "alerts-polling")
            assert alert_dms(t) == []
            poll_failure("x y<script>")
            assert st(t).poll_fail_class == "unknown"
            logging.getLogger("aiogram.dispatcher").error("Failed to fetch updates - %s: %s", 42, "x")
            assert st(t).poll_fail_class == "unknown"
    run(go())


def test_aiogram_still_logs_failed_to_fetch_updates_and_the_engine_still_logs_flood_control():
    import inspect
    from aiogram.dispatcher import dispatcher
    from stickerbot import engine
    src = inspect.getsource(dispatcher)
    assert "Failed to fetch updates - %s: %s" in src and "type(e).__name__" in src
    assert watch.FLOOD_PREFIX in inspect.getsource(engine.Hoover.tg)


# --------------------------------------------------------------------------- flood
def test_a_long_flood_wait_alerts_once_and_resolves_when_it_is_over(tmp_path):
    from fakebot import flood

    async def go():
        t = make(tmp_path, NO_ERR)
        async with running(t):
            await add_ok(t, "seed")
            t.fake.fail_next["add"] = [flood(30)]
            await add_ok(t, "short")
            await task(t, "alerts-flood")
            assert alert_dms(t) == []                              # 30 s is nothing
            t.fake.fail_next["add"] = [flood(700)]
            await add_ok(t, "long")
            await task(t, "alerts-flood")
            (dm,) = alert_dms(t)
            assert re.search(r"a wait of 700 s on [a-z_]+", dm)
            await task(t, "alerts-flood")
            assert alert_dms(t)[-1].startswith("✅") and len(alert_dms(t)) == 2
    run(go())


# --------------------------------------------------------------------------- command
def test_alerts_command_in_the_owner_dm_shows_five_lines(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await t.dm(OWNER, "/alerts")
            text = owner_texts(t)[-1]
            assert text.split("\n") == [
                "Alerts", "ntfy: off (alerts go to the owner&#x27;s DM)".replace("&#x27;", "'"),
                "heartbeat: off", "watching: errors &gt;= 3 per 10 min, failed adds &gt;= 5 in a row, "
                "polling failing &gt;= 300 s, flood waits &gt;= 600 s", "open: none"]
    run(go())


def test_alerts_command_shows_failing_channels_with_code_and_age_and_open_alerts(tmp_path):
    async def go():
        async with servers() as (ntfy, push):
            ntfy.status = 500
            t = make(tmp_path, env(ntfy, push))
            async with running(t):
                alive(t)
                await t.app.alert("stickerbot: x", "b", key="x")
                await task(t, "alerts-heartbeat")
                t.clock.advance(120)
                await t.dm(OWNER, "/alerts")
                text = owner_texts(t)[-1]
                assert "ntfy: on, last publish FAILED 2 min ago (http-500), 1 in a row" in text
                assert "heartbeat: on, last ping ok 2 min ago; paused: no progress" in text
                assert "open: x (2 min)" in text
    run(go())


def test_alerts_command_open_list_is_capped_at_ten(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            for i in range(12):
                await t.app.alert("t", "b", key=f"k{i:02d}")
                t.clock.advance(1)
            await t.dm(OWNER, "/alerts")
            assert owner_texts(t)[-1].endswith(" +2 more") and "k09" in owner_texts(t)[-1]
    run(go())


def test_alerts_in_the_group_answers_in_the_owner_dm_with_a_reaction_only(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await t.send(t.msg(user=OWNER, text="/alerts"))
            assert t.bot.reacts() == ["👍"]
            assert all(chat == OWNER for chat, _ in t.fake.messages) and "Alerts" in owner_texts(t)[-1]
    run(go())


def test_alerts_is_ignored_for_every_lower_role(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, env(ntfy))
            async with running(t):
                await t.send(t.msg(user=RANDO, text="hello"))                        # RANDO is now a member
                for who, chat in ((FRIEND, FRIEND), (RANDO, RANDO), (RANDO, GROUP), (FRIEND, GROUP), (999, 999)):
                    for text in ("/alerts", "/alerts test"):
                        await t.send(t.msg(user=who, chat=chat, text=text))
                assert t.fake.messages == [] and t.bot.reacts() == [] and ntfy.requests == []
    run(go())


def test_alerts_test_publishes_directly_every_time_and_never_touches_the_gate(tmp_path):
    async def go():
        async with servers() as (ntfy, push):
            t = make(tmp_path, env(ntfy, push))
            async with running(t):
                alive(t)
                await t.dm(OWNER, "/alerts test")
                await t.dm(OWNER, "/alerts test")
                assert [r["json"]["title"] for r in ntfy.requests] == ["stickerbot: test"] * 2
                assert ntfy.requests[0]["json"]["tags"] == ["test_tube"] and len(push.requests) == 2
                assert t.store.db.execute("SELECT COUNT(*) c FROM alerts_gate").fetchone()["c"] == 0
                assert "ntfy: delivered\nheartbeat: ok" in owner_texts(t)[-1]
                t.clock.advance(500)                                # no progress now
                await t.dm(OWNER, "/alerts test")
                assert "heartbeat: not pinged (no progress)" in owner_texts(t)[-1] and len(push.requests) == 2
                ntfy.status = 403
                await t.dm(OWNER, "/alerts test")
                assert "ntfy: FAILED (http-403)" in owner_texts(t)[-1]
    run(go())


def test_alerts_test_without_channels_and_unknown_argument(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await t.dm(OWNER, "/alerts test")
            assert "ntfy: off\nheartbeat: off" in owner_texts(t)[-1]
            await t.dm(OWNER, "/alerts foo")
            assert owner_texts(t)[-1] == "Usage: /alerts or /alerts test"
            await t.send(t.msg(user=OWNER, text="/alerts foo"))
            assert t.bot.reacts() == ["👎"]
    run(go())


def test_answers_never_show_setting_values_and_status_line_states(tmp_path):
    async def go():
        async with servers() as (ntfy, push):
            t = make(tmp_path, env(ntfy, push, NTFY_TOKEN=NTFY_TOKEN))
            async with running(t):
                status = lambda: next(x for x in owner_texts(t)[-1].split("\n") if x.startswith("• alerts:"))  # noqa: E731
                await t.dm(OWNER, "/status")
                assert status() == "• alerts: ntfy idle, heartbeat paused, open 0"
                alive(t)
                await task(t, "alerts-heartbeat")
                await t.app.alert("t", "b", key="k")
                await t.dm(OWNER, "/status")
                assert status() == "• alerts: ntfy ok, heartbeat ok, open 1"
                ntfy.status = 500
                push.status = 500
                await t.app.alert("t", "b", key="k2")
                await task(t, "alerts-heartbeat")
                await t.dm(OWNER, "/status")
                assert status() == "• alerts: ntfy failing, heartbeat failing, open 2"
                await t.dm(OWNER, "/alerts")
                await t.dm(OWNER, "/alerts test")
                everything = "\n".join(owner_texts(t))
                for secret in (ntfy.url, TOPIC, NTFY_TOKEN, PUSH_TOKEN, push.url_for(), "127.0.0.1"):
                    assert secret not in everything
    run(go())


# ------------------------------------------------------------------------ R27 / quiet
def test_nothing_leaves_when_nothing_is_wrong(tmp_path):
    async def go():
        t = make(tmp_path)
        async with running(t):
            await add_ok(t, "fine")
            t.clock.advance(3600)
            for name in ("alerts-errors", "alerts-polling", "alerts-flood"):
                await task(t, name)
            assert alert_dms(t) == [] and not any(n == "GetChatMember" for n, _ in t.bot.sent)
    run(go())


def test_no_message_text_names_or_secrets_leave_through_any_channel(tmp_path, caplog):
    async def go():
        async with servers() as (ntfy, push):
            t = make(tmp_path, env(ntfy, push, NTFY_TOKEN=NTFY_TOKEN, ALERT_FAILED_ADDS="1", ALERT_ERRORS_MIN="1"))
            async with running(t):
                alive(t)
                await fail_adds(t, 2, text="SECRETCAPTION of SECRETNAME")
                log_errors(2, text=f"SECRETCAPTION {hp.TOKEN}")
                t.app.poll_ok_at = t.clock.now() - 10
                poll_failure("x SECRETNAME"); t.clock.advance(400); poll_failure("x SECRETNAME")
                for name in ("alerts-errors", "alerts-polling", "alerts-heartbeat"):
                    await task(t, name)
                await t.dm(OWNER, "/alerts")
                sent = " ".join(r["json"]["title"] + r["json"]["message"] for r in ntfy.requests)
                assert len(ntfy.requests) >= 2
                blob = sent + " ".join(owner_texts(t)) + " ".join(str(r["query"]) for r in push.requests)
                for bad in ("SECRET", hp.TOKEN, NTFY_TOKEN, PUSH_TOKEN):
                    assert bad not in blob
                assert all(r["json"]["topic"] == TOPIC and TOPIC not in r["json"]["title"] + r["json"]["message"]
                           for r in ntfy.requests)
    with caplog.at_level(logging.DEBUG):
        run(go())
    mine = [r for r in caplog.records if r.name.startswith("stickerbot.alerts")]
    assert all(r.levelno <= logging.WARNING for r in mine)
    assert not any(bad in r.getMessage() for r in mine for bad in ("SECRET", hp.TOKEN, NTFY_TOKEN, PUSH_TOKEN, TOPIC))


def test_a_short_topic_does_not_blank_alert_titles(tmp_path):
    async def go():
        async with servers() as (ntfy, _):
            t = make(tmp_path, {"NTFY_URL": ntfy.url, "NTFY_TOPIC": "stickerbot"})
            async with running(t):
                await t.app.alert("stickerbot: x", "b", key="x")
                assert ntfy.requests[0]["json"]["title"] == "stickerbot: x"
    run(go())


PKG = Path(__file__).resolve().parent.parent / "stickerbot" / "features" / "alerts"


def test_static_rules_of_the_package():
    src = {p.name: p.read_text() for p in PKG.glob("*.py")}
    for name, text in src.items():
        assert not re.search(r"\bstr\((e|exc|err|ex)\)|\brepr\((e|exc|err|ex)\)|\{(e|exc|err)\}", text), name
        assert not re.search(r"\.get[M]essage\(|\.exc_info|\.exc_text", text), f"{name} formats a record"
    keys = set()
    for text in src.values():
        keys |= set(re.findall(r"key=\"([^\"]+)\"", text)) | set(re.findall(r"(?:_raise|healthy|resolve)\(app, \"([^\"]+)\"", text))
        keys |= set(re.findall(r"app\.resolve\(\"([^\"]+)\"", text))
    assert len(keys) >= 8 and all(k.startswith("alerts-") for k in keys), keys
    assert not re.search(r"getLogger\((?!LOGGER)[^)]*alerts", src["core.py"] + src["net.py"])


def test_every_alert_text_is_a_literal_with_closed_fields():
    from stickerbot.features.alerts import checks
    for text in (watch.ADDS, watch.ERRORS, watch.POLLING, watch.FLOOD, checks.PRIVACY, checks.INLINE,
                 checks.CONFIG_NTFY, checks.CONFIG_BEAT):
        assert set(re.findall(r"\{(\w+)\}", text)) <= {"count", "kind", "seconds", "error", "what", "name"}
