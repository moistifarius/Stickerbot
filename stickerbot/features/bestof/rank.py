"""Best-of: pure logic (no I/O). Ranking, the next pack change, and the text of /bestof."""
from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Iterable, Sequence

SHOW = 10   # lines in the /bestof answer


@dataclass(frozen=True)
class Cand:
    """One sticker that may be in the pack. `member` = it already has a Best-of copy."""
    id: int
    uses: int
    last_used: float
    member: bool
    has_file: bool       # archived original available (needed to make a copy)


@dataclass(frozen=True)
class Replace:
    leaver: int          # sticker id whose copy goes
    entrant: int


@dataclass(frozen=True)
class Add:
    entrant: int


@dataclass(frozen=True)
class Drop:
    leaver: int


Action = Replace | Add | Drop


def target(cands: Iterable[Cand], size: int, min_uses: int) -> list[int]:
    """The ids that should be in the pack, best first. A sticker needs `min_uses` uses; a non-member also
    needs its archived file. Ties go to current members (no churn), then to the most recent use, then id."""
    ok = [c for c in cands if c.uses >= max(1, min_uses) and (c.member or c.has_file)]
    ok.sort(key=lambda c: (-c.uses, 0 if c.member else 1, -(c.last_used or 0), c.id))
    return [c.id for c in ok[:max(0, size)]]


def next_action(want: Sequence[int], members: Sequence[int], size: int, skip: Iterable[int] = ()) -> Action | None:
    """The ONE next pack change, or None when membership is settled.

    `want`: target ids best first. `members`: sticker ids that have a copy (oldest first). `skip`: entrants
    that may not be tried now. A leaver is a member outside the target. Leavers are replaced by entrants;
    entrants fill free places; a leaver nobody replaces goes only while the pack is over `size` (a failing
    entrant never makes the pack shrink)."""
    want_set, have = set(want), set(members)
    skip = set(skip)
    leavers = [m for m in members if m not in want_set]
    entrants = [w for w in want if w not in have and w not in skip]
    if leavers and entrants:
        return Replace(leavers[0], entrants[0])
    if entrants and len(members) < size:
        return Add(entrants[0])
    if leavers and len(members) > size:
        return Drop(leavers[0])
    return None


def pending(want: Sequence[int], members: Sequence[int], size: int, skip: Iterable[int] = ()) -> int:
    """How many changes are still due (for /status); simulates next_action."""
    mem, n = list(members), 0
    while n < 1000:
        a = next_action(want, mem, size, skip)
        if a is None:
            return n
        if isinstance(a, Replace):
            mem.remove(a.leaver)
            mem.append(a.entrant)
        elif isinstance(a, Add):
            mem.append(a.entrant)
        else:
            mem.remove(a.leaver)
        n += 1
    return n


def should_move_to_front(top_id: int | None, top_uses: int, first_id: int | None, first_uses: int) -> bool:
    """Only the most used sticker is placed (position 0), and only when the one there is clearly less used."""
    if top_id is None or first_id is None or top_id == first_id:
        return False
    return top_uses > first_uses


def fmt_age(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return "under a minute"
    if s < 3600:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def render(state: str, pack: str | None, members: int, size: int, refreshed_ago: float | None,
           top: Sequence[tuple[str, int]], min_uses: int) -> str:
    """The /bestof answer (HTML). `state`: ok | none | missing. `top`: (first emoji, uses) per line. Never a
    name, caption, title or file id; never claims the pack is in rank order."""
    if state == "ok" and pack:
        age = "not refreshed yet" if refreshed_ago is None else f"refreshed {fmt_age(refreshed_ago)} ago"
        lines = [f"Best-of pack: https://t.me/addstickers/{html.escape(pack)}",
                 f"{members} of {size} stickers, {age}."]
    elif state == "missing":
        lines = ["Best-of pack: unavailable right now."]
    else:
        lines = ["Best-of pack: not built yet."]
    if top:
        lines.append("Most used in the group:")
        lines += [f"{i}. {html.escape(e)} {n}×" for i, (e, n) in enumerate(top[:SHOW], 1)]
    else:
        lines.append(f"No sticker has been used {min_uses} times in the group yet.")
    return "\n".join(lines)
