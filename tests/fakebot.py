"""In-memory stand-in for the Telegram side: sticker sets, files, a chat with message ids.

Switches for Telegram behaviour that only a live run can prove (see docs/live-checks):
  copies_keep_uid     adding by file_id keeps the source's file_unique_id (default: a new one)
  add_merges_silently adding an identical sticker answers ok but changes nothing
  stale_get_set       getStickerSet serves a frozen listing until `refresh(name)`
  edits_change_ids    edit methods (keywords, emoji, position) give the sticker a new file_id
  owner_started       False: calls that carry user_id fail like a user who never pressed Start
Sticker sets remember their `sticker_type` ("regular" | "custom_emoji"; custom emoji sets hold `custom_limit`=200).
`replace_sticker_in_set` swaps a sticker in place (fail_next / fail_after key: "replace").
Failure injection: `fail_next[method]` raises BEFORE applying; `fail_after[method]` applies the
request and THEN raises (a lost reply). Real error strings are used (research/09).
DeleteStickerSet is recorded in `delete_set_calls`; conftest fails any test that makes one unless it
opted in (`@pytest.mark.allow_delete_set`).
"""
from __future__ import annotations

import hashlib
import itertools
from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import GetMe

_ids = itertools.count(1)
M = GetMe()  # any method object will do for exception construction


def bad(msg: str) -> TelegramBadRequest:
    return TelegramBadRequest(M, f"Bad Request: {msg}")


def flood(sec: int = 3) -> TelegramRetryAfter:
    return TelegramRetryAfter(M, "Flood control exceeded", sec)


NAME_TAKEN = "sticker set name is already occupied"
NOT_STARTED = "user not found"


