"""/export, driven through the real dispatcher: roles, routing, content, splitting, failures, abuse."""
import asyncio
import hashlib
import json
import zipfile

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramBadRequest

import helpers as hp
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run, webp_bytes
from fakebot import flood
from stickerbot.features import export as ex
from stickerbot.features.export import plan
from stickerbot.engine import BULK
import support_export as se

PACK = "stickies_1_by_hooverbot"
net = lambda: TelegramNetworkError(se.M, "network down")  # noqa: E731


def mk(tmp_path, env=None, **cfg):
    t = H(tmp_path, features=("export",), environ=dict(env or {}), **cfg)
    se.install(t)
    return t


def docs_to(t, user):
    return [d for d in t.bot.docs if d["chat_id"] == user]


async def export(t, user=FRIEND, text="/export", chat=None):
    m = t.msg(user=user, chat=GROUP if chat is None else chat, text=text)
    await t.send(m)
    return m


def reacts_on(t, m):
    return [e for (c, i, e) in t.fake.reactions if i == m["message_id"]]


def export_jobs(t):
    return t.store.db.execute("SELECT * FROM jobs WHERE op='export'").fetchall()


def dm_texts(t, user):
    return [x for c, x in t.fake.messages if c == user]


def group_texts(t):
    return [x for c, x in t.fake.messages if c == GROUP]


async def start(t, n=3, **kw):
    await t.h.start()
    return await se.seed(t, n, **kw)


# ----------------------------------------------------------------------------- roles and routing
def test_member_and_stranger_are_ignored_and_every_lower_role_is_denied(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)                                               # RANDO is now a member
        before = len(t.fake.messages)
        for who, chat in ((RANDO, GROUP), (RANDO, RANDO), (OTHER, OTHER), (OTHER, GROUP)):
            m = await export(t, who, "/export", chat)
            assert reacts_on(t, m) == []
        await export(t, RANDO, "/export all")
        await t.drain(advance=True)
        assert not export_jobs(t) and not t.bot.attempts and len(t.fake.messages) == before

    run(go())


