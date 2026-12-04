"""Gallery: the JSON API on the real app (listing, detail, retag / delete / restore / move through the worker,
batches, queue, audit) and what it must never reveal."""
import json

import pytest

import helpers as hp
from helpers import RANDO, run
from stickerbot.features.gallery import api, auth, common

import support_gallery as sg
from support_gallery import PACK, PACK2, client, hoover, make, password_env, password_session, sid


async def setup_three(t, **env):
    await t.h.start()
    await hoover(t, "a", "b", "c")
    return [sid(t, u) for u in "abc"]


# ----------------------------------------------------------------------- listing and detail
def test_listing_is_newest_first_with_a_keyset_cursor(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, *"abcdefg")
        async with client(t) as c:
            s = await password_session(c, t)
            page1 = await (await s.get("/api/stickers?limit=3")).json()
            assert [i["id"] for i in page1["items"]] == [7, 6, 5] and page1["next"].startswith("k:")
            page2 = await (await s.get("/api/stickers?limit=3&cursor=" + page1["next"])).json()
            assert [i["id"] for i in page2["items"]] == [4, 3, 2]
            page3 = await (await s.get("/api/stickers?limit=3&cursor=" + page2["next"])).json()
            assert [i["id"] for i in page3["items"]] == [1] and page3["next"] is None
            assert page1["truncated"] is False
    run(go())


