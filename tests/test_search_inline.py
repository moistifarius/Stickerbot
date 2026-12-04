"""Dispatcher level: the gate, answers, paging, picks, rejected pages and /reindex."""
import logging

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe
from aiogram.methods import GetMe

from stickerbot.features.search import index as ix
from stickerbot.features.search import inline as inl
from stickerbot.features.search import query as Q
from stickerbot.features.search import read_settings
from stickerbot.config import Config

import support_search as ss
import helpers as hp
from fakebot import bad, flood
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run

PACK = ss.PACK
DENY = "Members only: post in the group first"


def seed(t, n, emoji="🐱", fmt="static"):
    """n catalogue rows without going through the worker (search only needs rows + the changed hook)."""
    out = []
    for i in range(n):
        rid = t.store.record_sticker(f"seed{i}", PACK, f"pkf{i}", f"pku{i}", emoji=emoji, fmt=fmt)
        t.app.hooks.changed(rid)
        out.append(rid)
    return out


def member(t, user=RANDO):
    return t.send(t.msg(user=user, text="hello"))


async def started(t):
    await t.h.start()
    return t


# ------------------------------------------------------------------ gate and roles
def test_inline_owner_trusted_member_get_results(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 3)
        await member(t, RANDO)
        return [ss.ids(await ss.ask(t, "cat", user=u)) for u in (OWNER, FRIEND, RANDO)]

    for got in run(go()):
        assert len(got) == 3


def test_inline_stranger_gets_empty_personal_uncached_answer_with_button(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 3)
        return await ss.ask(t, "cat", user=OTHER)

    a = run(go())
    assert a.results == [] and a.is_personal is True and a.cache_time == 0 and not a.next_offset
    assert a.button.text == DENY and a.button.start_parameter == "denied"


def test_inline_deny_button_off_when_text_empty(tmp_path):
    t = H(tmp_path, features=("search",), environ={"INLINE_DENY_TEXT": ""})

    async def go():
        await started(t)
        return await ss.ask(t, "cat", user=OTHER)

    a = run(go())
    assert a.results == [] and a.button is None and a.is_personal is True


def test_inline_no_group_bound_owner_and_allowed_only(tmp_path):
    t = H(tmp_path, group=None, features=("search",))

    async def go():
        await started(t)
        seed(t, 2)
        # a member row that outlived its binding proves nothing
        t.store.db.execute("INSERT INTO members(user_id,in_group,source,first_seen,last_seen) VALUES(?,1,'x',0,0)", (RANDO,))
        return [await ss.ask(t, "", user=u) for u in (OWNER, FRIEND, RANDO)]

    owner, allowed, stale = run(go())
    assert len(owner.results) == 2 and len(allowed.results) == 2 and stale.results == []


def test_inline_trust_members_does_not_open_the_gate_without_a_bound_group(tmp_path):
    t = H(tmp_path, group=None, features=("search",), trust_members=True)

    async def go():
        await started(t)
        seed(t, 1)
        t.store.db.execute("INSERT INTO members(user_id,in_group,source,first_seen,last_seen) VALUES(?,1,'x',0,0)", (RANDO,))
        assert t.app.role_of(RANDO) == "trusted"            # the role says trusted; the gate does not follow it
        return await ss.ask(t, "", user=RANDO), await ss.ask(t, "", user=OWNER)

    stale, owner = run(go())
    assert stale.results == [] and len(owner.results) == 1


def test_inline_member_who_left_is_denied_and_query_does_not_make_a_member(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 1)
        await member(t, RANDO)
        ok = await ss.ask(t, "", user=RANDO)
        await t.send(hp.left(GROUP, RANDO))
        gone = await ss.ask(t, "", user=RANDO)
        for _ in range(3):                                   # queries from a stranger never create access
            t.clock.advance(5)
            await ss.ask(t, "", user=OTHER)
        t.clock.advance(5)
        return ok, gone, await ss.ask(t, "", user=OTHER)

    ok, gone, stranger = run(go())
    assert len(ok.results) == 1 and gone.results == [] and stranger.results == []
    assert t.app.members.is_member(OTHER) is False


