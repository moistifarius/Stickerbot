"""App: the one object features get. Wires config, store, bot, dispatcher, hoover, hooks and the chat rules.

What a feature can do with it (see docs/ARCHITECTURE.md):
  cfg, store, bot, dp, hoover, hooks, catalog, members, clock, services
  router(name, priority=50)         an aiogram Router, included in priority order after all features loaded
  command(name, desc, role)         decorator: registers the command, enforces the role BEFORE the handler
  every(seconds, fn, name)          exception-safe periodic task
  op(kind, handler, priority=0)     a job kind the worker can run: payload dict -> (outcome, detail)
  enqueue(kind, payload, priority=None, dedup=None, delay=0)
  request / batch_info / cancel_batch   core ops remove | restore | move | retag in batches (ops.py)
  alert(title, body, key=None, priority="default") / resolve(key)   through the alert sinks
  status(fn)                        a line (or lines) for /status
  callbacks(prefix) / inline()      claimed callback_data prefix / the one inline-query router
  kv(prefix) / ensure(ddl, extra)   namespaced key-value facade / DDL checked against the feature name
  pack_kind(PackKind)               register a kind of secondary pack (bestof, emoji ...)
  save_job(job)                     persist job["_state"] mid-run
  say / react / respond / explain   the noise rule: silent, reactions first, failures to DMs
  shutdown(fn)                      called when the bot stops
"""
from __future__ import annotations

import asyncio
import contextvars
import html
import inspect
import logging
import random
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import CommandObject
from aiogram.types import (
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault, LinkPreviewOptions, Message,
    ReactionTypeEmoji, ReplyParameters, Update,
)

from .clock import Clock
from .config import Config
from .engine import Hoover, PackKind
from .hooks import Hooks
from .members import Members
from .ops import Requests
from .redact import redact
from .store import Store

log = logging.getLogger("stickerbot")

ROLES = ("anyone", "member", "trusted", "owner")  # lowest to highest
RANK = {r: i for i, r in enumerate(ROLES)}

# The 73 emoji a bot may use in ReactionTypeEmoji (Bot API doc text, fetched 2026-11-21).
REACTION_EMOJI = frozenset(
    "❤ 👍 👎 🔥 🥰 👏 😁 🤔 🤯 😱 🤬 😢 🎉 🤩 🤮 💩 🙏 👌 🕊 🤡 🥱 🥴 😍 🐳 ❤‍🔥 🌚 🌭 💯 🤣 ⚡ 🍌 🏆 💔 🤨 😐 🍓 🍾 💋 🖕 😈 😴 😭 "
    "🤓 👻 👨‍💻 👀 🎃 🙈 😇 😨 🤝 ✍ 🤗 🫡 🎅 🎄 ☃ 💅 🤪 🗿 🆒 💘 🙉 🦄 😘 💊 🙊 😎 👾 🤷‍♂ 🤷 🤷‍♀ 😡".split()
)
_VS16 = "️"
_REACTIONS_NORM = {e.replace(_VS16, ""): e for e in REACTION_EMOJI}   # normalised -> the exact string Telegram lists

AUTODELETE_SECONDS = 60
ALERT_INTERVAL = 3600.0

PREFIX_RE = re.compile(r"^[a-z]{1,4}$")                 # callback_data prefixes
KV_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")

ALLOWED_UPDATES = ["message", "callback_query", "inline_query", "chosen_inline_result", "my_chat_member"]


@dataclass
class CommandSpec:
    name: str
    desc: str
    role: str
    fn: Callable
    hidden: bool = False
    feature: str = ""
    takes_command: bool = False


_current_cmd: contextvars.ContextVar[CommandSpec | None] = contextvars.ContextVar("current_cmd", default=None)


