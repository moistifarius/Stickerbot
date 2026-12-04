"""Ignore lists and the pause switch: /ignore /unignore /ignored /pause /resume.

One protective `admit` hook, evaluated at enqueue AND again in the worker (see docs/features/ignore.md).
It only ever looks at jobs of origin `hoover` (automatic hoovering of the friend group). It fails CLOSED:
there is no try/except in `decide`, so an unreadable pause value, a missing table or a database error
makes the hook raise, and `Hooks.admit` refuses the job.

Everything that is not Telegram I/O is a plain function below (`decide`, `parse_target`, `add_rule`, ...)
so the logic is unit-testable without an app.
"""
from __future__ import annotations

import html
import logging
import math
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("stickerbot")

MAX_RULES = 500
MAX_MINUTES = 43200            # 30 days
TASK_SECONDS = 300
LIST_BUDGET = 3900             # characters of /ignored output
PAUSE_KEY = "pause"            # kv "ignore:pause"

DDL = (
    "CREATE TABLE IF NOT EXISTS ignore_rules ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "kind TEXT NOT NULL CHECK (kind IN ('user', 'pack')), "
    "value TEXT NOT NULL CHECK (value <> ''), "
    "label TEXT NOT NULL DEFAULT '', "
    "added_by INTEGER NOT NULL, "
    "added_at REAL NOT NULL, "
    "UNIQUE (kind, value))"
)

AT_RE = re.compile(r"^@[A-Za-z0-9_]{1,32}$")
PACK_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
LINK_RE = re.compile(r"^(?:(?:https?://)?(?:t|telegram)\.me/addstickers/|tg://addstickers\?set=)"
                     r"([A-Za-z][A-Za-z0-9_]{0,63})(?:[/?&#].*)?$", re.IGNORECASE)
NUM_RE = re.compile(r"[0-9]{1,9}")
MINUTES_RE = re.compile(r"[0-9]{1,5}")

# ------------------------------------------------------------------ texts (HTML)
T_USAGE = ("Usage:\n"
           "/{cmd} (as a reply to a sticker): its pack\n"
           "/{cmd} user (as a reply to a message, in the group): that person\n"
           "/{cmd} @name: that person\n"
           "/{cmd} &lt;pack name or t.me/addstickers link&gt;: that pack")
T_USAGE_NUMBER = "\n/unignore &lt;number&gt;: the entry with that number in /ignored"
T_USAGE_PAUSE = "Usage: /pause (until /resume) or /pause &lt;minutes&gt; (1 to 43200)."
T_NO_PACK = "That sticker does not belong to a pack. To pick the person instead, reply with /{cmd} user."
T_UNKNOWN_NAME = "I have not seen {name} here. Reply to one of their messages in the group with /{cmd} user."
T_USER_IN_GROUP = ("That form works only in the group: reply to one of the person's messages with /{cmd} user. "
                   "Here you can use /{cmd} @name.")
T_NOT_A_PERSON = "That message was not sent by a person."
T_BOT = "Bots are never hoovered, there is nothing to ignore."
T_OWNER = "The owner cannot be ignored."
T_OURS = "That is one of my own packs. Its stickers are never hoovered."
T_FULL = "The ignore list is full (500 entries). Remove one with /unignore first."
T_NOT_LISTED = "That is not on the ignore list. See /ignored."
C_IGNORED_PACK = ("Ignoring pack <code>{label}</code>: its stickers are no longer hoovered automatically. "
                  "Undo: /unignore {n}")
C_IGNORED_USER = "Ignoring {who}: their stickers are no longer hoovered automatically. Undo: /unignore {n}"
C_ALREADY = "Already on the ignore list (entry {n})."
C_UNIGNORED = "Entry {n} removed from the ignore list."
C_PAUSED_MIN = "Automatic hoovering is paused for {minutes} min. /resume ends it earlier."
C_PAUSED = "Automatic hoovering is paused until /resume."
C_RESUMED = "Automatic hoovering is on again."
C_NOT_PAUSED = "Automatic hoovering was not paused."


