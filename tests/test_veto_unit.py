"""Veto feature: pure logic and the offers table."""
import pytest

import helpers as hp
from helpers import GROUP, RANDO
from support_veto import mk, offers as rows

from stickerbot.features.veto import offers as of
from stickerbot.features.veto.panel import keyboard, per_row


def O(i, label="\U0001F602"):
    return of.Offer(i, i, GROUP, 1, label, 0, 60, 60, None, "open", None, None, 0, None)


def test_per_row_table():
    for n in range(1, 13):
        assert per_row(n, 8) == 4
    for lo, hi, want in ((13, 15, 5), (16, 18, 6), (19, 21, 7), (22, 24, 8)):
        for n in range(lo, hi + 1):
            assert per_row(n, 8) == want
    assert per_row(24, 4) == 4 and per_row(1, 1) == 1


def test_keyboard_order_text_and_data():
    kb = keyboard([O(3), O(1, ""), O(2)], 8)
    flat = [b for r in kb.inline_keyboard for b in r]
    assert [b.callback_data for b in flat] == ["v:1", "v:2", "v:3"]
    assert [b.text for b in flat] == ["❌", "❌ \U0001F602", "❌ \U0001F602"]
    big = keyboard([O(10 ** 17 + i) for i in range(24)], 8)
    assert [len(r) for r in big.inline_keyboard] == [8, 8, 8]
    assert all(len(b.callback_data.encode()) <= 64 for r in big.inline_keyboard for b in r)
    assert [len(r) for r in keyboard([O(i) for i in range(1, 13)], 8).inline_keyboard] == [4, 4, 4]


def test_ddl_passes_store_ensure_twice(tmp_path):
    h = mk(tmp_path)
    h.store.ensure(of.DDL, "veto")
    h.store.ensure(of.DDL, "veto")
    with pytest.raises(ValueError):
        h.store.ensure("CREATE TABLE other_x(a)", "veto")


def ofs(h, **kw):
    from stickerbot.app import KV
    return of.Offers(h.app, KV(h.store, "vt"), seconds=60, max_offers=kw.get("max", 3), limit=5, window=600)


def seed(h, n):
    """n active catalogue rows."""
    ids = []
    for i in range(n):
        h.store.db.execute("INSERT INTO stickers(source_uid, pack_name, pack_file_id, pack_uid, added_at, status, emoji) "
                           "VALUES(?,?,?,?,?,?,?)", (f"u{i}", "p", f"f{i}", f"pu{i}", 1, "active", "\U0001F602"))
        ids.append(h.store.db.execute("SELECT MAX(id) FROM stickers").fetchone()[0])
    return ids


def test_claim_results_table(tmp_path):
    h = mk(tmp_path)
    ids = seed(h, 3)
    os_ = ofs(h)
    a = os_.create(ids[0], GROUP, 1, "")
    assert os_.claim(a, -5, RANDO, False)[0] == "late"                 # other chat
    assert os_.claim(999, GROUP, RANDO, False)[0] == "late"
    r, o = os_.claim(a, GROUP, RANDO, False)
    assert r == "ok" and o.state == "vetoed" and o.vetoed_by == RANDO
    assert h.store.db.execute("SELECT COUNT(*) FROM veto_offers WHERE state='vetoed'").fetchone()[0] == 1
    assert os_.claim(a, GROUP, RANDO, False)[0] == "already"
    h.store.db.execute("UPDATE veto_offers SET state='closed' WHERE id=?", (a,))
    assert os_.claim(a, GROUP, RANDO, False)[0] == "already"
    b = os_.create(ids[1], GROUP, 1, "")
    h.store.db.execute("UPDATE veto_offers SET state='expired' WHERE id=?", (b,))
    assert os_.claim(b, GROUP, RANDO, False)[0] == "late"
    h.store.db.execute("UPDATE veto_offers SET state='dropped' WHERE id=?", (b,))
    assert os_.claim(b, GROUP, RANDO, False)[0] == "late"
    c = os_.create(ids[2], GROUP, 1, "")
    h.clock.advance(61)
    assert os_.claim(c, GROUP, RANDO, False)[0] == "late"