def test_all_is_owner_only(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        m = await export(t, FRIEND, "/export ALL")
        assert dm_texts(t, FRIEND) == [plan.T_ALL_OWNER] and not export_jobs(t) and reacts_on(t, m) == []
        m = await export(t, OWNER, "/export all")
        assert len(export_jobs(t)) == 1 and reacts_on(t, m) == ["👀"]
        await t.drain(advance=True)
        assert [d["name"] for d in docs_to(t, OWNER)] == ["stickies_all.zip"]

    run(go())


def test_group_command_reacts_and_zip_goes_silently_to_the_requester_dm(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 3)
        n_group = len(group_texts(t))
        m = await export(t, FRIEND, "/export")
        assert reacts_on(t, m) == ["👀"]
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👍"]
        assert len(group_texts(t)) == n_group                           # nothing but reactions in the group
        [d] = t.bot.docs
        assert d["chat_id"] == FRIEND and d["silent"] is True and d["name"] == f"{PACK}.zip"
        assert d["caption"] == "Stickies 1: 3 files."
        assert not export_jobs(t)

    run(go())


def test_private_chat_by_a_trusted_user(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        m = await export(t, FRIEND, "/export 1", chat=FRIEND)
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👍"] and len(docs_to(t, FRIEND)) == 1

    run(go())


def test_argument_forms_resolve_newest_number_name_link(tmp_path):
    t = mk(tmp_path, pack_limit=2)

    async def go():
        await start(t, 5)                                               # packs 1, 2, 3 (2 + 2 + 1)
        for text, pack_ in (("/export", "stickies_3_by_hooverbot"), ("/export 2", "stickies_2_by_hooverbot"),
                            ("/export stickies_1_by_hooverbot", "stickies_1_by_hooverbot"),
                            ("/export STICKIES_1_BY_HOOVERBOT", "stickies_1_by_hooverbot"),
                            ("/export https://t.me/addstickers/stickies_2_by_hooverbot", "stickies_2_by_hooverbot"),
                            ("/export t.me/addstickers/stickies_3_by_hooverbot", "stickies_3_by_hooverbot")):
            n = len(t.bot.docs)
            await export(t, FRIEND, text)
            await t.drain(advance=True)
            assert [d["name"] for d in t.bot.docs[n:]] == [f"{pack_}.zip"], text

    run(go())


def test_bad_argument_unknown_pack_and_empty_pack_explain_without_job(tmp_path):
    t = mk(tmp_path)

    async def go():
        await t.h.start()
        m = await export(t, FRIEND, "/export")                          # no pack yet
        assert dm_texts(t, FRIEND) == [plan.T_NO_PACKS] and reacts_on(t, m) == []
        ids = await se.seed(t, 2)
        for text, want in (("/export a b", plan.T_USAGE), ("/export ../x", plan.T_USAGE),
                           ("/export 7", plan.T_NO_SUCH_PACK), ("/export nopack", plan.T_NO_SUCH_PACK)):
            m = await export(t, FRIEND, text)
            assert dm_texts(t, FRIEND)[-1] == want and reacts_on(t, m) == [], text
        for i in ids:
            t.store.update_sticker(i, status="removed")
        await export(t, FRIEND, "/export 1")
        assert dm_texts(t, FRIEND)[-1] == plan.T_EMPTY
        assert not export_jobs(t) and not t.bot.attempts

    run(go())


def test_second_request_while_one_is_live_is_refused(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        await export(t, FRIEND, "/export")
        await export(t, FRIEND, "/export")
        assert dm_texts(t, FRIEND) == [plan.T_BUSY] and len(export_jobs(t)) == 1
        await export(t, OWNER, "/export")                                # another user is accepted
        assert len(export_jobs(t)) == 2
        await t.drain(advance=True)
        assert len(docs_to(t, FRIEND)) == 1 and len(docs_to(t, OWNER)) == 1
        await export(t, FRIEND, "/export")                               # and a finished one may be repeated
        await t.drain(advance=True)
        assert len(docs_to(t, FRIEND)) == 2

    run(go())


def test_owner_exports_in_private_when_no_group_is_bound(tmp_path):
    t = mk(tmp_path, group=None)

    async def go():
        await t.h.start()
        t.fake.files["Fo1"] = webp_bytes("blue")
        await t.send(t.msg(user=OWNER, chat=OWNER, **t.sticker("o1")))
        await t.drain()
        await export(t, OWNER, "/export", chat=OWNER)
        await t.drain(advance=True)
        assert len(docs_to(t, OWNER)) == 1

    run(go())


def test_usage_hint_falls_back_to_a_group_note_that_disappears(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 1)
        t.fake.dm_closed.add(FRIEND)
        m = await export(t, FRIEND, "/export a b")
        notes = [(k, v) for k, v in t.fake.live_messages(GROUP) if v["text"] == plan.T_USAGE]
        assert len(notes) == 1
        t.clock.advance(61)
        await t.app.sweep_autodelete()
        assert not [1 for k, v in t.fake.live_messages(GROUP) if v["text"] == plan.T_USAGE]

    run(go())


def test_feature_can_be_disabled(tmp_path):
    t = H(tmp_path, features=("export",), features_disabled={"export"})
    assert "export" not in t.app.commands


# ----------------------------------------------------------------------------- content
def test_zip_holds_archive_files_in_pack_order_with_a_manifest(tmp_path):
    t = mk(tmp_path)

    async def go():
        ids = await start(t, 3)
        t.store.update_sticker(ids[1], tags="cat,joy", caption="hi")
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        return ids

    ids = run(go())
    names, man, zf = se.unzip(t.bot.docs[0]["data"])
    assert names == [f"{PACK}/00{i + 1}_{sid}.webp" for i, sid in enumerate(ids)] + ["manifest.json"]
    for info in zf.infolist()[:-1]:
        assert info.compress_type == zipfile.ZIP_STORED
    assert zf.getinfo("manifest.json").compress_type == zipfile.ZIP_DEFLATED
    assert man["format"] == "stickerbot-export/1" and man["scope"] == "pack" and man["part"] == 1 and man["last"] is True
    assert man["label"] == PACK and man["packs"] == [{"name": PACK, "title": "Stickies 1", "index": 1}]
    assert man["not_archived"] == []
    for s, sid in zip(man["stickers"], ids):
        row = t.store.db.execute("SELECT * FROM stickers WHERE id=?", (sid,)).fetchone()
        assert set(s) == {"id", "pack", "pos", "file", "not_archived", "format", "emoji", "tags", "set_name",
                          "set_title", "added_at", "added_by", "caption", "origin", "sha256", "size", "dup_of",
                          "missing_in_pack"}
        assert hashlib.sha256(zf.read(s["file"])).hexdigest() == s["sha256"] == row["sha256"]
        assert s["size"] == len(zf.read(s["file"])) and s["emoji"] == ["😂"] and s["origin"] == "hoover"
        assert s["added_by"] == "u" and isinstance(s["added_at"], str) and s["format"] == "static"
    assert man["stickers"][1]["tags"] == ["cat", "joy"] and man["stickers"][1]["caption"] == "hi"
    assert all(s["added_by"] == "u" for s in man["stickers"]) and "adder" not in json.dumps(man)   # names, never ids


def test_unarchived_stickers_are_listed_and_never_waited_for(tmp_path):
    t = mk(tmp_path)

    async def go():
        ids = await start(t, 4)
        se.unarchive(t, ids[0], backfill="pending")
        se.unarchive(t, ids[1], backfill="failed")
        (tmp_path / "archive" / t.store.db.execute("SELECT archive FROM stickers WHERE id=?", (ids[2],)).fetchone()[0]).unlink()
        for i in ids:
            t.store.enqueue({"sticker_id": i}, priority=BULK, dedup=f"backfill:{i}", op="backfill")
        before = t.store.db.execute("SELECT id, priority FROM jobs WHERE op='backfill' ORDER BY id").fetchall()
        await export(t, FRIEND, "/export")
        await t.drain()                                                  # no clock advance: backfill stays paced
        after = t.store.db.execute("SELECT id, priority FROM jobs WHERE op='backfill' ORDER BY id").fetchall()
        assert {tuple(r) for r in after} <= {tuple(r) for r in before} and all(r[1] == BULK for r in after)
        return ids

    ids = run(go())
    [d] = t.bot.docs
    names, man, zf = se.unzip(d["data"])
    assert len(names) == 2                                               # one sticker + manifest
    assert [(x["id"], x["why"]) for x in man["not_archived"]] == [(ids[0], "pending"), (ids[1], "failed"),
                                                                  (ids[2], "missing-file")]
    assert man["stickers"][0]["file"] is None and man["stickers"][0]["size"] is None
    assert d["caption"] == ("Stickies 1: 1 files. 3 stickers are not in the archive yet and are left out; "
                            "manifest.json lists them.")


def test_removed_stickers_are_never_exported_not_even_for_the_owner(tmp_path):
    t = mk(tmp_path)

    async def go():
        ids = await start(t, 3)
        t.store.update_sticker(ids[1], status="removed", removed_at=5.0)
        await export(t, OWNER, "/export")
        await t.drain(advance=True)
        return ids

    ids = run(go())
    names, man, zf = se.unzip(t.bot.docs[0]["data"])
    assert [s["id"] for s in man["stickers"]] == [ids[0], ids[2]] and len(names) == 3
    assert not any(n.endswith(f"_{ids[1]}.webp") for n in names)


def test_dup_and_missing_rows_carry_their_markers(tmp_path):
    t = mk(tmp_path)

    async def go():
        ids = await start(t, 3)
        t.store.update_sticker(ids[1], dup_of=ids[0])
        t.store.update_sticker(ids[2], missing_since=77.0)
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        return ids

    ids = run(go())
    man = se.unzip(t.bot.docs[0]["data"])[1]
    assert [(s["dup_of"], s["missing_in_pack"]) for s in man["stickers"]] == [(None, False), (ids[0], False), (None, True)]


def test_a_photo_turned_sticker_exports_the_final_sticker_never_the_source(tmp_path):
    import io
    from PIL import Image
    t = mk(tmp_path)
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(buf, "JPEG")
    t.fake.files["PH1"] = buf.getvalue()

    async def go():
        await t.h.start()
        await t.send(t.msg(user=FRIEND, chat=FRIEND, photo=[{"file_id": "PH1", "file_unique_id": "ph1",
                                                             "width": 800, "height": 600}]))
        await t.drain()
        await export(t, FRIEND, "/export", chat=FRIEND)
        await t.drain(advance=True)

    run(go())
    row = t.store.db.execute("SELECT * FROM stickers").fetchone()
    names, man, zf = se.unzip(t.bot.docs[0]["data"])
    assert len(names) == 2 and not any("source" in n for n in names)
    assert hashlib.sha256(zf.read(names[0])).hexdigest() == row["sha256"] != hashlib.sha256(buf.getvalue()).hexdigest()


def test_nothing_archived_sends_no_document(tmp_path):
    t = mk(tmp_path)

    async def go():
        ids = await start(t, 2)
        for i in ids:
            se.unarchive(t, i)
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    assert not t.bot.attempts
    assert dm_texts(t, FRIEND) == ["Nothing to send yet: none of the 2 stickers is in the archive. "
                                   "Old packs are still being indexed; try again later."]


def test_crafted_archive_path_is_listed_missing_and_never_read(tmp_path):
    t = mk(tmp_path)
    (tmp_path / "secret.webp").write_bytes(b"RIFFxxxxWEBPsecret")

    async def go():
        ids = await start(t, 2)
        t.store.update_sticker(ids[0], archive="../secret.webp")
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        return ids

    ids = run(go())
    names, man, zf = se.unzip(t.bot.docs[0]["data"])
    assert len(names) == 2 and man["not_archived"][0]["why"] == "missing-file" and man["not_archived"][0]["id"] == ids[0]
    assert b"secret" not in b"".join(zf.read(n) for n in names)


def test_export_makes_no_sticker_set_call_and_no_download(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 3)
        n = len(t.bot.sent)
        await export(t, OWNER, "/export all")
        await t.drain(advance=True)
        return {name for name, _ in t.bot.sent[n:]}

    used = run(go())
    assert used <= {"SetMessageReaction", "SendDocument", "SendMessage"}, used


def test_caption_escapes_the_pack_title(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 1)
        t.store.db.execute("UPDATE packs SET title=?", ("A <b> & Co",))
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert t.bot.docs[0]["caption"] == "A &lt;b&gt; &amp; Co: 1 files."


# ----------------------------------------------------------------------------- splitting and limits
PART = {"EXPORT_PART_MB": "0.1"}        # 104,857 bytes


def test_splits_into_parts_one_part_per_run(tmp_path):
    t = mk(tmp_path, PART, pack_limit=120)

    async def go():
        ids = await start(t, 5, kb=40)
        await export(t, FRIEND, "/export")
        counts = []
        for _ in range(200):
            n = len(t.bot.attempts)
            if not await t.h.run_once():
                row = t.store.db.execute("SELECT MIN(not_before) m FROM jobs").fetchone()["m"]
                if row is None:
                    break
                t.clock.t = max(t.clock.t, row) + 0.01
                continue
            counts.append(len(t.bot.attempts) - n)
        assert max(counts) == 1                                          # at most one SendDocument per worker run
        return ids

    ids = run(go())
    assert [d["name"] for d in t.bot.docs] == [f"{PACK}.part0{i}.zip" for i in (1, 2, 3)]
    seen = []
    for k, d in enumerate(t.bot.docs, 1):
        names, man, zf = se.unzip(d["data"])
        assert man["part"] == k and man["last"] is (k == 3) and zf.testzip() is None
        seen += [s["id"] for s in man["stickers"]]
        assert len(d["data"]) < 104_857
    assert seen == ids
    assert t.bot.docs[0]["caption"] == "Stickies 1, part 1 of 3: 2 files."
    assert t.bot.docs[2]["caption"] == "Stickies 1, part 3 of 3: 1 files. Last part; 5 files in 3 parts."


def test_all_spans_packs_in_index_order(tmp_path):
    t = mk(tmp_path, pack_limit=3)

    async def go():
        await start(t, 7)
        await export(t, OWNER, "/export all")
        await t.drain(advance=True)

    run(go())
    [d] = t.bot.docs
    names, man, zf = se.unzip(d["data"])
    assert d["name"] == "stickies_all.zip"
    assert man["scope"] == "all" and d["caption"] == "All packs: 7 files."
    assert [p["name"] for p in man["packs"]] == [f"stickies_{i}_by_hooverbot" for i in (1, 2, 3)]
    assert [n.split("/")[0] for n in names[:-1]] == ["stickies_1_by_hooverbot"] * 3 + ["stickies_2_by_hooverbot"] * 3 + ["stickies_3_by_hooverbot"]


def test_all_crosses_pack_boundaries_in_parts(tmp_path):
    t = mk(tmp_path, PART, pack_limit=3)

    async def go():
        ids = await start(t, 7, kb=40)
        await export(t, OWNER, "/export all")
        await t.drain(advance=True)
        return ids

    ids = run(go())
    got = []
    for d in t.bot.docs:
        man = se.unzip(d["data"])[1]
        got += [s["id"] for s in man["stickers"]]
        assert {s["pack"] for s in man["stickers"]} == {p["name"] for p in man["packs"]}
    assert got == ids and len(t.bot.docs) == 4 and t.bot.docs[0]["name"] == "stickies_all.part01.zip"


def test_plan_over_max_parts_is_refused_before_any_send(tmp_path):
    t = mk(tmp_path, {**PART, "EXPORT_MAX_PARTS": "1"})

    async def go():
        await start(t, 5, kb=40)
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    assert not t.bot.attempts
    assert dm_texts(t, FRIEND) == ["That export needs 3 files of up to 0 MB; the limit is 1 files. "
                                   "Export single packs with /export and a pack number."]


def test_pause_between_parts_and_interactive_jobs_run_in_between(tmp_path):
    t = mk(tmp_path, PART)

    async def go():
        await start(t, 3, kb=40)
        await export(t, FRIEND, "/export")
        await t.drain()                                                  # plan, then part 1; part 2 not yet due
        assert len(t.bot.docs) == 1
        t.fake.files["Fnew"] = webp_bytes("green")
        await t.send(t.msg(user=RANDO, chat=GROUP, **t.sticker("new")))
        await t.drain()
        assert t.store.is_seen("new") and len(t.bot.docs) == 1           # the add ran; the export still waits
        t.clock.advance(3.1)
        await t.drain()
        assert len(t.bot.docs) == 2

    run(go())


def test_part_file_and_work_dir_are_gone_after_the_job(tmp_path):
    t = mk(tmp_path, PART)

    async def go():
        await start(t, 5, kb=40)
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert all(l == ["part.zip"] for l in t.bot.workdir_listing) and len(t.bot.docs) == 3
    assert not list((tmp_path / "work").glob("export-*"))


def test_built_file_over_the_hard_maximum_is_never_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(plan, "HARD_MAX_BYTES", 120_000)
    t = mk(tmp_path, {"EXPORT_PART_MB": "0.3"})

    async def go():
        await start(t, 5, kb=40)
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert t.bot.attempts and all(len(d["data"]) <= 120_000 for d in t.bot.attempts)
    assert len(t.bot.docs) == 5


# ----------------------------------------------------------------------------- failures and abuse
def test_dm_closed_gives_a_group_note_for_60s_and_a_thumbs_down(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.fake.dm_closed.add(FRIEND)
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]
        assert len(t.bot.attempts) == 1 and not t.bot.docs
        notes = [v for k, v in t.fake.live_messages(GROUP) if "press Start" in v["text"]]
        assert len(notes) == 1 and "@hooverbot" in notes[0]["text"]
        assert not export_jobs(t)
        t.clock.advance(61)
        await t.app.sweep_autodelete()
        assert not [v for k, v in t.fake.live_messages(GROUP) if "press Start" in v["text"]]

    run(go())


def test_flood_wait_then_one_marked_resend(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.bot.faults = [("before", flood(30))]
        await export(t, FRIEND, "/export")
        await t.drain()
        assert not t.bot.docs
        t0 = t.clock.now()
        await t.drain(advance=True)
        assert t.clock.now() - t0 >= 30

    run(go())
    [d] = t.bot.docs
    assert d["caption"].endswith("Sent again: the earlier try got no answer, so you may have this part twice.")


def test_a_429_that_delivered_gives_one_marked_duplicate(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.bot.faults = [("after", flood(5))]
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert len(t.bot.docs) == 2 and "Sent again" not in t.bot.docs[0]["caption"] and "Sent again" in t.bot.docs[1]["caption"]


def test_lost_reply_is_resent_once_and_marked(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.bot.faults = [("after", net())]
        await export(t, FRIEND, "/export")
        await t.drain()
        assert len(t.bot.docs) == 1
        t.clock.advance(14)
        await t.drain()
        assert len(t.bot.docs) == 1                                      # the retry waits 15 s
        t.clock.advance(1.5)
        await t.drain()

    run(go())
    assert len(t.bot.docs) == 2 and "Sent again" in t.bot.docs[1]["caption"] and not export_jobs(t)


def test_refused_send_without_answer_is_resent(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.bot.faults = [("before", net())]
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert len(t.bot.docs) == 1 and len(t.bot.attempts) == 2


def test_unanswered_sends_halve_the_part_then_the_bounds_end_the_job(tmp_path):
    t = mk(tmp_path, PART)

    async def go():
        await start(t, 5, kb=40)
        t.bot.faults = [("before", net())] * 20
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    sizes = [len(a["data"]) for a in t.bot.attempts]
    assert len(sizes) == plan.MAX_SENDS and not t.bot.docs
    assert sizes[0] == sizes[1] and sizes[2] == sizes[3] <= sizes[1] and not export_jobs(t)
    assert dm_texts(t, FRIEND) == ["I could not confirm that part 1 arrived. 0 parts were sent before it. "
                                   "Send /export again later."]


@pytest.mark.parametrize("mode", ["413json", "400"])
def test_too_large_answers_halve_at_once_and_alert_once(tmp_path, mode):
    t = mk(tmp_path, PART)

    async def go():
        await start(t, 3, kb=40)
        t.bot.limit = (60_000, mode)
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert len(t.bot.docs) == 3 and all(len(d["data"]) <= 60_000 for d in t.bot.docs)
    alerts = [x for c, x in t.fake.messages if c == OWNER and "too large" in x]
    assert len(alerts) == 1 and "EXPORT_PART_MB" in alerts[0]


def test_non_json_413_halves_after_two_unanswered_sends(tmp_path):
    t = mk(tmp_path, PART)

    async def go():
        await start(t, 3, kb=40)
        t.bot.limit = (60_000, "413html")
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert len(t.bot.docs) == 3 and len(t.bot.attempts) == 5            # 2 refused, then the rest fit


def test_too_large_after_all_halvings_fails_with_text(tmp_path):
    t = mk(tmp_path, PART)

    async def go():
        await start(t, 2, kb=40)
        t.bot.limit = (1_000, "413json")
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    assert not t.bot.docs and dm_texts(t, FRIEND) == ["Telegram refused the zip as too large. 0 parts were sent before that."]


def test_crash_after_a_send_resumes_and_loses_no_part(tmp_path):
    t = mk(tmp_path, PART)

    async def go():
        ids = await start(t, 5, kb=40)
        await export(t, FRIEND, "/export")
        await t.drain()                                                  # plan + part 1
        t.bot.faults = [("after", asyncio.CancelledError())]
        t.clock.advance(3.1)
        with pytest.raises(asyncio.CancelledError):
            await t.drain()                                              # part 2 delivered, process "dies"
        return ids

    ids = run(go())
    assert len(t.bot.docs) == 2
    t2 = mk(tmp_path, PART)
    t2.clock.t = t.clock.t
    t2.fake.dm_closed = set()

    async def go2():
        await t2.drain(advance=True)

    run(go2())
    docs = t.bot.docs + t2.bot.docs
    assert [d["name"] for d in docs] == [f"{PACK}.part0{i}.zip" for i in (1, 2, 2, 3)]
    assert "Sent again" in docs[2]["caption"] and "Sent again" not in docs[1]["caption"]
    got = []
    for d in docs:
        got += [s["id"] for s in se.unzip(d["data"])[1]["stickers"]]
    assert set(got) == set(ids) and not export_jobs(t2)


def test_crash_before_the_answer_of_the_first_part_resends_it(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        await export(t, FRIEND, "/export")
        t.bot.faults = [("before", asyncio.CancelledError())]
        with pytest.raises(asyncio.CancelledError):
            await t.drain()
            await t.drain()

    run(go())
    t2 = mk(tmp_path)
    t2.clock.t = t.clock.t

    async def go2():
        await t2.drain(advance=True)

    run(go2())
    assert len(t2.bot.docs) == 1 and "Sent again" in t2.bot.docs[0]["caption"]


def test_a_hanging_upload_counts_as_no_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(ex, "BACKSTOP_SECONDS", 0.05)
    t = mk(tmp_path, {"EXPORT_SEND_TIMEOUT": "0.01"})

    async def go():
        await start(t, 2)
        await export(t, FRIEND, "/export")
        t.bot.hang = True
        await t.drain()
        t.bot.hang = False
        await t.drain(advance=True)

    run(go())
    assert len(t.bot.docs) == 1 and "Sent again" in t.bot.docs[0]["caption"]


def test_a_bug_in_the_op_tells_the_requester_once(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug with secret detail")
    monkeypatch.setattr(ex.zipper, "build", boom)
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    assert dm_texts(t, FRIEND) == ["The export failed (internal)."] and not export_jobs(t)
    assert not list((tmp_path / "work").glob("export-*"))


def test_request_timeout_is_passed_to_the_upload(tmp_path):
    t = mk(tmp_path, {"EXPORT_SEND_TIMEOUT": "123"})

    async def go():
        await start(t, 1)
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert t.bot.docs[0]["timeout"] == 123.0


def test_pack_deleted_before_the_job_runs(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        m = await export(t, FRIEND, "/export")
        t.store.db.execute("DELETE FROM packs")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    assert dm_texts(t, FRIEND) == ["That pack no longer exists."] and not t.bot.attempts


def test_a_refusal_that_is_not_about_size_or_closed_dm_stops_the_export(tmp_path):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.bot.faults = [("before", TelegramBadRequest(se.M, "Bad Request: wrong file"))]
        await export(t, FRIEND, "/export")
        await t.drain(advance=True)

    run(go())
    assert len(t.bot.attempts) == 1 and dm_texts(t, FRIEND) == ["Telegram refused the file, so the export stopped."]


def test_startup_removes_work_dirs_of_jobs_that_no_longer_exist(tmp_path):
    t = mk(tmp_path)
    (tmp_path / "work" / "export-999").mkdir(parents=True)
    (tmp_path / "work" / "export-999" / "part.zip").write_bytes(b"x")

    async def go():
        await t.h.start()
        await t.h.hooks.fire("startup")

    run(go())
    assert not (tmp_path / "work" / "export-999").exists()


@pytest.mark.parametrize("text", ["Bad Request: chat not found", "Bad Request: user not found",
                                  "Bad Request: bot can't initiate conversation with a user"])
def test_closed_dm_shown_as_a_400_is_treated_like_a_403(tmp_path, text):
    t = mk(tmp_path)

    async def go():
        await start(t, 2)
        t.fake.dm_closed.add(FRIEND)                                   # the explanation cannot reach the DM either
        t.bot.faults = [("before", TelegramBadRequest(se.M, text))]
        m = await export(t, FRIEND, "/export")
        await t.drain(advance=True)
        assert reacts_on(t, m) == ["👀", "👎"]

    run(go())
    assert len(t.bot.attempts) == 1 and not t.bot.docs and not export_jobs(t)
    assert len([v for k, v in t.fake.live_messages(GROUP) if "press Start" in v["text"]]) == 1


def test_the_feature_is_found_by_the_loader():
    from stickerbot.features import discover
    assert "export" in discover()
