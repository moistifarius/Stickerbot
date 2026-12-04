"""Veto offers: one row per recent add that may be vetoed until a deadline. All methods are synchronous,
read the time from the app clock and join an open transaction (`store.tx()`)."""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING

from stickerbot import ops
from stickerbot.keywords import telegram_emoji_list

if TYPE_CHECKING:  # pragma: no cover
    from stickerbot.app import App

VETOED = "\U0001F648"          # 🙈
KEEP_SECONDS = 86400

DDL = """
CREATE TABLE IF NOT EXISTS veto_offers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sticker_id INTEGER NOT NULL,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    seconds    REAL NOT NULL,
    deadline   REAL NOT NULL,
    shown_at   REAL,
    state      TEXT NOT NULL DEFAULT 'open',
    closed_at  REAL,
    vetoed_by  INTEGER,
    requested  INTEGER NOT NULL DEFAULT 0,
    batch_id   INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS veto_offers_one_open ON veto_offers(sticker_id) WHERE state = 'open';
CREATE INDEX IF NOT EXISTS veto_offers_state ON veto_offers(state, deadline);
CREATE INDEX IF NOT EXISTS veto_offers_by ON veto_offers(vetoed_by, closed_at);
CREATE INDEX IF NOT EXISTS veto_offers_sticker ON veto_offers(sticker_id);
"""

# open at :now: the deadline is ahead, and not further ahead than the offer's own length (a wall clock that
# stepped back leaves offers that are not open and are expired by the next tick)
OPEN = "state = 'open' AND deadline > :now AND deadline <= :now + seconds"

SQL_EXPIRE = ("UPDATE veto_offers SET state = 'expired', closed_at = :now "
              "WHERE state = 'open' AND NOT (deadline > :now AND deadline <= :now + seconds)")
SQL_UNSEEN = ("SELECT COUNT(*) FROM veto_offers WHERE shown_at IS NULL "
              "AND state = 'open' AND NOT (deadline > :now AND deadline <= :now + seconds)")
SQL_INSERT = ("INSERT OR IGNORE INTO veto_offers (sticker_id, chat_id, message_id, label, created_at, seconds, deadline) "
              "VALUES (:sticker_id, :chat_id, :message_id, :label, :now, :seconds, :now + :seconds)")
SQL_DROP_OVERFLOW = ("UPDATE veto_offers SET state = 'dropped', closed_at = :now WHERE state = 'open' AND id NOT IN "
                     "(SELECT id FROM veto_offers WHERE state = 'open' ORDER BY id DESC LIMIT :max)")
SQL_CLAIM = ("UPDATE veto_offers SET state = 'vetoed', vetoed_by = :user_id, closed_at = :now "
             f"WHERE id = :id AND chat_id = :chat_id AND {OPEN}")
SQL_LIMIT_COUNT = ("SELECT COUNT(*) FROM veto_offers WHERE vetoed_by = :user_id AND state = 'vetoed' "
                   "AND closed_at > :now - :window")
SQL_CLOSE_STICKER = ("UPDATE veto_offers SET state = 'closed', closed_at = :now "
                     "WHERE sticker_id = :sticker_id AND state = 'open'")
SQL_PRUNE = "DELETE FROM veto_offers WHERE state != 'open' AND closed_at < :now - 86400"

TEXT = {"ok": "Removed \U0001F648", "already": "Already removed \U0001F648", "late": "Too late ⏱",
        "limit": "Limit reached: {limit} removals per {minutes} min. Try again later."}


@dataclass(frozen=True)
class Offer:
    id: int
    sticker_id: int
    chat_id: int
    message_id: int
    label: str
    created_at: float
    seconds: float
    deadline: float
    shown_at: float | None
    state: str
    closed_at: float | None
    vetoed_by: int | None
    requested: int
    batch_id: int | None


_COLS = [f.name for f in fields(Offer)]


def _offer(r) -> Offer | None:
    return None if r is None else Offer(**{c: r[c] for c in _COLS})


def first_emoji(emoji: str | None) -> str:
    lst = telegram_emoji_list(emoji or "")
    return lst[0] if lst else ""


