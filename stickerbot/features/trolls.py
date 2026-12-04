"""Capped teasing lines after automatic adds (moved out of the engine).

Off until TROLL_USER_ID and TROLL_NAME are set. One `added` hook; it never touches the add itself.
The daily slot is taken BEFORE the send and not given back, so the cap is a hard upper bound, also across
crashes and restarts. The only randomness is `app.rng`.
"""
from __future__ import annotations

import html
import logging
import time
from typing import Any

log = logging.getLogger("stickerbot")

STATE_KEY = "state"        # kv "trolls:state"

# Each line is HTML-safe literal text with {name} and / or {mention} and no other brace.
LINES: tuple[str, ...] = (
    "Yo {mention}, another one for you. 10-second job, remember?",
    "Adding stickers so {name} doesn't have to. Classic.",
    "{mention} could have done this while asleep by now 😂",
    "{name}, buddy, this is what procrastination looks like in a database.",
    "One more sticker saved. The to-do list of {name} remains untouched.",
    "Don't get up, {mention}. I've got it. As always.",
    "Sticker added in under a second. {name}'s estimate was \"I'll do it later\".",
    "{mention}, I added it for you. Again. You're welcome.",
    "Another sticker {name} was definitely about to add.",
    "Relax, {name}. The robot does the 10-second jobs now.",
    "Filed under: things {name} said would take 10 seconds.",
    "{mention}, that's one more on my tab.",
    "Still faster than {name}.",
    "I'd ask {mention} to add this one, but we all know how that goes.",
    "Somewhere {name} is thinking about adding a sticker. I already did.",
    "Breaking: sticker added by a bot. {name} reportedly \"was just about to\".",
)


def render(idx: int, *, name: str, user_id: int, mention: bool) -> str:
    n = html.escape(name, quote=False)
    m = f'<a href="tg://user?id={int(user_id)}">{n}</a>' if mention else n
    return LINES[idx].format(name=n, mention=m)


def day_key(ts: float) -> str:
    """The local calendar day (the container's TZ). Always called with `app.clock.now()`."""
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _nonneg_int(raw) -> int:
    v = int(raw)
    if v < 0:
        raise ValueError("must be >= 0")
    return v


def _chance(raw) -> float:
    v = float(raw)
    if not 0.0 <= v <= 1.0:      # also rejects NaN
        raise ValueError("must be between 0 and 1")
    return v


def _flag(raw) -> int:
    if raw not in ("0", "1"):
        raise ValueError("must be 0 or 1")
    return int(raw)


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def valid_state(v: Any) -> bool:
    return (isinstance(v, dict) and set(v) == {"day", "n", "last_at", "last_line"}
            and isinstance(v["day"], str) and isinstance(v["n"], int) and not isinstance(v["n"], bool)
            and v["n"] >= 0 and _num(v["last_at"]) and isinstance(v["last_line"], int)
            and not isinstance(v["last_line"], bool))


def setup(app) -> None:
    user_id = app.cfg.env("TROLL_USER_ID", 0, int)
    name = app.cfg.env("TROLL_NAME", "", str).strip()[:64]
    cap = app.cfg.env("TROLL_DAILY_CAP", 3, _nonneg_int)
    chance = app.cfg.env("TROLL_CHANCE", 0.25, _chance)
    min_gap = app.cfg.env("TROLL_MIN_GAP", 3600, _nonneg_int)
    mention = bool(app.cfg.env("TROLL_MENTION", 1, _flag))
    if user_id == 0 or not name or cap == 0:
        return
    kv = app.kv("trolls")

    async def on_added(row, ctx) -> None:
        if ctx.origin != "hoover" or ctx.late or ctx.chat_id is None or ctx.chat_id != app.group_id():
            return
        now = app.clock.now()
        today = day_key(now)
        with app.store.tx():                      # no await inside: nothing interleaves
            st = kv.get(STATE_KEY)
            if st is None:
                st = {"day": "", "n": 0, "last_at": 0.0, "last_line": -1}
            elif not valid_state(st):
                kv.delete(STATE_KEY)
                return
            if st["day"] != today:
                st["day"], st["n"] = today, 0
            if st["n"] >= cap or now - st["last_at"] < min_gap or app.rng.random() >= chance:
                return
            choices = [i for i in range(len(LINES)) if i != st["last_line"]]
            idx = choices[app.rng.randrange(len(choices))]
            st["n"] += 1
            st["last_at"], st["last_line"] = now, idx
            kv.put(STATE_KEY, st)
            sent_n = st["n"]
        await app.say(app.group_id(), render(idx, name=name, user_id=user_id, mention=mention))
        log.info("troll line sent (%d of %d today)", sent_n, cap)

    app.hooks.on("added", on_added, order=90, owner="trolls")

    def status() -> str:
        st = kv.get(STATE_KEY)
        n = st["n"] if valid_state(st) and st["day"] == day_key(app.clock.now()) else 0
        return f"trolls: {n} of {cap} lines today"

    app.status(status)