def esc(v: Any) -> str:
    return html.escape(str(v), quote=False)


# ------------------------------------------------------------------ data model
@dataclass(frozen=True)
class Target:
    kind: str            # "user" | "pack"
    value: str
    label: str


@dataclass(frozen=True)
class Rule:
    id: int
    kind: str
    value: str
    label: str
    added_by: int
    added_at: float


@dataclass(frozen=True)
class Pause:
    until: float | None  # None = until /resume
    by: int
    at: float


class ListFull(Exception):
    pass


class Unreadable(ValueError):
    """The stored pause value is not valid. `decide` lets it through: the hook then fails closed."""


def pack_target(name: str) -> Target:
    return Target("pack", name.lower(), name)


def user_target(user_id: int, label: str = "") -> Target:
    return Target("user", str(user_id), label)


def parse_pack(token: str) -> str | None:
    """A pack short name from an addstickers link or a plain name; None when it is neither."""
    m = LINK_RE.match(token)
    if m:
        return m.group(1)
    return token if PACK_RE.match(token) else None


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def valid_pause(v: Any) -> bool:
    return (isinstance(v, dict) and set(v) == {"until", "by", "at"}
            and (v["until"] is None or _num(v["until"]))
            and isinstance(v["by"], int) and not isinstance(v["by"], bool) and _num(v["at"]))


def get_pause(store) -> Pause | None:
    """None = no value. Raises Unreadable on an invalid value (also NaN / infinity, which would compare False)."""
    v = store.get("ignore:" + PAUSE_KEY)
    if v is None:
        return None
    if not valid_pause(v):
        raise Unreadable("invalid ignore:pause value")
    return Pause(v["until"], v["by"], v["at"])


def set_pause(store, *, until: float | None, by: int, now: float) -> None:
    store.put("ignore:" + PAUSE_KEY, {"until": until, "by": by, "at": now})   # never reads: repairs a bad value


def clear_pause(store) -> None:
    store.delete("ignore:" + PAUSE_KEY)


def _rule(r) -> Rule:
    return Rule(r["id"], r["kind"], r["value"], r["label"], r["added_by"], r["added_at"])


def add_rule(store, t: Target, *, by: int, now: float) -> tuple[int, bool]:
    """(rule id, created). Existing entry: unchanged (`added_by` kept). Raises ListFull at MAX_RULES."""
    with store.tx():
        r = store.db.execute("SELECT id FROM ignore_rules WHERE kind=? AND value=?", (t.kind, t.value)).fetchone()
        if r:
            return r["id"], False
        if store.db.execute("SELECT COUNT(*) FROM ignore_rules").fetchone()[0] >= MAX_RULES:
            raise ListFull()
        cur = store.db.execute(
            "INSERT INTO ignore_rules(kind,value,label,added_by,added_at) VALUES(?,?,?,?,?)",
            (t.kind, t.value, t.label, by, now))
        return cur.lastrowid, True


def remove_rule(store, *, target: Target | None = None, rule_id: int | None = None) -> Rule | None:
    with store.tx():
        if target is not None:
            r = store.db.execute("SELECT * FROM ignore_rules WHERE kind=? AND value=?",
                                 (target.kind, target.value)).fetchone()
        else:
            r = store.db.execute("SELECT * FROM ignore_rules WHERE id=?", (rule_id,)).fetchone()
        if r is None:
            return None
        store.db.execute("DELETE FROM ignore_rules WHERE id=?", (r["id"],))
        return _rule(r)


def all_rules(store) -> list[Rule]:
    return [_rule(r) for r in store.db.execute("SELECT * FROM ignore_rules ORDER BY id")]


