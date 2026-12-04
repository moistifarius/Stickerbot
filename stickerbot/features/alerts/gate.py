"""The alert gate and its sink: first / reminder / recovered, persisted, ntfy first and the owner's DM as fallback.

It REPLACES the foundation's default owner-DM sink (that one throttles in memory and forgets on a restart).
Reminders are call-driven: a repeated `app.alert` for a key still open is passed on at most every
ALERT_REMIND_HOURS, a one-off alert is never repeated. Alerts the foundation raises are never resolved by it,
so a gate row is also forgotten STALE_DAYS after its last delivery.
"""
from __future__ import annotations

import html

from stickerbot.redact import redact

from . import core, net
from .core import State, log

DDL = """CREATE TABLE IF NOT EXISTS alerts_gate(
    key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', first REAL NOT NULL, delivered REAL,
    count INTEGER NOT NULL DEFAULT 1);"""


class Gate:
    def __init__(self, app, st: State):
        self.app, self.st = app, st

    # ----------------------------------------------------------------- state
    def _row(self, key: str):
        return self.app.store.db.execute("SELECT * FROM alerts_gate WHERE key=?", (key,)).fetchone()

    def rows(self) -> list:
        return self.app.store.db.execute("SELECT key, first, delivered, count FROM alerts_gate ORDER BY first, key").fetchall()

    def prune(self) -> None:
        cutoff = self.app.clock.now() - core.STALE_DAYS * 86400
        self.app.store.db.execute("DELETE FROM alerts_gate WHERE COALESCE(delivered, first) < ?", (cutoff,))

    # ------------------------------------------------------------------ sink
    async def __call__(self, title: str, body: str, key: str | None = None, priority: str = "default") -> bool:
        """The alert sink (title, body, key, priority). True when this call reached a channel."""
        k = (key or title or "alert")[:200]
        now = self.app.clock.now()
        row = self._row(k)
        if row is not None and row["delivered"] is not None:
            age = now - row["delivered"]
            if age >= core.STALE_DAYS * 86400:
                self.app.store.db.execute("DELETE FROM alerts_gate WHERE key=?", (k,))
                row = None
            elif age < self.st.cfg.remind_hours * 3600:
                self.app.store.db.execute("UPDATE alerts_gate SET count=count+1 WHERE key=?", (k,))
                return False                                   # same alert, inside the reminder interval
        ok = await self._deliver(title, body, priority, resolved=False)
        delivered = now if ok else (row["delivered"] if row is not None else None)
        if row is None:
            self.app.store.db.execute("INSERT INTO alerts_gate(key, title, first, delivered, count) VALUES(?,?,?,?,1)",
                                      (k, redact(title)[:core.TITLE_MAX], now, delivered))
        else:
            self.app.store.db.execute("UPDATE alerts_gate SET delivered=?, count=count+1 WHERE key=?", (delivered, k))
        return ok

    async def resolve(self, key: str) -> None:
        """The condition is over: forget the key and, if the alert was ever delivered, say so once."""
        row = self._row(key[:200])
        if row is None:
            return
        self.app.store.db.execute("DELETE FROM alerts_gate WHERE key=?", (key[:200],))
        if row["delivered"] is not None:
            await self._deliver(row["title"] or key, "", "default", resolved=True)

    # -------------------------------------------------------------- delivery
    async def _deliver(self, title: str, body: str, priority: str, *, resolved: bool) -> bool:
        title, body = redact(str(title)), redact(str(body))
        text = body or ("recovered" if resolved else title)
        if self.st.cfg.ntfy_on:
            prio = core.PRIORITIES.get(priority, 3)
            if resolved:
                prio = min(prio, 3)
            ok = await net.publish(self.app, self.st, title=title, message=text, priority=prio,
                                   tags=("white_check_mark",) if resolved else ("warning",))
            log.debug("ntfy publish resolved=%s ok=%s", resolved, ok)
            if ok:
                return True
        return await self._dm(title, body, resolved)

    async def _dm(self, title: str, body: str, resolved: bool) -> bool:
        now = self.app.clock.now()
        n, window = core.DM_BURST
        times = self.st.dm_times
        while times and now - times[0] >= window:
            times.popleft()
        if len(times) >= n:
            log.warning("owner DM limit reached; an alert was only logged")
            return False
        head = ("✅" if resolved else "⚠️")
        text = f"{head} <b>{html.escape(title, quote=False)}</b>\n{html.escape(body or 'recovered', quote=False)}"
        sent = await self.app.dm(self.app.cfg.owner_id, text) is not None
        if sent:
            times.append(now)
        else:
            log.warning("owner DM failed or the owner never pressed Start; an alert was only logged")
        return sent


def install(app, st: State) -> Gate:
    """Put the gate where the foundation's owner-DM sink is (or append it)."""
    gate = Gate(app, st)

    async def sink(title: str, body: str, key: str | None = None, priority: str = "default") -> bool:
        return await gate(title, body, key, priority)
    sink.resolve = gate.resolve  # type: ignore[attr-defined]
    default = getattr(app, "_owner_dm_sink", None)
    sinks = app.alert_sinks
    for i, s in enumerate(sinks):
        if s == default:
            sinks[i] = sink
            break
    else:
        sinks.append(sink)
    st.gate = gate
    return gate
