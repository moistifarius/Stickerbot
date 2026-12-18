"""Group binding is fail-closed; roles are enforced before any handler runs."""
import pytest

from stickerbot.app import ALLOWED_UPDATES, RANK, ROLES

import helpers as hp
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run


def sizes(t):
    return {n: len(s["stickers"]) for n, s in t.fake.sets.items()}


def test_nothing_hoovered_until_group_bound_then_bind_works(tmp_path):
    t = H(tmp_path, group=None)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, **t.sticker("a")))
        await t.drain()
        assert t.fake.sets == {} and t.store.queue_size() == 0          # fail closed
        await t.send(t.msg(user=RANDO, text="/bind"))                    # not the owner
        await t.send(t.msg(user=FRIEND, text="/bind"))                   # trusted is not enough
        assert t.app.group_id() is None
        await t.send(t.msg(user=OWNER, text="/bind"))
        assert t.app.group_id() == GROUP
        await t.send(t.msg(user=RANDO, **t.sticker("b")))
        await t.drain()

    run(go())
    assert sizes(t) == {"stickies_1_by_hooverbot": 1}
    assert t.store.is_seen("b") and not t.store.is_seen("a")


def test_other_group_ignored_and_dm_strangers_ignored(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, chat=-555, **t.sticker("a")))             # some other group
        await t.send(t.msg(user=RANDO, chat=RANDO, **t.sticker("b")))            # stranger in DM
        await t.send(t.msg(user=FRIEND, chat=FRIEND, **t.sticker("c")))          # allowed user in DM
        await t.send(t.msg(user=RANDO, chat=-555, text="/packs"))
        await t.drain()
        # a member (seen in the bound group) may DM stickers
        await t.send(t.msg(user=OTHER, **t.sticker("d")))
        await t.send(t.msg(user=OTHER, chat=OTHER, **t.sticker("e")))
        await t.drain()

    run(go())
    seen = {u for u in "abcde" if t.store.is_seen(u)}
    assert seen == {"c", "d", "e"}
    assert not any("Packs" in x or "No packs" in x for x in t.bot.texts() if x)


def test_env_group_stays_the_main_group_and_bind_elsewhere_only_adds(tmp_path):
    t = H(tmp_path, group=GROUP)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OWNER, chat=-777, text="/bind"))

    run(go())
    assert t.app.group_id() == GROUP and t.store.get("group_id") is None
    assert t.app.groups() == {GROUP, -777}


def test_group_migration_is_followed(tmp_path):
    t = H(tmp_path, group=None)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OWNER, text="/bind"))
        await t.send(hp.migrate(GROUP, -1009))
        assert t.app.group_id() == -1009
        await t.send(t.msg(user=RANDO, chat=-1009, **t.sticker("a")))   # the new id is the group now
        await t.send(t.msg(user=RANDO, chat=GROUP, **t.sticker("b")))   # the old id no longer is
        await t.drain()

    run(go())
    assert t.store.is_seen("a") and not t.store.is_seen("b")


def test_env_group_migration_is_followed_too(tmp_path):
    t = H(tmp_path, group=GROUP)

    async def go():
        await t.h.start()
        await t.send(hp.migrate(GROUP, -1009))
        await t.send(t.msg(user=RANDO, chat=-1009, **t.sticker("a")))
        await t.drain()

    run(go())
    assert t.app.group_id() == -1009 and t.store.is_seen("a")


def test_roles_and_members_table(tmp_path):
    t = H(tmp_path, trust_members=False)

    async def go():
        await t.h.start()
        assert [t.app.role_of(u) for u in (OWNER, FRIEND, RANDO, None)] == ["owner", "trusted", "anyone", "anyone"]
        await t.send(t.msg(user=RANDO, text="hello"))
        assert t.app.role_of(RANDO) == "member"
        await t.send(hp.left(GROUP, RANDO))
        assert t.app.role_of(RANDO) == "anyone"
        await t.send(hp.join(GROUP, RANDO))
        assert t.app.role_of(RANDO) == "member"
        # a DM proves nothing about the group
        await t.send(t.msg(user=OTHER, chat=OTHER, text="hi"))
        assert t.app.role_of(OTHER) == "anyone"

    run(go())
    assert t.store.db.execute("SELECT name FROM users WHERE id=?", (RANDO,)).fetchone()["name"] == "u"


