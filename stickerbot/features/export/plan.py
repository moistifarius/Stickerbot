"""Pure parts of /export: constants, argument parsing, part planning, names, captions, texts. No I/O, no app."""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

HARD_MAX_BYTES = 49_000_000          # a finished zip above this is never sent
MIN_LIMIT_BYTES = 65_536
MAX_PLANNED_BYTES = 48_000_000
ENTRY_FIXED = 320                    # zip headers (local + central) per stored file, upper bound
MAX_ENTRIES = 2000                   # stickers per part
PLAN_ROWS_PER_RUN = 500
MAX_SENDS = 6                        # sends of one part
MAX_HALVINGS = 2
EXTS = ("webp", "png", "webm", "tgs")
FORMAT = "stickerbot-export/1"

# --------------------------------------------------------------------------- texts
T_USAGE = ("Usage: /export (newest pack), /export 3 (pack number 3), /export &lt;pack name or link&gt;, "
           "/export all (owner only).")
T_ALL_OWNER = "/export all is for the owner. Use /export with a pack number."
T_NO_PACKS = "There is no pack yet."
T_NO_SUCH_PACK = "No such pack. /packs lists them."
T_EMPTY = "That pack has no stickers."
T_BUSY = "Your previous export is still running. Wait for its files, then ask again."

# error codes carried in the job outcome detail
E_DM_CLOSED, E_NO_PACK, E_EMPTY = "dm-closed", "no-pack", "empty"
E_NOTHING, E_TOO_BIG, E_TOO_LARGE, E_UNCONFIRMED = "nothing-archived", "too-big", "too-large", "send-unconfirmed"
E_REFUSED = "refused"
KNOWN_ERRORS = (E_DM_CLOSED, E_NO_PACK, E_EMPTY, E_NOTHING, E_TOO_BIG, E_TOO_LARGE, E_UNCONFIRMED, E_REFUSED)


def failure_text(code: str | None, state: dict | None, bot_username: str = "") -> str:
    """The text for a failed export. `state` is the job's export state (numbers come from it; may be empty)."""
    st = state or {}
    plan, sent = st.get("plan") or {}, st.get("sent") or {}
    code = code if code in KNOWN_ERRORS else None
    if code == E_DM_CLOSED:
        who = f"@{html.escape(bot_username)}" if bot_username else "the bot"
        return f"Open a private chat with {who}, press Start, then send /export again."
    if code == E_NO_PACK:
        return "That pack no longer exists."
    if code == E_EMPTY:
        return "There are no stickers to export."
    if code == E_NOTHING:
        return (f"Nothing to send yet: none of the {int(plan.get('stickers', 0))} stickers is in the archive. "
                "Old packs are still being indexed; try again later.")
    if code == E_TOO_BIG:
        mb = round(int(st.get("limit0") or 0) / 1_048_576)
        return (f"That export needs {int(plan.get('parts', 0))} files of up to {mb} MB; the limit is "
                f"{int(st.get('max_parts', 0))} files. Export single packs with /export and a pack number.")
    if code == E_TOO_LARGE:
        return f"Telegram refused the zip as too large. {int(sent.get('parts', 0))} parts were sent before that."
    if code == E_UNCONFIRMED:
        n = int((st.get("cur") or {}).get("n") or int(sent.get("parts", 0)) + 1)
        return (f"I could not confirm that part {n} arrived. {int(sent.get('parts', 0))} parts were sent "
                "before it. Send /export again later.")
    if code == E_REFUSED:
        return "Telegram refused the file, so the export stopped."
    return "The export failed (internal)."



# --------------------------------------------------------------------------- arguments
_PREFIX = re.compile(r"^(?:https?://)?t\.me/addstickers/", re.I)
_NAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_INDEX = re.compile(r"^[0-9]{1,6}$")


