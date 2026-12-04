"""What a `/quote` quotes: the replied-to text, its author, spoilers hidden, and the identity of the result.

Pure functions over aiogram `Message` objects (no I/O). Entity offsets are UTF-16 code units; a Python
string is never sliced with a raw entity offset (`u16_to_cp` converts first).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from . import richtext as rt

BLOCK = "▒"            # shade block, present in DejaVu Sans
MAX_TEXT_CHARS = 1500
MAX_NAME_CHARS = 80
MAX_TEXT_JSON = 9000        # keeps the queued payload well under the 16 KiB job limit


@dataclass(frozen=True)
class QuoteSource:
    text: str                 # final render text: masked, prepared
    index_text: str           # masked clusters dropped, prepared
    name: str
    author_kind: str          # user | hidden_user | chat | channel | anonymous_admin
    author_id: int | None
    src_chat_id: int
    src_message_id: int
    reply_to: int | None      # SRC message id in CMD's chat; None in the external case
    partial: bool


class NoReply(Exception):
    """/quote was not sent as a reply to something quotable."""


class NoText(Exception):
    """The replied-to message has no text to quote."""


# --------------------------------------------------------------------------- spoilers

def u16_to_cp(s: str, offset: int) -> int:
    """Python index of the character that starts at UTF-16 code unit `offset` (len(s) when beyond the end)."""
    units = 0
    for i, ch in enumerate(s):
        if units >= offset:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(s)


def spoiler_mask(text: str, entities: list | None) -> list[bool]:
    """A bool per Python index: True inside any `spoiler` entity."""
    mask = [False] * len(text)
    for e in entities or []:
        if getattr(e, "type", None) != "spoiler":
            continue
        start = u16_to_cp(text, max(0, int(e.offset)))
        end = u16_to_cp(text, max(0, int(e.offset) + int(e.length)))
        for i in range(start, end):
            mask[i] = True
    return mask


def apply_mask(text: str, mask: list[bool], *, drop: bool = False) -> str:
    """Per cluster: any masked index turns the cluster into one block (whitespace is kept so wrapping still
    works); with `drop` masked clusters are removed instead."""
    out: list[str] = []
    i = 0
    for cl in rt.clusters(text):
        masked = any(mask[i:i + len(cl)])
        i += len(cl)
        if not masked:
            out.append(cl)
        elif drop:
            continue
        elif cl.isspace():
            out.append(cl)
        else:
            out.append(BLOCK)
    return "".join(out)


def _union_selection(sel_text: str, sel_entities: list | None, whole: str | None, whole_entities: list | None) -> list[bool]:
    """Mask of a manual selection: its own spoiler entities, plus the source's mask at every place the
    selection occurs in the source's full text (a selection can never un-spoiler the source)."""
    mask = spoiler_mask(sel_text, sel_entities)
    if whole and sel_text:
        src_mask = spoiler_mask(whole, whole_entities)
        if any(src_mask):
            start = whole.find(sel_text)
            while start != -1:
                for k in range(len(sel_text)):
                    if src_mask[start + k]:
                        mask[k] = True
                start = whole.find(sel_text, start + 1)
    return mask


# --------------------------------------------------------------------------- text preparation

def prepare(text: str) -> str:
    """Bounded, tidy render text. Idempotent."""
    t = rt.clean(text or "", MAX_TEXT_CHARS)
    t = "\n".join(ln.rstrip() for ln in t.split("\n")).strip("\n")
    while "\n\n\n" in t:
        t = t.replace("\n\n\n", "\n\n")
    while len(json.dumps(t)) > MAX_TEXT_JSON:
        cl = rt.clusters(t)
        keep = "".join(cl[: max(1, len(cl) * 3 // 4)]).rstrip()
        t = keep + "…"
    return t


def _clean_name(name: str | None) -> str:
    return " ".join(rt.clean(name or "", MAX_NAME_CHARS).split()) or "?"


# --------------------------------------------------------------------------- the source

def _author(cmd, src):
    """(name, kind, id) of whoever wrote the quoted message, or None."""
    origin = getattr(src, "forward_origin", None) if src is not None else getattr(
        getattr(cmd, "external_reply", None), "origin", None)
    if origin is not None:
        kind = getattr(origin, "type", None)
        if kind == "user" and origin.sender_user:
            return origin.sender_user.full_name, "user", origin.sender_user.id
        if kind == "hidden_user":
            return origin.sender_user_name, "hidden_user", None
        if kind == "chat" and origin.sender_chat:
            return origin.sender_chat.title, "chat", origin.sender_chat.id
        if kind == "channel" and origin.chat:
            return origin.chat.title, "channel", origin.chat.id
    if src is not None:
        sc = getattr(src, "sender_chat", None)
        if sc is not None:
            return sc.title, ("anonymous_admin" if sc.id == src.chat.id else "channel"), sc.id
        if src.from_user is not None:
            return src.from_user.full_name, "user", src.from_user.id
    return None


def quote_source(cmd) -> QuoteSource:
    """Rules Q2-Q7 and S1-S5. Raises NoReply (M1) or NoText (M2)."""
    src = cmd.reply_to_message
    ext = getattr(cmd, "external_reply", None)
    q = getattr(cmd, "quote", None)
    q_text = (q.text if q is not None else "") or ""
    if src is not None and getattr(src, "forum_topic_created", None) is not None:
        src = None
    external = False
    if src is None:
        if ext is not None and q_text:
            external = True
        else:
            raise NoReply()

    partial = False
    if q is not None and getattr(q, "is_manual", False) and q_text:
        text, ents, partial = q_text, q.entities, True
        if src is not None:
            whole, whole_ents = (src.text, src.entities) if src.text else (src.caption, src.caption_entities)
            mask = _union_selection(text, ents, whole, whole_ents)
        else:
            mask = spoiler_mask(text, ents)
    elif src is not None and src.text:
        text, ents = src.text, src.entities
        mask = spoiler_mask(text, ents)
    elif src is not None and src.caption:
        text, ents = src.caption, src.caption_entities
        mask = spoiler_mask(text, ents)
    elif external:
        text, ents, partial = q_text, q.entities, bool(getattr(q, "is_manual", False))
        mask = spoiler_mask(text, ents)
    else:
        raise NoText()

    render_text = prepare(apply_mask(text, mask))
    if not render_text.strip():
        raise NoText()
    index_text = prepare(apply_mask(text, mask, drop=True))

    who = _author(cmd, None if external else src)
    if who is None:
        raise NoText()
    name, kind, aid = who

    if external:
        chat = getattr(ext, "chat", None)
        src_chat = chat.id if chat is not None else cmd.chat.id
        src_msg = getattr(ext, "message_id", None) or cmd.message_id
        reply_to = None
    else:
        src_chat, src_msg, reply_to = src.chat.id, src.message_id, src.message_id
    return QuoteSource(text=render_text, index_text=index_text, name=_clean_name(name), author_kind=kind,
                       author_id=aid, src_chat_id=src_chat, src_message_id=src_msg, reply_to=reply_to,
                       partial=partial)


def identity(src: QuoteSource) -> str:
    """`<chat>:<message>:<12 hex of the render text>`: another selection or an edit is a new sticker; a changed
    name or avatar is not."""
    h = hashlib.sha256(src.text.encode("utf-8")).hexdigest()[:12]
    return f"{src.src_chat_id}:{src.src_message_id}:{h}"
