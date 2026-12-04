"""Helpers for the veto tests: a RecBot that also knows reply markup and editMessageReplyMarkup."""
from __future__ import annotations

import helpers as hp
from fakebot import bad, flood  # noqa: F401  (re-exported for the tests)
from helpers import GROUP, OWNER, RANDO, H, RecBot


class VetoBot(RecBot):
    """Adds to the shared RecBot: the fake chat remembers each message's inline keyboard, and
    EditMessageReplyMarkup applies to it (not found / not modified like Telegram says)."""

    async def __call__(self, method, request_timeout=None):
        name = type(method).__name__
        f = self.fake
        if name == "EditMessageReplyMarkup":
            self.sent.append((name, method))
            f._maybe_fail("edit_markup")
            e = f.chat.get((method.chat_id, method.message_id))
            if not e or e["deleted"]:
                raise bad("message to edit not found")
            new = method.reply_markup.model_dump(exclude_none=True) if method.reply_markup else None
            if new == e.get("markup"):
                raise bad("message is not modified")
            e["markup"] = new
            return True
        res = await super().__call__(method, request_timeout)
        if name == "SendMessage" and getattr(method, "reply_markup", None) is not None:
            f.chat[(method.chat_id, res.message_id)]["markup"] = method.reply_markup.model_dump(exclude_none=True)
        return res


def mk(tmp_path, features=("veto",), group=GROUP, **env):
    h = H(tmp_path, group=group, features=features, environ={k: str(v) for k, v in env.items()})
    h.bot.__class__ = VetoBot
    h.alerts = []

    async def sink(title, body, key, priority="default"):
        h.alerts.append((title, body, key))
        return True
    h.app.alert_sinks.append(sink)
    h.resolved = []
    h.app.alert_sinks[-1].resolve = lambda key: h.resolved.append(key)
    return h


async def add(h, uid="s1", user=RANDO, emoji="\U0001F602"):
    m = await h.send(h.msg(user=user, ts=int(h.clock.now()), **h.sticker(uid, emoji=emoji)))
    await h.drain()
    return m


async def tick(h):
    await h.app.run_task_once("veto")


def panels(h):
    """Live group messages that carry a keyboard: [(message_id, entry)]."""
    return [(k[1], v) for k, v in h.fake.live_messages(GROUP) if v.get("markup")]


def panel(h):
    p = panels(h)
    assert len(p) <= 1, p
    return p[0] if p else None


def buttons(h):
    p = panel(h)
    if p is None:
        return []
    return [[b["callback_data"] for b in row] for row in p[1]["markup"]["inline_keyboard"]]


def flat(h):
    return [d for row in buttons(h) for d in row]


def offers(h, state=None):
    q = "SELECT * FROM veto_offers" + (" WHERE state=?" if state else "") + " ORDER BY id"
    return h.store.db.execute(q, (state,) if state else ()).fetchall()


def removes(h):
    return h.store.db.execute("SELECT * FROM jobs WHERE op='remove'").fetchall()


def panel_msg(h):
    p = panel(h)
    return {"message_id": p[0], "date": 1_700_000_000, "chat": hp.chat(GROUP)}


async def tap(h, data, user=RANDO, message="panel"):
    msg = panel_msg(h) if message == "panel" else message
    before = len(h.bot.of("AnswerCallbackQuery"))
    await h.feed(callback_query=hp.callback_query(user, data, msg))
    ans = h.bot.of("AnswerCallbackQuery")[before:]
    assert len(ans) == 1, "every tap is answered exactly once"
    return ans[0]


def edits(h):
    return h.bot.of("EditMessageReplyMarkup")


def sends_with_markup(h):
    return [m for m in h.bot.of("SendMessage") if m.reply_markup is not None]