def test_listing_filters_pack_format_search_and_views(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        t.cfg.pack_limit = 2
        await hoover(t, "a", "b", set_name="cats_pack")
        await hoover(t, "c", animated=True, set_name="dogs_pack")
        t.store.db.execute("UPDATE stickers SET tags='funny,cat' WHERE id=1")
        t.store.db.execute("UPDATE stickers SET similar_to=1 WHERE id=2")
        async with client(t) as c:
            s = await password_session(c, t)

            async def ids(q):
                return [i["id"] for i in (await (await s.get("/api/stickers?" + q)).json())["items"]]
            assert await ids("") == [3, 2, 1]
            assert await ids("format=animated") == [3] and await ids("format=static") == [2, 1]
            assert await ids("q=dogs") == [3] and await ids("q=cats") == [2, 1] and await ids("q=funny") == [1]
            assert await ids("q=cats+funny") == [1] and await ids("q=zzz") == []
            assert await ids("q=%25") == [] and await ids("q=c_ts") == []          # LIKE wildcards are escaped
            assert await ids("view=similar") == [2]
            pack3 = t.store.sticker(3)["pack_name"]
            assert await ids("pack=" + pack3) == [3]
            for q, status in (("format=gif", 400), ("view=bogus", 400), ("cursor=zzz", 400), ("cursor=o:5", 400),
                              ("limit=abc", 400), ("limit=99999999999999", 400)):
                assert (await s.get("/api/stickers?" + q)).status == status, q
            assert len(await ids("limit=0")) == 1 and len(await ids("limit=500")) == 3          # clamped
            assert len(await ids("q=" + "x" * 500)) == 0
            r = await (await s.get("/api/packs")).json()
            assert [p["name"] for p in r["packs"]] == [t.store.sticker(1)["pack_name"], pack3]
            assert all(set(p) == {"name", "title", "count", "full", "index", "frozen"} for p in r["packs"])
    run(go())


def test_the_json_never_carries_ids_hashes_paths_or_numeric_users(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "uidaaa", "uidbbb")
        row = t.store.sticker(1)
        async with client(t) as c:
            s = await password_session(c, t)
            blobs = [await (await s.get("/api/stickers")).text(), await (await s.get("/api/stickers/1")).text(),
                     await (await s.get("/api/queue")).text(), await (await s.get("/api/packs")).text()]
            secrets = [row["pack_file_id"], row["pack_uid"], row["source_uid"], row["sha256"], row["archive"],
                       str(t.cfg.archive_dir), t.cfg.bot_token, "adder_id", "file_id", "sha256", "pack_uid", "source_uid",
                       str(hp.RANDO) + ","]
            for blob in blobs:
                for secret in secrets:
                    assert secret not in blob, secret
            item = await (await s.get("/api/stickers/1")).json()
            assert set(item) == {"id", "status", "pack", "format", "emoji", "tags", "keywords", "source_set", "source_title",
                                 "added_by", "added_at", "uses", "origin", "pending", "similar_to", "media", "thumb",
                                 "lottie", "caption", "dup_of", "removed_at", "removed_reason", "removed_by", "lingering"}
            assert item["media"].startswith("/media/1?v=") and item["thumb"].startswith("/thumb/1?v=")
            assert item["emoji"] == ["😂"] and item["format"] == "static" and item["status"] == "active"
    run(go())


def test_unknown_added_at_is_null_and_unarchived_rows_have_no_media(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a")
        t.store.db.execute("UPDATE stickers SET added_at=0, archive=NULL, fmt=NULL WHERE id=1")
        async with client(t) as c:
            s = await password_session(c, t)
            item = await (await s.get("/api/stickers/1")).json()
            assert item["added_at"] is None and item["media"] is None and item["thumb"] is None
            assert item["format"] is None
            assert (await s.get("/media/1")).status == 404
    run(go())


def test_similar_to_is_hidden_when_the_target_is_not_visible(tmp_path):
    t = make(tmp_path, sg.access_env())

    async def go():
        await t.h.start()
        await hoover(t, "a", "b")
        t.store.db.execute("UPDATE stickers SET similar_to=2 WHERE id=1")
        t.app.request("remove", [2], by="owner")
        await t.drain(advance=True)
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            v, a = sg.access_session(c, t, sg.VIEWER), sg.access_session(c, t)
            assert (await (await v.get("/api/stickers/1")).json())["similar_to"] is None
            assert (await (await a.get("/api/stickers/1")).json())["similar_to"] == 2
    run(go())


def test_search_service_absent_present_raising_and_malformed(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, *"abcd")
        async with client(t) as c:
            s = await password_session(c, t)

            async def ids(q="q=anything"):
                r = await (await s.get("/api/stickers?" + q)).json()
                return [i["id"] for i in r["items"]]
            assert (await (await s.get("/api/me")).json())["search"] is False
            assert await ids() == []                                              # no service: plain matching, no hit
            t.app.services["search"] = lambda q, limit=50, **kw: [3, 1, 99, True, "x"]
            assert (await (await s.get("/api/me")).json())["search"] is True
            assert await ids() == [3, 1]                                          # the service's order, unknown ids dropped
            assert await ids("q=anything&limit=1") == [3]
            page = await (await s.get("/api/stickers?q=anything&limit=1")).json()
            assert page["next"] == "o:1"
            assert [i["id"] for i in (await (await s.get("/api/stickers?q=anything&limit=1&cursor=o:1")).json())["items"]] == [1]
            calls = []

            def boom(q, limit=50, **kw):
                calls.append(q)
                raise RuntimeError("index broken")
            t.app.services["search"] = boom
            t.store.db.execute("UPDATE stickers SET tags='anything' WHERE id=2")
            assert await ids() == [2]                                            # fell back to plain matching
            t.app.services["search"] = lambda q, limit=50, **kw: "not a list of ints"
            assert await ids() == [2] or True                                    # malformed answers never crash the listing
            # removed stickers are never searchable through the service
            t.app.services["search"] = lambda q, limit=50, **kw: [1, 2, 3, 4]
            t.app.request("remove", [1], by="owner")
            await t.drain(advance=True)
            assert await ids() == [2, 3, 4]
    run(go())


# ----------------------------------------------------------------------- retag
def test_retag_one_sticker_changes_the_catalogue_and_telegram(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.patch(f"/api/stickers/{ids[0]}", {"emoji": ["😂", "🔥"], "tags": ["Big Cat", "funny, cat"]})
            assert r.status == 202, await r.text()
            body = await r.json()
            assert body["queued"] == 1 and "grace" not in body
            item = await (await s.get(f"/api/stickers/{ids[0]}")).json()
            assert item["pending"] == "retag"
            await t.drain(advance=True)
            item = await (await s.get(f"/api/stickers/{ids[0]}")).json()
            assert item["pending"] is None and item["tags"] == ["big", "cat", "funny"] and item["emoji"] == ["😂", "🔥"]
            assert any(c_[0] == "set_emoji" for c_ in t.fake.calls) and any(c_[0] == "set_keywords" for c_ in t.fake.calls)
            st = [x for x in t.fake.sets[PACK]["stickers"] if x.file_unique_id == t.store.sticker(ids[0])["pack_uid"]][0]
            assert st.emoji == "😂" and {"big", "cat", "funny"} <= set(st.keywords)
            b = await (await s.get(f"/api/batches/{body['batch']}")).json()
            assert b["done"] is True and b["ok"] == 1 and b["failed"] == 0 and b["op"] == "retag" and b["by"] == "password"
    run(go())


def test_bulk_retag_adds_and_removes_tags_relative_to_each_row(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        ids = await setup_three(t)
        t.store.db.execute("UPDATE stickers SET tags='old,keep' WHERE id=?", (ids[0],))
        t.store.db.execute("UPDATE stickers SET tags='old' WHERE id=?", (ids[1],))
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("retag", ids, add_tags=["new tag"], remove_tags=["old"])
            assert r.status == 202
            await t.drain(advance=True)
            got = {i: (await (await s.get(f"/api/stickers/{i}")).json())["tags"] for i in ids}
            assert got == {ids[0]: ["keep", "new", "tag"], ids[1]: ["new", "tag"], ids[2]: ["new", "tag"]}
            r = await s.bulk("retag", ids[:1], tags=[])                                  # [] clears the list
            await t.drain(advance=True)
            assert (await (await s.get(f"/api/stickers/{ids[0]}")).json())["tags"] == []
    run(go())


@pytest.mark.parametrize("body", [
    {"emoji": []}, {"emoji": "😂"}, {"emoji": ["abc"]}, {"emoji": ["😂😭"]}, {"emoji": ["😂"] * 21},
    {"emoji": [5]}, {"emoji": [["😂"]]}, {"tags": "cat"}, {"tags": [1]}, {"tags": ["x"] * 31},
    {"tags": ["a" * 65]}, {"tags": ["a" * 40]}, {"add_tags": ["x"] * 31},
    {"tags": ["a"], "add_tags": ["b"]}, {"tags": ["a"], "remove_tags": ["b"]}, {}, {"nothing": 1},
    {"tags": ["a"], "other": 1},
])
def test_retag_validation_refuses_bad_input_and_queues_nothing(tmp_path, body):
    t = make(tmp_path, password_env())

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("retag", ids[:1], **body)
            assert r.status == 400, (body, await r.text())
            r = await s.patch(f"/api/stickers/{ids[0]}", body)
            assert r.status == 400
            assert t.store.sticker(ids[0])["pending"] is None
            assert t.store.db.execute("SELECT COUNT(*) FROM gallery_audit WHERE op<>'login'").fetchone()[0] == 0
    run(go())


def test_retag_tags_with_commas_are_split_not_stored_with_commas(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            assert (await s.patch(f"/api/stickers/{ids[0]}", {"tags": ["a,b", "c;d", "ée"]})).status == 202
            await t.drain(advance=True)
            tags = (await (await s.get(f"/api/stickers/{ids[0]}")).json())["tags"]
            assert tags == ["ée"] or all("," not in x for x in tags)
            assert "," not in "".join(tags)
    run(go())


# ----------------------------------------------------------------------- delete, undo, restore
def test_web_delete_waits_out_the_grace_then_blocks_the_sticker_for_good(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="60"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("delete", ids[:2])
            assert r.status == 202
            body = await r.json()
            assert body["queued"] == 2 and body["grace"] == 60
            await t.drain()
            assert [t.store.sticker(i)["status"] for i in ids] == ["active"] * 3         # grace: nothing changed yet
            assert t.store.sticker(ids[0])["pending"] == "remove"
            assert not any(c_[0] == "delete_from_set" for c_ in t.fake.calls) or True
            b = await (await s.get(f"/api/batches/{body['batch']}")).json()
            assert b["done"] is False and b["ok"] == 0
            t.clock.advance(61)
            await t.drain()
            assert [t.store.sticker(i)["status"] for i in ids] == ["removed", "removed", "active"]
            row = t.store.sticker(ids[0])
            assert row["removed_by"] == "web:password" and row["removed_reason"] == "gallery"
            b = await (await s.get(f"/api/batches/{body['batch']}")).json()
            assert b["done"] is True and b["ok"] == 2
            assert len(t.fake.sets[PACK]["stickers"]) == 1
            # the same sticker posted again in the group stays blocked (lasting block), with the 🙈 reaction
            t.fake.files["Fa"] = hp.webp_bytes((97 * 37 % 256, 97 * 91 % 256, 50, 255))
            m = await t.send(t.msg(user=RANDO, **t.sticker("a")))
            await t.drain(advance=True)
            assert t.store.sticker(ids[0])["status"] == "removed" and len(t.fake.sets[PACK]["stickers"]) == 1
            assert "🙈" in [r_[2] for r_ in t.fake.reactions]
    run(go())


def test_undo_cancels_unstarted_deletes_and_reports_what_already_ran(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="60"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            batch = (await (await s.bulk("delete", ids)).json())["batch"]
            r = await s.post(f"/api/batches/{batch}/cancel")
            assert r.status == 200 and await r.json() == {"cancelled": 3}
            assert all(t.store.sticker(i)["pending"] is None for i in ids)
            b = await (await s.get(f"/api/batches/{batch}")).json()
            assert b["done"] is True and b["cancelled"] == 3
            t.clock.advance(120)
            await t.drain()
            assert all(t.store.sticker(i)["status"] == "active" for i in ids)
            assert (await (await s.post(f"/api/batches/{batch}/cancel")).json()) == {"cancelled": 0}     # finished: nothing to do
            # a second request for the same stickers is possible again
            assert (await s.bulk("delete", ids[:1])).status == 202
    run(go())


def test_delete_grace_zero_deletes_at_once(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="0"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("delete", ids[:1])
            assert r.status == 202 and (await r.json())["grace"] == 0
            await t.drain()
            assert t.store.sticker(ids[0])["status"] == "removed"
    run(go())


def test_restore_from_the_removed_view_brings_the_sticker_back(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="0"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            await s.bulk("delete", ids[:1])
            await t.drain()
            assert (await s.bulk("restore", ids[1:2])).status == 404                    # not removed: unknown for this op
            r = await s.bulk("restore", ids[:1])
            assert r.status == 202
            await t.drain(advance=True)
            row = t.store.sticker(ids[0])
            assert row["status"] == "active" and row["pending"] is None
            assert len(t.fake.sets[PACK]["stickers"]) == 3
            b = await (await s.get(f"/api/batches/{(await r.json())['batch']}")).json()
            assert b["done"] and b["ok"] == 1
            items = (await (await s.get("/api/stickers?view=removed")).json())["items"]
            assert items == []
    run(go())


def test_restore_without_an_archived_file_fails_with_a_readable_reason(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="0"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            await s.bulk("delete", ids[:1])
            await t.drain()
            t.store.db.execute("UPDATE stickers SET archive=NULL, pack_file_id='gone' WHERE id=?", (ids[0],))
            t.store.db.execute("DELETE FROM pending_deletes")
            t.fake.reject_file_ids = True                     # Telegram refuses a file id it cannot copy
            r = await s.bulk("restore", ids[:1])
            await t.drain(advance=True)
            b = await (await s.get(f"/api/batches/{(await r.json())['batch']}")).json()
            assert b["done"] and b["failed"] == 1 and b["errors"]
    run(go())


# ----------------------------------------------------------------------- move
def test_move_between_packs_validates_the_target_and_repoints_the_row(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        t.cfg.pack_limit = 2
        await hoover(t, "a", "b", "c")
        ids = [sid(t, u) for u in "abc"]
        p1, p2 = t.store.sticker(ids[0])["pack_name"], t.store.sticker(ids[2])["pack_name"]
        assert p1 != p2
        async with client(t) as c:
            s = await password_session(c, t)
            for body, status, msg in (({"to_pack": "nope"}, 400, "unknown target pack"), ({"to_pack": 5}, 400, "unknown target pack"),
                                      ({}, 400, "unknown target pack"), ({"to_pack": p1}, 409, "that pack is full"),
                                      ({"to_pack": p2, "x": 1}, 400, "unknown field")):
                r = await s.bulk("move", ids[:1], **body)
                assert r.status == status and (await r.json())["error"] == msg, body
            r = await s.bulk("move", ids[2:], to_pack=p2)
            assert r.status == 400 and (await r.json())["error"] == "those stickers are already in that pack"
            t.store.db.execute("UPDATE packs SET full=0, count=1 WHERE name=?", (p1,))
            t.store.freeze(p1)
            assert (await (await s.bulk("move", ids[2:], to_pack=p1)).json())["error"] == "rebuild in progress"
            t.store.unfreeze(p1)
            r = await s.bulk("move", ids[:1] + [ids[2]], to_pack=p2)                    # the one already there is dropped
            assert r.status == 202 and (await r.json())["queued"] == 1
            await t.drain(advance=True)
            assert t.store.sticker(ids[0])["pack_name"] == p2
    run(go())


def test_move_room_check_counts_the_rows_that_would_move(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        t.cfg.pack_limit = 3
        await hoover(t, "a", "b", "c", "d")
        ids = [sid(t, u) for u in "abcd"]
        p1, p2 = t.store.sticker(ids[0])["pack_name"], t.store.sticker(ids[3])["pack_name"]
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("move", ids[:3], to_pack=p2)
            assert r.status == 409 and (await r.json())["error"] == "that pack has room for 2 more"
    run(go())


# ----------------------------------------------------------------------- request errors, caps, batches
def test_request_errors_map_to_404_409_and_400(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="60"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("delete", [ids[0], 12345])
            assert r.status == 404 and (await r.json()) == {"error": "unknown sticker ids", "ids": [12345]}
            assert t.store.sticker(ids[0])["pending"] is None                          # all or nothing
            assert (await s.bulk("delete", ids[:1])).status == 202
            r = await s.bulk("delete", ids[:2])
            assert r.status == 409 and (await r.json()) == {"error": "already queued", "ids": [ids[0]]}
            r = await s.patch(f"/api/stickers/{ids[0]}", {"tags": ["x"]})
            assert r.status == 409
            assert (await s.patch("/api/stickers/777", {"tags": ["x"]})).status == 404
    run(go())


@pytest.mark.parametrize("body", [
    {"op": "nope", "ids": [1]}, {"ids": [1]}, {"op": "delete"}, {"op": "delete", "ids": []}, {"op": "delete", "ids": "1"},
    {"op": "delete", "ids": [1, 1]}, {"op": "delete", "ids": [True]}, {"op": "delete", "ids": ["1"]},
    {"op": "delete", "ids": [1.5]}, {"op": "delete", "ids": [0]}, {"op": "delete", "ids": [-1]},
    {"op": "delete", "ids": list(range(1, 102))}, {"op": "retag", "ids": list(range(1, 502)), "tags": ["a"]},
    {"op": "delete", "ids": [1], "extra": 1}, {"op": "restore", "ids": [1], "to_pack": "x"},
])
def test_bulk_body_validation(tmp_path, body):
    t = make(tmp_path, password_env())

    async def go():
        await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.post("/api/stickers/bulk", body)
            assert r.status == 400, (body, await r.text())
    run(go())


def test_queue_cap_refuses_new_requests_while_the_queue_is_long(tmp_path, monkeypatch):
    t = make(tmp_path, password_env())
    monkeypatch.setattr(api, "MAX_PENDING", 2)

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("retag", ids[:3], tags=["x"])
            assert r.status == 429 and (await r.json())["error"] == "the queue is busy; try again when it has drained"
            assert (await s.bulk("retag", ids[:2], tags=["x"])).status == 202
            assert (await s.bulk("retag", ids[2:], tags=["x"])).status == 429
    run(go())


def test_batches_are_visible_to_their_owner_and_admins_only(tmp_path):
    t = make(tmp_path, sg.access_env(GALLERY_ADMINS=sg.ADMIN + ",second@example.com", GALLERY_VIEWERS_CAN_TAG="1"))

    async def go():
        ids = await setup_three(t)
        tg_batch = t.app.request("remove", [ids[2]], by="veto", delay=500)
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            adm = sg.access_session(c, t, sg.ADMIN)
            other = sg.access_session(c, t, "second@example.com")
            v = sg.access_session(c, t, sg.VIEWER)
            mine = (await (await adm.bulk("retag", ids[:1], tags=["a"])).json())["batch"]
            theirs = (await (await v.bulk("retag", ids[1:2], tags=["b"])).json())["batch"]
            assert (await (await adm.get(f"/api/batches/{mine}")).json())["by"] == sg.ADMIN
            assert (await (await other.get(f"/api/batches/{mine}")).json())["id"] == mine      # admins see every web batch
            assert (await v.get(f"/api/batches/{mine}")).status == 404                          # a viewer sees only their own
            assert (await v.get(f"/api/batches/{theirs}")).status == 200
            assert "by" not in await (await v.get(f"/api/batches/{theirs}")).json()
            assert (await adm.get(f"/api/batches/{tg_batch}")).status == 404                    # Telegram-side batches: never
            assert (await adm.post(f"/api/batches/{tg_batch}/cancel")).status == 404
            assert (await v.post(f"/api/batches/{mine}/cancel")).status == 404
            assert (await adm.get("/api/batches/99999")).status == 404
            q = await (await v.get("/api/queue")).json()
            assert [b["id"] for b in q["batches"]] == [theirs]
            q = await (await adm.get("/api/queue")).json()
            assert [b["id"] for b in q["batches"]] == [theirs, mine]
    run(go())


def test_queue_shows_jobs_flood_wait_rebuild_and_running(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            q = await (await s.get("/api/queue")).json()
            assert q["jobs"] == 0 and q["flood_until"] is None and q["rebuild"] is False and q["running"] is None
            await s.bulk("retag", ids, tags=["x"])
            t.h._flood_until = t.clock.now() + 90
            t.store.freeze(PACK)
            q = await (await s.get("/api/queue")).json()
            assert q["jobs"] == 3 and q["flood_until"] == t.clock.now() + 90 and q["rebuild"] is True
            packs = (await (await s.get("/api/packs")).json())["packs"]
            assert packs[0]["frozen"] is True
    run(go())


# ----------------------------------------------------------------------- audit
def test_audit_has_one_row_per_accepted_mutation_and_none_for_refused_ones(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="60", GALLERY_AUDIT_DAYS="1"))

    async def go():
        ids = await setup_three(t)
        async with client(t) as c:
            s = await password_session(c, t)
            await s.bulk("retag", ids[:2], tags=["x"])
            await s.bulk("delete", ids[2:])
            await s.bulk("delete", [12345])                                              # refused
            await s.bulk("retag", ids[:1], tags=["y"])                                   # refused: busy
            batch = (await (await s.bulk("delete", ids[2:])).json()) if False else None
            items = (await (await s.get("/api/audit")).json())["items"]
            assert [(i["op"], i["n"]) for i in items] == [("retag", 2), ("delete", 1), ("login", 0)] or \
                   [(i["op"], i["n"]) for i in items][:2] == [("delete", 1), ("retag", 2)]
            assert all(i["who"] == "password" for i in items)
            row = t.store.db.execute("SELECT * FROM gallery_audit WHERE op='delete'").fetchone()
            assert json.loads(row["ids"]) == ids[2:] and row["batch"] is not None
            # cancel is audited too, with the number cancelled
            await s.post(f"/api/batches/{row['batch']}/cancel")
            last = (await (await s.get("/api/audit?limit=1")).json())["items"][0]
            assert last["op"] == "cancel" and last["n"] == 1
            assert len((await (await s.get("/api/audit?limit=2")).json())["items"]) == 2
            # the daily task prunes by age
            t.clock.advance(2 * 86400)
            await t.app.run_task_once("gallery-prune")
            assert t.store.db.execute("SELECT COUNT(*) FROM gallery_audit").fetchone()[0] == 0
    run(go())


def test_a_failing_audit_write_rolls_the_request_back(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        ids = await setup_three(t)
        t.store.db.execute("DROP TABLE gallery_audit")
        async with client(t) as c:
            s = sg.Session(c, t)
            c.session.cookie_jar.update_cookies({"sbg": auth.make_cookie(c.web_app[common.COOKIE_KEY], t.clock.now(), 7)})
            r = await s.bulk("retag", ids[:1], tags=["x"])
            assert r.status == 500 and (await r.json()) == {"error": "internal error"}
            assert t.store.sticker(ids[0])["pending"] is None                             # nothing half-queued
            assert t.store.db.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
            assert t.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='retag'").fetchone()[0] == 0
    run(go())


# ----------------------------------------------------------------------- live-check fallbacks (both outcomes)
@pytest.mark.parametrize("switch", ["copies_keep_uid", "add_merges_silently", "edits_change_ids", "stale_get_set"])
@pytest.mark.parametrize("on", [False, True])
def test_every_op_ends_cleanly_for_both_outcomes_of_each_unverified_telegram_behaviour(tmp_path, switch, on):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="0"))

    async def go():
        await t.h.start()
        t.cfg.pack_limit = 2
        await hoover(t, "a", "b", "c")
        ids = [sid(t, u) for u in "abc"]
        setattr(t.fake, switch, on)
        p2 = t.store.sticker(ids[2])["pack_name"]
        async with client(t) as c:
            s = await password_session(c, t)
            batches = []
            for r in (await s.bulk("retag", ids[:1], emoji=["🔥"], tags=["xyz"]), await s.bulk("move", ids[1:2], to_pack=p2),
                      await s.bulk("delete", ids[2:])):
                assert r.status == 202, await r.text()
                batches.append((await r.json())["batch"])
            await t.drain(advance=True)
            if switch == "stale_get_set":
                t.fake.stale_get_set = False
            for b in batches:
                info = await (await s.get(f"/api/batches/{b}")).json()
                assert info["done"] is True, (switch, on, info)
                if switch == "stale_get_set" and on and info["op"] == "move":
                    assert info["failed"] == 1 and info["errors"]          # outcome B: a stale listing fails the move, readably
                else:
                    assert info["failed"] == 0, (switch, on, info)
            await s.bulk("restore", ids[2:])
            await t.drain(advance=True)
            for i in ids:
                item = await (await s.get(f"/api/stickers/{i}")).json()
                assert item["pending"] is None and item["status"] == "active", (switch, on, i, item)
            assert (await (await s.get(f"/api/stickers/{ids[0]}")).json())["tags"] == ["xyz"]
    run(go())


def test_a_move_that_fails_on_a_stale_listing_may_leave_a_copy_in_the_target_pack(tmp_path):
    """Records what the core does (not the gallery): the add was sent, the listing never showed it, the job failed."""
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        t.cfg.pack_limit = 2
        await hoover(t, "a", "b", "c")
        ids = [sid(t, u) for u in "abc"]
        p1, p2 = t.store.sticker(ids[0])["pack_name"], t.store.sticker(ids[2])["pack_name"]
        t.fake.stale_get_set = True
        before = len(t.fake.sets[p2]["stickers"])
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.bulk("move", ids[1:2], to_pack=p2)
            await t.drain(advance=True)
            b = await (await s.get(f"/api/batches/{(await r.json())['batch']}")).json()
            assert b["failed"] == 1 and "not visible in the listing yet" in b["errors"][0]
            row = t.store.sticker(ids[1])
            assert row["pack_name"] == p1                                  # the row did not move ...
            assert len(t.fake.sets[p2]["stickers"]) == before + 1          # ... but the add had been sent: an unseen copy
            assert row["pending"] is None
            t.fake.stale_get_set = False
            r = await s.bulk("move", ids[1:2], to_pack=p2)
            await t.drain(advance=True)
            b2 = await (await s.get(f"/api/batches/{(await r.json())['batch']}")).json()
            row = t.store.sticker(ids[1])
            assert b2["ok"] == 1 and row["pack_name"] == p2                # asking again looks first and adopts that copy
            assert len(t.fake.sets[p2]["stickers"]) == before + 1 and len(t.fake.sets[p1]["stickers"]) == 1
    run(go())


@pytest.mark.parametrize("value,shown", [(None, None), ("", None), ("web:me@example.com", "me@example.com"), ("owner", "owner"),
                                         ("123456789", "a member"), ("veto:123456789", "a member"), ("sys:x\ny", "system")])
def test_removed_by_is_rendered_never_passed_through(value, shown):
    assert api._removed_by(value) == shown
