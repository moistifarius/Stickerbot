"""Query language, ranking SQL and hostile input."""
import random
import re
from pathlib import Path

import pytest

from stickerbot.features.search import query as Q
from stickerbot.keywords import emoji_words

import support_search as ss
from helpers import FRIEND, OWNER, RANDO, run

EW = emoji_words()


def parse(text):
    return Q.parse_query(text, EW)


# ------------------------------------------------------------------ parser (pure)
def test_parse_words_emoji_filters_sort():
    q = parse('From:"Luke S" pack:cats "new" top 🐱cat DOG')
    assert q.from_ == [["luke"]] and q.pack == [["cats"]]
    assert q.words == ["new", "cat", "dog"] and q.emoji == ["🐱"] and q.sort == "top" and not q.browse


@pytest.mark.parametrize("text", [None, "", "from:", "pack:\"", '"', "!!!", "a", "new", "top new", "from:luke"])
def test_parse_degenerate_input_is_browse(text):
    assert parse(text).browse


def test_parse_limits_terms_lengths_and_query_max():
    q = parse(" ".join(f"w{i}x" for i in range(30)) + " " + "z" * 40)
    assert len(q.words) == Q.MAX_TERMS
    assert all(len(w) <= Q.MAX_TERM_LEN for w in parse("z" * 40).words)
    assert parse("cat " * 100 + "needle").words == ["cat"]                # text beyond QUERY_MAX is ignored
    assert len(parse(" ".join(f"from:p{i}x" for i in range(30))).from_) == Q.MAX_TERMS
    assert len(parse("🐱🐶🐭🐹🐰🦊🐻🐼🐨🐯🦁").emoji) == Q.MAX_TERMS


def test_from_me_is_a_switch_and_quoted_me_is_a_name():
    assert parse("From:ME").me and not parse("From:ME").from_
    q = parse('from:"me"')
    assert not q.me and q.from_ == [["me"]]
    assert parse("from:@luke").from_ == [["luke"]]


def test_fts_operators_are_plain_words():
    q = parse("NOT cat OR dog kw:cat cat* -cat")
    assert "not" in q.words and "or" in q.words and all(re.fullmatch(r"[^\W_]+", w) for w in q.words)
    assert Q.fts_term('a"b') == '"a""b"' and Q.fts_term("ca", True) == '"ca"*'
    assert Q.fts_all(['"a"', '"b"'], ("kw", "emo")) == '{kw emo} : ("a" AND "b")'


def test_no_user_text_reaches_match_unquoted():
    ok = re.compile(r'^(?:\{[a-z ]+\} : )?[(]?(?:"(?:[^"]|"")*"\*?|\s|AND|OR|[()])*$')
    rnd = random.Random(7)
    alphabet = list('ab "*:-()+^{}OR AND NOT NEAR ') + ["🐱", "‍", "from:", "pack:"]
    for _ in range(2000):
        text = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 40)))
        sql, p = Q.build_sql(parse(text), EW, limit=5, offset=0, user_id=1)
        for k, v in p.items():
            if k.startswith(("m", "f_")) and k not in ("me",):
                assert ok.match(v), (text, k, v)


# ------------------------------------------------------------------ ranking over a real catalogue
async def ranking_set(t):
    r = {}
    r["emoji"] = await ss.add(t, "r1", emoji="🐱", title="Plain", set_name="p1")
    r["related"] = await ss.add(t, "r2", emoji="😺", title="Plain", set_name="p1")
    r["word"] = await ss.add(t, "r3", emoji="😂", caption="my cat is angry", title="Plain", set_name="p1")
    r["prefix"] = await ss.add(t, "r4", emoji="😂", caption="category theory", title="Plain", set_name="p1")
    r["pack"] = await ss.add(t, "r5", emoji="😂", title="Cat Memes", set_name="p2")
    r["adder"] = await ss.add(t, "r6", emoji="😂", user=FRIEND, name="Catherine Zed", title="Plain", set_name="p1")
    r["other"] = await ss.add(t, "r7", emoji="🍕", user=FRIEND, name="Luke Skywalker", title="Plain", set_name="p1")
    return r


def ids_of(t, text, **kw):
    kw.setdefault("limit", 50)
    return [h.id for h in Q.run(t.store, EW, text, **kw).hits]


def tiers_of(t, text, **kw):
    return {h.id: h.tier for h in Q.run(t.store, EW, text, limit=50, **kw).hits}