def test_inline_denied_user_is_throttled(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 1)
        n0 = len(t.bot.of("AnswerInlineQuery"))
        a = await ss.ask(t, "x", user=OTHER)
        b = await ss.ask(t, "y", user=OTHER)
        assert a is not None and b is None                    # second inside DENY_INTERVAL: no Telegram call
        t.clock.advance(inl.DENY_INTERVAL)
        c = await ss.ask(t, "z", user=OTHER)
        assert c is not None
        # an allowed user is never throttled
        for _ in range(3):
            assert (await ss.ask(t, "", user=OWNER)) is not None
        # the deny table is bounded
        for u in range(1000, 1000 + inl.DENY_TRACK_MAX + 5):
            t.app.search.deny_last[u] = 0
        await ss.ask(t, "", user=OTHER + 1)
        assert len(t.app.search.deny_last) <= inl.DENY_TRACK_MAX

    run(go())


def test_every_inline_answer_is_personal(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 3)
        await ss.ask(t, "cat", user=OWNER)
        await ss.ask(t, "zzzzz", user=OWNER)
        await ss.ask(t, "cat", user=OTHER)
        await ss.ask(t, "cat", user=OWNER, offset="abc")
        monkeypatch.setattr(Q, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        await ss.ask(t, "cat", user=OWNER)

    run(go())
    sent = t.bot.of("AnswerInlineQuery")
    assert len(sent) == 5 and all(m.is_personal is True for m in sent)
    src = open(inl.__file__).read()
    assert src.count("answer_inline_query(") == 1               # ONE call site


def test_start_denied_from_stranger_gets_no_reply(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        n = len(t.bot.sent)
        await t.dm(OTHER, "/start denied")
        return [x for x in t.bot.sent[n:] if x[0] in ("SendMessage", "SetMessageReaction", "SendSticker")]

    assert run(go()) == []


# ------------------------------------------------------------------ /reindex
def test_reindex_is_owner_only(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        before = t.store.get("search:rebuilt")
        n = len(t.bot.sent)
        await member(t, RANDO)
        for u in (FRIEND, RANDO):
            await t.send(t.msg(user=u, text="/reindex"))
            await t.dm(u, "/reindex")
        sent = [x for x in t.bot.sent[n:] if x[0] in ("SendMessage", "SetMessageReaction")]
        assert sent == []
        assert t.store.get("search:rebuilt") == before

    run(go())


def test_reindex_in_group_reacts_and_answers_in_owner_dm(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 4)
        m = await t.send(t.msg(user=OWNER, text="/reindex"))
        return m

    m = run(go())
    key = (GROUP, m["message_id"])
    assert [e for c, i, e in t.fake.reactions if (c, i) == key] == ["👀", "👍"]
    dm = [x for x in t.bot.texts() if x.startswith("Search index rebuilt: 4 stickers in ")]
    assert len(dm) == 1 and dm[0].endswith(" s.")
    assert not [1 for k, v in t.fake.chat.items() if k[0] == GROUP and "rebuilt" in str(v.get("text"))]


def test_reindex_reports_skipped_recreated_and_failure(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 3)
        real = ix.keywords_for
        monkeypatch.setattr(ix, "keywords_for", lambda app, row: (_ for _ in ()).throw(ValueError("x")) if row["id"] == ids[0] else real(app, row))
        await t.dm(OWNER, "/reindex")
        monkeypatch.setattr(ix, "keywords_for", real)
        t.store.db.execute("UPDATE search_fts_data SET block = x'0102030405'")
        await t.dm(OWNER, "/reindex")
        monkeypatch.setattr(ix, "rebuild_all", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        await t.dm(OWNER, "/reindex")

    run(go())
    texts = [x for x in t.bot.texts() if "ndex" in x]
    assert "1 could not be indexed, see /logs." in texts[0] and "recreated" not in texts[0]
    assert texts[1].endswith("The index tables were recreated.") and "could not" not in texts[1]
    assert texts[2] == "Reindex failed, see /logs." and "👎" in t.bot.reacts()


# ------------------------------------------------------------------ results and paging
def test_inline_result_is_cached_sticker_with_row_id_and_pack_file_id(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        sid = await ss.add(t, "res1", emoji="🐱")
        return sid, await ss.ask(t, "🐱")

    sid, a = run(go())
    row = t.store.sticker(sid)
    r = a.results[0]
    assert r.type == "sticker" and r.id == str(sid) and r.sticker_file_id == row["pack_file_id"]
    assert r.sticker_file_id != "Fres1" and r.reply_markup is None and r.input_message_content is None


def test_inline_pages_50_50_20_with_offsets_and_unique_ids(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 120)
        return [await ss.ask(t, "", user=OWNER, offset=o) for o in ("", "50", "100")]

    pages = run(go())
    assert [len(p.results) for p in pages] == [50, 50, 20]
    assert [p.next_offset for p in pages] == ["50", "100", None]
    allids = [i for p in pages for i in ss.ids(p)]
    assert len(allids) == len(set(allids)) == 120


@pytest.mark.parametrize("offset", ["abc", "-1", "99999", "5001", "１２", "1.5", " 50", "50\n", "0x10"])
def test_inline_offset_not_issued_gets_empty_last_page(tmp_path, offset):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 60)
        return await ss.ask(t, "", offset=offset)

    a = run(go())
    assert a.results == [] and not a.next_offset


def test_inline_paging_stops_at_max_offset(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)
    monkeypatch.setattr(Q, "MAX_OFFSET", 100)

    async def go():
        await started(t)
        seed(t, 160)
        return [await ss.ask(t, "", offset=o) for o in ("50", "100", "150")]

    p50, p100, p150 = run(go())
    assert p50.next_offset == "100" and len(p100.results) == 50 and not p100.next_offset
    assert p150.results == [] and not p150.next_offset                # past the cap: empty, never page 1


def test_parse_offset_bounds():
    assert inl.parse_offset("5000") == 5000 and inl.parse_offset("5001") is None
    assert inl.parse_offset("") == 0 and inl.parse_offset(None) == 0 and inl.parse_offset("0") == 0


def test_inline_cache_time_follows_setting_and_empty_is_never_cached(tmp_path):
    t = H(tmp_path, features=("search",), environ={"INLINE_CACHE_SECONDS": "45"})

    async def go():
        await started(t)
        seed(t, 2)
        return await ss.ask(t, ""), await ss.ask(t, "nomatchatall"), await ss.ask(t, "", user=OTHER)

    full, empty, denied = run(go())
    assert (full.cache_time, empty.cache_time, denied.cache_time) == (45, 0, 0)


def test_inline_formats_setting_filters_results_and_bad_value_stops_startup(tmp_path):
    t = H(tmp_path, features=("search",), environ={"INLINE_FORMATS": "static, video"})

    async def go():
        await started(t)
        a, b, c = seed(t, 1, fmt="static"), seed(t, 1, fmt="animated"), seed(t, 1, fmt="video")
        return a + c, await ss.ask(t, "")

    want, got = run(go())
    assert set(ss.ids(got)) == set(want) and len(want) == 2
    for bad_value in ("static,gif", ",", "  "):
        cfg = Config(bot_token=hp.TOKEN, owner_id=OWNER, environ={"INLINE_FORMATS": bad_value})
        if bad_value.strip():
            with pytest.raises(SystemExit, match="INLINE_FORMATS"):
                read_settings(cfg)
    assert read_settings(Config(bot_token=hp.TOKEN, owner_id=OWNER, environ={})).formats == ("static", "animated", "video")


def test_inline_settings_are_clamped(tmp_path):
    s = read_settings(Config(bot_token=hp.TOKEN, owner_id=OWNER,
                             environ={"INLINE_RECENTS": "9999", "INLINE_SUSPECT_SECONDS": "1", "INLINE_DENY_TEXT": "x" * 100}))
    assert (s.recents, s.suspect_seconds, len(s.deny_text)) == (200, 60.0, 64)
    assert read_settings(Config(bot_token=hp.TOKEN, owner_id=OWNER, environ={"INLINE_RECENTS": "-3"})).recents == 0


def test_inline_removed_sticker_gone_before_worker_runs(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        a = await ss.add(t, "rm1", emoji="🐱")
        b = await ss.add(t, "rm2", emoji="🐱")
        assert set(ss.ids(await ss.ask(t, "🐱"))) == {a, b}
        t.app.request("remove", [a], by="owner")                      # queued; the worker has NOT run
        assert t.store.sticker(a)["status"] == "active" and t.store.sticker(a)["pending"] == "remove"
        assert ss.ids(await ss.ask(t, "🐱")) == [b]
        await t.drain(advance=True)
        assert t.store.sticker(a)["status"] == "removed" and ss.ids(await ss.ask(t, "🐱")) == [b]

    run(go())


def test_inline_search_error_still_answers_empty(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 2)
        monkeypatch.setattr(Q, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("corrupt")))
        return await ss.ask(t, "cat")

    a = run(go())
    assert a.results == [] and a.is_personal is True
    assert t.store.db.execute("SELECT COUNT(*) FROM search_suspect").fetchone()[0] == 0


def test_inline_query_text_never_logged_or_sent(tmp_path, caplog, monkeypatch):
    t = ss.mk(tmp_path)
    needle = "zxqneedle77"

    async def go():
        await started(t)
        seed(t, 2)
        await ss.ask(t, needle)
        await ss.ask(t, needle, offset="bogus")
        await ss.pick(t, 1, query=needle)
        monkeypatch.setattr(Q, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        await ss.ask(t, needle)

    with caplog.at_level(logging.DEBUG):
        run(go())
    assert needle not in caplog.text and not any(needle in x for x in t.bot.texts())
    assert needle not in str(t.store.db.execute("SELECT * FROM kv").fetchall())


def test_allowed_updates_cover_inline_and_chosen(tmp_path):
    t = ss.mk(tmp_path)
    used = t.dp.resolve_used_update_types()
    assert {"inline_query", "chosen_inline_result", "message"} <= set(used)


def test_search_sends_nothing_into_the_group(tmp_path, monkeypatch):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 2)
        n = len(t.bot.sent)
        await ss.ask(t, "cat")
        await ss.pick(t, 1)
        t.fake.answer_inline_query = _rejecting(t, {"pkf0", "pkf1"})
        await ss.ask(t, "cat")
        return [x for x in t.bot.sent[n:] if getattr(x[1], "chat_id", None) == GROUP]

    assert run(go()) == []


# ------------------------------------------------------------------ recent picks
def test_chosen_result_floats_to_top_of_own_browse_only_and_is_not_usage(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 5)
        await member(t, RANDO)
        before_top = ss.ids(await ss.ask(t, "top", user=OWNER))
        before_cat = ss.ids(await ss.ask(t, "cat", user=OWNER))
        usage = t.store.db.execute("SELECT COUNT(*) FROM usage").fetchone()[0]
        counts = [r[0] for r in t.store.db.execute("SELECT use_count FROM stickers ORDER BY id")]
        await ss.pick(t, ids[0], user=OWNER)
        assert ss.ids(await ss.ask(t, "", user=OWNER))[0] == ids[0]
        assert ss.ids(await ss.ask(t, "", user=RANDO))[0] != ids[0]
        assert ss.ids(await ss.ask(t, "top", user=OWNER)) == before_top
        assert ss.ids(await ss.ask(t, "cat", user=OWNER)) == before_cat
        assert t.store.db.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == usage
        assert [r[0] for r in t.store.db.execute("SELECT use_count FROM stickers ORDER BY id")] == counts

    run(go())


def test_chosen_result_garbage_unknown_removed_and_non_member_ignored(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 3)
        for rid in ("abc", "1234567890123", "999999", "", "-1", "１２", "1; DROP TABLE x"):
            await t.feed(chosen_inline_result=hp.chosen_inline_result(OWNER, rid, "q"))
        t.app.catalog.update(ids[1], status="removed")
        await ss.pick(t, ids[1])                                         # removed
        await ss.pick(t, ids[0], user=OTHER)                             # stranger
        assert t.store.db.execute("SELECT COUNT(*) FROM search_picks").fetchone()[0] == 0

    run(go())


def test_picks_one_row_per_user_sticker_and_capped(tmp_path):
    t = H(tmp_path, features=("search",), environ={"INLINE_RECENTS": "3"})

    async def go():
        await started(t)
        ids = seed(t, 6)
        await ss.pick(t, ids[0])
        t.clock.advance(1)
        await ss.pick(t, ids[0])
        assert t.store.db.execute("SELECT COUNT(*), MAX(ts) FROM search_picks").fetchone()[0] == 1
        for i in ids[1:]:
            t.clock.advance(1)
            await ss.pick(t, i)
        rows = [r[0] for r in t.store.db.execute("SELECT sticker_id FROM search_picks WHERE user_id=? ORDER BY ts DESC", (OWNER,))]
        assert rows == [ids[5], ids[4], ids[3]]
        got = ss.ids(await ss.ask(t, ""))
        assert got[:3] == [ids[5], ids[4], ids[3]] and len(got) == len(set(got)) == 6

    run(go())


def test_recents_zero_disables_recording_and_ordering(tmp_path):
    t = H(tmp_path, features=("search",), environ={"INLINE_RECENTS": "0"})

    async def go():
        await started(t)
        ids = seed(t, 3)
        await ss.pick(t, ids[0])
        assert t.store.db.execute("SELECT COUNT(*) FROM search_picks").fetchone()[0] == 0
        assert ss.ids(await ss.ask(t, "")) == sorted(ids, reverse=True)

    run(go())


def test_pick_of_removed_sticker_stops_showing(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 3)
        await ss.pick(t, ids[0])
        t.app.catalog.update(ids[0], status="removed")
        got = ss.ids(await ss.ask(t, ""))
        assert ids[0] not in got and len(got) == 2

    run(go())


# ------------------------------------------------------------------ rejected pages
def _rejecting(t, dead: set, text="STICKER_DOCUMENT_INVALID"):
    async def f(inline_query_id, results, **kw):
        if any(r.sticker_file_id in dead for r in results):
            raise bad(text)
        t.fake.inline_answers.append((inline_query_id, results, kw))
        return True
    return f


def suspects(t):
    return {r["sticker_id"]: dict(r) for r in t.store.db.execute("SELECT * FROM search_suspect")}


def test_rejected_page_marks_suspects_enqueues_resync_and_alerts(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 3)
        t.fake.answer_inline_query = _rejecting(t, {"pkf1"})
        await ss.ask(t, "")
        return ids

    ids = run(go())
    sus = suspects(t)
    assert set(sus) == set(ids) and all(s["strikes"] == 1 for s in sus.values())
    jobs = t.store.db.execute("SELECT op, priority, dedup FROM jobs WHERE op='search-resync'").fetchall()
    assert [tuple(j) for j in jobs] == [("search-resync", 0, f"search-resync:{PACK}")]
    alerts = [x for x in t.bot.texts() if "refused a result page" in x]
    assert len(alerts) == 1 and "3 stickers, 1 packs" in alerts[0]
    assert ss.ids(run(ss.ask(t, ""))) == []                              # hidden from the next identical query


def test_dead_copy_telegram_still_accepts_the_dead_file_id(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        a = await ss.add(t, "dc1", emoji="🐱")
        b = await ss.add(t, "dc2", emoji="🐱")
        t.fake.sets[PACK]["stickers"] = [s for s in t.fake.sets[PACK]["stickers"] if s.file_unique_id != t.store.sticker(a)["pack_uid"]]
        assert set(ss.ids(await ss.ask(t, "🐱"))) == {a, b}              # accepted: no refusal, no suspect
        assert suspects(t) == {}
        t.clock.advance(2000)                                             # older than any listing cache
        t.app.enqueue("search-resync", {"pack": PACK}, priority=0)
        await t.drain()
        return a, b

    a, b = run(go())
    assert t.store.sticker(a)["missing_since"] is not None
    assert ss.ids(run(ss.ask(t, "🐱"))) == [b]


def test_dead_copy_telegram_rejects_the_dead_file_id(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        a = await ss.add(t, "dd1", emoji="🐱")
        b = await ss.add(t, "dd2", emoji="🐱")
        dead = t.store.sticker(a)["pack_file_id"]
        t.fake.sets[PACK]["stickers"] = [s for s in t.fake.sets[PACK]["stickers"] if s.file_id != dead]
        t.clock.advance(2000)
        t.fake.answer_inline_query = _rejecting(t, {dead})
        await ss.ask(t, "🐱")                                            # refused: the user sees one blank answer
        assert t.fake.inline_answers == []
        assert set(suspects(t)) == {a, b}
        await t.drain()                                                  # the re-read: the dead copy leaves, strike 1 released
        return a, b

    a, b = run(go())
    assert t.store.sticker(a)["missing_since"] is not None
    assert ss.ids(run(ss.ask(t, "🐱"))) == [b]                           # everything else is back
    assert [r for r in suspects(t).values() if r["until"] > t.clock.now()] == []


def test_repeat_rejection_is_strike2_with_clock_hold_and_delayed_resync(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 2)
        h = [Q.Hit(i, f"pkf{k}", PACK, "static", 0) for k, i in enumerate(ids)]
        S = t.app.search.s.suspect_seconds
        t.clock.t = 1000.0
        for _ in range(3):
            await t.app.search.bad_page(h)
        s = suspects(t)[ids[0]]
        assert (s["strikes"], s["until"]) == (3, 1000 + 2 * S)           # S, S, 2S
        for _ in range(30):
            await t.app.search.bad_page(h)
        assert suspects(t)[ids[0]]["until"] == 1000 + inl.MAX_SUSPECT_HOLD   # never more than a day
        # a strike-1 release never frees a repeat offender
        await t.drain(advance=False)
        assert suspects(t)[ids[0]]["until"] > t.clock.now()
        return ids

    run(go())


def test_resync_delay_for_repeat_is_hold_minus_a_minute(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 1)
        h = [Q.Hit(ids[0], "pkf0", PACK, "static", 0)]
        await t.app.search.bad_page(h)
        t.store.db.execute("DELETE FROM jobs WHERE op='search-resync'")
        t.clock.t = 5000.0
        await t.app.search.bad_page(h)                       # strike 2
        S = t.app.search.s.suspect_seconds
        row = t.store.db.execute("SELECT not_before FROM jobs WHERE op='search-resync'").fetchone()
        assert row["not_before"] == pytest.approx(5000 + S - 60, abs=1)

    run(go())


def test_suspect_released_by_clock_and_dropped_with_memory(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 2)
        t.fake.answer_inline_query = _rejecting(t, {"pkf0"})
        await ss.ask(t, "")
        t.store.db.execute("DELETE FROM jobs")                              # no resync ever finishes
        S = t.app.search.s.suspect_seconds
        t.fake.answer_inline_query = _rejecting(t, set())
        assert ss.ids(await ss.ask(t, "")) == []
        t.clock.advance(S + 1)
        assert set(ss.ids(await ss.ask(t, ""))) == set(ids)                # released by the clock alone
        assert len(suspects(t)) == 2                                      # remembered: a repeat is recognised
        t.clock.advance(inl.SUSPECT_MEMORY + 10)
        await t.app.run_task_once("search_repair")
        assert suspects(t) == {} and "search-bad-page" not in t.app._alert_last

    run(go())


@pytest.mark.parametrize("exc", [
    lambda: bad("query is too old and response timeout expired or query ID is invalid"),
    lambda: flood(3),
    lambda: TelegramNetworkError(GetMe(), "boom"),
])
def test_late_flood_and_network_mark_nothing(tmp_path, exc):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 3)

        async def f(*a, **k):
            raise exc()
        t.fake.answer_inline_query = f
        n = len(t.bot.texts())
        await ss.ask(t, "")
        assert suspects(t) == {} and len(t.bot.texts()) == n
        assert t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='search-resync'").fetchone()[0] == 0

    run(go())


def test_refused_empty_answer_marks_nothing(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        seed(t, 1)

        async def f(*a, **k):
            raise bad("something about empty answers")
        t.fake.answer_inline_query = f
        await ss.ask(t, "nomatchatall")
        await ss.ask(t, "", user=OTHER)
        assert suspects(t) == {}

    run(go())


def test_suspect_dropped_when_copy_changes_and_reindex_clears_all(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 2)
        h = [Q.Hit(i, f"pkf{k}", PACK, "static", 0) for k, i in enumerate(ids)]
        await t.app.search.bad_page(h)
        t.app.catalog.update(ids[0], pack_file_id="NEWCOPY")                # a move: new file_id
        assert ids[0] not in suspects(t) and ids[1] in suspects(t)
        assert ids[0] in ss.ids(await ss.ask(t, ""))
        await t.dm(OWNER, "/reindex")
        assert suspects(t) == {}

    run(go())


def test_bad_page_alert_fields_are_numbers_only(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        ids = seed(t, 2)
        t.app.catalog.update(ids[0], caption="secret caption words")
        t.fake.answer_inline_query = _rejecting(t, {"pkf0"})
        await ss.ask(t, "secret caption")

    run(go())
    body = [x for x in t.bot.texts() if "refused a result page" in x][0]
    assert "secret" not in body and "pkf" not in body and "stickies" not in body


def test_cancelled_remove_request_offers_the_sticker_again(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        a = await ss.add(t, "cr1", emoji="🐱")
        batch = t.app.request("remove", [a], by="owner", delay=60)
        assert ss.ids(await ss.ask(t, "🐱")) == []
        t.app.cancel_batch(batch)
        assert ss.ids(await ss.ask(t, "🐱")) == [a]

    run(go())


def test_resync_refreshes_a_changed_file_id_and_frees_the_page(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        a = await ss.add(t, "fi1", emoji="🐱")
        b = await ss.add(t, "fi2", emoji="🐱")
        old = t.store.sticker(a)["pack_file_id"]
        for st in t.fake.sets[PACK]["stickers"]:             # an edit changed the file_id on Telegram's side
            if st.file_id == old:
                st.file_id = old + "e"
        t.fake.answer_inline_query = _rejecting(t, {old})
        await ss.ask(t, "🐱")
        assert set(suspects(t)) == {a, b}
        await t.drain()
        assert t.store.sticker(a)["pack_file_id"] == old + "e"     # refreshed through catalog.update
        got = await ss.ask(t, "🐱")
        assert {r.sticker_file_id for r in got.results} == {old + "e", t.store.sticker(b)["pack_file_id"]}
        assert len(t.fake.inline_answers) == 1                      # and Telegram accepted it

    run(go())


def test_resync_with_a_stale_listing_never_hides_a_fresh_sticker(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await started(t)
        a = await ss.add(t, "sl1", emoji="🐱")
        t.fake.stale_get_set = True                          # listings freeze as they are now
        fresh = await ss.add(t, "sl2", emoji="🐱")            # added AFTER the listing froze
        t.fake.answer_inline_query = _rejecting(t, {"nothing"})
        t.app.enqueue("search-resync", {"pack": PACK}, priority=0)
        await t.drain()
        assert t.store.sticker(fresh)["missing_since"] is None
        assert ss.ids(await ss.ask(t, "🐱")) == [a]       # (no file id yet: the core fills it at the next import)
        assert t.store.sticker(a)["missing_since"] is None

    run(go())
