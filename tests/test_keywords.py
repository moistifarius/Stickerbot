from stickerbot.keywords import (
    build_keywords, emoji_words, split_emoji, telegram_emoji_list, tg_len, TG_MAX_KEYWORDS, TG_MAX_TOTAL,
)


def test_emoji_splitting():
    assert split_emoji("😂😭") == ["😂", "😭"]
    assert split_emoji("👍🏽❤️") == ["👍🏽", "❤️"]
    assert split_emoji("👨‍👩‍👧🇩🇪1️⃣") == ["👨‍👩‍👧", "🇩🇪", "1️⃣"]
    assert split_emoji(None) == [] and split_emoji(" ") == []


def test_telegram_emoji_list_splits_dedups_caps_and_defaults():
    assert telegram_emoji_list("😂😭😂") == ["😂", "😭"]
    assert telegram_emoji_list("") == ["🙂"] and telegram_emoji_list(None, default="🔥") == ["🔥"]
    assert telegram_emoji_list("abc") == ["🙂"]                       # not emoji at all
    many = "".join(chr(0x1F600 + i) for i in range(30))
    assert len(telegram_emoji_list(many)) == 20


def test_vendored_emoji_words_and_licence_exist():
    ew = emoji_words()
    assert "cat" in ew.name_words("🐱")
    from stickerbot.keywords import DATA_FILE
    assert (DATA_FILE.parent / "LICENSE-unicode.txt").read_text().strip()


def test_telegram_keywords_are_tags_emoji_names_pack_title_only():
    kw = build_keywords("Funny Cats", "FunnyCats_by_fStikBot", "🐱", "my friend Dave said no", "Dave Smith",
                        tags=["reaction"])
    tg = kw.telegram
    assert tg[0] == "reaction" and "cat" in tg and "funny" in tg and "cats" in tg
    assert "dave" not in tg and "smith" not in tg and "said" not in tg and "friend" not in tg   # no names, no captions
    assert not any("fstikbot" in w or w == "by" for w in tg)
    # ...but our own index keeps captions and the adder
    assert "dave" in kw.index["kw"] and "dave" in kw.index["who"] and "funny" in kw.index["pack"]


def test_telegram_keywords_respect_the_budget_counting_separators():
    kw = build_keywords("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar "
                        "papa quebec romeo sierra tango uniform victor whiskey", None, "😂🐱🐶", None, None,
                        tags=[f"tag{i}" for i in range(30)])
    tg = kw.telegram
    assert len(tg) <= TG_MAX_KEYWORDS and tg_len(tg) <= TG_MAX_TOTAL
    assert sum(len(w) for w in tg) + len(tg) - 1 <= TG_MAX_TOTAL        # separators are counted
    assert tg[0] == "tag0"                                             # priority order: tags first


def test_a_long_title_does_not_push_the_emoji_names_out():
    kw = build_keywords("a very long title " * 10 + "zebra", None, "🐱", None, None)
    assert "cat" in kw.telegram