def parse_args(args: str | None) -> tuple[str, int | str | None]:
    """"" -> newest; "all" -> all; digits -> index; a pack name or t.me/addstickers link -> name; else usage."""
    s = (args or "").strip()
    if not s:
        return "newest", None
    if len(s.split()) != 1:
        return "usage", None
    if s.lower() == "all":
        return "all", None
    if _INDEX.match(s):
        return "index", int(s)
    s = _PREFIX.sub("", s, count=1)
    if _NAME.match(s):
        return "name", s
    return "usage", None


# --------------------------------------------------------------------------- entries and parts
@dataclass(frozen=True)
class Entry:
    sticker_id: int
    pack: str
    arcname: str | None          # None = not archived
    path: str | None
    size: int                    # bytes of the archive file, 0 when not archived
    why: str | None              # None | "pending" | "failed" | "missing-file"
    meta: dict = field(default_factory=dict, compare=False)
    meta_len: int = 0

    @property
    def cost(self) -> int:
        """Upper bound of what the entry adds to a zip."""
        return self.meta_len + (self.size + ENTRY_FIXED if self.arcname else 0)


def meta_len_of(meta: dict) -> int:
    return len(json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode()) + 2


def fits(open_cost: int, open_n: int, e: Entry, limit: int) -> bool:
    """True when the part is still empty (every part makes progress), or `e` fits under the limit."""
    return open_n == 0 or (open_cost + e.cost <= limit and open_n < MAX_ENTRIES)


def part_limit(mb: float) -> int:
    return max(MIN_LIMIT_BYTES, min(int(mb * 1_048_576), MAX_PLANNED_BYTES))


def arcname(pack: str, seq: int, sticker_id: int, suffix: str) -> str:
    ext = suffix.lower().lstrip(".")
    if ext not in EXTS:
        ext = "bin"
    safe = re.sub(r"[^A-Za-z0-9_]", "_", pack) or "pack"
    return f"{safe}/{seq:03d}_{int(sticker_id)}.{ext}"


def part_filename(label: str, n: int, multi: bool) -> str:
    safe = re.sub(r"[^A-Za-z0-9_]", "_", label) or "export"
    if not multi:
        return f"{safe}.zip"
    return f"{safe}.part{n:02d}.zip" if n < 100 else f"{safe}.part{n:03d}.zip"


def caption(title: str, n: int, total: int, files: int, last: bool, *, halvings: int = 0, total_files: int = 0,
            total_missing: int = 0, resend: bool = False) -> str:
    """Caption of part `n` (HTML; `title` is escaped here). `total` is the planned number of parts."""
    t = html.escape(title)
    single = n == 1 and last
    if single:
        s = f"{t}: {files} files."
    elif halvings == 0:
        s = f"{t}, part {n} of {total}: {files} files."
    else:
        s = f"{t}, part {n}: {files} files."
    if last and not single:
        s += f" Last part; {total_files} files in {n} parts."
    if last and total_missing:
        s += f" {total_missing} stickers are not in the archive yet and are left out; manifest.json lists them."
    if resend:
        s += " Sent again: the earlier try got no answer, so you may have this part twice."
    return s


def iso(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sticker_meta(*, id: int, pack: str, pos: int, file: str | None, why: str | None, fmt: str | None,
                 emoji: list[str], tags: list[str], set_name: str | None, set_title: str | None,
                 added_at: float | None, added_by: str | None, caption: str | None, origin: str | None,
                 sha256: str | None, size: int | None, dup_of: int | None, missing_in_pack: bool) -> dict:
    """One manifest entry. Every key is always present; unknown is None (never a guess, never a user id)."""
    return {"id": int(id), "pack": pack, "pos": pos, "file": file, "not_archived": why, "format": fmt,
            "emoji": list(emoji), "tags": list(tags), "set_name": set_name, "set_title": set_title,
            "added_at": iso(added_at), "added_by": added_by, "caption": caption, "origin": origin,
            "sha256": sha256, "size": size, "dup_of": dup_of, "missing_in_pack": bool(missing_in_pack)}
