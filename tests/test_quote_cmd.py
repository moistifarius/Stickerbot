"""/quote at dispatcher level: the real Dispatcher fed with updates, Telegram replaced by the fake."""
import logging

import pytest

import helpers as hp
import support_quote as sq
from helpers import FRIEND, GROUP, OTHER, OWNER, RANDO, H, run
from stickerbot.features import quote as qf
from stickerbot.features.quote import quote_render, richtext
from stickerbot.hooks import Verdict

PACK = "stickies_1_by_hooverbot"


def make(tmp_path, *extra, **cfg):
    return H(tmp_path, features=["quote", *extra], **cfg)


def pack_ids(t):
    return [s.file_id for s in t.fake.sets[PACK]["stickers"]]


def reacts_on(t, msg):
    return [r[2] for r in t.fake.reactions if r[1] == msg["message_id"]]


def group_texts(t):
    return [x for x in t.bot.texts() if not x.startswith("New pack created")]


# ------------------------------------------------------------------ the happy path
def test_quote_in_group_adds_to_pack_and_posts_reply(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello there")
        cmd = await sq.quote(t, src, user=RANDO)
        return src, cmd
    src, cmd = run(go())
    assert len(sq.uploads(t)) == 1 and len(t.fake.sets[PACK]["stickers"]) == 1
    (sent,) = sq.sent_stickers(t)
    assert sent.sticker == pack_ids(t)[0]                              # the pack copy's file_id
    assert sent.reply_parameters.message_id == src["message_id"] and sent.disable_notification is True
    assert reacts_on(t, cmd) == ["👀", "👍"]
    posts = t.store.db.execute("SELECT * FROM quote_posts").fetchall()
    assert len(posts) == 1 and posts[0]["chat_id"] == GROUP


def test_quote_group_feedback_is_reaction_and_sticker_only(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
    run(go())
    assert group_texts(t) == []


def test_quote_payload_matches_contract(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello there")
        cmd = await sq.quote(t, src, user=RANDO, args="😂 words ignored", drain=False)
        return src, cmd
    src, cmd = run(go())
    (job,) = sq.jobs(t)
    p = sq.payloads(t)[0]
    ident = p["identity"]
    assert ident.startswith(f"{GROUP}:{src['message_id']}:") and len(ident.split(":")[2]) == 12
    assert job["dedup"] == "quote:" + ident and job["op"] == "add"
    assert p["uid"] == "r:quote:" + ident and p["render"] == "quote" and p["kind"] == "media" and p["media"] == "image"
    assert (p["origin"], p["command"], p["chat_id"], p["message_id"], p["user_id"]) == ("command", "quote", GROUP, cmd["message_id"], RANDO)
    assert p["target_message_id"] == src["message_id"] and p["private"] is False and p["emoji"] == "😂"
    assert p["caption"] == "Ann: hello there"
    assert p["x"]["quote"] == {"text": "hello there", "name": "Ann", "author_kind": "user", "author_id": RANDO,
                               "src_chat_id": GROUP, "src_message_id": src["message_id"], "partial": False}
    assert len(job["payload"]) < 16 * 1024


def test_quote_row_fields(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello there"), user=FRIEND)
    run(go())
    (row,) = sq.rows(t)
    assert row["origin"] == "command" and row["adder_id"] == FRIEND and row["emoji"] == "💬"
    assert row["caption"].startswith("Ann: ") and row["fmt"] == "static" and row["status"] == "active"
    assert row["source_uid"].startswith("r:quote:") and row["sha256"] and t.h.archive.read(row["archive"])


def test_quote_picture_is_a_valid_sticker(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello there"))
    run(go())
    img = sq.last_upload_image(t)
    assert img.width == 512 and img.height <= 512 and img.mode == "RGBA" and img.getpixel((0, 0))[3] == 0


# ------------------------------------------------------------------ what is quoted
def test_quote_manual_selection_wins_and_automatic_quote_is_ignored(tmp_path, monkeypatch):
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello brave new world")
        await sq.quote(t, src, quote={"text": "brave new", "position": 6, "is_manual": True})
        await sq.quote(t, src, quote={"text": "hello brave new world", "position": 0})   # automatic: full text
    run(go())
    assert [c[0][1] for c in calls] == ["brave new", "hello brave new world"]
    posts = [r["caption"] for r in sq.rows(t)]
    assert posts == ["Ann: brave new", "Ann: hello brave new world"]


def test_quote_partial_flag_in_payload(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello brave new world")
        await sq.quote(t, src, drain=False, quote={"text": "brave", "position": 6, "is_manual": True})
    run(go())
    assert sq.payloads(t)[0]["x"]["quote"]["partial"] is True


def test_quote_caption_of_photo_is_quoted(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, None, caption="a caption", **hp.photo("PHQ", "phq"))
        await sq.quote(t, src, drain=False)
    run(go())
    assert sq.payloads(t)[0]["x"]["quote"]["text"] == "a caption"


def test_quote_without_reply_explains(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.say(t, "hi")
        cmd = sq.mk("/quote", user=RANDO)
        await t.send(cmd)
        return cmd
    cmd = run(go())
    assert t.bot.texts()[-1] == qf.M1 and sq.jobs(t) == [] and reacts_on(t, cmd) == []
    assert t.fake.messages[-1][0] == RANDO                               # in the DM


def test_quote_explain_falls_back_to_group_note(tmp_path):
    t = make(tmp_path)
    t.fake.dm_closed.add(RANDO)

    async def go():
        await t.h.start()
        await sq.say(t, "hi")
        await t.send(sq.mk("/quote", user=RANDO))
        assert t.fake.messages[-1] == (GROUP, qf.M1)
        t.clock.advance(61)
        await t.app.sweep_autodelete()
    run(go())
    (key, msg), = [(k, v) for k, v in t.fake.chat.items() if v["text"] == qf.M1]
    assert msg["deleted"] is True


@pytest.mark.parametrize("fields", [{"sticker": None}, {"photo": None}, {"service": None}])
def test_quote_message_without_text_explains(tmp_path, fields):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        if "sticker" in fields:
            t.store.mark_seen("zz")                                      # (a sticker in the group is hoovered)
            src = await sq.say(t, None, **hp.sticker("zz"))
        elif "photo" in fields:
            src = await sq.say(t, None, **hp.photo("PHX", "phx"))
        else:
            src = await sq.say(t, None, new_chat_title="x")      # a service message
        await sq.quote(t, src)
    run(go())
    assert t.bot.texts()[-1] == qf.M2 and sq.jobs(t) == [] and t.fake.sets == {}


def test_quote_author_forward_origins(tmp_path):
    t = make(tmp_path)
    cases = [
        ({"type": "user", "date": 1, "sender_user": hp.user(77, "Cy")}, ("Cy", "user", 77)),
        ({"type": "hidden_user", "date": 1, "sender_user_name": "Hidden Hank"}, ("Hidden Hank", "hidden_user", None)),
        ({"type": "chat", "date": 1, "sender_chat": {"id": -1001, "type": "supergroup", "title": "Club"}}, ("Club", "chat", -1001)),
        ({"type": "channel", "date": 1, "message_id": 5, "chat": {"id": -1002, "type": "channel", "title": "News"}}, ("News", "channel", -1002)),
    ]

    async def go():
        await t.h.start()
        for i, (origin, _) in enumerate(cases):
            src = await sq.say(t, f"fwd {i}", forward_origin=origin)
            await sq.quote(t, src, drain=False)
    run(go())
    got = [(p["x"]["quote"]["name"], p["x"]["quote"]["author_kind"], p["x"]["quote"]["author_id"]) for p in sq.payloads(t)]
    assert got == [c[1] for c in cases]


def test_quote_author_sender_chat_beats_placeholder_user(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        anon = await sq.say(t, "from an admin", sender_chat={"id": GROUP, "type": "supergroup", "title": "g"})
        chan = await sq.say(t, "from a channel", sender_chat={"id": -1003, "type": "channel", "title": "Chan"})
        for s in (anon, chan):
            await sq.quote(t, s, drain=False)
    run(go())
    got = [(p["x"]["quote"]["name"], p["x"]["quote"]["author_kind"], p["x"]["quote"]["author_id"]) for p in sq.payloads(t)]
    assert got == [("g", "anonymous_admin", GROUP), ("Chan", "channel", -1003)]


def test_quote_external_reply(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.say(t, "hi")
        cmd = sq.mk("/quote", user=RANDO,
                    external_reply={"origin": sq.user_origin(88, "Dee"), "chat": {"id": -555, "type": "supergroup", "title": "Else"},
                                    "message_id": 9},
                    quote={"text": "words from elsewhere", "position": 0, "is_manual": True})
        await t.send(cmd)
        await t.drain()
        return cmd
    cmd = run(go())
    assert sq.rows(t)[0]["caption"] == "Dee: words from elsewhere"
    (sent,) = sq.sent_stickers(t)
    assert sent.reply_parameters.message_id == cmd["message_id"]          # no source here: reply to the command
    assert sq.rows(t)[0]["source_uid"].startswith("r:quote:-555:9:")


# ------------------------------------------------------------------ spoilers
def test_quote_spoiler_masked_in_picture_payload_and_index(tmp_path, monkeypatch):
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)
    text = "the secret code is hunter2 ok"

    async def go():
        await t.h.start()
        src = await sq.say(t, text, entities=[sq.spoiler(text, "hunter2")])
        await sq.quote(t, src)
    run(go())
    assert calls[0][0][1] == "the secret code is " + "\u2592" * 7 + " ok"      # one block per character
    (row,) = sq.rows(t)
    assert "hunter2" not in row["caption"] and "\u2592" not in row["caption"] and row["caption"].startswith("Ann: the secret code is")
    assert "hunter2" not in repr(sq.jobs(t))


def test_quote_spoiler_after_emoji_uses_utf16_offsets(tmp_path, monkeypatch):
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)
    text = "😀😀 shh word end"

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, text, entities=[sq.spoiler(text, "word")]))
    run(go())
    assert calls[0][0][1] == "😀😀 shh " + "\u2592" * 4 + " end"


def test_quote_selection_cannot_unspoiler_and_selection_with_spoiler_entity(tmp_path, monkeypatch):
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)
    text = "plan: the vault code is 4711 tonight"

    async def go():
        await t.h.start()
        src = await sq.say(t, text, entities=[sq.spoiler(text, "4711")])
        await sq.quote(t, src, quote={"text": "code is 4711", "position": 15, "is_manual": True})       # no entities
        sel = "code is 4711"
        await sq.quote(t, src, quote={"text": sel, "position": 15, "is_manual": True,
                                      "entities": [sq.spoiler(sel, "code")]})
    run(go())
    assert calls[0][0][1] == "code is " + "\u2592" * 4
    assert calls[1][0][1] == "\u2592" * 4 + " is " + "\u2592" * 4


# ------------------------------------------------------------------ identity and dedup
def test_quote_same_message_twice_posts_existing_sticker(tmp_path, monkeypatch):
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        await sq.quote(t, src)
        c2 = await sq.quote(t, src, user=OTHER)
        return c2
    c2 = run(go())
    assert len(sq.uploads(t)) == 1 and len(sq.rows(t)) == 1
    a, b = sq.sent_stickers(t)
    assert a.sticker == b.sticker == pack_ids(t)[0]
    assert len(calls) == 1                                                 # the second request never renders
    assert reacts_on(t, c2) == ["👀", None]                                # group: 👀 cleared, no 👌


def test_quote_dup_in_private_chat_gets_thumb(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        for _ in range(2):
            src = hp.message(FRIEND, FRIEND, "dm words")
            src["from"] = hp.user(FRIEND, "Fred")
            cmd = hp.message(FRIEND, FRIEND, "/quote", src)
            await t.send(cmd)
            await t.drain()
        return cmd
    cmd = run(go())
    assert reacts_on(t, cmd) == ["👀", "👌"] and len(sq.sent_stickers(t)) == 2


def test_quote_same_request_while_queued_is_dropped(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        await sq.quote(t, src, drain=False)
        c2 = await sq.quote(t, src, user=OTHER, drain=False)
        await t.drain()
        return c2
    c2 = run(go())
    assert len(sq.rows(t)) == 1 and len(sq.sent_stickers(t)) == 1 and reacts_on(t, c2) == []


def test_quote_edited_text_is_a_new_sticker(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "first draft")
        await sq.quote(t, src)
        src2 = dict(src, text="second draft")
        await sq.quote(t, src2)
    run(go())
    assert len(sq.rows(t)) == 2


def test_quote_identical_output_from_two_messages_is_one_sticker(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        a = await sq.say(t, "same words")
        b = await sq.say(t, "same words")
        await sq.quote(t, a)
        await sq.quote(t, b)
    run(go())
    assert len(sq.uploads(t)) == 1 and len(sq.rows(t)) == 1
    s1, s2 = sq.sent_stickers(t)
    assert s1.sticker == s2.sticker                                       # the existing one is posted


def test_quote_blocked_after_removal(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        await sq.quote(t, src)
        await t.h.remove_row(sq.rows(t)[0]["id"], by="owner", reason="manual")
        sent_before = len(sq.sent_stickers(t))
        cmd = await sq.quote(t, src)
        return cmd, sent_before
    cmd, before = run(go())
    assert reacts_on(t, cmd) == ["👀", "🙈"] and len(sq.sent_stickers(t)) == before
    assert len(sq.uploads(t)) == 1


def test_quote_dup_without_sendable_row_gets_thumbs_down(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        cmd = await sq.quote(t, src, drain=False)
        t.store.mark_seen(sq.payloads(t)[0]["uid"])                        # known only in `seen`
        await t.drain()
        return cmd
    cmd = run(go())
    assert reacts_on(t, cmd) == ["👀", "👎"] and sq.sent_stickers(t) == [] and t.fake.sets == {}


# ------------------------------------------------------------------ removal cleans up the chat
def test_quote_removed_deletes_posted_stickers_and_old_posts_are_kept(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        await sq.quote(t, src)
        t.clock.advance(3 * 86400)
        await sq.quote(t, src, user=OTHER)                                  # a second, recent post
        assert len(t.store.db.execute("SELECT * FROM quote_posts").fetchall()) == 1   # the old row was pruned
        await t.h.remove_row(sq.rows(t)[0]["id"], by="owner", reason="veto")
    run(go())
    live = [k for k, v in t.fake.chat.items() if v["text"].startswith("<sticker") and not v["deleted"]]
    dead = [k for k, v in t.fake.chat.items() if v["text"].startswith("<sticker") and v["deleted"]]
    assert len(live) == 1 and len(dead) == 1                                # the 3-day-old post is not touched
    assert t.store.db.execute("SELECT COUNT(*) FROM quote_posts").fetchone()[0] == 0


def test_quote_removed_skips_posts_older_than_48h_and_rebuild_deletes_nothing(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        await sq.quote(t, src)
        rid = sq.rows(t)[0]["id"]
        row = t.store.sticker(rid)
        await t.app.hooks.fire("removed", row, "owner", "rebuild")           # reason rebuild: nothing deleted
        assert not any(v["deleted"] for v in t.fake.chat.values())
        t.clock.advance(49 * 3600)
        await t.app.hooks.fire("removed", row, "owner", "manual")           # old post: not attempted, row gone
    run(go())
    assert not any(v["deleted"] for v in t.fake.chat.values() if v["text"].startswith("<sticker"))
    assert not [c for n, c in t.bot.sent if n == "DeleteMessage"]
    assert t.store.db.execute("SELECT COUNT(*) FROM quote_posts").fetchone()[0] == 0


# ------------------------------------------------------------------ avatars
def author_photo_setup(t, **kw):
    sq.peer(t, sq.RANDO, **kw)


def test_quote_avatar_photo_and_accent_used(tmp_path, monkeypatch):
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)
    sq.peer(t, RANDO, photo=sq.jpeg("blue"), accent=3)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
    run(go())
    (a, kw), = calls
    assert a[2] is not None and kw["accent_color_id"] == 3 and kw["user_id"] == RANDO
    assert len([m for n, m in t.bot.sent if n == "GetChat"]) == 1


def test_quote_avatar_photo_changes_the_picture(tmp_path):
    imgs = []
    for photo in (None, sq.jpeg("blue")):
        (tmp_path / f"p{bool(photo)}").mkdir()
        t = make(tmp_path / f"p{bool(photo)}")
        if photo:
            sq.peer(t, RANDO, photo=photo)

        async def go():
            await t.h.start()
            await sq.quote(t, await sq.say(t, "hello"))
        run(go())
        imgs.append(sq.uploads(t)[0])
    assert imgs[0] != imgs[1]


def test_quote_avatar_getchat_fails_initials(tmp_path, monkeypatch):
    t = make(tmp_path)                                                      # no chats entry: getChat raises
    calls = sq.count_renders(monkeypatch)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
    run(go())
    assert calls[0][0][2] is None and len(sq.rows(t)) == 1 and t.h.stats["ok"] == 1


def test_quote_avatar_no_photo_initials_and_cached(tmp_path, monkeypatch):
    t = make(tmp_path)
    sq.peer(t, RANDO, accent=5)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "one"))
        await sq.quote(t, await sq.say(t, "two"))
    run(go())
    assert len([m for n, m in t.bot.sent if n == "GetChat"]) == 1 and len(sq.rows(t)) == 2


def test_quote_avatar_download_flood_does_not_defer_job(tmp_path):
    from stickerbot.engine import Transient  # noqa: F401
    import fakebot
    t = make(tmp_path)
    sq.peer(t, RANDO, photo=sq.jpeg())

    async def flooded(file_id):
        raise fakebot.flood(600)
    t.fake.get_file = flooded

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
    run(go())
    assert len(sq.rows(t)) == 1 and t.h.stats["ok"] == 1 and t.store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert t.clock.now() < 1_700_000_000 + 100                              # nothing waited out the flood


def test_quote_avatar_hang_falls_back(tmp_path, monkeypatch):
    import asyncio
    t = make(tmp_path)
    monkeypatch.setattr(qf, "AVATAR_BUDGET", 0.05)

    async def hang(chat_id):
        await asyncio.sleep(10 ** 6)
    t.fake.get_chat = hang

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
    run(go())
    assert len(sq.rows(t)) == 1 and t.h.stats["ok"] == 1


def test_quote_avatar_cached_for_a_day(tmp_path):
    t = make(tmp_path)
    sq.peer(t, RANDO, photo=sq.jpeg())

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "one"))
        await sq.quote(t, await sq.say(t, "two"))
        t.clock.advance(86_401)
        await sq.quote(t, await sq.say(t, "three"))
    run(go())
    assert len([m for n, m in t.bot.sent if n == "GetChat"]) == 2


def test_quote_avatar_disabled_and_hidden_user_make_no_calls(tmp_path):
    t = make(tmp_path, environ={"QUOTE_AVATAR": "0"})

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
    run(go())
    assert not [1 for n, m in t.bot.sent if n == "GetChat"] and len(sq.rows(t)) == 1
    (tmp_path / "b").mkdir()
    t2 = make(tmp_path / "b")

    async def go2():
        await t2.h.start()
        src = await sq.say(t2, "hello", forward_origin={"type": "hidden_user", "date": 1, "sender_user_name": "Hank"})
        await sq.quote(t2, src)
    run(go2())
    assert not [1 for n, m in t2.bot.sent if n == "GetChat"] and len(sq.rows(t2)) == 1


# ------------------------------------------------------------------ roles and limits
def test_quote_member_rate_limit_trusted_exempt(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        for i in range(12):
            await sq.quote(t, await sq.say(t, f"msg {i}"), drain=False)
        await sq.quote(t, await sq.say(t, "msg 13"), drain=False)               # the 13th: refused
        assert t.bot.texts()[-1] == qf.M4.format(n=12) and len(sq.jobs(t)) == 12
        for i in range(14):                                                    # trusted and owner: unlimited
            await sq.quote(t, await sq.say(t, f"f {i}"), user=FRIEND, drain=False)
            await sq.quote(t, await sq.say(t, f"o {i}"), user=OWNER, drain=False)
        assert len(sq.jobs(t)) == 12 + 28
        t.clock.advance(3601)
        await sq.quote(t, await sq.say(t, "later"), drain=False)                # the window slides
        assert len(sq.jobs(t)) == 41
    run(go())


def test_quote_private_chat_needs_trusted(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.say(t, "hi")                                                  # RANDO is a member
        src = hp.message(RANDO, RANDO, "dm words")
        await t.send(hp.message(RANDO, RANDO, "/quote", src))
        assert t.bot.texts()[-1] == qf.M3 and sq.jobs(t) == []
        srcf = hp.message(FRIEND, FRIEND, "friend words")
        srcf["from"] = hp.user(FRIEND, "Fred")
        await t.send(hp.message(FRIEND, FRIEND, "/quote", srcf))
        await t.drain()
    run(go())
    (sent,) = sq.sent_stickers(t)
    assert sent.chat_id == FRIEND


def test_quote_stranger_is_ignored(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        dm = hp.message(999, 999, "/quote", hp.message(RANDO, 999, "dm words"))      # a stranger in a DM
        await t.send(dm)
        other = sq.mk("/quote", user=999, chat=-777, reply=sq.mk("hi", chat=-777))   # a group that is not ours
        await t.send(other)
        return dm, other
    dm, other = run(go())
    assert sq.jobs(t) == [] and reacts_on(t, dm) == [] and reacts_on(t, other) == [] and t.bot.texts() == []


# ------------------------------------------------------------------ gate, flood, failures
def test_quote_closed_add_gate_notice_then_posts_once(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        t.h._flood_until = t.clock.now() + 2400
        await sq.quote(t, src, drain=False)
        assert t.bot.texts()[-1] == qf.M5.format(m=40)
        await t.drain()
    run(go())
    assert len(sq.sent_stickers(t)) == 1


def test_quote_flood_on_add_does_not_render_twice(tmp_path, monkeypatch):
    import fakebot
    t = make(tmp_path)
    calls = sq.count_renders(monkeypatch)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "first"))                            # creates the pack
        t.fake.fail_next["add"] = [fakebot.flood(5)]
        await sq.quote(t, await sq.say(t, "second"))
    run(go())
    assert len(calls) == 2 and len(sq.sent_stickers(t)) == 2 and len(sq.rows(t)) == 2


def test_quote_send_failure_records_nothing_and_a_repeat_posts(tmp_path):
    import fakebot
    t = make(tmp_path)
    real = t.fake.send_sticker

    async def refuse(chat_id, sticker, **kw):
        raise fakebot.bad("wrong file identifier")
    t.fake.send_sticker = refuse

    async def go():
        await t.h.start()
        src = await sq.say(t, "hello")
        await sq.quote(t, src)
        assert t.store.db.execute("SELECT COUNT(*) FROM quote_posts").fetchone()[0] == 0 and len(sq.rows(t)) == 1
        t.fake.send_sticker = real
        await sq.quote(t, src)
    run(go())
    assert t.store.db.execute("SELECT COUNT(*) FROM quote_posts").fetchone()[0] == 1
    assert len(sq.uploads(t)) == 1


def test_quote_flat_sticker_refused_fails_cleanly(tmp_path):
    import fakebot
    t = make(tmp_path)
    t.fake.fail_next["create"] = [fakebot.bad("STICKER_PNG_DIMENSIONS")] * 8

    async def go():
        await t.h.start()
        return await sq.quote(t, await sq.say(t, "hello"))
    cmd = run(go())
    assert reacts_on(t, cmd) == ["👀", "👎"] and sq.sent_stickers(t) == [] and sq.rows(t) == []


def test_quote_keywords_carry_no_text_and_no_name(tmp_path):
    t = make(tmp_path)

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "zebra giraffe secrets"))
        await sq.quote(t, await sq.say(t, "okapi lemur"))
    run(go())
    kws = []
    for n, m in t.bot.sent:
        if n == "CreateNewStickerSet":
            kws += [k for s in m.stickers for k in (s.keywords or [])]
        elif n == "AddStickerToSet":
            kws += list(m.sticker.keywords or [])
    blob = " ".join(kws).lower()
    assert not any(w in blob for w in ("zebra", "giraffe", "secrets", "okapi", "lemur", "ann"))


def test_quote_never_identified(tmp_path):
    seen = []

    def spy(app):
        async def identify(ctx):
            seen.append(ctx.job["uid"])
        app.hooks.on("identify", identify)

    t = make(tmp_path, ("spy", spy))

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hello"))
        await t.send(t.msg(user=RANDO, **t.sticker("plain")))
        await t.drain()
    run(go())
    assert seen == ["plain"] and len(sq.rows(t)) == 2


def test_quote_emoji_argument(tmp_path):
    t = make(tmp_path, environ={"QUOTE_EMOJI": "🗨"})

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "one"), args="😂")
        await sq.quote(t, await sq.say(t, "two"))
    run(go())
    assert [r["emoji"] for r in sq.rows(t)] == ["😂", "🗨"]


def test_quote_bad_emoji_setting_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        make(tmp_path, environ={"QUOTE_EMOJI": "abc"})


def test_quote_long_and_hostile_text_is_bounded(tmp_path):
    t = make(tmp_path)
    texts = ["x" * 4096, "😀" * 1500, "a‮b\u0000c​d" * 300, "\n" * 50 + "z" + "\n" * 50, "<b>&amp;</b> " * 200]

    async def go():
        await t.h.start()
        for tx in texts:
            await sq.quote(t, await sq.say(t, tx[:4096]), user=OWNER, drain=False)
        assert all(len(j["payload"]) < 16 * 1024 for j in sq.jobs(t))
        await t.drain()
    run(go())
    assert len(sq.rows(t)) == len(texts) and t.h.stats["ok"] == len(texts)


def test_quote_min_height_pads_canvas(tmp_path):
    t = make(tmp_path, environ={"QUOTE_MIN_HEIGHT": "300"})

    async def go():
        await t.h.start()
        await sq.quote(t, await sq.say(t, "hi"))
    run(go())
    img = sq.last_upload_image(t)
    assert img.width == 512 and img.height >= 300


def test_quote_logs_and_alerts_carry_no_text_or_name(tmp_path, caplog):
    t = make(tmp_path)
    word, who = "pineapplexyz", "Quentin"
    with caplog.at_level(logging.DEBUG):
        async def go():
            await t.h.start()
            src = await sq.say(t, f"{word} for everyone", name=who)
            await sq.quote(t, src)
            await sq.quote(t, src)
        run(go())
    blob = " ".join(r.getMessage() for r in caplog.records)
    assert word not in blob and who not in blob and "quote" in blob.lower()
    assert all(word not in x and who not in x for x in t.bot.texts() if not x.startswith("New pack"))


def test_quote_fonts_missing_alert_then_resolved(tmp_path, monkeypatch):
    t = make(tmp_path)

    async def go():
        monkeypatch.setattr(richtext, "health", lambda: {"raqm": 1, "emoji": 0, "text": 1})
        await t.h.start()
        await t.app.hooks.fire("startup")
        assert any("quote rendering is degraded" in x and "emoji_font=0" in x for x in t.bot.texts())
        monkeypatch.setattr(richtext, "health", lambda: {"raqm": 1, "emoji": 1, "text": 1})
        await t.app.hooks.fire("startup")
    run(go())
    assert "quote-fonts" not in t.app._alert_last                          # resolved: it may alert again at once
