"""Telegram contract: every call the bot makes is checked against the documented limits.

Sources: research/02, 09 (caps, reaction list, byte caps, keyword budget, inline limits). These tests cannot
prove what Telegram DOES (see docs/LIVE_CHECKS.md); they prove the bot never SENDS something Telegram's own
documentation says is invalid.
"""
import re

import pytest
from aiogram.types import InputSticker

from stickerbot import keywords as kw
from stickerbot.app import ALLOWED_UPDATES, REACTION_EMOJI
from stickerbot.features import discover

import helpers as hp
from helpers import FRIEND, OWNER, RANDO, H, run

NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def test_the_reaction_list_is_exactly_telegrams_73_and_has_no_variation_selector_forms():
    assert len(REACTION_EMOJI) == 73
    assert all("️" not in e for e in REACTION_EMOJI)     # the doc lists U+2764, not U+2764 U+FE0F
    assert not REACTION_EMOJI & {"✅", "❌", "♻"}                # the three a bot may NOT use


def test_react_sends_the_canonical_string_whatever_form_the_caller_used(tmp_path):
    t = H(tmp_path)

    async def go():
        await t.h.start()
        assert await t.app.react(hp.GROUP, 1, "❤️")  # heart WITH the selector
        assert await t.app.react(hp.GROUP, 2, "\U0001f54a️")
        assert not await t.app.react(hp.GROUP, 3, "❌")     # a cross is not allowed
        assert not await t.app.react(hp.GROUP, 4, "✅")

    run(go())
    assert t.bot.reacts() == ["❤", "\U0001f54a"]


def test_allowed_updates_are_exactly_what_the_handlers_need():
    assert set(ALLOWED_UPDATES) == {"message", "callback_query", "inline_query", "chosen_inline_result",
                                    "my_chat_member"}
    assert "message_reaction" not in ALLOWED_UPDATES            # the bot never reads reactions (needs admin)


def test_command_menu_obeys_botcommand_limits(tmp_path):
    t = H(tmp_path, features=discover())
    for scope, cmds in t.app.command_menu():
        assert len(cmds) <= 100
        for c in cmds:
            assert re.fullmatch(r"[a-z0-9_]{1,32}", c.command), c.command
            assert 1 <= len(c.description) <= 256, c.command


def test_keyword_budget_never_exceeds_telegrams_limits():
    for words in (["a"] * 40, ["abcdefgh"] * 20, ["x" * 24] * 5, ["\U0001f431" * 10] * 8, []):
        got = kw.fit_telegram_keywords(words)
        assert len(got) <= 20
        assert sum(len(w) for w in got) <= 64            # Telegram counts characters, separators not counted
        assert kw.tg_len(got) <= 64                      # we budget more strictly (UTF-16 units + separators)
    assert len(kw.telegram_emoji_list("".join(["\U0001f431", "\U0001f436"] * 30))) <= 20
    assert kw.telegram_emoji_list("no emoji here") == ["\U0001f642"]


