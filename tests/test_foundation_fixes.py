"""Foundation fixes and the extension API features rely on (v2.2 review round)."""
import asyncio
import logging
import random

import pytest
from aiogram.exceptions import TelegramNetworkError

import helpers as hp
from fakebot import M
from helpers import FRIEND, OWNER, RANDO, H, png_bytes, run
from stickerbot.errors import HookAbort
from stickerbot.engine import Transient
from stickerbot.hooks import Verdict

PACK = "stickies_1_by_hooverbot"


def net():
    return TelegramNetworkError(M, "connection reset")


def calls(t, what):
    return [c for c in t.fake.calls if c[0] == what]


def pending(t):
    return t.store.db.execute("SELECT COUNT(*) FROM pending_deletes").fetchone()[0]


async def post(t, *uids, user=RANDO):
    for u in uids:
        await t.send(t.msg(user=user, **t.sticker(u)))
    await t.drain(advance=True)


# ------------------------------------------------------------------ restore vs deferred delete
def test_restore_of_a_row_with_a_deferred_delete_cancels_the_delete_and_does_not_re_add(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        await t.send(t.msg(text="/undo"))                      # the pack's only sticker: delete deferred
        row = t.store.sticker_for_uid("a")
        assert row["status"] == "removed" and pending(t) == 1
        await t.send(t.msg(text=f"/restore {row['id']}"))
        await t.drain(advance=True)
        again = t.store.sticker(row["id"])
        assert again["status"] == "active" and again["removed_at"] is None and again["removed_by"] is None
        assert pending(t) == 0 and calls(t, "add") == [] and calls(t, "delete") == []
        assert len(t.fake.sets[PACK]["stickers"]) == 1
        assert t.fake.sets[PACK]["stickers"][0].file_unique_id == again["pack_uid"]
        await post(t, "b")                                      # a later add must not delete the restored one
        uids = [s.file_unique_id for s in t.fake.sets[PACK]["stickers"]]
        assert len(uids) == 2 and again["pack_uid"] in uids and calls(t, "delete") == []

    run(go())


def test_steal_of_a_removed_row_with_a_deferred_delete_restores_in_place(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        await t.send(t.msg(text="/undo"))
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("a"))))
        await t.drain(advance=True)
        assert t.store.sticker_for_uid("a")["status"] == "active" and pending(t) == 0
        assert len(t.fake.sets[PACK]["stickers"]) == 1 and calls(t, "add") == []

    run(go())


