"""Look-alike dedup through the real dispatcher: auto / flag / off, blocked, /steal, back-processing, abuse."""
import gzip
import json
import logging

import helpers as hp
from helpers import FRIEND, OWNER, RANDO, H, run
from lookalike_art import art, enc, make_webm
from PIL import Image

SKIP = "🤔"


def mk(tmp_path, features=("lookalike",), **env):
    return H(tmp_path, features=features, environ=env)


async def add(t, uid, data, sender=RANDO, **kw):
    t.fake.files["F" + uid] = data
    m = await t.send(t.msg(user=sender, **t.sticker(uid, **kw)))
    await t.drain()
    return m


def reacts_for(t, m):
    return [e for c, mid, e in t.fake.reactions if (c, mid) == (m["chat"]["id"], m["message_id"])]


def rows(t):
    return t.store.db.execute("SELECT * FROM stickers ORDER BY id").fetchall()


def log(t):
    return t.store.db.execute("SELECT * FROM lookalike_log ORDER BY id").fetchall()


def test_auto_skips_a_reencoded_copy_from_another_pack_with_its_own_reaction(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        m = await add(t, "b", enc(art(), "WEBP", quality=55), set_name="other")
        return m

    m = run(go())
    assert [r["source_uid"] for r in rows(t)] == ["a"]                     # nothing added twice
    assert reacts_for(t, m)[-1] == SKIP                                    # not the engine's exact-duplicate 👌
    (entry,) = log(t)
    assert entry["verdict"] == "same" and entry["row_id"] == 1 and entry["block"] <= 12
    assert entry["dhash"] is not None and entry["amask"] is not None and entry["mode"] == "auto"
    assert t.store.sticker_for_uid("b")["id"] == 1                         # learned as an alias: reposting is a plain dup


def test_different_stickers_are_both_added_and_the_hard_negative_is_linked(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", enc(art("smile")))
        await add(t, "b", enc(art("frown")))                                # same character, other face
        await add(t, "c", enc(art("smile", colour=(30, 90, 250))))          # other colour
        await add(t, "d", enc(Image.new("RGBA", (400, 300), (10, 200, 10, 255))))   # opaque photo-ish

    run(go())
    assert [r["source_uid"] for r in rows(t)] == ["a", "b", "c", "d"]
    assert all(e["verdict"] != "same" for e in log(t))


def test_flag_mode_adds_the_copy_and_links_it(tmp_path):
    t = mk(tmp_path, LOOKALIKE="flag")

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        return await add(t, "b", enc(art(), "WEBP", quality=55))

    m = run(go())
    r = rows(t)
    assert [x["source_uid"] for x in r] == ["a", "b"] and r[1]["similar_to"] == 1
    assert SKIP not in reacts_for(t, m)
    assert "flagged" in log(t)[0]["detail"] and log(t)[0]["verdict"] == "similar"


def test_off_does_nothing_and_stores_nothing(tmp_path):
    t = mk(tmp_path, LOOKALIKE="off")

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        await add(t, "b", enc(art(), "WEBP", quality=55))
        await t.bg()

    run(go())
    assert len(rows(t)) == 2 and rows(t)[1]["similar_to"] is None
    for tbl in ("lookalike_sig", "lookalike_done", "lookalike_exact", "lookalike_log"):
        assert t.store.db.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0


def test_unknown_mode_value_never_skips(tmp_path, caplog):
    with caplog.at_level(logging.ERROR, logger="stickerbot"):
        t = mk(tmp_path, LOOKALIKE="yes please")

        async def go():
            await t.h.start()
            await add(t, "a", enc(art()))
            await add(t, "b", enc(art(), "WEBP", quality=55))

        run(go())
    assert len(rows(t)) == 2 and any("LOOKALIKE" in r.getMessage() for r in caplog.records)


def test_removed_lookalike_is_blocked_and_steal_overrides(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "seed", enc(art(colour=(200, 40, 60))))
        await add(t, "a", enc(art()))
        await t.h.remove_row(t.store.sticker_for_uid("a")["id"], by="owner", reason="manual")
        m = await add(t, "b", enc(art(), "WEBP", quality=55))                # a look-alike of the removed one
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("c"))))
        t.fake.files["Fc"] = enc(art(), "WEBP", quality=70)
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("c"))))
        await t.drain()
        return m

    m = run(go())
    assert reacts_for(t, m)[-1] == "🙈" and not t.store.is_seen("b")
    assert t.store.sticker_for_uid("c")["status"] == "active"                # /steal overrode the block
    assert "removed earlier" in [e for e in log(t) if e["verdict"] == "blocked"][0]["detail"]


