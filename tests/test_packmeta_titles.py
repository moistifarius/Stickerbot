"""packmeta: date-range pack titles from known dates, batched by a sweep."""
import calendar
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramRetryAfter

from fakebot import bad, flood
from helpers import FRIEND, OWNER, RANDO, run

from stickerbot.features.packmeta.titles import compute_title, label
from support_packmeta import PACK, add, packmeta_app, titles_called

NOV = calendar.timegm((2026, 11, 15, 0, 0, 0))
JAN = calendar.timegm((2027, 1, 20, 0, 0, 0))


def ts(y, m, d=15):
    return float(calendar.timegm((y, m, d, 12, 0, 0)))


# ------------------------------------------------------------------------------ pure
def test_title_forms():
    assert compute_title("Stickies 1", []) == "Stickies 1"
    assert compute_title("Stickies 1", [None, None]) == "Stickies 1"
    assert compute_title("Stickies 3", [NOV, None, JAN]) == "Stickies 3 · until Jan 2027"
    assert compute_title("Stickies 4", [NOV, JAN, NOV]) == "Stickies 4 · Nov 2026 – Jan 2027"
    assert compute_title("Stickies 7", [NOV, NOV + 86400]) == "Stickies 7 · Nov 2026"
    assert compute_title("Stickies 7", [0, NOV]) == "Stickies 7 · until Nov 2026"          # 0 is unknown too


def test_title_ascii_style():
    assert compute_title("S 3", [NOV, None], "ascii") == "S 3 - until Nov 2026"
    assert compute_title("S 4", [NOV, JAN], "ascii") == "S 4 - Nov 2026 to Jan 2027"
    assert compute_title("S 7", [NOV], "ascii") == "S 7 - Nov 2026"


def test_month_label_is_utc_and_fixed_table():
    end = calendar.timegm((2026, 11, 30, 23, 59, 59))
    assert label(end) == "Nov 2026" and label(end + 1) == "Dec 2026"
    assert label(calendar.timegm((2027, 1, 1, 0, 0, 0)) - 1) == "Dec 2026"


def test_suffix_dropped_over_64_bytes_and_never_cut():
    base = "x" * 44                               # leaves 20 bytes
    assert compute_title(base, [NOV, JAN]) == base                    # " · Nov 2026 – Jan 2027" is longer
    two = compute_title(base, [NOV, None])                            # " · until Nov 2026"
    assert two.startswith(base + " · until") and len(two.encode()) <= 64
    # multi-byte base: bytes count, not characters
    wide = "é" * 25
    assert compute_title(wide, [NOV, JAN]) == wide


# ------------------------------------------------------------------------------ dispatcher
def sweep(t):
    return t.app.run_task_once("packmeta_titles")


def legacy(t, idx=1, n=3, title=None):
    """A pre-existing pack (imported rows: no known date)."""
    sts = [NS(file_id=f"pf{idx}_{i}", file_unique_id=f"old{idx}_{i}", type="regular", is_animated=False,
              is_video=False, emoji="🙂") for i in range(n)]
    t.fake.sets[f"stickies_{idx}_by_hooverbot"] = {"title": title or f"Stickies {idx}", "stickers": sts}


