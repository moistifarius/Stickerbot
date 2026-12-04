"""The plug-in surface: loader, hooks, ops, periodic tasks, alerts."""
import asyncio
import logging

import pytest

from stickerbot.hooks import Ctx, Hooks, Verdict

import helpers as hp
from helpers import FRIEND, OWNER, RANDO, H, run, webp_bytes

PACK = "stickies_1_by_hooverbot"


def make(tmp_path, *features, **cfg):
    return H(tmp_path, features=features, **cfg)


# ----------------------------------------------------------------------- loader
def test_loader_order_disabled_and_failed_feature_rolled_back(tmp_path):
    order = []

    def good_b(app):
        order.append("b")
        app.services["b"] = 1

    def good_a(app):
        order.append("a")

    def broken(app):
        order.append("c")
        app.hooks.on("added", lambda row, ctx: None)
        app.command("zzz", "never", "owner")(lambda msg: None)
        app.op("zzz-op", lambda p: None)
        app.router("r")
        app.every(5, lambda: None, "zzz-task")
        app.shutdown(lambda: None)
        app.services["zzz"] = 1
        raise RuntimeError("boom")

    t = make(tmp_path, ("b", good_b), ("a", good_a), ("c", broken), ("d", lambda app: order.append("d")),
             features_disabled={"d"})
    assert order == ["a", "b", "c"]                                  # sorted; disabled never runs
    assert t.app.features == {"loaded": ["a", "b"], "disabled": ["d"], "failed": ["c"]}
    assert "zzz" not in t.app.commands and "zzz-op" not in t.h.ops
    assert t.app.hooks.fns["added"] == []                              # the failed feature's hook is gone
    assert t.app.services == {"b": 1}
    assert all(n != "zzz-task" for n, _, _ in t.app._every) and t.app._shutdown == []
    assert not any(feat == "c" for _, _, feat, _ in t.app._routers)


def test_loader_loads_real_modules_by_name(tmp_path, monkeypatch):
    import sys
    import types
    mod = types.ModuleType("stickerbot.features.demo")
    mod.setup = lambda app: app.services.__setitem__("demo", True)
    monkeypatch.setitem(sys.modules, "stickerbot.features.demo", mod)
    t = make(tmp_path, "demo")
    assert t.app.services == {"demo": True}


def test_feature_command_and_router_are_live_after_loading(tmp_path):
    def setup(app):
        r = app.router("mine", priority=5)

        @app.command("ping", "Ping", "trusted")
        async def ping(msg):
            await app.respond(msg, "pong")

        @r.callback_query(lambda cq: True)
        async def cb(cq):
            await cq.answer("mine")

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, chat=hp.GROUP, text="/ping"))     # a member, not trusted: denied
        await t.send(t.msg(user=FRIEND, text="/ping"))
        await t.feed(callback_query=hp.callback_query(FRIEND, "x"))

    run(go())
    assert t.bot.texts() == ["pong"]
    assert t.fake.callback_answers[0][1]["text"] == "mine"            # the feature router ran before the fallback


# ------------------------------------------------------------------------ hooks
def test_hooks_are_exception_isolated_and_admit_fails_closed(tmp_path, caplog):
    seen = []

    def setup(app):
        async def boom(ctx):
            raise RuntimeError("identify bug")

        async def fine(ctx):
            seen.append("identify")

        app.hooks.on("identify", boom)
        app.hooks.on("identify", fine)
        app.hooks.on("added", lambda row, ctx: 1 / 0)
        app.hooks.on("added", lambda row, ctx: seen.append(("added", row["source_uid"], ctx.row["id"])))
        app.hooks.on("outcome", lambda job, outcome, detail: seen.append(("outcome", outcome)))
        app.hooks.on("startup", lambda: seen.append("startup"))
        app.hooks.on("changed", lambda sid: 1 / 0)
        app.hooks.on("changed", lambda sid: seen.append(("changed", sid)))

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        await t.app.hooks.fire("startup")
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()

    with caplog.at_level(logging.ERROR, logger="stickerbot"):
        run(go())
    assert "identify" in seen and ("added", "a", 1) in seen and ("outcome", "ok") in seen and "startup" in seen
    assert any(x[0] == "changed" for x in seen if isinstance(x, tuple))
    assert t.store.is_seen("a")                                       # the add itself was not harmed
    assert sum("failed" in r.getMessage() for r in caplog.records) >= 3


def test_admit_runs_at_enqueue_and_again_in_the_worker_and_fails_closed(tmp_path):
    calls = []
    state = {"mode": "allow"}

    def setup(app):
        async def admit(msg, job):
            calls.append("msg" if msg is not None else "worker")
            if state["mode"] == "refuse":
                return "no thanks"
            if state["mode"] == "raise":
                raise RuntimeError("bug")
        app.hooks.on("admit", admit)

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        state["mode"] = "refuse"
        await t.drain()                                               # the worker asks again and refuses
        assert not t.store.is_seen("a") and t.h.stats["skipped"] == 1
        await t.send(t.msg(user=RANDO, **t.sticker("b")))             # refused at enqueue: never queued
        assert t.store.queue_size() == 0
        state["mode"] = "raise"
        await t.send(t.msg(user=RANDO, **t.sticker("c")))             # a raising admit hook refuses
        await t.drain()
        assert t.fake.sets == {}

    run(go())
    assert calls[0] == "msg" and "worker" in calls


