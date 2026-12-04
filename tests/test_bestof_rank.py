"""Best-of: pure logic (rank.py)."""
import pytest

from stickerbot.features.bestof import rank
from stickerbot.features.bestof.rank import Add, Cand, Drop, Replace


def c(i, uses, member=False, last=0, file=True):
    return Cand(i, uses, last, member, file)


def test_target_orders_by_uses_then_member_then_recent_then_id():
    got = rank.target([c(1, 5), c(2, 9), c(3, 5, member=True), c(4, 5, last=10), c(5, 1)], size=10, min_uses=2)
    assert got == [2, 3, 4, 1]                         # 5 is under min_uses; the member beats the others at 5 uses


def test_target_needs_a_file_for_entrants_only_and_cuts_at_size():
    got = rank.target([c(1, 9, file=False), c(2, 8, member=True, file=False), c(3, 7), c(4, 6)], size=2, min_uses=1)
    assert got == [2, 3]                               # 1 is no member and has no file: not a candidate
    assert rank.target([c(1, 3)], size=0, min_uses=1) == []
    assert rank.target([c(1, 0)], size=5, min_uses=0) == []     # a never-used sticker never ranks


def test_next_action_replaces_adds_and_drops():
    assert rank.next_action([1, 2, 3], [], 3) == Add(1)
    assert rank.next_action([1, 2, 3], [1, 2, 3], 3) is None
    assert rank.next_action([1, 2, 9], [1, 2, 3], 3) == Replace(3, 9)
    assert rank.next_action([1], [1, 2, 3], 2) == Drop(2)             # over size: a leaver nobody replaces goes
    assert rank.next_action([1, 2], [1, 3], 2) == Replace(3, 2)
    # room left and an entrant: add; leavers stay while the pack is not over size and nobody can replace
    assert rank.next_action([1, 2], [1, 3], 3) == Replace(3, 2)
    assert rank.next_action([1, 2, 5], [1, 3], 3, skip=[2, 5]) is None


def test_a_failing_entrant_never_makes_the_pack_shrink():
    # want [1,2], member 3 is a leaver, entrant 2 may not be tried: 3 stays (pack not over size)
    assert rank.next_action([1, 2], [1, 3], 2, skip=[2]) is None


def test_pending_counts_every_change_and_terminates():
    assert rank.pending([1, 2, 3], [], 3) == 3
    assert rank.pending([1, 2, 3], [1, 2, 3], 3) == 0
    assert rank.pending([1], [1, 2, 3, 4], 2) == 2
    assert rank.pending([4, 5], [1, 2], 2) == 2


def test_should_move_to_front_only_when_clearly_more_used():
    assert not rank.should_move_to_front(None, 0, 1, 1)
    assert not rank.should_move_to_front(1, 5, 1, 5)
    assert not rank.should_move_to_front(1, 5, 2, 5)         # a tie is left alone (no flapping)
    assert rank.should_move_to_front(1, 6, 2, 5)
    assert rank.should_move_to_front(1, 6, -1, 0)


@pytest.mark.parametrize("secs,text", [(0, "under a minute"), (59, "under a minute"), (60, "1 min"), (3599, "59 min"),
                                       (3600, "1 h"), (172799, "47 h"), (172800, "2 d"), (-5, "under a minute")])
def test_fmt_age(secs, text):
    assert rank.fmt_age(secs) == text


def test_render_states():
    top = [("😂", 7), ("🙂", 3)]
    ok = rank.render("ok", "best_1_by_x", 5, 120, 7200, top, 2)
    assert ok.splitlines() == ["Best-of pack: https://t.me/addstickers/best_1_by_x",
                               "5 of 120 stickers, refreshed 2 h ago.", "Most used in the group:", "1. 😂 7×", "2. 🙂 3×"]
    assert "not refreshed yet" in rank.render("ok", "p", 1, 120, None, top, 2)
    assert rank.render("none", None, 0, 120, None, [], 2).splitlines() == [
        "Best-of pack: not built yet.", "No sticker has been used 2 times in the group yet."]
    assert rank.render("missing", None, 0, 120, None, top, 2).startswith("Best-of pack: unavailable right now.")


def test_render_escapes_and_never_claims_an_order_or_names_people():
    out = rank.render("ok", "a<b>", 1, 5, 5, [("<i>", 1)], 1)
    assert "<b>" not in out and "&lt;b&gt;" in out and "&lt;i&gt;" in out
    assert "order" not in out.lower() and "ranked" not in out.lower()


def test_render_shows_at_most_ten_lines():
    out = rank.render("none", None, 0, 5, None, [("🙂", 20 - i) for i in range(15)], 1)
    assert len([ln for ln in out.splitlines() if ln[:1].isdigit()]) == rank.SHOW
