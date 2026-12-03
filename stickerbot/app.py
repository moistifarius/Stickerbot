"""App: the one object features get. Wires config, store, bot, dispatcher, hoover, hooks and the chat rules.

What a feature can do with it (see docs/ARCHITECTURE.md):
  cfg, store, bot, dp, hoover, hooks, catalog, members, clock, services
  router(name, priority=50)         an aiogram Router, included in priority order after all features loaded
  command(name, desc, role)         decorator: registers the command, enforces the role BEFORE the handler
  every(seconds, fn, name)          exception-safe periodic task
  op(kind, handler, priority=0)     a job kind the worker can run: payload dict -> (outcome, detail)
  enqueue(kind, payload, priority=None, dedup=None)
  alert(title, body, key=None)      through the alert sinks (default: owner DM, rate limited)
  say / react / respond / explain   the noise rule: silent, reactions first, failures to DMs
  shutdown(fn)                      called when the bot stops
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import CommandObject
from aiogram.types import (
    BotCommand, BotCommandScopeChat, BotCommandScopeDefault, LinkPreviewOptions, Message,
    ReactionTypeEmoji, ReplyParameters, Update,
)

from .clock import Clock
from .config import Config
from .engine import Hoover
from .hooks import Hooks
from .members import Members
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
_REACTIONS_NORM = {e.replace(_VS16, "") for e in REACTION_EMOJI}

AUTODELETE_SECONDS = 60
ALERT_INTERVAL = 3600.0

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
        self.commands: dict[str, CommandSpec] = {}
        self.current_feature = ""
        self.features: dict[str, list[str]] = {"loaded": [], "disabled": [], "failed": []}
        self._routers: list[tuple[int, int, str, Router]] = []
        self._every: list[tuple[str, float, Callable]] = []
        self._shutdown: list[Callable] = []
        self.alert_sinks: list[Callable[[str, str, str | None], Awaitable[bool]]] = [self._owner_dm_sink]
        self._alert_last: dict[str, float] = {}
        self._tasks: list[asyncio.Task] = []
        self.included = False
        hoover.app = self  # type: ignore[attr-defined]
        hoover.guards.append(self._guard)
        hoover.react_fn, hoover.say_fn = self.react, self.say
        hoover.explain_fn, hoover.alert_fn = self.explain_job, self.alert
        dp.update.outer_middleware(_Tracker(self))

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
        if not origin or origin in ("rebuild", "gallery", "command"):
            return None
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
        if chat == bound:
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
                raise ValueError(f"command /{key} is already registered")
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
        self.hoover.register_op(kind, handler, priority)

    def enqueue(self, kind: str, payload: dict, priority: int | None = None, dedup: str | None = None) -> int:
        if priority is None:
            priority = 0 if kind == "add" else self.hoover.ops.get(kind, (None, 0))[1]
        return self.hoover.enqueue(payload, priority=priority, dedup=dedup, op=kind)

    def shutdown(self, fn: Callable) -> None:
        self._shutdown.append(fn)

    # feature rollback
    def snapshot(self) -> dict:
        return {
            "hooks": self.hooks.snapshot(), "ops": dict(self.hoover.ops), "commands": dict(self.commands),
            "routers": list(self._routers), "every": list(self._every), "shutdown": list(self._shutdown),
            "sinks": list(self.alert_sinks), "services": dict(self.services), "guards": list(self.hoover.guards),
        }

    def restore(self, s: dict) -> None:
        self.hooks.restore(s["hooks"])
        self.hoover.ops.clear(); self.hoover.ops.update(s["ops"])
        self.commands.clear(); self.commands.update(s["commands"])
        self._routers[:] = s["routers"]; self._every[:] = s["every"]; self._shutdown[:] = s["shutdown"]
        self.alert_sinks[:] = s["sinks"]; self.services.clear(); self.services.update(s["services"])
        self.hoover.guards[:] = s["guards"]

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
        if emoji.replace(_VS16, "") not in _REACTIONS_NORM:
            log.warning("refusing reaction %r: not one of Telegram's allowed emoji", emoji)
            return False
        try:
            await self.hoover.tg(lambda: self.bot.set_message_reaction(
                chat_id=chat, message_id=msg_id, reaction=[ReactionTypeEmoji(emoji=emoji)]), "react")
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
    async def alert(self, title: str, body: str, key: str | None = None) -> None:
        for sink in list(self.alert_sinks):
            try:
                await sink(title, body, key)
            except Exception:  # noqa: BLE001
                log.exception("alert sink failed")

    async def _owner_dm_sink(self, title: str, body: str, key: str | None) -> bool:
        k = key or title
        last = self._alert_last.get(k)
        if last is not None and self.now() - last < ALERT_INTERVAL:
            return False
        self._alert_last[k] = self.now()
        return await self.dm(self.cfg.owner_id, f"⚠️ <b>{title}</b>\n{body}") is not None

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
        elif role != "owner" and (self.group_id() is None or msg.chat.id != self.group_id()):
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
            bound = app.group_id()
            if msg.chat.type == "private":
                self._user(msg.from_user)
                return
            if msg.migrate_to_chat_id and msg.chat.id == bound:
                app.migrate(msg.chat.id, msg.migrate_to_chat_id)
                return
            if bound is None or msg.chat.id != bound:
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
            if cq.message is not None and cq.message.chat.id == app.group_id() and not cq.from_user.is_bot:
                app.members.touch(cq.from_user.id, True, "callback")
        elif upd.inline_query is not None:
            self._user(upd.inline_query.from_user)
        elif upd.chosen_inline_result is not None:
            self._user(upd.chosen_inline_result.from_user)
