"""Pure logic of the ignore feature: grammar helpers, table access, the admit decision, the pause value."""
import math

import pytest

from stickerbot.clock import ManualClock
from stickerbot.features import ignore as ig
from stickerbot.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "s.db", clock=ManualClock())
    s.ensure(ig.DDL, "ignore")
    return s


def job(**kw):
    return {"origin": "hoover", "user_id": 5, "set_name": "Memes", **kw}


@pytest.mark.parametrize("tok,want", [
    ("Cats", "Cats"), ("a_b9", "a_b9"), ("9cats", None), ("_x", None), ("a-b", None), ("", None), ("a" * 65, None),
    ("https://t.me/addstickers/Cats", "Cats"), ("t.me/addstickers/Cats/", "Cats"),
    ("http://telegram.me/addstickers/Cats?x=1", "Cats"), ("tg://addstickers?set=Cats", "Cats"),
    ("HTTPS://T.ME/ADDSTICKERS/Cats", "Cats"), ("https://t.me/addstickers/9x", None), ("https://evil.example/addstickers/Cats", None),
])
def test_parse_pack(tok, want):
    assert ig.parse_pack(tok) == want


@pytest.mark.parametrize("args,want", [
    ("", None), ("  ", None), ("1", 1), ("43200", 43200), ("0", False), ("43201", False), ("99999", False),
    ("100000", False), ("-5", False), ("1.5", False), ("30m", False), ("5 6", False), ("٣", False), ("5\n", 5),
])
def test_pause_minutes(args, want):
    assert ig.pause_minutes(args) == want


def test_pause_value_validation(store):
    for bad in ("x", 3, [], {}, {"until": None}, {"until": None, "by": 1, "at": 0, "x": 1},
                {"until": "1", "by": 1, "at": 0}, {"until": True, "by": 1, "at": 0}, {"until": None, "by": True, "at": 0},
                {"until": None, "by": 1, "at": None}, {"until": float("inf"), "by": 1, "at": 0},
                {"until": None, "by": 1, "at": float("nan")}):
        store.put("ignore:pause", bad)
        with pytest.raises(ig.Unreadable):
            ig.get_pause(store)
        with pytest.raises(ig.Unreadable):
            ig.decide(store, job(), 0)                         # fail closed: the exception reaches the hook runner
    ig.set_pause(store, until=None, by=1, now=3.0)              # overwriting repairs without reading
    assert ig.get_pause(store) == ig.Pause(None, 1, 3.0)
    ig.clear_pause(store)
    assert ig.get_pause(store) is None


def test_decide_order_and_origins(store):
    ig.add_rule(store, ig.pack_target("MEMES"), by=1, now=0)
    ig.add_rule(store, ig.user_target(5), by=1, now=0)
    assert ig.decide(store, job(), 0) == "ignored-user"          # person first on a double match
    assert ig.decide(store, job(user_id=6), 0) == "ignored-pack"
    assert ig.decide(store, job(user_id=6, set_name="memes"), 0) == "ignored-pack"
    assert ig.decide(store, job(user_id=6, set_name="Other"), 0) is None
    assert ig.decide(store, job(user_id=None, set_name=None), 0) is None
    for origin in ("dm", "steal", "grab", "command", "gallery", "rebuild", None):
        assert ig.decide(store, job(origin=origin), 0) is None
    ig.set_pause(store, until=100, by=1, now=0)
    assert ig.decide(store, job(), 99.9) == "paused"
    assert ig.decide(store, job(), 100) == "ignored-user"        # the pause is over; the lists still apply
    assert ig.decide(store, job(origin="steal"), 50) is None
    ig.set_pause(store, until=None, by=1, now=0)
    assert ig.decide(store, job(user_id=9, set_name="x"), 1e12) == "paused"


def test_a_pack_value_is_never_confused_with_a_user_value(store):
    ig.add_rule(store, ig.pack_target("a123"), by=1, now=0)
    assert ig.decide(store, job(user_id=123, set_name=None), 0) is None
    ig.add_rule(store, ig.user_target(123), by=1, now=0)
    assert ig.decide(store, job(user_id=1, set_name="x"), 0) is None


def test_add_remove_count_and_cap(store):
    assert ig.add_rule(store, ig.pack_target("A"), by=1, now=1) == (1, True)
    assert ig.add_rule(store, ig.pack_target("a"), by=2, now=2) == (1, False)
    assert store.db.execute("SELECT added_by, label FROM ignore_rules").fetchone()[:] == (1, "A")
    assert ig.add_rule(store, ig.user_target(7, "Zed"), by=1, now=1) == (2, True)
    assert ig.counts(store) == (1, 1)
    assert ig.remove_rule(store, rule_id=1).value == "a"
    assert ig.remove_rule(store, rule_id=1) is None
    assert ig.remove_rule(store, target=ig.user_target(7)).label == "Zed"
    assert ig.add_rule(store, ig.pack_target("B"), by=1, now=1)[0] == 3       # ids are never reused
    with store.tx():
        for i in range(499):
            store.db.execute("INSERT INTO ignore_rules(kind,value,label,added_by,added_at) VALUES('pack',?,'',1,0)", (f"x{i}",))
    with pytest.raises(ig.ListFull):
        ig.add_rule(store, ig.pack_target("new"), by=1, now=0)
    assert ig.add_rule(store, ig.pack_target("x4"), by=1, now=0)[1] is False


def test_table_rejects_bad_rows(store):
    import sqlite3
    for args in (("x", "a"), ("pack", "")):
        with pytest.raises(sqlite3.IntegrityError):
            store.db.execute("INSERT INTO ignore_rules(kind,value,added_by,added_at) VALUES(?,?,1,0)", args)


def test_ddl_is_owned_by_the_feature(store):
    from stickerbot.store import ddl_names
    assert ddl_names(ig.DDL) == ["ignore_rules"]
    with pytest.raises(ValueError):
        store.ensure("CREATE TABLE IF NOT EXISTS other_x(a INTEGER)", "ignore")


def test_render_list_escapes_and_orders(store):
    ig.add_rule(store, ig.user_target(7, "<i>Zed</i>"), by=1, now=0)
    ig.add_rule(store, ig.pack_target("Cats"), by=1, now=0)
    text = ig.render_list(store, 0, lambda u: "<u>", lambda r: r.label)
    assert text.index("Ignored packs") < text.index("Ignored people") and "&lt;i&gt;Zed&lt;/i&gt;" in text
    assert "(by &lt;u&gt;)" in text and "<u>" not in text.replace("&lt;u&gt;", "")


def test_state_text(store):
    who = lambda u: "Al"
    assert ig.state_text(store, 0, who) == "on"
    ig.set_pause(store, until=61, by=1, now=0)
    assert ig.state_text(store, 0, who) == "paused, 2 min left (by Al)"
    assert ig.state_text(store, 61, who) == "on"
    store.put("ignore:pause", "bad")
    assert "unreadable" in ig.state_text(store, 0, who)