def test_rank_tiers_emoji_word_prefix_pack_adder(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ranking_set(t)

    r = run(go())
    tiers = tiers_of(t, "cat")
    assert tiers == {r["emoji"]: 1, r["related"]: 1, r["word"]: 1, r["prefix"]: 2, r["pack"]: 3, r["adder"]: 4}
    assert ids_of(t, "cat")[-2:] == [r["pack"], r["adder"]]                 # worse tiers come last
    # the emoji itself: tier 0 first, the related name-word hits follow
    assert ids_of(t, "🐱")[0] == r["emoji"] and tiers_of(t, "🐱")[r["emoji"]] == 0
    assert r["other"] not in ids_of(t, "🐱")
    assert ids_of(t, "ca")[:3] and set(ids_of(t, "ca")) >= {r["emoji"], r["word"], r["prefix"]}
    assert all(v >= 1 for v in tiers_of(t, "🐱😂").values())                    # nobody carries both: only related hits
    assert ids_of(t, "nosuchword") == []


def test_emoji_match_ignores_tone_selector_and_gender(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        a = await ss.add(t, "e1", emoji="👍🏽❤️")
        b = await ss.add(t, "e2", emoji="🤦🏽‍♀️")
        return a, b

    a, b = run(go())
    for q in ("👍", "👍🏿", "❤"):
        assert a in ids_of(t, q), q
    for q in ("🤦", "🤦‍♂️"):
        assert b in ids_of(t, q), q


def test_words_fold_case_diacritics_punctuation_and_emoji_words(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        a = await ss.add(t, "w1", caption="Café olé", emoji="🍕")
        b = await ss.add(t, "w2", emoji="😂")
        c = await ss.add(t, "w3", emoji="🍕")
        t.store.db.execute("INSERT INTO search_fts(rowid,kw,emo,pack,who) VALUES (999,'zzonlyextra','','','')")
        return a, b, c

    a, b, c = run(go())
    for q in ("CAFÉ", "cafe ole", "  cafe!! ", "ＣＡＦＥ"):
        assert ids_of(t, q) == [a], q
    assert b in ids_of(t, "laugh") and a not in ids_of(t, "laugh")
    assert c in ids_of(t, "pizza")


def test_filters_from_pack_and_combinations(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        return await ranking_set(t)

    r = run(go())
    assert set(ids_of(t, "from:luke")) == {r["other"]}
    assert set(ids_of(t, "from:@Luke pizza")) == {r["other"]}
    assert set(ids_of(t, "from:luke from:catherine")) == {r["other"], r["adder"]}          # OR
    assert set(ids_of(t, 'pack:"cat memes"')) == {r["pack"]}
    assert ids_of(t, "pack:nosuch cat") == []
    assert set(ids_of(t, "from:me", user_id=FRIEND)) == {r["adder"], r["other"]}
    assert ids_of(t, "from:me") == []                                        # no asker: matches nothing
    assert ids_of(t, 'from:"me"', user_id=FRIEND) == []                      # quoted: the NAME "me"


def test_sort_switches_quoted_literals_and_browse_order(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        r = await ranking_set(t)
        await ss.use(t, r["prefix"], 3)
        await ss.use(t, r["pack"], 1)
        return r

    r = run(go())
    assert ids_of(t, "new")[:2] == [r["other"], r["adder"]]                  # newest (ord DESC) first
    assert ids_of(t, "top")[:2] == [r["prefix"], r["pack"]]
    assert ids_of(t, "cat top")[:2] == [r["prefix"], r["pack"]]
    assert ids_of(t, "")[:2] == [r["prefix"], r["pack"]]                     # browse: most used, then newest
    assert ids_of(t, "cat new")[0] == r["adder"]
    assert ids_of(t, '"new"') == []                                          # the WORD new


def test_formats_before_and_suspect_filters(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        s = await ss.add(t, "f1", fmt="static")
        a = await ss.add(t, "f2", fmt="animated")
        v = await ss.add(t, "f3", fmt="video")
        return s, a, v

    s, a, v = run(go())
    assert set(ids_of(t, "")) == {s, a, v}
    assert set(ids_of(t, "", formats=("static",))) == {s}
    assert set(ids_of(t, "", formats=("animated", "video"))) == {a, v}
    ordv = t.store.sticker(v)["ord"]
    assert set(ids_of(t, "", before=ordv)) == {s, a}
    t.store.db.execute("INSERT INTO search_suspect VALUES(?, 'p', 'f', 1, 0, 100)", (a,))
    assert set(ids_of(t, "", now=50)) == {s, v} and set(ids_of(t, "", now=150)) == {s, a, v}
    assert set(ids_of(t, "")) == {s, a, v}                                   # now=None: no suspect filter


def test_hostile_query_strings_never_raise(tmp_path):
    t = ss.mk(tmp_path)

    async def go():
        await t.h.start()
        await ss.add(t, "h1", emoji="🐱", caption="cat")

    run(go())
    hostile = ['"', '""', "'", "' OR 1=1 --", '") UNION SELECT 1 --', "*", "cat*", "NOT", "NEAR(a b)", "a:b", "{kw}:cat",
               "^cat", "-cat", "(", ")", "\x00", "cat\x00dog", "‍", "‍🐱‍", "🏴󠁧󠁢󠁥󠁮󠁧󠁿", "️", "from:\x00",
               "pack:'", "from:from:from:", "pack:" * 50, '"' * 300, "🐱" * 500, "a" * 5000, "%", "_", "\\", "cat OR", "AND",
               "sticker_fts", "from:me from:me", "top top new new"]
    rnd = random.Random(1234)
    alphabet = list('ab "*:-()^{}\'') + ["🐱", "‍", "️", "from:", "pack:", "new", "top", "\x00", "é", "猫"]
    randoms = ["".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 30))) for _ in range(20000)]
    for text in hostile + randoms:
        Q.run(t.store, EW, text, user_id=OWNER, formats=("static",), now=1.0, before=10**9)
        Q.run(t.store, EW, text)
    assert t.store.db.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')") is not None
    assert ids_of(t, "cat")


def test_sql_of_the_query_module_reads_only_v_searchable_and_own_tables():
    src = "".join((Path(Q.__file__).parent / n).read_text() for n in ("query.py", "inline.py"))
    for table in ("stickers", "users", "usage", "packs", "sticker_uids", "members", "jobs"):
        assert not re.search(rf"\b(?:FROM|JOIN|INTO|UPDATE)\s+{table}\b", src, re.I), table