class Offers:
    def __init__(self, app: "App", kv, *, seconds: int, max_offers: int, limit: int, window: int) -> None:
        self.app, self.db, self.store, self.kv = app, app.store.db, app.store, kv
        self.seconds, self.max_offers, self.limit, self.window = seconds, max_offers, limit, window

    def _now(self) -> float:
        return self.app.clock.now()

    # ---- create / read
    def create(self, sticker_id: int, chat_id: int, message_id: int, label: str) -> int | None:
        now = self._now()
        with self.store.tx():
            self.db.execute(SQL_EXPIRE, {"now": now})
            cur = self.db.execute(SQL_INSERT, {"sticker_id": sticker_id, "chat_id": chat_id, "message_id": message_id,
                                               "label": label, "now": now, "seconds": self.seconds})
            if cur.rowcount != 1:
                return None
            oid = cur.lastrowid
            self.db.execute(SQL_DROP_OVERFLOW, {"now": now, "max": self.max_offers})
        return oid

    def open(self) -> list[Offer]:
        rows = self.db.execute(f"SELECT * FROM veto_offers WHERE {OPEN} ORDER BY id", {"now": self._now()}).fetchall()
        return [_offer(r) for r in rows]

    def get(self, offer_id: int) -> Offer | None:
        return _offer(self.db.execute("SELECT * FROM veto_offers WHERE id = ?", (offer_id,)).fetchone())

    # ---- the tap
    def claim(self, offer_id: int, chat_id: int, user_id: int, limited: bool) -> tuple[str, Offer | None]:
        """The atomic claim: one transaction, no await. Returns (result, claimed offer or None)."""
        now = self._now()
        with self.store.tx():
            o = self.get(offer_id)
            if o is None or o.chat_id != chat_id:
                return "late", None
            if o.state in ("vetoed", "closed"):
                return "already", None
            if o.state in ("expired", "dropped"):
                return "late", None
            if not (o.deadline > now and o.deadline <= now + o.seconds):
                return "late", None
            if limited and self.limit > 0:
                n = self.db.execute(SQL_LIMIT_COUNT, {"user_id": user_id, "now": now, "window": self.window}).fetchone()[0]
                if n >= self.limit:
                    self.kv.put("limit_until", now + self.window)
                    return "limit", None
            cur = self.db.execute(SQL_CLAIM, {"id": offer_id, "chat_id": chat_id, "user_id": user_id, "now": now})
            if cur.rowcount != 1:
                return "late", None
            claimed = self.get(offer_id)
            self.request(claimed)
            return "ok", self.get(offer_id)

    def request(self, o: Offer) -> None:
        """Queue the core `remove` for a vetoed offer (inside the caller's transaction)."""
        row = self.store.sticker(o.sticker_id)
        if row is None or row["status"] != "active":
            self.db.execute("UPDATE veto_offers SET requested = 1 WHERE id = ?", (o.id,))
            return
        if row["pending"] is not None:
            return                       # another core op holds the row: a later tick repeats this
        try:
            batch = self.app.request("remove", [o.sticker_id], by=f"tg:{o.vetoed_by}", args={"reason": "veto"},
                                     priority=0)
        except ops.Unknown:
            self.db.execute("UPDATE veto_offers SET requested = 1 WHERE id = ?", (o.id,))
            return
        except ops.Busy:
            return
        self.db.execute("UPDATE veto_offers SET requested = 1, batch_id = ? WHERE id = ?", (batch, o.id))

    def unrequested(self) -> list[Offer]:
        rows = self.db.execute("SELECT * FROM veto_offers WHERE state = 'vetoed' AND requested = 0 ORDER BY id").fetchall()
        return [_offer(r) for r in rows]

    # ---- sweeping
    def expire(self) -> int:
        """Expire what is over; returns how many of them never had a button shown."""
        now = self._now()
        with self.store.tx():
            n = self.db.execute(SQL_UNSEEN, {"now": now}).fetchone()[0]
            self.db.execute(SQL_EXPIRE, {"now": now})
        return n

    def close_sticker(self, sticker_id: int) -> None:
        now = self._now()
        with self.store.tx():
            self.db.execute(SQL_CLOSE_STICKER, {"sticker_id": sticker_id, "now": now})
            self.db.execute("UPDATE veto_offers SET requested = 1 WHERE sticker_id = ? AND state = 'vetoed' "
                            "AND requested = 0", (sticker_id,))

    def stale_in(self, ids: list[int]) -> list[int]:
        if not ids:
            return []
        q = ",".join("?" * len(ids))
        rows = self.db.execute(f"SELECT id FROM veto_offers WHERE id IN ({q}) "
                               "AND state IN ('vetoed','closed','dropped')", ids).fetchall()
        return [r["id"] for r in rows]

    def mark_shown(self, ids: list[int]) -> None:
        if ids:
            q = ",".join("?" * len(ids))
            self.db.execute(f"UPDATE veto_offers SET shown_at = ? WHERE id IN ({q}) AND shown_at IS NULL",
                            [self._now(), *ids])

    def prune(self) -> int:
        return self.db.execute(SQL_PRUNE, {"now": self._now()}).rowcount

    def stats(self) -> dict:
        now = self._now()
        one = lambda sql, p=None: self.db.execute(sql, p or {}).fetchone()[0]  # noqa: E731
        return {"open": one(f"SELECT COUNT(*) FROM veto_offers WHERE {OPEN}", {"now": now}),
                "vetoed_24h": one("SELECT COUNT(*) FROM veto_offers WHERE state = 'vetoed' AND closed_at > :now - 86400",
                                  {"now": now}),
                "waiting": one("SELECT COUNT(*) FROM veto_offers WHERE state = 'vetoed' AND requested = 0")}