def test_identify_verdicts_same_similar_blocked_and_force(tmp_path):
    def setup(app):
        async def identify(ctx):
            uid = ctx.job["uid"]
            if uid == "same":
                return Verdict("same", row_id=1, detail="looks identical")
            if uid == "blocked":
                return Verdict("blocked", detail="ignored pack")
            if uid == "similar":
                return Verdict("similar", row_id=1)
        app.hooks.on("identify", identify)

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("first")))
        await t.drain()
        for u in ("same", "blocked", "similar"):
            await t.send(t.msg(user=RANDO, **t.sticker(u)))
        await t.drain()
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("blocked"))))
        await t.drain()

    run(go())
    s = t.store
    assert s.is_seen("same") and s.sticker_for_uid("same")["id"] == 1   # an alias of row 1
    assert s.sticker_for_uid("similar")["similar_to"] == 1 and s.sticker_for_uid("similar")["id"] != 1
    assert s.sticker_for_uid("blocked")["status"] == "active"          # /steal (force) overrides a feature's block
    assert t.h.stats["dup"] == 1 and len(t.fake.sets[PACK]["stickers"]) == 3


def test_transform_hooks_run_in_order_for_media_only_and_may_replace_data(tmp_path):
    import io
    from PIL import Image
    trace, clip_seen = [], []

    def setup(app):
        async def second(ctx):
            trace.append(("second", ctx.kind))
            ctx.notes["x"] = ctx.notes.get("x", "") + "2"

        async def first(ctx):
            trace.append(("first", ctx.kind))
            buf = io.BytesIO()
            Image.new("RGB", (100, 100), "blue").save(buf, "PNG")
            ctx.data = buf.getvalue()                                  # replace the picture
            ctx.clip_start = 1.5
            clip_seen.append(ctx.clip_start)
            ctx.notes["x"] = "1"
        app.hooks.on("transform", second, order=20)
        app.hooks.on("transform", first, order=10)

    t = make(tmp_path, ("demo", setup))
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(buf, "JPEG")
    t.fake.files["PH1"] = buf.getvalue()

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("s1")))             # a sticker: no transform
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **hp.photo()))
        await t.drain()

    run(go())
    assert trace == [("first", "media"), ("second", "media")]
    row = t.store.sticker_for_uid("m:ph1")
    img = Image.open(io.BytesIO((tmp_path / "archive" / row["archive"]).read_bytes())).convert("RGB")
    assert img.getpixel((10, 10))[2] > 200 and img.getpixel((10, 10))[0] < 60      # the replaced (blue) picture
    assert clip_seen == [1.5]


def test_hooks_class_basics():
    h = Hooks()
    with pytest.raises(ValueError):
        h.on("nope", lambda: None)
    with pytest.raises(TypeError):
        async def bad(sid):
            pass
        h.on("changed", bad)
    with pytest.raises(ValueError):
        Verdict("maybe")
    snap = h.snapshot()
    h.on("startup", lambda: None)
    h.restore(snap)
    assert h.fns["startup"] == []


# -------------------------------------------------------------------- ops, tasks
def test_ops_run_by_the_worker_with_priority_dedup_failures_and_outcome_hook(tmp_path):
    ran, outcomes = [], []

    def setup(app):
        async def handler(payload):
            ran.append(payload["n"])
            return ("ok", f"did {payload['n']}")

        async def crash(payload):
            raise RuntimeError("bug in my op")

        async def waits(payload):
            from stickerbot.engine import Transient
            raise Transient("later")
        app.op("demo-op", handler, priority=3)
        app.op("demo-bulk", handler, priority=9)
        app.op("demo-crash", crash)
        app.op("demo-wait", waits)
        app.hooks.on("outcome", lambda job, outcome, detail: outcomes.append((job["op"], outcome, detail)))

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        e = t.app.enqueue
        e("demo-bulk", {"n": "bulk"})
        e("demo-op", {"n": 2})
        assert e("demo-op", {"n": 99}, dedup="once") == e("demo-op", {"n": 100}, dedup="once")   # deduplicated
        await t.send(t.msg(user=RANDO, **t.sticker("a")))              # an add job (priority 0)
        await t.drain()
        e("demo-crash", {})
        e("demo-wait", {})
        await t.drain(advance=True)

    run(go())
    assert ran == [2, 99, "bulk"]                                       # priority order; the dedup'd job ran once
    assert t.store.is_seen("a") and t.store.queue_size() == 0
    assert ("demo-crash", "fail", "internal error: bug in my op") in outcomes
    assert ("demo-wait", "fail", "later") in outcomes                   # transient forever -> gives up after retries
    assert ("demo-op", "ok", "did 2") in outcomes


