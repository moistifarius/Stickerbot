"""Unit tests of the quote source: UTF-16 offsets, spoiler masks, text preparation, identity, /text arguments."""
import json
from types import SimpleNamespace

import pytest

from stickerbot.features.quote import caption, source as src


def spoiler(offset, length):
    return SimpleNamespace(type="spoiler", offset=offset, length=length)


def test_u16_to_cp_after_astral_characters():
    s = "a😀b😀c"
    assert [src.u16_to_cp(s, o) for o in (0, 1, 3, 4, 6, 7, 99)] == [0, 1, 2, 3, 4, 5, 5]


def test_spoiler_mask_masks_whole_clusters():
    s = "a😀b"
    mask = src.spoiler_mask(s, [spoiler(1, 2)])                       # the emoji is 2 UTF-16 units
    assert mask == [False, True, False]
    assert src.spoiler_mask(s, [SimpleNamespace(type="bold", offset=0, length=3)]) == [False] * 3
    assert src.spoiler_mask(s, None) == [False] * 3
    # a mask covering one half of a cluster hides the whole cluster
    z = "éx"
    assert src.apply_mask(z, [True, False, False]) == src.BLOCK + "x"


def test_apply_mask_keeps_whitespace():
    assert src.apply_mask("ab cd", [True, True, True, True, False]) == src.BLOCK * 2 + " " + src.BLOCK + "d"


def test_apply_mask_drop_removes_clusters():
    t = "keep 😀 secret end"
    m = [t.index("secret") <= i < t.index("secret") + 6 for i in range(len(t))]
    assert src.apply_mask(t, m, drop=True) == "keep 😀  end"
    assert "secret" not in src.apply_mask("a secret b", [False, False] + [True] * 6 + [False] * 2, drop=True)


def test_prepare_is_idempotent_and_bounds_json_size():
    for t in ("  hi  \n\n\n\n there \n", "\n\nx\n\n", "😀" * 1500, "\u0000‮" * 100 + "ok", "é" * 5000):
        once = src.prepare(t)
        assert src.prepare(once) == once
        assert len(json.dumps(once)) <= src.MAX_TEXT_JSON
    assert src.prepare("a  \n\n\n\nb") == "a\n\nb"
    assert src.prepare("😀" * 1500).endswith("…")


def _msg(text, name="Ann", msg_id=5, chat=-1):
    return SimpleNamespace(
        text=text, entities=None, caption=None, caption_entities=None, forward_origin=None, sender_chat=None,
        from_user=SimpleNamespace(id=1, full_name=name), chat=SimpleNamespace(id=chat), message_id=msg_id,
        forum_topic_created=None)


def _cmd(reply):
    return SimpleNamespace(reply_to_message=reply, external_reply=None, quote=None, chat=SimpleNamespace(id=-1), message_id=9)


def test_identity_depends_on_text_not_on_name():
    a = src.quote_source(_cmd(_msg("same", "Ann")))
    b = src.quote_source(_cmd(_msg("same", "Annabel")))
    c = src.quote_source(_cmd(_msg("other", "Ann")))
    d = src.quote_source(_cmd(_msg("same", "Ann", msg_id=6)))
    assert src.identity(a) == src.identity(b) != src.identity(c)
    assert src.identity(a) != src.identity(d)
    assert src.identity(a).startswith("-1:5:") and len(src.identity(a).split(":")[2]) == 12


def test_no_reply_and_no_text_raise():
    with pytest.raises(src.NoReply):
        src.quote_source(_cmd(None))
    with pytest.raises(src.NoText):
        src.quote_source(_cmd(_msg(None)))
    with pytest.raises(src.NoText):
        src.quote_source(_cmd(_msg("​‮  ")))                 # nothing visible is left


def test_name_is_cleaned():
    s = src.quote_source(_cmd(_msg("x", "  A‮​nn \n  Smith  ")))
    assert s.name == "Ann Smith" and src.quote_source(_cmd(_msg("x", ""))).name == "?"
    assert len(src.quote_source(_cmd(_msg("x", "n" * 500))).name) <= src.MAX_NAME_CHARS + 1


def test_parse_args_options_once_per_class():
    p = caption.parse_args
    assert p("hello") == ("bottom", False, "hello")
    assert p("top: hello") == ("top", False, "hello")
    assert p("RAW: Center: hi there") == ("center", True, "hi there")
    assert p("bottom: top: x") == ("bottom", False, "top: x")
    assert p("raw: raw: x") == ("bottom", True, "raw: x")
    assert p("top:no space") == ("top", False, "no space")
    assert p("hello top: x") == ("bottom", False, "hello top: x")
    assert p("") == ("bottom", False, "") and p(None) == ("bottom", False, "")


def test_normalize_collapses_whitespace_and_uppercases():
    n = caption.normalize
    assert n("  hello   world \n\n  second\tline  ", upper=True) == "HELLO WORLD\nSECOND LINE"
    assert n("Keep Case", upper=False) == "Keep Case"
    assert n("a‮b​c", upper=False) == "abc"
    assert len(n("x" * 1000, upper=False)) <= caption.MAX_CHARS + 1