def test_trust_members_flag(tmp_path):
    t = H(tmp_path, trust_members=True)

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, text="hello"))
        assert t.app.role_of(RANDO) == "trusted"

    run(go())


def test_every_command_denies_every_lower_role(tmp_path):
    """Walk the registry: a user below the command's role never reaches the handler."""
    import itertools
    t = H(tmp_path, trust_members=False)
    called = []
    strangers = itertools.count(5000)         # a NEW stranger each time: speaking in the group makes you a member

    def who(role):
        return {"anyone": lambda: next(strangers), "member": lambda: OTHER, "trusted": lambda: FRIEND,
                "owner": lambda: OWNER}[role]()

    async def go():
        await t.h.start()
        await t.send(t.msg(user=OTHER, text="hello"))           # OTHER is a member
        for spec in list(t.app.commands.values()):
            async def spy(*a, _n=spec.name):
                called.append(_n)
            spec.fn = spy
            spec.takes_command = False
            for role in ROLES:
                if RANK[role] >= RANK[spec.role]:
                    continue
                before = len(called)
                for chat in ("group", "dm", "foreign"):
                    if chat == "group" and role == "anyone" and spec.role == "member":
                        continue          # speaking in the group is what makes you a member
                    u = who(role)
                    cid = {"group": GROUP, "dm": u, "foreign": -555}[chat]
                    await t.send(t.msg(user=u, chat=cid, text=f"/{spec.name} x"))
                assert len(called) == before, (spec.name, role)
            # and the right role does get through (in the group; an `anyone` command also for a member in a DM)
            before = len(called)
            await t.send(t.msg(user=who(spec.role), text=f"/{spec.name} x"))
            assert len(called) == before + 1, spec.name

    run(go())
    assert {"status", "logs", "undo", "remove", "rebuild", "bind", "steal", "grab", "packs", "help"} <= set(called)
    assert t.bot.texts() == []        # denial is silent


def test_help_comes_from_the_registry(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()

        @t.app.command("zap", "Zap something", "trusted")
        async def zap(msg):
            pass
        await t.dm(RANDO, "/help")               # stranger: nothing
        await t.dm(OTHER, "/help")               # not a member: nothing
        await t.dm(FRIEND, "/help")
        await t.dm(OWNER, "/help")

    run(go())
    texts = t.bot.texts()
    assert len(texts) == 2
    friend, owner = texts
    assert "/zap — Zap something" in friend and "/status" not in friend and "/packs" in friend
    assert "/status" in owner and "/zap" in owner and "/start" not in owner


def test_allowed_updates_and_unmatched_updates_are_answered(tmp_path):
    assert set(ALLOWED_UPDATES) == {"message", "callback_query", "inline_query", "chosen_inline_result",
                                    "my_chat_member"}
    t = H(tmp_path)

    async def go():
        await t.h.start()
        await t.feed(callback_query=hp.callback_query(RANDO, "nobody-owns-this"))
        await t.feed(inline_query=hp.inline_query(RANDO, "cat"))
        await t.feed(chosen_inline_result=hp.chosen_inline_result(RANDO))
        await t.feed(my_chat_member=hp.my_chat_member(GROUP, "kicked"))

    run(go())
    assert len(t.fake.callback_answers) == 1                # the spinner is stopped
    assert len(t.fake.inline_answers) == 1 and t.fake.inline_answers[0][1] == []
    assert any("Removed from the friend group" in x for x in t.bot.texts())
    assert set(t.dp.resolve_used_update_types()) <= set(ALLOWED_UPDATES)


def test_config_from_env_reads_the_v22_settings():
    from stickerbot.config import Config
    c = Config.from_env({"BOT_TOKEN": "x", "OWNER_ID": "1", "GROUP_ID": "-1001", "TRUST_MEMBERS": "1",
                         "ARCHIVE_DIR": "/data/a", "FEATURES_DISABLED": "gallery, quote", "DEMO": "5"})
    assert c.group_id == -1001 and c.trust_members and str(c.archive_dir) == "/data/a"
    assert c.features_disabled == {"gallery", "quote"} and c.env("DEMO", 0, int) == 5
    d = Config.from_env({"BOT_TOKEN": "x", "OWNER_ID": "1"})
    assert d.group_id is None and not d.trust_members and str(d.archive_dir) == "/data/archive"
