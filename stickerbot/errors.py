"""The ONE place that matches Telegram error text (case-insensitive substrings).

Strings are the real ones from research/09-telegram-behaviour.md; the v2.1 guesses
NAME_OCCUPIED / USER_NOT_FOUND could never match.
"""
from __future__ import annotations


def has(msg: str, *needles: str) -> bool:
    m = (msg or "").casefold()
    return any(n.casefold() in m for n in needles)


def is_full(msg: str) -> bool:
    return has(msg, "TOO_MUCH", "TOO_MANY", "STICKERSET_FULL", "STICKERS_TOO")


def is_missing_set(msg: str) -> bool:
    return has(msg, "STICKERSET_INVALID", "STICKERSET_NOT_FOUND", "STICKER_SET_INVALID")


def is_file_error(msg: str) -> bool:
    return has(msg, "FILE", "STICKER_PNG", "STICKER_VIDEO", "STICKER_TGS", "DIMENSIONS",
               "IDENTIFIER", "WEBM", "IMAGE_PROCESS", "STICKER_INVALID", "STICKER_GIF")


def is_emoji_error(msg: str) -> bool:
    return has(msg, "EMOJI")


def is_name_taken(msg: str) -> bool:
    """createNewStickerSet on a name that exists (or was deleted: names are never freed)."""
    return has(msg, "already occupied", "NAME_OCCUPIED", "SHORTNAME_OCCUPY")


def is_owner_unreachable(msg: str) -> bool:
    """The owner never pressed Start / blocked the bot: calls carrying user_id=OWNER fail like this."""
    return has(msg, "user not found", "have no access to the user", "PEER_ID_INVALID",
               "USER_ID_INVALID", "bot was blocked by the user")


def is_not_modified(msg: str) -> bool:
    return has(msg, "STICKERSET_NOT_MODIFIED", "message is not modified")


class HookAbort(Exception):
    """Raised by a `transform` (or `prepare`) hook to END the job as a failure with nothing added.

    Every other exception in a hook is fail-open (the media is added as it was). Use this when
    adding the unmodified media would be wrong, e.g. `/text` whose caption cannot be drawn.
    The message becomes the failure detail the user sees.
    """