def test_sweep_titles_new_pack_then_is_quiet(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        await sweep(t)
        await t.drain()
        assert [m.title for m in titles_called(t)] == ["Stickies 1 · Nov 2023"]
        assert t.fake.sets[PACK]["title"] == "Stickies 1 · Nov 2023"
        assert t.store.pack(PACK)["title"] == "Stickies 1 · Nov 2023"
        await sweep(t)
        await t.drain()
        assert len(titles_called(t)) == 1                              # nothing changed: nothing queued

    run(go())


def test_an_add_alone_never_sends_a_title_call_and_a_sweep_itself_sends_nothing(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        await add(t, "b")
        assert not titles_called(t)
        before = len(t.bot.sent)
        await sweep(t)                                                  # queues only
        assert len(t.bot.sent) == before and not titles_called(t)
        assert t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='packmeta_title'").fetchone()[0] == 1

    run(go())


def test_legacy_rows_have_no_date_and_the_number_comes_from_the_name(tmp_path):
    t = packmeta_app(tmp_path)
    legacy(t, 1, 3)
    legacy(t, 3, 2, title="Stickies 1")                                 # v1 title with the wrong number

    async def go():
        await t.h.start()
        await sweep(t)
        await t.drain()
        calls = {m.name: m.title for m in titles_called(t)}
        assert calls == {"stickies_3_by_hooverbot": "Stickies 3"}     # pack 1 keeps its title: no invented date
        assert all(r["added_at"] == 0 for r in t.store.db.execute("SELECT added_at FROM stickers"))

    run(go())


def test_legacy_pack_with_a_new_add_gets_the_until_form(tmp_path):
    t = packmeta_app(tmp_path)
    legacy(t, 1, 3)

    async def go():
        await t.h.start()
        await add(t, "n")
        await sweep(t)
        await t.drain()
        assert t.fake.sets[PACK]["title"] == "Stickies 1 · until Nov 2023"

    run(go())


def test_range_grows_in_a_new_month_with_one_call(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        await sweep(t); await t.drain()
        t.clock.advance(40 * 86400)
        await add(t, "b")
        await sweep(t); await t.drain()
        assert [m.title for m in titles_called(t)] == ["Stickies 1 · Nov 2023", "Stickies 1 · Nov 2023 – Dec 2023"]

    run(go())


def test_title_follows_removal_and_restore(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        t.clock.advance(40 * 86400)
        b = await add(t, "b")
        await sweep(t); await t.drain()
        assert t.store.pack(PACK)["title"].endswith("Nov 2023 – Dec 2023")
        await t.h.remove_row(b["id"], by="owner")
        await sweep(t); await t.drain()
        assert t.store.pack(PACK)["title"].endswith("· Nov 2023")        # removed rows stop counting
        t.app.request("restore", [b["id"]], by="owner")
        await t.drain()
        await sweep(t); await t.drain()
        assert t.store.pack(PACK)["title"].endswith("Nov 2023 – Dec 2023")

    run(go())


def make_packs(t, n):
    for i in range(1, n + 1):
        legacy(t, i, 1, title="wrong")


def test_batch_cap_newest_pack_first_and_queued_jobs_keep_their_slot(tmp_path):
    t = packmeta_app(tmp_path, env={"PACKMETA_TITLE_BATCH": "2"})
    make_packs(t, 5)

    async def go():
        await t.h.start()
        await sweep(t)
        jobs = lambda: [dict(__import__("json").loads(r["payload"])) for r in            # noqa: E731
                        t.store.db.execute("SELECT payload FROM jobs WHERE op='packmeta_title' ORDER BY id")]
        assert [j["pack"] for j in jobs()] == ["stickies_5_by_hooverbot", "stickies_4_by_hooverbot"]
        await sweep(t)                                                  # still queued: no job beyond the batch
        assert len(jobs()) == 2
        await t.drain()
        await sweep(t); await t.drain()
        await sweep(t); await t.drain()
        assert sorted(m.name for m in titles_called(t)) == sorted(f"stickies_{i}_by_hooverbot" for i in range(1, 6))
        await sweep(t)
        assert not jobs()

    run(go())


def test_sweep_skips_frozen_packs_until_unfrozen(tmp_path):
    t = packmeta_app(tmp_path)
    legacy(t, 1, 1, title="wrong")

    async def go():
        await t.h.start()
        t.store.freeze("stickies_1_by_hooverbot")
        await sweep(t); await t.drain()
        assert not titles_called(t)
        t.store.unfreeze("stickies_1_by_hooverbot")
        await sweep(t); await t.drain()
        assert [m.title for m in titles_called(t)] == ["Stickies 1"]

    run(go())


def test_job_queued_before_a_freeze_waits(tmp_path):
    t = packmeta_app(tmp_path)
    legacy(t, 1, 1, title="wrong")

    async def go():
        await t.h.start()
        await sweep(t)
        t.store.freeze("stickies_1_by_hooverbot")
        await t.drain()
        assert not titles_called(t) and t.store.queue_size() == 1
        t.store.unfreeze("stickies_1_by_hooverbot")
        await t.drain(advance=True)
        assert len(titles_called(t)) == 1

    run(go())


def test_pack_the_catalogue_does_not_know_yet_is_never_retitled(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        t.store.upsert_pack("stickies_9_by_hooverbot", 9, "Stickies 9 · Nov 2026", 5, False)   # no rows
        await sweep(t); await t.drain()
        assert not titles_called(t)

    run(go())


def test_flood_control_on_the_edit_is_waited_out(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        t.fake.fail_next["set_title"] = [flood(30)]
        await sweep(t); await t.drain()
        assert len(titles_called(t)) == 2 and t.fake.sets[PACK]["title"] == "Stickies 1 · Nov 2023"
        assert t.h.stats["flood_waits"] == 1
        # while a flood wait is running the sweep queues nothing
        t.store.upsert_pack(PACK, 1, "wrong", 1, False)
        t.h._flood_until = t.clock.now() + 100
        await sweep(t)
        assert t.store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0

    run(go())


def test_refused_title_is_remembered_alerted_once_retried_after_24h_and_cleared(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        t.fake.fail_next["set_title"] = [bad("TITLE_INVALID")]
        await sweep(t); await t.drain()
        rows = t.store.db.execute("SELECT * FROM packmeta_title_refused").fetchall()
        assert len(rows) == 1 and rows[0]["title"] == "Stickies 1 · Nov 2023" and "TITLE_INVALID" in rows[0]["error"]
        alerts = [m for m in t.fake.messages if m[0] == OWNER and "titles could not be set" in m[1]]
        assert len(alerts) == 1
        calls = len(titles_called(t))
        t.clock.advance(3600)
        await sweep(t); await t.drain()
        assert len(titles_called(t)) == calls                           # inside 24 h: not tried again
        t.clock.advance(86400)
        await sweep(t); await t.drain()
        assert len(titles_called(t)) == calls + 1                       # then once more, and it works
        assert t.store.db.execute("SELECT COUNT(*) FROM packmeta_title_refused").fetchone()[0] == 0
        assert t.fake.sets[PACK]["title"] == "Stickies 1 · Nov 2023"
        # resolved: a later failure alerts again at once
        t.fake.fail_next["set_title"] = [bad("TITLE_INVALID")]
        t.clock.advance(40 * 86400)
        await add(t, "b")
        await sweep(t); await t.drain()
        assert len([m for m in t.fake.messages if m[0] == OWNER and "titles could not be set" in m[1]]) == 2

    run(go())


def test_refusal_memory_is_per_title(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        t.fake.fail_next["set_title"] = [bad("TITLE_INVALID")]
        await sweep(t); await t.drain()
        t.clock.advance(40 * 86400)
        await add(t, "b")                                               # a different computed title
        await sweep(t); await t.drain()
        assert t.fake.sets[PACK]["title"].endswith("Nov 2023 – Dec 2023")

    run(go())


def test_not_modified_counts_as_success_and_a_vanished_set_is_a_failure(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        t.fake.fail_next["set_title"] = [bad("STICKERSET_NOT_MODIFIED")]
        await sweep(t); await t.drain()
        assert t.store.pack(PACK)["title"] == "Stickies 1 · Nov 2023"
        assert not t.store.db.execute("SELECT * FROM packmeta_title_refused").fetchall()

    run(go())


def test_outcome_hook_ignores_other_jobs_and_is_idempotent(tmp_path):
    t = packmeta_app(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a")
        await t.app.hooks.fire("outcome", {"op": "unlink", "pack": PACK, "title": "x"}, "fail", "boom")
        await t.app.hooks.fire("outcome", {"op": "add", "pack": PACK}, "fail", "boom")
        assert not t.store.db.execute("SELECT * FROM packmeta_title_refused").fetchall()
        job = {"op": "packmeta_title", "pack": PACK, "title": "T"}
        await t.app.hooks.fire("outcome", job, "fail", "boom")
        await t.app.hooks.fire("outcome", job, "fail", "boom")
        assert t.store.db.execute("SELECT COUNT(*) FROM packmeta_title_refused").fetchone()[0] == 1
        await t.app.hooks.fire("outcome", {"op": "packmeta_title", "pack": "gone_by_x", "title": "T"}, "fail", "x")
        assert t.store.db.execute("SELECT COUNT(*) FROM packmeta_title_refused").fetchone()[0] == 1

    run(go())


def test_zero_minutes_means_no_sweep_task_but_the_op_still_exists(tmp_path):
    t = packmeta_app(tmp_path, env={"PACKMETA_TITLE_MINUTES": "0"})
    assert all(n != "packmeta_titles" for n, _, _ in t.app._every)
    assert "packmeta_cover" in t.h.ops and "cover" in t.app.commands
    (tmp_path / "b").mkdir()
    t2 = packmeta_app(tmp_path / "b")
    assert any(n == "packmeta_titles" and s == 3600 for n, s, _ in t2.app._every)


@pytest.mark.parametrize("env", [{"PACKMETA_TITLE_STYLE": "x"}, {"PACKMETA_TITLE_BATCH": "0"},
                                 {"PACKMETA_TITLE_MINUTES": "-1"}, {"PACKMETA_TITLE_BATCH": "many"}])
def test_bad_settings_stop_startup_naming_the_variable(tmp_path, env):
    with pytest.raises(SystemExit) as e:
        packmeta_app(tmp_path, env=env)
    assert list(env)[0] in str(e.value)


def test_ascii_style_setting_is_used(tmp_path):
    t = packmeta_app(tmp_path, env={"PACKMETA_TITLE_STYLE": "ascii"})

    async def go():
        await t.h.start()
        await add(t, "a")
        await sweep(t); await t.drain()
        assert t.fake.sets[PACK]["title"] == "Stickies 1 - Nov 2023"

    run(go())