class FakeBot:
    instances: list["FakeBot"] = []

    def __init__(self, username="hooverbot", limit=120):
        FakeBot.instances.append(self)
        self.username = username
        self.limit = limit
        self.custom_limit = 200
        self.sets: dict[str, dict] = {}  # name -> {"title", "stickers": [ns]}
        self.deleted_names: set[str] = set()
        self.files: dict[str, bytes] = {}
        self.file_uids: dict[str, str] = {}      # source file_id -> its file_unique_id
        self.calls: list[tuple] = []
        self.fail_next: dict[str, list[Exception]] = {}   # method -> raise before applying
        self.fail_after: dict[str, list[Exception]] = {}  # method -> apply, then raise
        self.reject_file_ids = False
        self.reactions: list[tuple] = []
        self.messages: list[tuple] = []                   # (chat_id, text) for every send
        # chat side
        self.chat: dict[tuple, dict] = {}                 # (chat_id, message_id) -> {text, deleted, edits, kw}
        self._mid = itertools.count(5000)
        self.chat_members: dict[tuple, str] = {}          # (chat_id, user_id) -> status
        self.chats: dict[int, dict] = {}
        self.dm_closed: set[int] = set()                  # users who never started the bot (Forbidden on send)
        self.me_flags = {"can_read_all_group_messages": True, "supports_inline_queries": True}   # getMe flags (BotFather)
        self.callback_answers: list[tuple] = []
        self.inline_answers: list[tuple] = []
        self.my_commands: list[tuple] = []
        # switches
        self.copies_keep_uid = False
        self.add_merges_silently = False
        self._stale = False
        self.edits_change_ids = False
        self.owner_started = True
        self.allow_delete_set = False
        self.delete_set_calls: list[str] = []
        self._frozen: dict[str, list] = {}

    # -- helpers ---------------------------------------------------------------
    def _maybe_fail(self, method: str):
        q = self.fail_next.get(method)
        if q:
            raise q.pop(0)

    def _fail_after(self, method: str):
        q = self.fail_after.get(method)
        if q:
            raise q.pop(0)

    @staticmethod
    def _key(inp):
        src = inp.sticker
        if isinstance(src, str):
            return ("id", src)
        data = getattr(src, "data", b"")
        return ("bytes", hashlib.sha256(data).hexdigest())

    def _mk(self, inp, sticker_type="regular"):
        n = next(_ids)
        src = inp.sticker
        kind = "upload" if not isinstance(src, str) else "file_id"
        uid = f"pu{n}"
        if kind == "file_id" and self.copies_keep_uid and src in self.file_uids:
            uid = self.file_uids[src]
        return SimpleNamespace(file_id=f"pk{n}", file_unique_id=uid, type=sticker_type,
                               is_animated=(inp.format == "animated"), is_video=(inp.format == "video"),
                               emoji=inp.emoji_list[0], source=kind, format=inp.format, key=self._key(inp),
                               keywords=list(getattr(inp, "keywords", None) or []))

    def _check_input(self, inp):
        if isinstance(inp.sticker, str) and self.reject_file_ids:
            raise bad("STICKER_PNG_DIMENSIONS")

    def _check_owner(self):
        if not self.owner_started:
            raise bad(NOT_STARTED)

    @property
    def stale_get_set(self) -> bool:
        return self._stale

    @stale_get_set.setter
    def stale_get_set(self, on: bool) -> None:
        """Switching it on freezes every listing as it is NOW (a Telegram cache); `refresh()` thaws."""
        self._stale = on
        self._frozen = {n: list(s["stickers"]) for n, s in self.sets.items()} if on else {}

    def refresh(self, name: str | None = None):
        """Make a stale listing current again."""
        for n in ([name] if name else list(self._frozen)):
            self._frozen.pop(n, None)

    # -- stickers --------------------------------------------------------------
    async def get_me(self):
        return SimpleNamespace(username=self.username, id=999, **self.me_flags)

    async def get_sticker_set(self, name):
        self.calls.append(("get_sticker_set", name))
        self._maybe_fail("get_sticker_set")
        if name not in self.sets:
            raise bad("STICKERSET_INVALID")
        s = self.sets[name]
        stickers = list(s["stickers"])
        if self._stale and name in self._frozen:
            stickers = list(self._frozen[name])
        return SimpleNamespace(name=name, title=s["title"], stickers=stickers,
                               sticker_type=s.get("sticker_type", "regular"))

    async def create_new_sticker_set(self, user_id, name, title, stickers, sticker_type=None):
        self.calls.append(("create", name, len(stickers)))
        self._maybe_fail("create")
        self._check_owner()
        if name in self.sets or name in self.deleted_names:
            raise bad(NAME_TAKEN)
        for i in stickers:
            self._check_input(i)
        stype = sticker_type or "regular"
        self.sets[name] = {"title": title, "sticker_type": stype,
                           "stickers": [self._mk(i, stype) for i in stickers]}
        self._fail_after("create")
        return True

    async def add_sticker_to_set(self, user_id, name, sticker):
        self.calls.append(("add", name, sticker.format))
        self._maybe_fail("add")
        self._check_owner()
        if name not in self.sets:
            raise bad("STICKERSET_INVALID")
        stype = self.sets[name].get("sticker_type", "regular")
        if len(self.sets[name]["stickers"]) >= (self.custom_limit if stype == "custom_emoji" else self.limit):
            raise bad("STICKERS_TOO_MUCH")
        self._check_input(sticker)
        new = self._mk(sticker, stype)
        merged = self.add_merges_silently and any(s.key == new.key for s in self.sets[name]["stickers"])
        if not merged:
            self.sets[name]["stickers"].append(new)
        self._fail_after("add")
        return True

    async def replace_sticker_in_set(self, user_id, name, old_sticker, sticker):
        self.calls.append(("replace", name, old_sticker))
        self._maybe_fail("replace")
        self._check_owner()
        if name not in self.sets:
            raise bad("STICKERSET_INVALID")
        stickers = self.sets[name]["stickers"]
        for i, st in enumerate(stickers):
            if st.file_id == old_sticker:
                stickers[i] = self._mk(sticker, self.sets[name].get("sticker_type", "regular"))
                self._fail_after("replace")
                return True
        raise bad("STICKER_INVALID")

    async def delete_sticker_from_set(self, sticker):
        self.calls.append(("delete", sticker))
        self._maybe_fail("delete")
        for s in self.sets.values():
            for st in s["stickers"]:
                if st.file_id == sticker:
                    s["stickers"].remove(st)
                    return True
        raise bad("STICKER_INVALID")

    async def _edit(self, method, sticker, attr=None, value=None):
        self.calls.append((method, sticker))
        self._maybe_fail(method)
        for s in self.sets.values():
            for st in s["stickers"]:
                if st.file_id == sticker:
                    if attr:
                        setattr(st, attr, value)
                    if self.edits_change_ids:
                        st.file_id = st.file_id + "e"
                    return True
        raise bad("STICKER_INVALID")

    async def set_sticker_keywords(self, sticker, keywords=None):
        return await self._edit("set_keywords", sticker, "keywords", list(keywords or []))

    async def set_sticker_emoji_list(self, sticker, emoji_list):
        return await self._edit("set_emoji", sticker, "emoji", emoji_list[0])

    async def set_sticker_position_in_set(self, sticker, position):
        self.calls.append(("set_position", sticker, position))
        for s in self.sets.values():
            for st in s["stickers"]:
                if st.file_id == sticker:
                    s["stickers"].remove(st)
                    s["stickers"].insert(position, st)
                    if self.edits_change_ids:
                        st.file_id += "e"
                    return True
        raise bad("STICKER_INVALID")

    async def set_sticker_set_title(self, name, title):
        self.calls.append(("set_title", name, title))
        if name not in self.sets:
            raise bad("STICKERSET_INVALID")
        self.sets[name]["title"] = title
        return True

    async def delete_sticker_set(self, name):
        self.calls.append(("delete_set", name))
        self.delete_set_calls.append(name)
        if name not in self.sets:
            raise bad("STICKERSET_INVALID")
        del self.sets[name]
        self.deleted_names.add(name)   # Telegram never frees the name
        return True

    # -- files -----------------------------------------------------------------
    async def get_file(self, file_id):
        if file_id not in self.files:
            raise bad("wrong file_id or the file is temporarily unavailable")
        return SimpleNamespace(file_id=file_id, file_path=f"path/{file_id}", file_size=len(self.files[file_id]))

    async def download_file(self, file_path, destination):
        destination.write(self.files[file_path.split("/", 1)[1]])

    # -- chat side ---------------------------------------------------------------
    async def set_message_reaction(self, chat_id, message_id, reaction):
        self.reactions.append((chat_id, message_id, reaction[0].emoji if reaction else None))   # [] clears

    def _new_message(self, chat_id, text, **kw):
        from aiogram.exceptions import TelegramForbiddenError
        if chat_id in self.dm_closed:
            raise TelegramForbiddenError(M, "Forbidden: bot can't initiate conversation with a user")
        mid = next(self._mid)
        self.chat[(chat_id, mid)] = {"text": text, "deleted": False, "edits": [], "kw": kw}
        return SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id))

    async def send_message(self, chat_id, text, **kw):
        self._maybe_fail("send_message")
        m = self._new_message(chat_id, text, **kw)
        self.messages.append((chat_id, text))
        return m

    async def send_sticker(self, chat_id, sticker, **kw):
        m = self._new_message(chat_id, f"<sticker {sticker}>", **kw)
        self.messages.append((chat_id, f"<sticker {sticker}>"))
        return m

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        m = self.chat.get((chat_id, message_id))
        if not m or m["deleted"]:
            raise bad("message to edit not found")
        m["edits"].append(m["text"])
        m["text"] = text
        return True

    async def delete_message(self, chat_id, message_id):
        m = self.chat.get((chat_id, message_id))
        if not m or m["deleted"]:
            raise bad("message to delete not found")
        m["deleted"] = True
        return True

    def live_messages(self, chat_id=None):
        return [(k, v) for k, v in self.chat.items() if not v["deleted"] and (chat_id is None or k[0] == chat_id)]

    async def get_chat(self, chat_id):
        if chat_id not in self.chats:
            raise bad("chat not found")
        return SimpleNamespace(id=chat_id, **self.chats[chat_id])

    async def get_chat_member(self, chat_id, user_id):
        st = self.chat_members.get((chat_id, user_id))
        if st is None:
            raise bad("user not found")
        return SimpleNamespace(status=st, user=SimpleNamespace(id=user_id), is_member=st != "left")

    async def answer_callback_query(self, callback_query_id, **kw):
        self.callback_answers.append((callback_query_id, kw))
        return True

    async def answer_inline_query(self, inline_query_id, results, **kw):
        self.inline_answers.append((inline_query_id, results, kw))
        return True

    async def set_my_commands(self, commands, scope=None, **kw):
        self.my_commands.append((scope, [c.command for c in commands]))
        return True