class App:
    def __init__(self, cfg: Config, store: Store, bot: Bot, dp: Dispatcher, hoover: Hoover,
                 clock: Clock | None = None):
        self.cfg, self.store, self.bot, self.dp, self.hoover = cfg, store, bot, dp, hoover
        if clock is not None:
            store.clock = clock
        self.clock: Clock = store.clock
        self.hooks: Hooks = hoover.hooks
        self.catalog = hoover.catalog
        self.members = Members(store)
        self.services: dict[str, Any] = {}
        self.steal_items = self.jobs_from = None                  # set by bot.py
        self.commands: dict[str, CommandSpec] = {}
        self.current_feature = ""
        self.features: dict[str, list[str]] = {"loaded": [], "disabled": [], "failed": []}
        self._routers: list[tuple[int, int, str, Router]] = []
        self._every: list[tuple[str, float, Callable]] = []
        self._shutdown: list[Callable] = []
        # sink protocol: async (title, body, key, priority) -> bool; an old 3-argument sink still works.
        # A sink may have an optional `resolve(key)` attribute, called by app.resolve.
        self.alert_sinks: list[Callable[..., Awaitable[bool]]] = [self._owner_dm_sink]
        self._alert_last: dict[str, float] = {}
        self._status: list[tuple[str, Callable]] = []
        self._cb_prefixes: dict[str, str] = {}
        self._inline_owner: str | None = None
        self._kv_prefixes: dict[str, str] = {}
        self.rng = random.Random()           # tests seed it (trolls, sampling)
        self.poll_ok_at: float | None = None  # last successful getUpdates (see watch_polling)
        self._tasks: list[asyncio.Task] = []
        self.included = False
        hoover.app = self  # type: ignore[attr-defined]
        hoover.guards.append(self._guard)
        hoover.react_fn, hoover.say_fn = self.react, self.say
        hoover.explain_fn, hoover.alert_fn = self.explain_job, self.alert
        dp.update.outer_middleware(_Tracker(self))
        self.requests = Requests(self)

    # ------------------------------------------------------------------ time
    def now(self) -> float:
        return self.clock.now()

    # --------------------------------------------------------- group binding
    def group_id(self) -> int | None:
        """The bound friend group: GROUP_ID (env wins) or what the owner bound with /bind; follows migration."""
        base = self.cfg.group_id if self.cfg.group_id is not None else self.store.get("group_id")
        if base is None:
            return None
        return self.store.get("group_migrated", {}).get(str(base), base)

    def groups(self) -> set[int]:
        """Every group stickers are filed from: the main group plus the ones added with further /bind calls."""
        main = self.group_id()
        if main is None:
            return set()
        return {main, *self.store.get("extra_groups", [])}

    def add_group(self, chat_id: int) -> str:
        """Owner's /bind: the first group is the main one, later ones are extra filing groups."""
        if self.group_id() is None:
            self.bind(chat_id)
            return "main"
        if chat_id in self.groups():
            return "already"
        self.store.put("extra_groups", [*self.store.get("extra_groups", []), chat_id])
        return "extra"

    def unbind(self, chat_id: int) -> bool:
        """Remove an extra filing group. The main group is changed with GROUP_ID, not here."""
        extra = self.store.get("extra_groups", [])
        if chat_id not in extra:
            return False
        self.store.put("extra_groups", [c for c in extra if c != chat_id])
        self.members.clear()       # people of that group are no longer members; the others re-appear when they write
        return True

    def bind(self, chat_id: int) -> bool:
        """Owner's /bind. False when GROUP_ID is set in the environment (it wins)."""
        if self.cfg.group_id is not None:
            return False
        if self.store.get("group_id") != chat_id:
            self.members.clear()
        self.store.put("group_id", chat_id)
        return True

    def migrate(self, old: int, new: int) -> None:
        """A basic group became a supergroup: the chat id changed."""
        extra = self.store.get("extra_groups", [])
        if old in extra:
            self.store.put("extra_groups", [new if c == old else c for c in extra])
            return
        if old == self.group_id():
            mig = self.store.get("group_migrated", {})
            base = self.cfg.group_id if self.cfg.group_id is not None else self.store.get("group_id")
            mig[str(base)] = new
            for k, v in list(mig.items()):
                if v == old:
                    mig[k] = new
            self.store.put("group_migrated", mig)
            log.info("Bound group migrated to a supergroup")

    # ------------------------------------------------------------------ roles
    def role_of(self, user_id: int | None) -> str:
        if user_id is None:
            return "anyone"
        if user_id == self.cfg.owner_id:
            return "owner"
        member = self.members.is_member(user_id)
        if user_id in self.cfg.allowed_users or (self.cfg.trust_members and member):
            return "trusted"
        return "member" if member else "anyone"

    def can(self, user_id: int | None, role: str) -> bool:
        return RANK[self.role_of(user_id)] >= RANK[role]

    async def _guard(self, job: dict, msg: Any) -> str | None:
        """Built-in admit: fail closed until a group is bound; DMs only for owner/trusted/members."""
        origin = job.get("origin")
        if origin in ("rebuild", "gallery", "command"):
            return None            # explicit requests: the command layer already checked who may ask
        chat, user = job.get("chat_id"), job.get("user_id")
        private = bool(job.get("private")) or (chat is not None and chat > 0)
        if private:
            return None if self.role_of(user) != "anyone" else "not allowed in DM"
        if chat is None:
            return None
        if self.cfg.allowed_chats and chat not in self.cfg.allowed_chats:
            return "chat not allowed"
        if origin == "hoover" and not self.cfg.hoover_groups:
            return "group hoovering is off"
        bound = self.group_id()
        if chat in self.groups():
            return None
        if user == self.cfg.owner_id and origin != "hoover" and bound is not None:
            return None   # the owner may /steal from another group
        return "group not bound" if bound is None else "not the bound group"

    # ---------------------------------------------------------- registrations
    def router(self, name: str, priority: int = 50) -> Router:
        r = Router(name=f"{self.current_feature or 'core'}.{name}")
        self._routers.append((priority, len(self._routers), self.current_feature, r))
        return r

    def include_routers(self) -> None:
        """Attach every router to the dispatcher, in priority order. Called once, after features loaded."""
        if self.included:
            return
        for _, _, _, r in sorted(self._routers, key=lambda t: (t[0], t[1])):
            self.dp.include_router(r)
        self.included = True

    def command(self, name: str, desc: str, role: str = "anyone", *, hidden: bool = False):
        if role not in RANK:
            raise ValueError(f"unknown role {role!r}")

        def deco(fn: Callable) -> Callable:
            key = name.lower().lstrip("/")
            if key in self.commands:
                raise ValueError(f"command /{key} is registered by {self.commands[key].feature or 'core'} "
                                 f"and again by {self.current_feature or 'core'}")
            takes = len([p for p in inspect.signature(fn).parameters.values()
                         if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) >= 2
            self.commands[key] = CommandSpec(key, desc, role, fn, hidden, self.current_feature, takes)
            return fn
        return deco

    def every(self, seconds: float, fn: Callable, name: str = "") -> None:
        self._every.append((name or getattr(fn, "__name__", "task"), seconds, fn))

    async def run_task_once(self, name: str) -> None:
        """Run one periodic task now, exception-safe (what the loop does every interval)."""
        for n, _, fn in self._every:
            if n == name:
                await self._safe(n, fn)

    async def _safe(self, name: str, fn: Callable) -> None:
        try:
            res = fn()
            if inspect.isawaitable(res):
                await res
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("periodic task %s failed", name)

    async def _loop(self, name: str, seconds: float, fn: Callable) -> None:
        while True:
            await asyncio.sleep(seconds)
            await self._safe(name, fn)

    def op(self, kind: str, handler: Callable, priority: int = 0) -> None:
        """A job kind. The handler gets the payload dict plus `_id`, `_attempts`, `_state`; see Hoover.run_once.
        Raises ValueError if another feature already owns the kind."""
        self.hoover.register_op(kind, handler, priority, owner=self.current_feature)

    def enqueue(self, kind: str, payload: dict, priority: int | None = None, dedup: str | None = None,
                delay: float = 0) -> int:
        if priority is None:
            priority = 0 if kind == "add" else self.hoover.ops.get(kind, (None, 0))[1]
        return self.hoover.enqueue(payload, priority=priority, dedup=dedup, op=kind,
                                   not_before=self.now() + delay if delay else 0)

    def request(self, op: str, ids: list[int], *, by: str, args: dict | None = None, priority: int = 5,
                delay: float = 0) -> int:
        """Queue `op` (remove | restore | move | retag) for catalogue stickers as one batch; returns the batch id.
        One transaction. Raises ops.Unknown(ids) / ops.Busy(ids) (ValueErrors with `.ids`), or ValueError for bad
        args (e.g. a move into a full pack). `delay` is a grace period: `cancel_batch` can stop it meanwhile."""
        return self.requests.request(op, ids, by=by, args=args, priority=priority, delay=delay)

    def batch_info(self, batch_id: int) -> dict | None:
        return self.requests.batch_info(batch_id)

    def cancel_batch(self, batch_id: int) -> int:
        return self.requests.cancel_batch(batch_id)

    def save_job(self, job: dict) -> None:
        self.hoover.save_job(job)

    def pack_kind(self, pk: PackKind) -> None:
        """Register a kind of secondary pack (own `kind_packs` registry, never the main stream)."""
        self.hoover.register_kind(pk)

    def status(self, fn: Callable[[], Any]) -> None:
        """A line (str) or lines (list[str]) for /status. Plain text: it is HTML-escaped for you. A raising
        `fn` shows `<feature>: error` and nothing else breaks."""
        self._status.append((self.current_feature or getattr(fn, "__name__", "status"), fn))

    def status_lines(self) -> list[str]:
        out: list[str] = []
        for name, fn in self._status:
            try:
                res = fn()
                for line in ([res] if isinstance(res, str) else list(res or [])):
                    out.append(html.escape(str(line)))
            except Exception as e:  # noqa: BLE001
                log.exception("status line of %s failed", name)
                out.append(html.escape(f"{name}: error ({type(e).__name__})"))
        return out

    def callbacks(self, prefix: str, priority: int = 40) -> Router:
        """A router for callback_data `<prefix>:...` (prefix `[a-z]{1,4}`, unique across features). Only buttons
        whose data starts with `<prefix>:` reach its handlers; unclaimed taps are answered by the fallback."""
        if not PREFIX_RE.match(prefix):
            raise ValueError(f"callback prefix {prefix!r} must match [a-z]{{1,4}}")
        if prefix in self._cb_prefixes:
            raise ValueError(f"callback prefix {prefix!r} is claimed by {self._cb_prefixes[prefix] or 'core'} "
                             f"and again by {self.current_feature or 'core'}")
        self._cb_prefixes[prefix] = self.current_feature
        r = self.router(f"cb-{prefix}", priority)
        r.callback_query.filter(F.data.startswith(prefix + ":"))
        return r

    def inline(self, priority: int = 40) -> Router:
        """THE router for inline queries (only one feature may own it: search)."""
        if self._inline_owner is not None:
            raise ValueError(f"inline queries are owned by {self._inline_owner or 'core'}; "
                             f"{self.current_feature or 'core'} cannot claim them too")
        self._inline_owner = self.current_feature
        return self.router("inline", priority)

    def kv(self, prefix: str) -> "KV":
        """A private slice of the key-value store: keys are stored as `<prefix>:<key>`. The prefix must match
        `[a-z][a-z0-9_]*`, be unique, and not be one the core uses (store.RESERVED_KV)."""
        if not KV_RE.match(prefix):
            raise ValueError(f"kv prefix {prefix!r} must match [a-z][a-z0-9_]*")
        if prefix in self.store.RESERVED_KV:
            raise ValueError(f"kv prefix {prefix!r} is reserved for the core")
        if prefix in self._kv_prefixes:
            raise ValueError(f"kv prefix {prefix!r} is used by {self._kv_prefixes[prefix] or 'core'} "
                             f"and again by {self.current_feature or 'core'}")
        self._kv_prefixes[prefix] = self.current_feature
        return KV(self.store, prefix)

    def ensure(self, ddl: str, extra: tuple[str, ...] = ()) -> None:
        """Create the feature's tables: every object must be named `<feature>_...` (or be listed in `extra`)."""
        self.store.ensure(ddl, self.current_feature, extra)

    def registry(self) -> dict[str, dict[str, str]]:
        """Who owns what (ops, commands, tables, kv prefixes, callback prefixes), for the uniqueness test."""
        return {"ops": {k: self.hoover.op_owner.get(k, "") for k in self.hoover.ops},
                "commands": {k: s.feature for k, s in self.commands.items()},
                "tables": dict(self.store.object_owners), "kv": dict(self._kv_prefixes),
                "callbacks": dict(self._cb_prefixes),
                "kinds": {k: "" for k in self.hoover.kinds}}

    def shutdown(self, fn: Callable) -> None:
        self._shutdown.append(fn)

    # feature rollback
    def snapshot(self) -> dict:
        return {
            "hooks": self.hooks.snapshot(), "ops": dict(self.hoover.ops), "commands": dict(self.commands),
            "routers": list(self._routers), "every": list(self._every), "shutdown": list(self._shutdown),
            "sinks": list(self.alert_sinks), "services": dict(self.services), "guards": list(self.hoover.guards),
            "status": list(self._status), "cb": dict(self._cb_prefixes), "inline": self._inline_owner,
            "kv": dict(self._kv_prefixes), "op_owner": dict(self.hoover.op_owner), "kinds": dict(self.hoover.kinds),
        }

    def restore(self, s: dict) -> None:
        self.hooks.restore(s["hooks"])
        self.hoover.ops.clear(); self.hoover.ops.update(s["ops"])
        self.commands.clear(); self.commands.update(s["commands"])
        self._routers[:] = s["routers"]; self._every[:] = s["every"]; self._shutdown[:] = s["shutdown"]
        self.alert_sinks[:] = s["sinks"]; self.services.clear(); self.services.update(s["services"])
        self.hoover.guards[:] = s["guards"]
        self._status[:] = s["status"]
        self._cb_prefixes.clear(); self._cb_prefixes.update(s["cb"]); self._inline_owner = s["inline"]
        self._kv_prefixes.clear(); self._kv_prefixes.update(s["kv"])
        self.hoover.op_owner.clear(); self.hoover.op_owner.update(s["op_owner"])
        self.hoover.kinds.clear(); self.hoover.kinds.update(s["kinds"])

    # ------------------------------------------------------------- chat side
    async def say(self, chat: int, text: str, *, reply_to: int | None = None, **kw) -> int | None:
        """Silent send (no notification). Returns the message id, or None if it could not be sent."""
        rp = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
        try:
            m = await self.hoover.tg(lambda: self.bot.send_message(
                chat, text, disable_notification=True, reply_parameters=rp, **kw), "send")
            return getattr(m, "message_id", None)
        except Exception as e:  # noqa: BLE001
            log.warning("send_message failed: %s", redact(str(e)))
            return None

    async def react(self, chat: int, msg_id: int, emoji: str) -> bool:
        """Set a reaction. Emoji outside Telegram's 73 allowed ones are refused here (returns False)."""
        canonical = _REACTIONS_NORM.get(emoji.replace(_VS16, ""))
        if canonical is None:
            log.warning("refusing reaction %r: not one of Telegram's allowed emoji", emoji)
            return False
        try:
            await self.hoover.tg(lambda: self.bot.set_message_reaction(
                chat_id=chat, message_id=msg_id, reaction=[ReactionTypeEmoji(emoji=canonical)]), "react")
            return True
        except Exception as e:  # noqa: BLE001 - message deleted, reactions off ...
            log.debug("Reaction failed: %s", redact(str(e)))
            return False

    async def dm(self, user_id: int, text: str, **kw) -> int | None:
        """Send to a user's DM. None when they never started the bot / blocked it."""
        try:
            m = await self.hoover.tg(lambda: self.bot.send_message(user_id, text, **kw), "dm")
            return getattr(m, "message_id", 0)
        except (TelegramForbiddenError, TelegramAPIError) as e:
            log.debug("DM to a user failed: %s", redact(str(e)))
            return None

    async def respond(self, msg: Message, text: str, *, output: bool = True, **kw) -> None:
        """Answer a command under the noise rule.
        DM: normal reply. Group: owner commands answer in the owner's DM (reaction on the command);
        other commands get a reaction, unless the output IS the point (output=True): then a silent reply."""
        spec = _current_cmd.get()
        if msg.chat.type == "private":
            await self.say_plain(msg.chat.id, text, reply_to=msg.message_id, **kw)
            return
        if spec is not None and spec.role == "owner" and msg.from_user:
            if await self.dm(msg.from_user.id, text, **kw) is not None:
                await self.react(msg.chat.id, msg.message_id, "👍")
                return
            await self.explain(msg, text)   # owner never started the bot: silent, self-deleting
            return
        if output:
            await self.say(msg.chat.id, text, reply_to=msg.message_id, **kw)
        else:
            await self.react(msg.chat.id, msg.message_id, "👍")

    async def say_plain(self, chat: int, text: str, *, reply_to: int | None = None, **kw) -> int | None:
        rp = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
        try:
            m = await self.hoover.tg(lambda: self.bot.send_message(chat, text, reply_parameters=rp, **kw), "send")
            return getattr(m, "message_id", None)
        except Exception as e:  # noqa: BLE001
            log.warning("send_message failed: %s", redact(str(e)))
            return None

    async def explain(self, msg: Message, text: str) -> None:
        """A failure explanation: the user's DM, else a silent reply that deletes itself after 60 s."""
        user = msg.from_user.id if msg.from_user else None
        await self._explain(user, msg.chat.id, msg.message_id, text)

    async def explain_job(self, job: dict, chat: int, text: str) -> None:
        await self._explain(job.get("user_id"), chat, job.get("message_id"), text)

    async def _explain(self, user: int | None, chat: int, reply_to: int | None, text: str) -> None:
        if user is not None and chat != user and await self.dm(user, text) is not None:
            return
        mid = await self.say(chat, text, reply_to=reply_to)
        if mid:
            self.store.schedule_delete(chat, mid, AUTODELETE_SECONDS)

    async def sweep_autodelete(self) -> int:
        n = 0
        for r in self.store.due_deletes():
            try:
                await self.hoover.tg(lambda r=r: self.bot.delete_message(r["chat_id"], r["message_id"]), "autodelete")
            except Exception as e:  # noqa: BLE001 - already gone
                log.debug("autodelete failed: %s", e)
            self.store.clear_delete(r["chat_id"], r["message_id"])
            n += 1
        return n

    # ----------------------------------------------------------------- alerts
    async def alert(self, title: str, body: str, key: str | None = None, *, priority: str = "default") -> None:
        """Raise an alert through every sink. The owner-DM sink sends one per key per hour (until `resolve`);
        other sinks see every call. `priority`: "low" | "default" | "high" (sinks may map it)."""
        for sink in list(self.alert_sinks):
            try:
                if _sink_takes_priority(sink):
                    await sink(title, body, key, priority)
                else:
                    await sink(title, body, key)
            except Exception:  # noqa: BLE001
                log.exception("alert sink failed")

    async def resolve(self, key: str) -> None:
        """The condition behind alert `key` is over: the DM sink may alert again at once if it recurs, and
        every sink that has a `resolve(key)` attribute is told (e.g. to close an ntfy notification)."""
        self._alert_last.pop(key, None)
        for sink in list(self.alert_sinks):
            fn = getattr(sink, "resolve", None)
            if fn is None:
                continue
            try:
                res = fn(key)
                if inspect.isawaitable(res):
                    await res
            except Exception:  # noqa: BLE001
                log.exception("alert sink resolve failed")

    async def _owner_dm_sink(self, title: str, body: str, key: str | None, priority: str = "default") -> bool:
        k = key or title
        last = self._alert_last.get(k)
        if last is not None and self.now() - last < ALERT_INTERVAL:
            return False
        self._alert_last[k] = self.now()
        return await self.dm(self.cfg.owner_id, f"⚠️ <b>{title}</b>\n{body}") is not None

    def watch_polling(self, bot: Bot | None = None) -> None:
        """Record the time of every successful getUpdates in `poll_ok_at` (a request middleware on the session)."""
        from aiogram.client.session.middlewares.base import BaseRequestMiddleware
        from aiogram.methods import GetUpdates
        app = self

        class PollWatch(BaseRequestMiddleware):
            async def __call__(self, make_request, b, method):
                res = await make_request(b, method)
                if isinstance(method, GetUpdates):
                    app.poll_ok_at = app.now()
                return res

        (bot or self.bot).session.middleware(PollWatch())

    # ------------------------------------------------------------ commands
    def help_text(self, role: str) -> str:
        lines = []
        for spec in sorted(self.commands.values(), key=lambda s: (RANK[s.role], s.name)):
            if spec.hidden or RANK[spec.role] > RANK[role]:
                continue
            lines.append(f"/{spec.name} — {spec.desc}")
        return "\n".join(lines)

    def command_menu(self) -> list[tuple[Any, list[BotCommand]]]:
        """setMyCommands plan: everyone sees the non-owner commands, the owner's chat sees all."""
        vis = [s for s in sorted(self.commands.values(), key=lambda s: s.name) if not s.hidden]
        pub = [BotCommand(command=s.name, description=s.desc[:256]) for s in vis if s.role != "owner"]
        every = [BotCommand(command=s.name, description=s.desc[:256]) for s in vis]
        return [(BotCommandScopeDefault(), pub), (BotCommandScopeChat(chat_id=self.cfg.owner_id), every)]

    async def dispatch_command(self, msg: Message, command: CommandObject) -> None:
        spec = self.commands.get(command.command.lower())
        if spec is None or msg.from_user is None:
            return
        role = self.role_of(msg.from_user.id)
        if msg.chat.type == "private":
            if role == "anyone":
                return  # strangers get nothing in DM
        elif role != "owner" and msg.chat.id not in self.groups():
            return      # unbound or foreign group: only the owner (so /bind can work)
        if RANK[role] < RANK[spec.role]:
            log.debug("denied /%s for role %s", spec.name, role)
            return
        token = _current_cmd.set(spec)
        try:
            await (spec.fn(msg, command) if spec.takes_command else spec.fn(msg))
        finally:
            _current_cmd.reset(token)

    # -------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        """Hoover start-up, startup hooks, periodic tasks. (Polling is started by the caller.)"""
        await self.hoover.start()
        await self.hooks.fire("startup")
        if not any(n == "autodelete" for n, _, _ in self._every):
            self.every(15, self.sweep_autodelete, "autodelete")
        if not any(n == "flush-deletes" for n, _, _ in self._every):
            self.every(300, self.hoover.flush_all_deletes, "flush-deletes")
        self._tasks = [asyncio.create_task(self._loop(n, s, f)) for n, s, f in self._every]

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for fn in reversed(self._shutdown):
            await self._safe("shutdown", fn)


class _Tracker:
    """Outer middleware on updates: who is in the group, sticker usage, group migration."""

    def __init__(self, app: App):
        self.app = app

    async def __call__(self, handler, event: Update, data: dict):
        try:
            self.observe(event)
        except Exception:  # noqa: BLE001 - tracking must never break handling
            log.exception("update tracking failed")
        return await handler(event, data)

    def _user(self, u) -> None:
        if u is not None and not u.is_bot:
            name = " ".join(x for x in (u.first_name, u.last_name) if x)
            self.app.catalog.touch_user(u.id, name, u.username)

    def observe(self, upd: Update) -> None:
        app = self.app
        msg = upd.message
        if msg is not None:
            groups = app.groups()
            if msg.chat.type == "private":
                self._user(msg.from_user)
                return
            if msg.migrate_to_chat_id and msg.chat.id in groups:
                app.migrate(msg.chat.id, msg.migrate_to_chat_id)
                return
            if msg.chat.id not in groups:
                return
            for u in msg.new_chat_members or []:
                if not u.is_bot:
                    self._user(u)
                    app.members.touch(u.id, True, "join")
            if msg.left_chat_member:
                if not msg.left_chat_member.is_bot:
                    app.members.touch(msg.left_chat_member.id, False, "left")
                return  # from_user may be the admin who removed them
            u = msg.from_user
            # sender_chat set => `from` is a placeholder (anonymous admin / linked channel)
            if u is not None and not u.is_bot and msg.sender_chat is None and not msg.new_chat_members:
                self._user(u)
                app.members.touch(u.id, True, "message")
                st = msg.sticker
                if st is not None and st.type != "custom_emoji":
                    app.catalog.note_usage(msg.chat.id, msg.message_id, st.file_unique_id, u.id,
                                           msg.date.timestamp())
        elif upd.callback_query is not None:
            cq = upd.callback_query
            self._user(cq.from_user)
            if cq.message is not None and cq.message.chat.id in app.groups() and not cq.from_user.is_bot:
                app.members.touch(cq.from_user.id, True, "callback")
        elif upd.inline_query is not None:
            self._user(upd.inline_query.from_user)
        elif upd.chosen_inline_result is not None:
            self._user(upd.chosen_inline_result.from_user)


def _sink_takes_priority(sink: Callable) -> bool:
    try:
        ps = inspect.signature(sink).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.kind == p.VAR_POSITIONAL for p in ps) or \
        len([p for p in ps if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) >= 4


class KV:
    """A key-value slice (`app.kv(prefix)`): get / put / delete / keys, stored as `<prefix>:<key>`."""

    def __init__(self, store: Store, prefix: str):
        self.store, self.prefix = store, prefix

    def _k(self, key: str) -> str:
        return f"{self.prefix}:{key}"

    def get(self, key: str, default: Any = None) -> Any:
        return self.store.get(self._k(key), default)

    def put(self, key: str, value: Any) -> None:
        self.store.put(self._k(key), value)

    def delete(self, key: str) -> None:
        self.store.delete(self._k(key))

    def keys(self) -> list[str]:
        n = len(self.prefix) + 1
        return [r["key"][n:] for r in self.store.db.execute(
            "SELECT key FROM kv WHERE key LIKE ? ESCAPE '\\' ORDER BY key",
            (self.prefix.replace("_", "\\_") + ":%",))]