def counts(store) -> tuple[int, int]:
    rows = {r["kind"]: r["n"] for r in store.db.execute("SELECT kind, COUNT(*) n FROM ignore_rules GROUP BY kind")}
    return rows.get("pack", 0), rows.get("user", 0)


def decide(store, job: dict, now: float) -> str | None:
    """The admit decision. Refusal reason or None. NO try/except: anything that goes wrong must reach the
    hook runner, which refuses the job (fail closed). No cache: every call reads the database."""
    if job.get("origin") != "hoover":
        return None                                        # explicit requests are never gated
    p = get_pause(store)                                   # Unreadable propagates
    if p is not None and (p.until is None or now < p.until):
        return "paused"
    uid = job.get("user_id")
    r = store.db.execute(
        "SELECT kind FROM ignore_rules WHERE (kind='user' AND value=?) OR (kind='pack' AND value=?) "
        "ORDER BY kind DESC LIMIT 1", ("" if uid is None else str(uid), (job.get("set_name") or "").lower())).fetchone()
    if r:
        return "ignored-user" if r["kind"] == "user" else "ignored-pack"
    return None


# ------------------------------------------------------------------ target grammar
@dataclass
class Parsed:
    target: Target | None = None
    number: int | None = None
    user: Any = None               # a User object when one is at hand (bots are checked on it)
    hint: str | None = None        # an already formatted hint text


def _hint(text: str, cmd: str, **kw) -> str:
    return text.format(cmd=cmd, **kw)


def _usage(cmd: str) -> str:
    return _hint(T_USAGE, cmd) + (T_USAGE_NUMBER if cmd == "unignore" else "")


def parse_target(msg, args: str, cmd: str, lookup, label_of) -> Parsed:
    """The grammar of /ignore and /unignore (rows G1-G11 of the spec). `lookup(@name) -> user id | None`,
    `label_of(user_id) -> display name or ''`."""
    reply = msg.reply_to_message
    tokens = args.split()
    if len(args) > 256:
        return Parsed(hint=_usage(cmd))
    for e in msg.entities or []:
        if e.type == "text_mention" and e.user is not None:
            u = e.user
            return Parsed(target=user_target(u.id, " ".join(x for x in (u.first_name, u.last_name) if x)), user=u)
    if len(tokens) > 1:
        return Parsed(hint=_usage(cmd))
    if not tokens:
        if reply is not None and reply.sticker is not None:
            name = reply.sticker.set_name
            if not name:
                return Parsed(hint=_hint(T_NO_PACK, cmd))
            return Parsed(target=pack_target(name))
        return Parsed(hint=_usage(cmd))
    tok = tokens[0]
    if tok.lower() == "user":
        if msg.chat.type == "private":
            return Parsed(hint=_hint(T_USER_IN_GROUP, cmd))
        if reply is None:
            return Parsed(hint=_usage(cmd))
        if reply.sender_chat is not None or reply.from_user is None:
            return Parsed(hint=T_NOT_A_PERSON)
        u = reply.from_user
        return Parsed(target=user_target(u.id, " ".join(x for x in (u.first_name, u.last_name) if x)), user=u)
    if AT_RE.match(tok):
        uid = lookup(tok)
        if uid is None:
            return Parsed(hint=_hint(T_UNKNOWN_NAME, cmd, name=esc(tok)))
        return Parsed(target=user_target(uid, label_of(uid)))
    if cmd == "unignore" and NUM_RE.fullmatch(tok):
        return Parsed(number=int(tok))
    name = parse_pack(tok)
    if name is None:
        return Parsed(hint=_usage(cmd))
    return Parsed(target=pack_target(name))


def pause_minutes(args: str) -> int | None | bool:
    """None = no argument (until /resume); an int of minutes; False = bad usage."""
    tokens = args.split()
    if not tokens:
        return None
    if len(tokens) > 1 or not MINUTES_RE.fullmatch(tokens[0]):
        return False
    m = int(tokens[0])
    return m if 1 <= m <= MAX_MINUTES else False


