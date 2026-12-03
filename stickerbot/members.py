"""Who has been seen in the bound friend group (the only evidence a non-admin bot can get for free)."""
from __future__ import annotations

import sqlite3
from typing import Any

from .store import Store


def is_member_status(cm: Any) -> bool:
    """A getChatMember result -> currently in the chat ('restricted' carries is_member)."""
    status = getattr(cm, "status", None)
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool(getattr(cm, "is_member", False))
    return False


class Members:
    def __init__(self, store: Store):
        self.store = store

    def touch(self, user_id: int, in_group: bool | None, source: str = "") -> None:
        """Record a sighting. in_group=None leaves membership untouched (a DM proves nothing)."""
        now = self.store.now()
        self.store.db.execute(
            "INSERT INTO members(user_id,in_group,source,first_seen,last_seen) VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_seen=excluded.last_seen",
            (user_id, int(bool(in_group)), source or None, now, now))
        if in_group is not None:
            self.store.db.execute("UPDATE members SET in_group=?, source=? WHERE user_id=?",
                                  (int(in_group), source or None, user_id))

    def get(self, user_id: int) -> sqlite3.Row | None:
        return self.store.db.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()

    def is_member(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        r = self.get(user_id)
        return bool(r and r["in_group"])

    def all(self) -> list[sqlite3.Row]:
        return self.store.db.execute("SELECT * FROM members WHERE in_group=1 ORDER BY first_seen").fetchall()

    def clear(self) -> None:
        """The binding changed to another group: sightings of the old one prove nothing."""
        self.store.db.execute("UPDATE members SET in_group=0")