def test_blocked_wins_over_same(tmp_path):
    """An active copy exists AND a removed copy exists: the removal decides."""
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "seed", enc(art(colour=(200, 40, 60))))
        await add(t, "a", enc(art()))
        await t.h.remove_row(t.store.sticker_for_uid("a")["id"])
        t.fake.files["Fb"] = enc(art(), "WEBP", quality=70)
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("b"))))   # active twin
        await t.drain()
        m = await add(t, "d", enc(art(), "WEBP", quality=50))
        return m

    m = run(go())
    assert t.store.sticker_for_uid("b")["status"] == "active"
    assert reacts_for(t, m)[-1] == "🙈"
    assert [e["verdict"] for e in log(t)][-1] == "blocked"


def test_steal_of_a_live_lookalike_adds_it_and_links(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        t.fake.files["Fb"] = enc(art(), "WEBP", quality=60)
        await t.send(t.msg(user=FRIEND, text="/steal", reply=t.msg(user=RANDO, **t.sticker("b"))))
        await t.drain()

    run(go())
    r = rows(t)
    assert [x["source_uid"] for x in r] == ["a", "b"] and r[1]["similar_to"] == 1


def test_tgs_exact_and_canonical_only(tmp_path):
    def tgs(doc, level=9):
        return gzip.compress(json.dumps(doc).encode(), compresslevel=level)

    base = {"v": "5.5.2", "nm": "x", "layers": [{"nm": "l", "ks": {"o": {"k": 100}}}]}
    renamed = {"nm": "other", "layers": [{"ks": {"o": {"k": 100}}, "nm": "m"}], "v": "5.9"}
    changed = {"v": "5.5.2", "layers": [{"nm": "l", "ks": {"o": {"k": 20}}}]}
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", tgs(base), animated=True)
        m1 = await add(t, "b", tgs(renamed, 1), animated=True)
        await add(t, "c", tgs(changed), animated=True)
        return m1

    m1 = run(go())
    assert [r["source_uid"] for r in rows(t)] == ["a", "c"]
    assert reacts_for(t, m1)[-1] == SKIP and "same drawing" in log(t)[0]["detail"]

    t2 = mk(tmp_path / "flag", LOOKALIKE="flag")

    async def go2():
        await t2.h.start()
        await add(t2, "a", tgs(base), animated=True)
        await add(t2, "b", tgs(renamed, 1), animated=True)

    (tmp_path / "flag").mkdir(exist_ok=True)
    run(go2())
    assert len(rows(t2)) == 2 and rows(t2)[1]["similar_to"] == 1            # flag: canonical match is only linked


def test_video_is_flag_only_even_in_auto(tmp_path):
    a, b = make_webm(tmp_path), make_webm(tmp_path, crf=40)
    if a is None:
        import pytest
        pytest.skip("no ffmpeg/libvpx-vp9 here")
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", a, video=True)
        await add(t, "b", b, video=True)

    run(go())
    r = rows(t)
    assert [x["source_uid"] for x in r] == ["a", "b"] and r[1]["similar_to"] == 1
    assert [e["verdict"] for e in log(t)] == ["similar"] and "video" in log(t)[0]["detail"]


def test_media_photo_is_checked_but_phone_video_is_not(tmp_path):
    t = mk(tmp_path)
    t.fake.files["PH1"] = enc(art(), "PNG")

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        t.fake.files["PH_x"] = enc(art(), "PNG")
        # a DM photo of the same picture (the media path: identify runs on the original photo)
        m = await t.send(t.msg(user=OWNER, chat=OWNER, **hp.photo("PH_x", "phx")))
        await t.drain()
        return m

    run(go())
    assert [r["source_uid"] for r in rows(t)] == ["a"]


def test_backprocessing_of_rows_archived_before_the_feature(tmp_path):
    first = mk(tmp_path, features=())            # an older version: no look-alike feature, rows get archived

    async def go1():
        await first.h.start()
        await add(first, "a", enc(art()))
        await add(first, "z", enc(art("open", colour=(1, 100, 200))))

    run(go1())
    first.store.db.close()
    t = H(tmp_path, features=("lookalike",))

    async def go():
        await t.h.start()
        assert t.store.db.execute("SELECT COUNT(*) FROM lookalike_done").fetchone()[0] == 0
        await t.app.hooks.fire("startup")
        await t.bg()
        await t.bg()
        n = t.store.db.execute("SELECT COUNT(*) FROM lookalike_done WHERE state='ok'").fetchone()[0]
        t.fake.files["Fb"] = enc(art(), "WEBP", quality=55)
        m = await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.drain()
        return n, m

    n, m = run(go())
    assert n == 2
    assert reacts_for(t, m)[-1] == SKIP and t.store.sticker_for_uid("b")["id"] == 1


def test_backprocessing_marks_unreadable_files_and_does_not_loop(tmp_path):
    first = mk(tmp_path, features=())

    async def go1():
        await first.h.start()
        await add(first, "a", b"this is not an image")

    run(go1())
    first.store.db.close()
    t = H(tmp_path, features=("lookalike",))

    async def go():
        await t.h.start()
        await t.app.hooks.fire("startup")
        await t.bg()
        await t.app.run_task_once("lookalike-scan")
        assert t.store.queue_size() + t.store.bulk_size() == 0              # not queued again

    run(go())
    assert t.store.db.execute("SELECT state FROM lookalike_done").fetchone()[0] == "bad"


def test_corrupt_oversized_and_blank_files_are_added_unchecked(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "junk", b"\x00\x01garbage")
        await add(t, "blank", enc(Image.new("RGBA", (64, 64), (0, 0, 0, 0)), "PNG"))
        await add(t, "ok", enc(art()))

    run(go())
    assert len(rows(t)) == 3 and log(t) == []


def test_a_crashing_check_never_blocks_an_add(tmp_path, monkeypatch, caplog):
    import stickerbot.features.lookalike as lk
    t = mk(tmp_path)
    monkeypatch.setattr(lk.lh, "compare", lambda *a, **k: 1 / 0)

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        await add(t, "b", enc(art(), "WEBP", quality=55))

    with caplog.at_level(logging.ERROR, logger="stickerbot"):
        run(go())
    assert len(rows(t)) == 2                                                   # fail open


def test_lookalikes_command_is_owner_only_and_lists_numbers(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        await add(t, "b", enc(art(), "WEBP", quality=55))
        before = len(t.bot.texts())
        for who in (RANDO, FRIEND):                                           # member, trusted: both refused
            await t.send(t.msg(user=who, text="/lookalikes"))
        after = len(t.bot.texts())
        await t.send(t.msg(user=OWNER, text="/lookalikes"))
        return before, after

    before, after = run(go())
    assert before == after
    out = t.bot.texts()[-1]
    assert "look-alike: auto" in out and "same #1" in out and "block=" in out and "dhash=" in out


def test_status_line_and_log_is_capped(tmp_path):
    t = mk(tmp_path, LOOKALIKE_LOG_KEEP="100")

    async def go():
        await t.h.start()
        await add(t, "a", enc(art()))
        for i in range(105):
            t.store.db.execute("INSERT INTO lookalike_log(ts,mode,verdict) VALUES(?,?,?)", (1, "auto", "none"))
        await add(t, "b", enc(art(), "WEBP", quality=55))

    run(go())
    assert t.store.db.execute("SELECT COUNT(*) FROM lookalike_log").fetchone()[0] <= 101
    assert any(line.startswith("look-alike: auto") for line in t.app.status_lines())


def test_fallback_when_telegram_alters_the_picture_more_than_expected(tmp_path):
    """Live check, outcome 'Telegram re-encodes hard': the copy fails the pixel check and is only linked."""
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        await add(t, "a", enc(art("smile")))
        await add(t, "b", enc(art("smile").resize((100, 100)).resize((512, 512)).point(lambda v: v ^ 0x30)))

    run(go())
    assert len(rows(t)) == 2                       # never a wrong skip: a heavily changed copy is added


def test_fallback_when_telegram_keeps_the_bytes(tmp_path):
    """Live check, outcome 'bytes kept': identical files under another uid are caught as exact copies."""
    t = mk(tmp_path)
    data = enc(art())

    async def go():
        await t.h.start()
        await add(t, "a", data)
        await add(t, "b", data)

    run(go())
    assert [r["source_uid"] for r in rows(t)] == ["a"]


def test_backprocessing_rows_with_missing_files_back_off_and_do_not_starve_the_rest(tmp_path):
    first = mk(tmp_path, features=())

    async def go1():
        await first.h.start()
        for u in ("a", "b", "c"):
            await add(first, u, enc(art("open", colour=(ord(u), 90, 40))))
        await add(first, "z", enc(art(colour=(1, 100, 200))))

    run(go1())
    first.store.db.close()
    t = H(tmp_path, features=("lookalike",), environ={"LOOKALIKE_BACKFILL": "2"})
    gone = t.store.db.execute("SELECT id, archive FROM stickers WHERE id<=3 ORDER BY id").fetchall()
    for r in gone:
        (t.h.archive.root / r["archive"]).unlink()

    def state(i):
        r = t.store.db.execute("SELECT state FROM lookalike_done WHERE sticker_id=?", (i,)).fetchone()
        return r and r[0]

    async def go():
        await t.h.start()
        for _ in range(3):
            await t.app.run_task_once("lookalike-scan")
            for _ in range(4):
                await t.bg()
        assert [state(i) for i in (1, 2, 3)] == ["missing"] * 3
        assert state(4) == "ok"                                   # not starved by the three misses
        assert t.store.queue_size() + t.store.bulk_size() == 0
        await t.app.run_task_once("lookalike-scan")
        assert t.store.queue_size() + t.store.bulk_size() == 0     # backed off, not re-enqueued
        t.clock.advance(86400 + 1)
        await t.app.run_task_once("lookalike-scan")
        assert t.store.queue_size() + t.store.bulk_size() == 2     # retried after the back-off

    run(go())