def state_text(store, now: float, who) -> str:
    try:
        p = get_pause(store)
    except Unreadable:
        return "paused (state unreadable, send /resume)"
    if p is None or (p.until is not None and now >= p.until):
        return "on"
    if p.until is None:
        return f"paused until /resume (by {esc(who(p.by))})"
    return f"paused, {math.ceil((p.until - now) / 60)} min left (by {esc(who(p.by))})"


def render_list(store, now: float, who, person) -> str:
    """The /ignored text (HTML). `who(user_id)` names the caller of an entry; `person(rule)` the ignored person."""
    head = f"<b>Automatic hoovering</b>: {state_text(store, now, who)}"
    rules = all_rules(store)
    if not rules:
        return head + "\nNothing is ignored."
    packs = [r for r in rules if r.kind == "pack"]
    people = [r for r in rules if r.kind == "user"]
    foot = "\nRemove an entry: /unignore &lt;number&gt;"
    out = head
    shown = 0
    total = len(rules)
    for title, group, line in (
        ("Ignored packs", packs, lambda r: f"{r.id}. <code>{esc(r.label or r.value)}</code> (by {esc(who(r.added_by))})"),
        ("Ignored people", people, lambda r: f"{r.id}. {esc(person(r))} (by {esc(who(r.added_by))})"),
    ):
        if not group:
            continue
        block = f"\n<b>{title}</b> ({len(group)})"
        if len(out) + len(block) > LIST_BUDGET - 40:
            break
        out += block
        for r in group:
            ln = "\n" + line(r)
            if len(out) + len(ln) > LIST_BUDGET - 40:
                break
            out += ln
            shown += 1
    if shown < total:
        out += f"\n... and {total - shown} more."
    return out + foot


# ------------------------------------------------------------------ the feature
def _hours(raw) -> int:
    v = int(raw)
    if v < 0:
        raise ValueError("must be >= 0")
    return v


