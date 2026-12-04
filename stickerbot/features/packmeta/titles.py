"""Pack titles with a date range, from KNOWN dates only.

Pure helpers (`label`, `compute_title`) plus the sweep that queues at most a few title edits per run
(Telegram apps take up to an hour to show a new title, so edits are batched and an add never causes one).
"""
from __future__ import annotations

import time
from typing import Sequence

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
STYLES = {"pretty": (" · ", " – "), "ascii": (" - ", " to ")}      # (separator, range dash)
MAX_TITLE_BYTES = 64
TITLE_RETRY_SECONDS = 86400.0
OP_TITLE = "packmeta_title"
TITLE_PRIORITY = 8          # after adds (0) and core requests (5), before background work (9)


def label(ts: float) -> str:
    """`Nov 2026`, UTC, fixed English month table (no locale, no time-zone setting)."""
    t = time.gmtime(ts)
    return f"{MONTHS[t.tm_mon - 1]} {t.tm_year}"


def compute_title(base: str, dates: Sequence[float | None], style: str = "pretty") -> str:
    """F1 base | F2 `base · until Jan 2027` | F3 `base · Nov 2026` | F4 `base · Nov 2026 – Jan 2027`.
    A decorated title longer than 64 UTF-8 bytes falls back to the base (a date suffix is never cut)."""
    sep, dash = STYLES[style]
    dated = [t for t in dates if t]
    if not dated:
        return base
    lo, hi = label(min(dated)), label(max(dated))
    if len(dated) < len(dates):
        out = f"{base}{sep}until {hi}"
    elif lo == hi:
        out = f"{base}{sep}{lo}"
    else:
        out = f"{base}{sep}{lo}{dash}{hi}"
    return out if len(out.encode("utf-8")) <= MAX_TITLE_BYTES else base


def all_pack_dates(store) -> dict[str, list[float | None]]:
    """`added_at` of every counted row (active, not missing) per pack. 0 / NULL = unknown = None.
    One read-only query; never first_seen, ord, import time or the clock."""
    out: dict[str, list[float | None]] = {}
    for r in store.db.execute("SELECT pack_name, added_at FROM stickers "
                              "WHERE status='active' AND missing_since IS NULL"):
        out.setdefault(r["pack_name"], []).append(r["added_at"] or None)
    return out


def refused_count(store) -> int:
    return store.db.execute("SELECT COUNT(*) FROM packmeta_title_refused").fetchone()[0]


def sweep_plan(app, style: str, batch: int) -> list[tuple[str, str]]:
    """The (pack, title) edits one sweep should queue, newest pack first, at most `batch` packs counted."""
    store, now = app.store, app.clock.now()
    packs = sorted(store.packs(), key=lambda p: p["idx"], reverse=True)
    live = {p["name"] for p in packs}
    for r in store.db.execute("SELECT pack FROM packmeta_title_refused").fetchall():
        if r["pack"] not in live:
            store.db.execute("DELETE FROM packmeta_title_refused WHERE pack=?", (r["pack"],))
    frozen = store.frozen_names()
    dates = all_pack_dates(store)
    refused = {r["pack"]: r for r in store.db.execute("SELECT * FROM packmeta_title_refused")}
    plan: list[tuple[str, str]] = []
    counted = 0
    for p in packs:
        if counted >= batch:
            break
        name = p["name"]
        if name in frozen:
            continue
        rows = dates.get(name, [])
        if not rows and p["count"] > 0:
            continue                     # the catalogue does not know this pack yet: never guess its title
        want = compute_title(app.cfg.title_for(p["idx"]), rows, style)
        if want == p["title"]:
            continue
        r = refused.get(name)
        if r is not None and r["title"] == want and now < r["at"] + TITLE_RETRY_SECONDS:
            continue
        plan.append((name, want))
        counted += 1
    return plan