# ---------------------------------------------------------------------------------------- whole-run audit
def audit(method):
    """Raise AssertionError when one recorded Bot API method breaks a documented limit."""
    n = type(method).__name__
    if n == "SetMessageReaction":
        assert len(method.reaction) <= 1
        for r in method.reaction:
            assert r.emoji in REACTION_EMOJI, r.emoji
    elif n == "AnswerInlineQuery":
        assert len(method.results) <= 50
        assert method.is_personal is True
        assert len((method.next_offset or "").encode()) <= 64
        for r in method.results:
            assert 1 <= len(r.id.encode()) <= 64
    elif n == "AnswerCallbackQuery":
        assert len(method.text or "") <= 200
    elif n in ("CreateNewStickerSet", "AddStickerToSet", "ReplaceStickerInSet"):
        inputs = method.stickers if n == "CreateNewStickerSet" else [method.sticker]
        if n == "CreateNewStickerSet":
            assert 1 <= len(method.title) <= 64
            assert len(method.stickers) <= 50
        for i in inputs:
            assert isinstance(i, InputSticker) and i.format in ("static", "animated", "video")
            assert 1 <= len(i.emoji_list) <= 20
            assert len(i.keywords or []) <= 20 and sum(len(k) for k in (i.keywords or [])) <= 64
        name = method.name
        assert len(name) <= 64 and NAME_RE.match(name) and "__" not in name and name.endswith("_by_hooverbot")
    elif n in ("SetStickerKeywords",):
        assert len(method.keywords or []) <= 20 and sum(len(k) for k in (method.keywords or [])) <= 64
    elif n == "SetStickerSetTitle":
        assert 1 <= len(method.title) <= 64
    elif n == "SendMessage":
        assert 1 <= len(method.text) <= 4096
        for row in getattr(method.reply_markup, "inline_keyboard", []) or []:
            for b in row:
                assert len((b.callback_data or "").encode()) <= 64
    elif n == "SetMyCommands":
        assert all(1 <= len(c.description) <= 256 for c in method.commands)


def test_every_call_of_a_realistic_run_passes_the_audit(tmp_path):
    t = H(tmp_path, features=discover(), allowed_users={FRIEND})

    async def go():
        await t.h.start()
        await t.send(t.msg(user=RANDO, text="hello"))                       # becomes a member
        for i in range(6):
            await t.send(t.msg(user=RANDO, **t.sticker(f"s{i}", emoji="\U0001f431\U0001f436")))
        await t.send(t.msg(user=FRIEND, **t.sticker("v1", video=True)))
        await t.send(t.msg(user=FRIEND, **t.sticker("a1", animated=True)))
        await t.drain(advance=True)
        await t.bg()
        await t.dm(OWNER, "/packs")
        await t.dm(OWNER, "/help")
        await t.app.run_task_once("veto")
        for q in ("cat", "", "zzzz"):
            await t.feed(inline_query=hp.inline_query(RANDO, q))
        await t.feed(inline_query=hp.inline_query(hp.OTHER, "cat"))           # a stranger
        await t.feed(callback_query=hp.callback_query(RANDO, "v:999"))        # a stale veto button
        await t.feed(callback_query=hp.callback_query(RANDO, "zz:1"))         # nobody's button

    run(go())
    sent = [m for _, m in t.bot.sent]
    names = {type(m).__name__ for m in sent}
    for m in sent:
        audit(m)
    # not vacuous: the run really exercised the risky methods
    assert {"SetMessageReaction", "AnswerInlineQuery", "AnswerCallbackQuery"} <= names
    assert names & {"CreateNewStickerSet", "AddStickerToSet"}
    assert t.bot.of("AnswerInlineQuery") and all(m.is_personal for m in t.bot.of("AnswerInlineQuery"))
    assert len(t.bot.of("AnswerCallbackQuery")) == 2                           # every tap answered, even unclaimed ones


def test_full_pack_error_rolls_over_and_unknown_texts_are_not_taken_for_it():
    from stickerbot import errors
    for s in ("Bad Request: STICKERS_TOO_MUCH", "Bad Request: STICKERPACK_STICKERS_TOO_MUCH"):
        assert errors.is_full(s)
    for s in ("Too Many Requests: retry after 5", "Bad Request: sticker set name is already occupied",
              "Bad Request: STICKERSET_INVALID"):
        assert not errors.is_full(s)
    assert errors.is_name_taken("Bad Request: sticker set name is already occupied")
    for s in ("Bad Request: user not found", "Bad Request: have no access to the user",
              "Bad Request: PEER_ID_INVALID", "Bad Request: USER_ID_INVALID", "Forbidden: bot was blocked by the user"):
        assert errors.is_owner_unreachable(s)
    assert not errors.is_owner_unreachable("Bad Request: STICKER_FILE_INVALID")
    assert errors.is_not_modified("Bad Request: STICKERSET_NOT_MODIFIED")