def setup(app) -> None:
    alert_hours = app.cfg.env("PAUSE_ALERT_HOURS", 24, _hours)
    app.ensure(DDL)
    app.store.db.execute("SELECT id, kind, value, label, added_by, added_at FROM ignore_rules LIMIT 1").fetchone()
    store = app.store

    def name_of(user_id: int) -> str:
        return app.catalog.user_name(user_id) or "someone"

    def lookup(at_name: str) -> int | None:
        r = store.db.execute("SELECT id FROM users WHERE lower(username)=lower(?)", (at_name[1:],)).fetchone()
        return r["id"] if r else None

    def person(r: Rule) -> str:
        return app.catalog.user_name(int(r.value)) or r.label or "someone"

    async def admit(msg, job) -> str | None:
        return decide(store, job, app.clock.now())

    app.hooks.on("admit", admit, order=10, owner="ignore")

    async def ok(msg, text: str) -> None:
        """Written first, feedback second: a thumbs-up on the command and one line to the caller's DM."""
        await app.react(msg.chat.id, msg.message_id, "👍")
        if msg.from_user is not None:
            await app.dm(msg.from_user.id, text)

    async def fail(msg, text: str) -> None:
        await app.react(msg.chat.id, msg.message_id, "👎")
        await app.explain(msg, text)

    def is_ours(name: str) -> bool:
        low = name.lower()
        un = (app.hoover.bot_username or "").lower()
        if un and low.endswith(f"_by_{un}"):
            return True
        return any(low == n.lower() for n in store.pack_names()) or bool(
            store.db.execute("SELECT 1 FROM kind_packs WHERE lower(name)=?", (low,)).fetchone())

    async def target_cmd(msg, command, cmd: str) -> None:
        p = parse_target(msg, command.args or "", cmd, lookup, lambda uid: app.catalog.user_name(uid) or "")
        caller = msg.from_user.id
        if p.hint is not None:
            await fail(msg, p.hint)
            return
        if cmd == "unignore":
            if p.number is not None:
                r = remove_rule(store, rule_id=p.number)
            else:
                r = remove_rule(store, target=p.target)
            if r is None:
                await fail(msg, T_NOT_LISTED)
                return
            await ok(msg, C_UNIGNORED.format(n=r.id))
            return
        t = p.target
        if t.kind == "user":
            if p.user is not None and p.user.is_bot:
                await fail(msg, T_BOT)
                return
            if int(t.value) == app.cfg.owner_id and caller != app.cfg.owner_id:
                await fail(msg, T_OWNER)
                return
        elif is_ours(t.value):
            await fail(msg, T_OURS)
            return
        try:
            rid, created = add_rule(store, t, by=caller, now=app.clock.now())
        except ListFull:
            await fail(msg, T_FULL)
            return
        if not created:
            await ok(msg, C_ALREADY.format(n=rid))
        elif t.kind == "pack":
            await ok(msg, C_IGNORED_PACK.format(label=esc(t.label), n=rid))
        else:
            who = t.label or app.catalog.user_name(int(t.value)) or "that person"
            await ok(msg, C_IGNORED_USER.format(who=esc(who), n=rid))

    @app.command("ignore", "Stop hoovering a pack or a person", "trusted")
    async def ignore_cmd(msg, command) -> None:
        await target_cmd(msg, command, "ignore")

    @app.command("unignore", "Hoover a pack or a person again", "trusted")
    async def unignore_cmd(msg, command) -> None:
        await target_cmd(msg, command, "unignore")

    @app.command("ignored", "Show the ignore list and the pause state", "trusted")
    async def ignored_cmd(msg) -> None:
        text = render_list(store, app.clock.now(), name_of, person)
        await app.respond(msg, text, output=True)

    @app.command("pause", "Pause automatic hoovering: /pause [minutes]", "trusted")
    async def pause_cmd(msg, command) -> None:
        m = pause_minutes(command.args or "")
        if m is False:
            await fail(msg, T_USAGE_PAUSE)
            return
        now = app.clock.now()
        set_pause(store, until=None if m is None else now + m * 60, by=msg.from_user.id, now=now)
        await ok(msg, C_PAUSED if m is None else C_PAUSED_MIN.format(minutes=m))

    @app.command("resume", "Resume automatic hoovering", "trusted")
    async def resume_cmd(msg) -> None:
        try:
            was = get_pause(store)
            was_on = was is not None and (was.until is None or app.clock.now() < was.until)
        except Unreadable:
            was_on = True
        clear_pause(store)
        await app.resolve("ignore-paused")
        await ok(msg, C_RESUMED if was_on else C_NOT_PAUSED)

    async def watch() -> None:
        try:
            p = get_pause(store)
        except Unreadable:
            return                                         # the hook already fails closed (and the runner logs it)
        now = app.clock.now()
        if p is not None and p.until is not None and now >= p.until:
            clear_pause(store)
            p = None
        over = p is not None and p.until is None and alert_hours > 0 and now - p.at >= alert_hours * 3600
        if over:
            await app.alert("ignore-paused", f"automatic hoovering has been paused for {int((now - p.at) // 3600)} hours",
                            key="ignore-paused")
        else:
            await app.resolve("ignore-paused")

    app.every(TASK_SECONDS, watch, "ignore-pause")

    def status_lines() -> list[str]:
        try:
            p = get_pause(store)
            now = app.clock.now()
            if p is None or (p.until is not None and now >= p.until):
                st = "not paused"
            elif p.until is None:
                st = "paused until /resume"
            else:
                st = f"paused, {math.ceil((p.until - now) / 60)} min left"
        except Unreadable:
            st = "pause state unreadable"
        packs, people = counts(store)
        return [f"ignore: {st}; {packs} packs, {people} people ignored"]

    app.status(status_lines)
