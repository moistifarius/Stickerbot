"""Final permissions-safety audit: the rules that must hold with EVERY feature loaded together.

  * who may run what (a pinned role table + a walk of the whole registry, features included)
  * a pack is never emptied, not even by racing removals, and /remove cannot bypass it
  * DeleteStickerSet exists only on the confirmed rebuild path, and that path refuses when anything is left behind
  * the built-in guard refuses a job with no origin (it used to let it through)
"""
import asyncio
import itertools

import helpers as hp
from test_handlers import _fragments, _owner_dm
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run
from stickerbot.app import RANK
from stickerbot.features import discover

PACK = "stickies_1_by_hooverbot"

# Every command and the lowest role allowed to run it. A change here is a deliberate decision, not drift.
EXPECTED_ROLES = {
    "start": "anyone", "help": "anyone", "packs": "anyone",
    "quote": "member", "bestof": "member",
    "steal": "trusted", "grab": "trusted", "ignore": "trusted", "unignore": "trusted", "ignored": "trusted",
    "pause": "trusted", "resume": "trusted", "cover": "trusted", "export": "trusted", "emoji": "trusted",
    "text": "trusted", "clip": "trusted",
    "status": "owner", "logs": "owner", "bind": "owner", "unbind": "owner", "rebuild": "owner", "undo": "owner", "remove": "owner",
    "removed": "owner", "restore": "owner", "reindex": "owner", "lookalikes": "owner", "alerts": "owner",
}


def full(tmp_path, **cfg):
    cfg.setdefault("trust_members", False)
    return H(tmp_path, features=discover(), **cfg)


def test_command_roles_are_pinned_with_every_feature_loaded(tmp_path):
    t = full(tmp_path)
    got = {n: s.role for n, s in t.app.commands.items()}
    assert got == EXPECTED_ROLES
    assert t.app.features["failed"] == [], t.app.features


def test_every_command_denies_every_lower_role_with_all_features_loaded(tmp_path):
    t = full(tmp_path)
    called = []
    strangers = itertools.count(7000)

    def who(role):
        return {"anyone": lambda: next(strangers), "member": lambda: OTHER, "trusted": lambda: FRIEND,
                "owner": lambda: OWNER}[role]()

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OTHER, text="hello"))
        for spec in list(t.app.commands.values()):
            async def spy(*a, _n=spec.name):
                called.append(_n)
            spec.fn, spec.takes_command = spy, False
            for role in ("anyone", "member", "trusted"):
                if RANK[role] >= RANK[spec.role]:
                    continue
                before = len(called)
                for where in ("group", "dm", "foreign"):
                    if where == "group" and role == "anyone" and spec.role == "member":
                        continue      # whoever speaks in the bound group IS a member (by design)
                    u = who(role)
                    cid = {"group": GROUP, "dm": u, "foreign": -555}[where]
                    await t.send(t.msg(user=u, chat=cid, text=f"/{spec.name} x"))
                assert len(called) == before, (spec.name, role)
            # a command from a bot's own @mention of another bot is not ours
            before = len(called)
            await t.send(t.msg(user=OWNER, text=f"/{spec.name}@some_other_bot x"))
            assert len(called) == before, spec.name

    run(go())
    assert t.bot.texts() == []


def test_a_stranger_who_was_never_in_the_group_gets_nothing_in_a_dm_and_no_state(tmp_path):
    t = full(tmp_path)

    async def go():
        await t.h.start()
        for text in ("/start", "/help", "/packs", "/quote", "/bestof", "/steal"):
            await t.dm(9001, text)
        await t.send(t.msg(user=9001, chat=9001, **t.sticker("x")))
        await t.feed(inline_query=hp.inline_query(9001, "cat"))
        await t.drain(advance=True)

    run(go())
    assert t.bot.texts() == []
    assert t.store.sticker_for_uid("x") is None
    assert not t.app.members.is_member(9001)


# ------------------------------------------------------------------------------------ never empty a pack
def test_two_racing_removals_never_empty_a_pack(tmp_path):
    """Handlers, the worker and the periodic flush run concurrently: both used to read 'two stickers' and both
    delete. The per-pack lock makes the second one see one sticker and defer."""
    t = H(tmp_path)

    async def go():
        await t.h.start()
        for u in ("a", "b"):
            await t.send(t.msg(user=RANDO, **t.sticker(u)))
        await t.drain()
        assert len(t.fake.sets[PACK]["stickers"]) == 2
        real = t.fake.get_sticker_set

        async def slow(name):               # a network round trip between the look and the delete
            res = await real(name)
            await asyncio.sleep(0)
            return res
        t.fake.get_sticker_set = slow
        a, b = t.store.sticker_for_uid("a"), t.store.sticker_for_uid("b")
        await asyncio.gather(t.h.remove_row(a["id"], by="x", reason="t1"), t.h.remove_row(b["id"], by="y", reason="t2"))
        assert len(t.fake.sets[PACK]["stickers"]) == 1
        pend = t.store.db.execute("SELECT COUNT(*) FROM pending_deletes").fetchone()[0]
        assert pend == 1
        # the periodic flush racing a third removal is held to the same rule
        await t.send(t.msg(user=RANDO, **t.sticker("c")))
        await t.drain()
        c = t.store.sticker_for_uid("c")
        await asyncio.gather(t.h.flush_all_deletes(), t.h.remove_row(c["id"], by="z", reason="t3"),
                             t.h.flush_all_deletes())
        assert len(t.fake.sets[PACK]["stickers"]) >= 1

    run(go())