def test_op_priority_order_and_unknown_op_is_kept(tmp_path):
    ran = []

    def setup(app):
        async def handler(payload):
            ran.append(payload["n"])
            return ("ok", "")
        app.op("late", handler, priority=7)
        app.op("early", handler, priority=1)

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        t.app.enqueue("late", {"n": "late"})
        t.app.enqueue("early", {"n": "early"})
        t.app.enqueue("add", {"kind": "sticker", "file_id": "Fa", "uid": "a", "format": "static", "emoji": "🙂"})
        t.h.enqueue({"x": 1}, op="switched-off-feature")
        await t.drain()

    run(go())
    assert ran == ["early", "late"] and t.store.is_seen("a")
    assert t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='switched-off-feature'").fetchone()[0] == 1


def test_periodic_task_is_exception_safe(tmp_path, caplog):
    n = []

    def setup(app):
        async def flaky():
            n.append(1)
            raise RuntimeError("tick failed")
        app.every(30, flaky, "flaky")

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.app.run_task_once("flaky")
        await t.app.run_task_once("flaky")

    with caplog.at_level(logging.ERROR, logger="stickerbot"):
        run(go())
    assert len(n) == 2 and any("periodic task flaky failed" in r.getMessage() for r in caplog.records)


def test_start_creates_periodic_tasks_and_close_runs_shutdown(tmp_path):
    done = []

    def setup(app):
        app.shutdown(lambda: done.append("bye"))
        app.shutdown(lambda: 1 / 0)                                    # a failing shutdown does not stop the others

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.app.start()
        assert len(t.app._tasks) >= 1
        await t.app.close()

    run(go())
    assert done == ["bye"]


# ------------------------------------------------------------------ chat helpers
def test_react_validates_against_telegrams_allowed_emoji(tmp_path):
    t = make(tmp_path)

    async def go():
        assert await t.app.react(-100, 1, "👍") is True
        assert await t.app.react(-100, 2, "❤️") is True                # with the variation selector
        assert await t.app.react(-100, 3, "🐙") is False               # not one of the 73
        assert await t.app.react(-100, 4, "🙈") is True

    run(go())
    assert [r[2] for r in t.fake.reactions] == ["👍", "\u2764", "🙈"]   # sent in the form the Bot API lists (no U+FE0F)


def test_alert_goes_to_the_owner_rate_limited_and_to_extra_sinks(tmp_path):
    got = []

    def setup(app):
        async def sink(title, body, key):
            got.append((title, key))
            return True
        app.alert_sinks.append(sink)

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.app.alert("Disk low", "10% left", key="disk")
        await t.app.alert("Disk low", "9% left", key="disk")            # rate limited for the owner DM
        await t.app.alert("Other", "x")
        t.clock.advance(3601)
        await t.app.alert("Disk low", "8% left", key="disk")

    run(go())
    dms = [m for m in t.fake.messages if m[0] == OWNER]
    assert len(dms) == 3 and "Disk low" in dms[0][1]
    assert len(got) == 4                                                # extra sinks see every alert


def test_cfg_env_for_feature_settings(tmp_path):
    t = make(tmp_path)
    t.cfg.environ.update({"DEMO_N": "7", "DEMO_ON": "1", "DEMO_BAD": "x"})
    assert t.cfg.env("DEMO_N", 3, int) == 7 and t.cfg.env("MISSING", 3, int) == 3
    assert t.cfg.env("DEMO_ON", False, lambda s: s == "1") is True
    with pytest.raises(SystemExit):
        t.cfg.env("DEMO_BAD", 0, int)


def test_clip_start_set_by_a_transform_reaches_the_video_conversion(tmp_path, monkeypatch):
    from stickerbot import media
    got = {}

    async def fake_to_video(data, suffix=".mp4", start=None):
        got["start"], got["suffix"] = start, suffix
        return b"\x1a\x45\xdf\xa3webm"
    monkeypatch.setattr(media, "to_video", fake_to_video)

    def setup(app):
        async def clip(ctx):
            ctx.clip_start = 4.5
        app.hooks.on("transform", clip)

    t = make(tmp_path, ("demo", setup))
    t.fake.files["V1"] = b"video"

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, video={"file_id": "V1", "file_unique_id": "v1", "width": 10,
                                                            "height": 10, "duration": 9}))
        await t.drain()

    run(go())
    assert got == {"start": 4.5, "suffix": ".mp4"}


def test_keywords_set_by_an_identify_hook_reach_the_telegram_call(tmp_path):
    def setup(app):
        async def identify(ctx):
            ctx.keywords = ["cat", "funny"]
        app.hooks.on("identify", identify)

    t = make(tmp_path, ("demo", setup))

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.drain()

    run(go())
    assert [s.keywords for s in t.fake.sets[PACK]["stickers"]] == [["cat", "funny"], ["cat", "funny"]]