def test_flush_skips_and_clears_a_pending_delete_whose_row_is_active_again(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        row = t.store.sticker_for_uid("a")
        t.store.db.execute("INSERT INTO pending_deletes(sticker_id, pack_name) VALUES(?,?)", (row["id"], PACK))
        await t.h._flush_deletes(PACK)
        assert pending(t) == 0 and calls(t, "delete") == [] and len(t.fake.sets[PACK]["stickers"]) == 2

    run(go())


def test_record_add_revive_clears_a_pending_delete(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b")
        row = t.store.sticker_for_uid("a")
        t.store.db.execute("INSERT INTO pending_deletes(sticker_id, pack_name) VALUES(?,?)", (row["id"], PACK))
        from types import SimpleNamespace as NS
        ctx = NS(job={"uid": "a"}, emoji_list=["🙂"], fmt="static", source_set=None, source_title=None,
                 adder_id=None, caption=None, notes={})
        t.h.catalog.record_add(ctx, NS(pack=PACK), "fid", "puid", revive_id=row["id"])
        assert pending(t) == 0

    run(go())


# ------------------------------------------------------------------ removal under network trouble
def test_a_network_error_during_undo_records_the_removal_and_retries_the_delete(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        t.fake.fail_next["delete"] = [net() for _ in range(10)]
        await t.send(t.msg(text="/undo"))                       # must not raise out of the handler
        row = t.store.sticker_for_uid("c")
        assert row["status"] == "removed" and pending(t) == 1
        assert len(t.fake.sets[PACK]["stickers"]) == 3          # Telegram still has it
        assert any("deferred" in x for x in t.bot.texts())
        t.fake.fail_next["delete"] = []
        await t.h.flush_all_deletes()                           # what start-up and the periodic task do
        assert len(t.fake.sets[PACK]["stickers"]) == 2 and pending(t) == 0

    run(go())


def test_startup_flushes_deferred_deletes_of_every_pack(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        t.fake.fail_next["delete"] = [net() for _ in range(10)]
        await t.h.remove_row(t.store.sticker_for_uid("c")["id"])
        assert pending(t) == 1

    run(go())
    t2 = H(tmp_path)
    t2.fake.sets, t2.fake.deleted_names = t.fake.sets, t.fake.deleted_names

    async def go2():
        await t2.h.start()

    run(go2())
    assert len(t2.fake.sets[PACK]["stickers"]) == 2 and pending(t2) == 0


def test_the_periodic_flush_task_is_registered(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.app.start()
        names = [n for n, _, _ in t.app._every]
        await t.app.close()
        return names

    assert "flush-deletes" in run(go())


# ------------------------------------------------------------------ in-flight marker per mutation
def test_a_second_job_does_not_overwrite_the_first_jobs_look_first_marker(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await post(t, "a")
        real = t.fake.get_sticker_set
        left = {"n": 100}

        async def flaky(name):
            if left["n"] > 0:
                left["n"] -= 1
                raise net()
            return await real(name)
        t.fake.get_sticker_set = flaky
        t.fake.fail_after["add"] = [net()]                       # b: applied, reply lost, re-read fails
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.h.run_once()                                     # b deferred (marker inflight:add:b)
        assert t.store.inflight_get("add", "b") is not None and t.store.queue_size() == 1
        left["n"] = 0                                            # Telegram reads work again
        await t.send(t.msg(user=RANDO, **t.sticker("c")))
        await t.drain()                                          # c runs first (b is not due yet)
        assert t.store.inflight_get("add", "b") is not None      # c did not clobber it
        await t.drain(advance=True)                              # b is retried: it looks, it does not resend

    run(go())
    assert len(t.fake.sets[PACK]["stickers"]) == 3 and len(calls(t, "add")) == 2   # b once, c once
    assert t.store.is_seen("b") and t.store.queue_size() == 0


def test_old_inflight_markers_are_swept_and_the_legacy_slot_converted(tmp_path):
    t = H(tmp_path)
    t.store.put("inflight:add:old", {"pack": PACK, "before": [], "at": t.clock.now() - 8 * 86400})
    t.store.inflight_put("add", "fresh", {"pack": PACK, "before": []})
    t.store.put("inflight", {"op": "add", "uid": "legacy", "pack": PACK, "before": ["x"]})
    assert t.store.inflight_sweep() == 1
    assert t.store.inflight_get("add", "old") is None and t.store.inflight_get("add", "fresh") is not None
    assert t.store.get("inflight") is None and t.store.inflight_get("add", "legacy")["before"] == ["x"]


# ------------------------------------------------------------------ hooks: abort, prepare, order, timeouts
def photo_dm(t, uid="ph1"):
    t.fake.files["PH_" + uid] = png_bytes()
    return t.send(t.msg(user=OWNER, chat=OWNER, **hp.photo("PH_" + uid, uid)))


def test_hook_abort_fails_the_job_and_adds_nothing_while_other_errors_stay_fail_open(tmp_path):
    outcomes = []
    mode = {"m": "abort"}

    def setup(app):
        async def tf(ctx):
            if mode["m"] == "abort":
                raise HookAbort("caption cannot be drawn")
            raise ValueError("bug")
        app.hooks.on("transform", tf)
        app.hooks.on("outcome", lambda job, o, d: outcomes.append((o, d)))

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await photo_dm(t, "p1")
        await t.drain(advance=True)
        assert outcomes[-1] == ("fail", "caption cannot be drawn")
        assert calls(t, "add") == [] and calls(t, "create") == [] and t.fake.sets == {}
        assert t.store.sticker_for_uid("m:p1") is None
        mode["m"] = "bug"
        await photo_dm(t, "p2")
        await t.drain(advance=True)
        assert outcomes[-1][0] == "ok" and len(t.fake.sets[PACK]["stickers"]) == 1

    run(go())


def test_prepare_runs_for_every_callback_even_after_a_similar_verdict_and_keywords_reach_the_add(tmp_path):
    def lookalike(app):
        async def identify(ctx):
            first = app.store.sticker_for_uid("a")
            if ctx.job["uid"] == "b" and first:
                return Verdict("similar", first["id"], "looks like a")
        app.hooks.on("identify", identify)

    def search(app):
        async def prepare(ctx):
            ctx.keywords = ["cat"]
        app.hooks.on("prepare", prepare)

    seen = []

    def other(app):
        app.hooks.on("prepare", lambda ctx: seen.append(("other", ctx.kind)))

    t = H(tmp_path, features=[("lookalike", lookalike), ("search", search), ("zother", other)])

    async def go():
        await t.h.start()
        await post(t, "a", "b")

    run(go())
    a, b = t.store.sticker_for_uid("a"), t.store.sticker_for_uid("b")
    assert b["similar_to"] == a["id"]                                # identify said "similar", still added
    assert [s.keywords for s in t.fake.sets[PACK]["stickers"]] == [["cat"], ["cat"]]   # prepare still ran
    assert seen == [("other", "sticker")] * 2


def test_hooks_run_in_order_for_every_hook_not_only_transform(tmp_path):
    log = []

    def setup(app):
        for order in (90, 10, 50):
            app.hooks.on("admit", (lambda o: lambda msg, job: log.append(("admit", o)))(order), order=order)
            app.hooks.on("added", (lambda o: lambda row, ctx: log.append(("added", o)))(order), order=order)
            app.hooks.on("outcome", (lambda o: lambda j, oc, d: log.append(("outcome", o)))(order), order=order)
            app.hooks.on("prepare", (lambda o: lambda ctx: log.append(("prepare", o)))(order), order=order)

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await post(t, "a")

    run(go())
    for name in ("admit", "added", "outcome", "prepare"):
        assert [o for n, o in log if n == name][:3] == [10, 50, 90], name


def test_a_hung_transform_is_cancelled_at_its_limit_and_the_media_is_added_unchanged(tmp_path):
    state = {"cleaned": False}

    def setup(app):
        async def tf(ctx):
            try:
                await asyncio.sleep(30)
            finally:
                state["cleaned"] = True
        app.hooks.on("transform", tf, timeout=0.05)

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await photo_dm(t)
        await t.drain(advance=True)

    run(go())
    assert state["cleaned"] and len(t.fake.sets[PACK]["stickers"]) == 1


def test_a_hung_startup_hook_does_not_block_start_and_a_hung_admit_refuses(tmp_path):
    def setup(app):
        async def hang(*a):
            await asyncio.sleep(30)
        app.hooks.on("startup", hang, timeout=0.05)
        app.hooks.on("admit", hang, timeout=0.05)

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await asyncio.wait_for(t.app.start(), 5)
        await post(t, "a")
        await t.app.close()

    run(go())
    assert t.fake.sets == {} and t.h.stats["ok"] == 0                # refused: admit fails closed on a timeout


def test_default_timeouts_are_set():
    from stickerbot.hooks import DEFAULT_TIMEOUTS
    assert DEFAULT_TIMEOUTS["transform"] == 120 and DEFAULT_TIMEOUTS["startup"] == 30
    assert DEFAULT_TIMEOUTS["added"] == 15 and DEFAULT_TIMEOUTS["outcome"] == 15


# ------------------------------------------------------------------ removed hook, by / reason
def test_removed_hook_gets_by_and_reason_and_removed_lists_them(tmp_path):
    got = []

    def setup(app):
        app.hooks.on("removed", lambda row, by, reason: got.append((row["source_uid"], row["status"], by, reason)))

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await post(t, "a", "b", "c")
        await t.send(t.msg(text="/undo"))
        await t.send(t.msg(text="/removed"))

    run(go())
    assert got == [("c", "removed", f"user:{OWNER}", "undo")]
    listing = [x for x in t.bot.texts() if "Removed" in x and "/restore" in x][0]
    assert f"user:{OWNER}" in listing and "undo" in listing and "ago" in listing


# ------------------------------------------------------------------ late / origin
def test_late_messages_are_flagged_and_origin_is_exposed(tmp_path):
    seen = []

    def setup(app):
        app.hooks.on("added", lambda row, ctx: seen.append((ctx.job["uid"], ctx.late, ctx.origin)))

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, ts=1_700_000_000 - 1000, **t.sticker("old")))   # 1000 s before "now"
        await t.send(t.msg(user=RANDO, **t.sticker("new")))
        t.app.enqueue("add", {"kind": "sticker", "file_id": "Fx", "uid": "x", "format": "static", "emoji": "🙂",
                              "origin": "command"})
        await t.drain(advance=True)

    run(go())
    assert seen == [("old", True, "hoover"), ("new", False, "hoover"), ("x", False, "command")]


# ------------------------------------------------------------------ trolls are out of the engine
def test_app_has_a_seedable_rng_and_the_engine_never_trolls(tmp_path):
    t = H(tmp_path, environ={"TROLL_USER_ID": "7", "TROLL_NAME": "Zed"})
    assert isinstance(t.app.rng, random.Random)

    async def go():
        await t.h.start()
        await post(t, *[f"s{i}" for i in range(10)])

    run(go())
    assert not [x for x in t.bot.texts() if "Zed" in x]


# ------------------------------------------------------------------ job state
def test_op_state_survives_a_transient_retry_and_parts_are_sent_once(tmp_path):
    sent = []

    def setup(app):
        async def export(job):
            st = job["_state"]
            for part in (1, 2, 3):
                if part in st.setdefault("sent", []):
                    continue
                if part == 2 and not st.get("failed"):
                    st["failed"] = True
                    raise Transient("network")
                sent.append(part)
                st["sent"].append(part)
                app.save_job(job)                                   # write-through
            return "ok", f"attempts={job['_attempts']}"
        app.op("demo-export", export)

    t = H(tmp_path, features=[("demo", setup)])
    outcomes = []
    t.app.hooks.on("outcome", lambda j, o, d: outcomes.append((o, d)))

    async def go():
        await t.h.start()
        t.app.enqueue("demo-export", {"x": 1})
        await t.h.run_once()
        row = t.store.db.execute("SELECT state, attempts FROM jobs").fetchone()
        assert row["attempts"] == 1 and '"sent": [1]' in row["state"]    # persisted on the deferral
        await t.drain(advance=True)

    run(go())
    assert sent == [1, 2, 3] and outcomes == [("ok", "attempts=1")]


def test_job_state_is_saved_for_defer_too(tmp_path):
    from stickerbot.engine import Defer

    def setup(app):
        async def op(job):
            job["_state"]["n"] = job["_state"].get("n", 0) + 1
            if job["_state"]["n"] < 3:
                raise Defer(5)
            return "ok", str(job["_state"]["n"])
        app.op("demo-defer", op)

    t = H(tmp_path, features=[("demo", setup)])
    seen = []
    t.app.hooks.on("outcome", lambda j, o, d: seen.append(d))

    async def go():
        await t.h.start()
        t.app.enqueue("demo-defer", {})
        await t.drain(advance=True)

    run(go())
    assert seen == ["3"]


# ------------------------------------------------------------------ /status lines
def test_status_lines_from_features_and_a_raising_one_does_not_break_the_rest(tmp_path):
    def alpha(app):
        app.status(lambda: "alpha <ok>")

    def beta(app):
        app.status(lambda: 1 / 0)

    def gamma(app):
        app.status(lambda: ["gamma one", "gamma two"])

    t = H(tmp_path, features=[("alpha", alpha), ("beta", beta), ("gamma", gamma)])

    async def go():
        await t.h.start()
        await t.dm(OWNER, "/status")

    run(go())
    text = [x for x in t.bot.texts() if "Status" in x][0]
    assert "Uptime" in text and "alpha &lt;ok&gt;" in text and "gamma one" in text and "gamma two" in text
    assert "beta: error" in text


def test_status_registration_is_rolled_back_with_a_failed_feature(tmp_path):
    def bad(app):
        app.status(lambda: "ghost")
        raise RuntimeError("boom")

    t = H(tmp_path, features=[("bad", bad)])
    assert t.app.status_lines() == []


# ------------------------------------------------------------------ alerts
def test_alert_resolve_and_priority_and_old_three_argument_sinks(tmp_path):
    t = H(tmp_path)
    got, old, closed = [], [], []

    async def sink(title, body, key, priority):
        got.append((title, key, priority))
        return True
    sink.resolve = lambda key: closed.append(key)

    async def old_sink(title, body, key):
        old.append((title, key))
        return True

    t.app.alert_sinks += [sink, old_sink]
    dms = lambda: [x for x in t.bot.texts() if "⚠️" in x]  # noqa: E731

    async def go():
        await t.h.start()
        await t.app.alert("Down", "it broke", key="k", priority="high")
        await t.app.alert("Down", "still broken", key="k")
        assert len(dms()) == 1 and len(got) == 2 and len(old) == 2     # DM throttled, other sinks see every call
        assert got[0][2] == "high" and got[1][2] == "default"
        await t.app.resolve("k")
        assert closed == ["k"]
        await t.app.alert("Down", "again", key="k")
        assert len(dms()) == 2                                          # delivered again after resolve

    run(go())


# ------------------------------------------------------------------ progress / heartbeat
def test_a_stuck_job_makes_the_heartbeat_go_stale_and_an_idle_worker_keeps_it_fresh(tmp_path):
    gate = {}

    def setup(app):
        async def slow(job):
            await gate["ev"].wait()
            return "ok", "done"
        app.op("demo-slow", slow)

    t = H(tmp_path, features=[("demo", setup)])
    read = lambda: int(t.cfg.heartbeat_path.read_text())  # noqa: E731

    async def go():
        await t.h.start()
        gate["ev"] = asyncio.Event()
        t.h.heartbeat()
        first = read()
        assert t.h.progress()["last_done_at"] is None and t.h.progress()["running_op"] is None
        t.app.enqueue("demo-slow", {})
        task = asyncio.create_task(t.h.run_once())
        for _ in range(5):
            await asyncio.sleep(0)
        p = t.h.progress()
        assert p["running_op"] == "demo-slow" and p["running_since"] == t.clock.now()
        t.clock.advance(60)
        t.h.heartbeat()
        assert read() == first + 60                                     # busy, but not for long: still fresh
        t.clock.advance(601)
        t.h.heartbeat()
        assert read() == first + 60                                     # stuck: the file stays stale
        gate["ev"].set()
        await task
        t.h.heartbeat()
        assert read() == int(t.clock.now())                             # idle again
        p = t.h.progress()
        assert p["running_op"] is None and p["last_done_at"] == t.clock.now() and p["queued"] == 0

    run(go())


def test_oldest_due_age_counts_waiting_jobs(tmp_path):
    t = H(tmp_path)
    t.store.enqueue({"a": 1}, op="whatever")
    t.clock.advance(42)
    assert t.h.progress()["oldest_due_age"] == 42 and t.h.progress()["queued"] == 1


def test_poll_health_is_recorded_by_the_session_middleware(tmp_path):
    from aiogram.methods import GetUpdates
    t = H(tmp_path)
    assert t.app.poll_ok_at is None
    t.app.watch_polling(t.bot)
    mw = t.bot.session.middleware[-1]

    async def make_request(bot, method):
        return []

    run(mw(make_request, t.bot, GetUpdates()))
    assert t.app.poll_ok_at == t.clock.now()


# ------------------------------------------------------------------ callbacks / inline
def test_callback_prefixes_route_only_to_their_router_and_duplicates_roll_back(tmp_path):
    def veto(app):
        r = app.callbacks("v")

        @r.callback_query()
        async def cb(cq):
            await cq.answer("veto")

    def other(app):
        r = app.callbacks("o")

        @r.callback_query()
        async def cb(cq):
            await cq.answer("other")

    def thief(app):
        app.callbacks("v")

    t = H(tmp_path, features=[("a_veto", veto), ("b_other", other), ("c_thief", thief)])
    assert t.app.features["failed"] == ["c_thief"] and set(t.app._cb_prefixes) == {"v", "o"}

    async def go():
        await t.h.start()
        await t.feed(callback_query=hp.callback_query(FRIEND, "v:1", id="c1"))
        await t.feed(callback_query=hp.callback_query(FRIEND, "o:1", id="c2"))
        await t.feed(callback_query=hp.callback_query(FRIEND, "zz:1", id="c3"))

    run(go())
    answers = {cid: kw.get("text") for cid, kw in t.fake.callback_answers}
    assert answers == {"c1": "veto", "c2": "other", "c3": None}          # the unmatched one hit the fallback


def test_callback_prefix_shape_and_a_single_inline_owner(tmp_path):
    def bad(app):
        app.callbacks("Veto")

    def one(app):
        app.inline()

    def two(app):
        app.inline()

    t = H(tmp_path, features=[("a", bad), ("b", one), ("c", two)])
    assert t.app.features["failed"] == ["a", "c"] and t.app.features["loaded"] == ["b"]


# ------------------------------------------------------------------ namespaces
def test_a_duplicate_op_from_another_feature_fails_the_second_feature_clearly(tmp_path, caplog):
    def a(app):
        app.op("shared", lambda p: None)

    def b(app):
        app.op("shared", lambda p: None)

    with caplog.at_level(logging.ERROR, logger="stickerbot"):
        t = H(tmp_path, features=[("a", a), ("b", b)])
    assert t.app.features["failed"] == ["b"] and t.h.op_owner["shared"] == "a"
    assert any("already registered by 'a'" in (r.exc_text or "") for r in caplog.records)
    with pytest.raises(ValueError, match="core"):                          # nobody may take a core op either
        t.h.register_op("backfill", lambda p: None, owner="x")
    t.h.register_op("shared", lambda p: None, owner="a")                    # the same owner may re-register


def test_ensure_checks_names_before_running_anything(tmp_path):
    def ok(app):
        app.ensure("CREATE TABLE IF NOT EXISTS ok_items(id INTEGER PRIMARY KEY);"
                   "CREATE INDEX IF NOT EXISTS ok_items_idx ON ok_items(id);"
                   "CREATE VIEW IF NOT EXISTS ok_view AS SELECT id FROM ok_items;")

    def sneaky(app):
        app.ensure("CREATE TABLE IF NOT EXISTS sneaky_fine(id INTEGER); CREATE TABLE IF NOT EXISTS stickers2(id INTEGER);")

    def drops(app):
        app.ensure("DROP TABLE IF EXISTS stickers;")

    def extra(app):
        app.ensure("CREATE TABLE IF NOT EXISTS extra_a(x); CREATE TABLE IF NOT EXISTS sticker_fts(a);",
                   extra=("sticker_fts",))

    t = H(tmp_path, features=[("ok", ok), ("sneaky", sneaky), ("drops", drops), ("extra", extra)])
    assert t.app.features["loaded"] == ["extra", "ok"] and t.app.features["failed"] == ["drops", "sneaky"]
    names = {r[0] for r in t.store.db.execute("SELECT name FROM sqlite_master")}
    assert {"ok_items", "ok_items_idx", "ok_view", "extra_a", "sticker_fts"} <= names
    assert "sneaky_fine" not in names and "stickers2" not in names and "stickers" in names   # nothing ran
    with pytest.raises(ValueError, match="must be named"):
        t.store.ensure("CREATE TABLE IF NOT EXISTS other_t(x);", owner="ok")
    t.store.ensure("CREATE TABLE IF NOT EXISTS legacy_free(x);")           # empty owner = core / legacy path


def test_kv_facade_registers_prefixes_and_rejects_clashes(tmp_path):
    holder = {}

    def a(app):
        holder["kv"] = app.kv("alpha")
        holder["kv"].put("k", {"n": 1})

    def b(app):
        app.kv("alpha")

    def c(app):
        app.kv("listing")

    def d(app):
        app.kv("Bad:Name")

    t = H(tmp_path, features=[("a", a), ("b", b), ("c", c), ("d", d)])
    assert t.app.features["loaded"] == ["a"] and t.app.features["failed"] == ["b", "c", "d"]
    kv = holder["kv"]
    assert kv.get("k") == {"n": 1} and t.store.get("alpha:k") == {"n": 1} and kv.keys() == ["k"]
    kv.delete("k")
    assert kv.get("k") is None


def test_duplicate_command_error_names_both_features(tmp_path):
    t = H(tmp_path)
    t.app.current_feature = "alpha"
    t.app.command("dup", "x")(lambda msg: None)
    t.app.current_feature = "beta"
    with pytest.raises(ValueError, match="alpha.*beta"):
        t.app.command("dup", "y")(lambda msg: None)
    t.app.current_feature = ""
    with pytest.raises(ValueError, match="core"):
        t.app.command("help", "y")(lambda msg: None)


def test_registry_owners_are_consistent_after_loading(tmp_path):
    def a(app):
        app.op("a-op", lambda p: None)
        app.command("acmd", "x")(lambda msg: None)
        app.kv("alpha")
        app.callbacks("a")
        app.ensure("CREATE TABLE IF NOT EXISTS a_t(x);")

    def b(app):
        app.op("b-op", lambda p: None)
        app.command("bcmd", "x")(lambda msg: None)
        app.kv("beta")
        app.callbacks("b")
        app.ensure("CREATE TABLE IF NOT EXISTS b_t(x);")
        app.op("a-op", lambda p: None)         # clash: b fails as a whole

    t = H(tmp_path, features=[("a", a), ("b", b)])
    reg = t.app.registry()
    assert t.app.features["failed"] == ["b"]
    assert reg["ops"]["a-op"] == "a" and "b-op" not in reg["ops"] and reg["ops"]["backfill"] == "core"
    assert reg["commands"]["acmd"] == "a" and "bcmd" not in reg["commands"]
    assert reg["kv"] == {"alpha": "a"} and reg["callbacks"] == {"a": "a"}
    for category in ("ops", "commands", "kv", "callbacks"):
        assert set(reg[category].values()) <= {"", "core", "a"}, category
    assert all(owner in ("a", "b") for owner in reg["tables"].values())


# ------------------------------------------------------------------ catalogue helpers
def test_catalog_update_fires_changed_once_and_validates_columns(tmp_path):
    changed = []

    def setup(app):
        app.hooks.on("changed", lambda sid: changed.append(sid))

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await post(t, "a")

    run(go())
    rid = t.store.sticker_for_uid("a")["id"]
    changed.clear()
    t.app.catalog.update(rid, tags="cat,dog", similar_to=None)
    assert changed == [rid] and t.store.sticker(rid)["tags"] == "cat,dog"
    with pytest.raises(ValueError):
        t.app.catalog.update(rid, nonsense=1)
    assert changed == [rid]


def test_catalog_conveniences_by_uid_archive_path_top_page(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        for u in ("a", "b", "c"):
            t.fake.files["F" + u] = hp.webp_bytes({"a": "red", "b": "green", "c": "blue"}[u])
        await post(t, "a", "b", "c")

    run(go())
    cat = t.app.catalog
    a, b = cat.by_uid("a"), cat.by_uid("b")
    p = cat.archive_path(a)
    assert p is not None and p.is_file() and cat.archive_path(None) is None
    p.unlink()
    assert cat.archive_path(a) is None                                   # the row says archived, the file is gone
    t.store.update_sticker(b["id"], use_count=5, last_used=10)
    t.store.update_sticker(a["id"], use_count=5, last_used=20)
    assert [r["source_uid"] for r in cat.top(2, 1)] == ["a", "b"] and cat.top(10, 6) == []
    assert [r["source_uid"] for r in cat.page(2)] == ["a", "b"] and [r["source_uid"] for r in cat.page(2, 2)] == ["c"]


def test_hook_abort_from_prepare_is_a_clean_failure_too(tmp_path):
    outcomes = []

    def setup(app):
        async def prep(ctx):
            raise HookAbort("no keywords possible")
        app.hooks.on("prepare", prep)
        app.hooks.on("outcome", lambda job, o, d: outcomes.append((o, d)))

    t = H(tmp_path, features=[("demo", setup)])

    async def go():
        await t.h.start()
        await post(t, "a")

    run(go())
    assert outcomes == [("fail", "no keywords possible")] and t.fake.sets == {} and t.store.queue_size() == 0