def test_open_predicate_bounds(tmp_path):
    h = mk(tmp_path)
    ids = seed(h, 1)
    os_ = ofs(h)
    t0 = h.clock.now()
    os_.create(ids[0], GROUP, 1, "")
    assert len(os_.open()) == 1
    h.clock.t = t0 + 59.99
    assert len(os_.open()) == 1
    h.clock.t = t0 + 60
    assert os_.open() == []                       # deadline > now is strict
    h.clock.t = t0 - 0.01
    assert os_.open() == []                       # deadline more than `seconds` ahead
    h.clock.t = t0
    assert len(os_.open()) == 1


def test_request_rules(tmp_path):
    h = mk(tmp_path)
    ids = seed(h, 3)
    os_ = ofs(h)
    jobs = lambda: h.store.db.execute("SELECT COUNT(*) FROM jobs WHERE op='remove'").fetchone()[0]  # noqa: E731
    a = os_.create(ids[0], GROUP, 1, "")
    h.store.db.execute("UPDATE veto_offers SET state='vetoed', vetoed_by=?, closed_at=? WHERE id=?", (RANDO, h.clock.now(), a))
    h.store.db.execute("UPDATE stickers SET status='removed' WHERE id=?", (ids[0],))
    os_.request(os_.get(a))
    assert os_.get(a).requested == 1 and jobs() == 0
    b = os_.create(ids[1], GROUP, 1, "")
    h.store.db.execute("UPDATE veto_offers SET state='vetoed', vetoed_by=? WHERE id=?", (RANDO, b))
    h.store.db.execute("UPDATE stickers SET pending='retag' WHERE id=?", (ids[1],))
    os_.request(os_.get(b))
    assert os_.get(b).requested == 0 and jobs() == 0
    c = os_.create(ids[2], GROUP, 1, "")
    h.store.db.execute("UPDATE veto_offers SET state='vetoed', vetoed_by=? WHERE id=?", (RANDO, c))
    os_.request(os_.get(c))
    got = os_.get(c)
    assert got.requested == 1 and got.batch_id is not None and jobs() == 1


def test_drop_overflow_keeps_newest(tmp_path):
    h = mk(tmp_path)
    ids = seed(h, 5)
    os_ = ofs(h, max=3)
    made = [os_.create(i, GROUP, 1, "") for i in ids]
    st = {o["id"]: o["state"] for o in rows(h)}
    assert [st[m] for m in made] == ["dropped", "dropped", "open", "open", "open"]
    assert os_.create(ids[4], GROUP, 1, "") is None            # one open offer per sticker


def test_prune_keeps_a_day(tmp_path):
    h = mk(tmp_path)
    ids = seed(h, 3)
    os_ = ofs(h)
    t0 = h.clock.now()
    a, b = os_.create(ids[0], GROUP, 1, ""), os_.create(ids[1], GROUP, 1, "")
    h.store.db.execute("UPDATE veto_offers SET state='expired', closed_at=? WHERE id=?", (t0 - 86401, a))
    h.store.db.execute("UPDATE veto_offers SET state='expired', closed_at=? WHERE id=?", (t0 - 100, b))
    c = os_.create(ids[2], GROUP, 1, "")
    assert os_.prune() == 1
    assert {o["id"] for o in rows(h)} == {b, c}


def test_settings_range_checks(tmp_path):
    cases = {"VETO_SECONDS": (9, 601), "VETO_MAX_OFFERS": (0, 65), "VETO_PER_ROW": (0, 9),
             "VETO_PANEL_SECONDS": (4, 601), "VETO_SWEEP_SECONDS": (0.5, 31), "VETO_LIMIT": (-1, 1001),
             "VETO_LIMIT_WINDOW": (59, 86401)}
    n = 0
    for var, bad_values in cases.items():
        for v in bad_values:
            n += 1
            d = tmp_path / f"c{n}"
            d.mkdir()
            assert mk(d, **{var: v}).app.features["failed"] == ["veto"], (var, v)
    d = tmp_path / "ok"
    d.mkdir()
    assert mk(d).app.features["loaded"] == ["veto"]