def test_remove_of_an_uncatalogued_last_sticker_does_not_empty_the_pack(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        only = t.fake.sets[PACK]["stickers"][0]
        t.store.db.execute("DELETE FROM stickers")              # the catalogue does not know it
        t.store.db.execute("DELETE FROM sticker_uids")
        ours = t.sticker(only.file_unique_id, PACK)
        ours["sticker"]["file_id"] = only.file_id
        await t.send(t.msg(text="/remove", reply=t.msg(user=RANDO, **ours)))
        assert len(t.fake.sets[PACK]["stickers"]) == 1
        assert not [c for c in t.fake.calls if c[0] == "delete"]

    run(go())


# ------------------------------------------------------------------------------------ guard fails closed
def test_a_job_without_an_origin_is_refused_in_an_unbound_foreign_or_private_context(tmp_path):
    t = H(tmp_path, group=None)

    async def go():
        job = {"kind": "sticker", "uid": "x", "file_id": "f", "chat_id": -555, "user_id": RANDO}
        assert await t.h.admit(dict(job)) == "group not bound"
        t.app.bind(GROUP)
        assert await t.h.admit(dict(job)) == "not the bound group"
        assert await t.h.admit({**job, "chat_id": GROUP}) is None
        assert await t.h.admit({"kind": "sticker", "uid": "x", "chat_id": 9001, "user_id": 9001}) == \
            "not allowed in DM"

    run(go())


def test_a_raising_admit_hook_refuses_at_enqueue_and_again_in_the_worker(tmp_path):
    t = H(tmp_path)

    async def boom(msg, job):
        raise RuntimeError("broken feature")

    async def go():
        await t.h.start()
        t.h.hooks.on("admit", boom, owner="test")
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain(advance=True)
        assert t.store.sticker_for_uid("a") is None
        # a job that got into the queue before the hook broke is refused by the worker too
        t.h.hooks.fns["admit"][:] = []
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        t.h.hooks.on("admit", boom, owner="test")
        await t.drain(advance=True)
        assert t.store.sticker_for_uid("b") is None
        assert not t.fake.sets

    run(go())


# ------------------------------------------------------------------------------------ rebuild is the only pack delete
def _copied(t):
    t.cfg.pack_limit = 4
    t.fake.limit = 4
    _fragments(t, [2, 1, 4])


def test_rebuild_delete_refuses_while_an_active_sticker_still_lives_in_an_old_pack(tmp_path):
    t = H(tmp_path)
    _copied(t)

    async def go():
        await t.h.start()
        await _owner_dm(t, "/rebuild start")
        await t.drain()
        await _owner_dm(t, "/rebuild status")
        st = t.store.get("rebuild")
        assert st and st["state"] == "copied", st
        # a catalogue row that was never repointed (e.g. an import that raced the copy)
        row = t.store.db.execute("SELECT id FROM stickers WHERE status='active' LIMIT 1").fetchone()
        t.store.db.execute("UPDATE stickers SET pack_name=? WHERE id=?", (st["old"][0], row["id"]))
        await _owner_dm(t, "/rebuild delete yes")
        assert t.fake.delete_set_calls == []
        assert any("still live in the old packs" in x for x in t.bot.texts())

    run(go())


def test_rebuild_delete_needs_the_owner_a_dm_and_the_word_yes(tmp_path):
    t = H(tmp_path)
    t.fake.allow_delete_set = True
    _copied(t)

    async def go():
        await t.h.start()
        await _owner_dm(t, "/rebuild start")
        await t.drain()
        for who, chat, text in ((FRIEND, FRIEND, "/rebuild delete yes"), (OWNER, GROUP, "/rebuild delete yes"),
                                (OWNER, OWNER, "/rebuild delete"), (OWNER, OWNER, "/rebuild delete maybe")):
            await t.send(t.msg(user=who, chat=chat, text=text))
        assert t.fake.delete_set_calls == []
        await _owner_dm(t, "/rebuild delete yes")
        assert t.fake.delete_set_calls            # only now, and only the old packs

    run(go())
    assert sorted(t.fake.delete_set_calls) == [f"stickies_{i}_by_hooverbot" for i in (1, 2, 3)]
