"""Search/keyword helpers: emoji splitting, emoji words (CLDR) and Telegram-side keyword building.

Pure functions, standard library only. The emoji word table is vendored at
`stickerbot/data/emoji_en.json` (Unicode CLDR annotations; licence next to it).
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent / "data" / "emoji_en.json"
# ----------------------------------------------------------------------------------------
# 1. Emoji splitting and normalisation
# --------------------------------------------------------------------------------------------
ZWJ, VS15, VS16, KEYCAP = chr(0x200D), chr(0xFE0E), chr(0xFE0F), chr(0x20E3)  # joiner, text/emoji selectors, keycap


def _is_tone(cp: int) -> bool:  # skin-tone modifiers
    return 0x1F3FB <= cp <= 0x1F3FF


def _is_tag(cp: int) -> bool:  # tag characters used by subdivision flags (England, Scotland, Wales)
    return 0xE0020 <= cp <= 0xE007F


def _is_ri(cp: int) -> bool:  # regional indicators: two of them make one flag
    return 0x1F1E6 <= cp <= 0x1F1FF


def split_clusters(text: str) -> list[str]:
    """Split text into emoji-aware clusters. Every character starts a new cluster unless it is a
    variation selector, skin tone, keycap mark or tag (they extend the previous cluster), follows a
    zero-width joiner, or is the second regional indicator of a flag. Whitespace is its own cluster."""
    out: list[str] = []
    cur = ""
    joined = False  # previous char was ZWJ
    ri_open = False  # cur is a single regional indicator waiting for its pair
    for ch in text:
        cp = ord(ch)
        if cur and not cur.isspace():
            if ch in (VS15, VS16, KEYCAP) or _is_tone(cp) or _is_tag(cp):
                cur += ch
                continue
            if ch == ZWJ:
                cur += ch
                joined = True
                continue
            if joined and not ch.isspace():
                cur += ch
                joined = False
                ri_open = False
                continue
            if ri_open and _is_ri(cp):
                cur += ch
                ri_open = False
                continue
        if cur:
            out.append(cur.rstrip(ZWJ) or cur)
        cur, joined, ri_open = ch, False, _is_ri(cp)
    if cur:
        out.append(cur.rstrip(ZWJ) or cur)
    return out


def split_emoji(s: str | None) -> list[str]:
    """Split a Telegram sticker's `.emoji` string into individual emoji (whitespace dropped).
    '😂😭' -> ['😂','😭'];  '👍🏽❤️' -> ['👍🏽','❤️'];  '👨‍👩‍👧🇩🇪1️⃣' -> ['👨‍👩‍👧','🇩🇪','1️⃣']"""
    return [c for c in split_clusters(s or "") if not c.isspace() and c not in (ZWJ, VS15, VS16)]


def emoji_key(e: str) -> str:
    """Normal form used for lookups and for the index: no variation selectors, no skin tones.
    '❤️' (2764 FE0F) -> '❤';  '👍🏽' -> '👍';  '🤷🏽‍♀️' -> '🤷‍♀'."""
    return "".join(c for c in e if c not in (VS15, VS16) and not _is_tone(ord(c)))


_GENDER_SUFFIX = (ZWJ + chr(0x2642), ZWJ + chr(0x2640))  # joiner + male / female sign


def emoji_search_key(e: str) -> str:
    """Key used for exact-emoji matching (sticker_emoji table and queries): emoji_key() minus a trailing
    gender sign, so 🤦, 🤦‍♂️ and 🤦🏽‍♀️ all meet under '🤦'. Words still come from the precise emoji."""
    k = emoji_key(e)
    return k[:-2] if len(k) > 2 and k.endswith(_GENDER_SUFFIX) else k


# --------------------------------------------------------------------------------------------
# 2. Emoji -> English words (Unicode CLDR annotations, compact table built by build_emoji_data.py)
# --------------------------------------------------------------------------------------------
GENERIC_EMOJI_WORDS = frozenset(
    "face with of and the in on at for button sign symbol mark person people".split()
)


class EmojiWords:
    def __init__(self, table: dict[str, list[str]]):
        self.table = table

    @classmethod
    def load(cls, path: Path | str = DATA_FILE) -> "EmojiWords":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f)["emoji"])

    def lookup(self, e: str) -> tuple[list[str], list[str]] | None:
        """(name words, keyword words) or None. Falls back to the ZWJ components for unknown sequences."""
        k = emoji_key(e)
        hit = self.table.get(k)
        if hit:
            return hit[0].split(), hit[1].split()
        if ZWJ in k:
            name: list[str] = []
            kws: list[str] = []
            for part in k.split(ZWJ):
                p = self.table.get(part)
                if p:
                    name += p[0].split()
                    kws += p[1].split()
            if name:
                return name, kws
        return None

    def is_emoji(self, cluster: str) -> bool:
        k = emoji_key(cluster)
        if not k:
            return False
        if k in self.table:
            return True
        if ZWJ in k:
            return all(p in self.table for p in k.split(ZWJ))
        cp = ord(k[0])  # emoji newer than the table: pictograph blocks only
        return 0x1F000 <= cp <= 0x1FAFF

    def words(self, e: str) -> list[str]:
        """All search words for one emoji: name words first, then keywords (deduplicated)."""
        hit = self.lookup(e)
        return _dedup(hit[0] + hit[1]) if hit else []

    def name_words(self, e: str) -> list[str]:
        """The distinctive words of the emoji's name ('cat face' -> ['cat'])."""
        hit = self.lookup(e)
        if not hit:
            return []
        return [w for w in hit[0] if w not in GENERIC_EMOJI_WORDS] or hit[0]

    def segment(self, text: str) -> tuple[str, list[str]]:
        """Split free text into (text with emoji blanked out, [emoji in order])."""
        plain: list[str] = []
        emoji: list[str] = []
        for cl in split_clusters(text):
            if not cl.isspace() and self.is_emoji(cl):
                emoji.append(cl)
                plain.append(" ")
            else:
                plain.append(cl)
        return "".join(plain), emoji


# --------------------------------------------------------------------------------------------
# 3. Tokenising and keyword generation
# --------------------------------------------------------------------------------------------
_WORD = re.compile(r"[^\W_]+")  # runs of Unicode letters/digits
_HANDLE_OR_URL = re.compile(r"(?:https?://|www\.|t\.me/)\S+|@\w+|(?<!\S)/\w+", re.I)
_BY_SUFFIX = re.compile(r"_by_[A-Za-z0-9_]+$", re.I)

STOP_GENERIC = frozenset(
    """a an the of and or to in on at for with by is it its this that from as be are was were am im
    you he she we they me my your our his her their not no do does did have has had so but if then
    than there here just very too can will would when what who how why which""".split()
)
STOP_PACK = frozenset(
    """pack packs sticker stickers stiker stikers stickerpack stickerset set sets vol volume part pt
    ver version official animated anim video static emoji emojis telegram tg bot bots new hd www http
    https com org net me addstickers channel join free original edition collection""".split()
)
TG_MAX_KEYWORDS = 20
TG_MAX_TOTAL = 64
TG_MAX_WORD = 24



def normalize_text(text: str) -> str:
    """NFKC (turns fancy letters like 𝓬𝓪𝓽 / ｃａｔ into plain ones) + casefold."""
    return unicodedata.normalize("NFKC", text).casefold()


def tokens(text: str | None) -> list[str]:
    """Lower-cased word tokens. The same function is used for index text and for queries."""
    if not text:
        return []
    # one-letter tokens are noise ("x", "с", "и") unless the script writes words that way (猫, 笑)
    return [t for t in _WORD.findall(normalize_text(text)) if len(t) > 1 or unicodedata.category(t) == "Lo"]


def _dedup(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _is_botname(tok: str, bots: frozenset[str]) -> bool:
    return tok in bots or (tok.endswith("bot") and len(tok) >= 6)  # fstikbot, quotlybot ("robot" is kept)


def _round_robin(lists: list[list[str]]) -> list[str]:
    out = []
    for i in range(max((len(x) for x in lists), default=0)):
        out += [x[i] for x in lists if i < len(x)]
    return out


def set_name_tokens(set_name: str | None) -> list[str]:
    """Words hidden in a set's short name: 'CoolCats_2_by_fStikBot' -> ['cool', 'cats']."""
    if not set_name:
        return []
    s = _BY_SUFFIX.sub("", set_name)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", " ", s)
    out = []
    for t in tokens(s.replace("_", " ")):
        if t.isascii() and (len(t) < 3 or not re.search(r"[aeiouy]", t)):
            continue  # ids and fragments: 'vk', 'x7', 'bttv'
        out.append(t)
    return out


def tg_len(words: list[str]) -> int:
    """Length the way we budget Telegram's '64 characters': UTF-16 units of every keyword plus one
    separator between keywords (TDLib joins keywords with ','). Conservative on purpose."""
    return sum(len(w.encode("utf-16-le")) // 2 for w in words) + max(0, len(words) - 1)


def fit_telegram_keywords(candidates: list[str], max_n: int = TG_MAX_KEYWORDS, max_total: int = TG_MAX_TOTAL) -> list[str]:
    """Greedy fit in priority order; a word that does not fit is skipped, later shorter ones may still fit."""
    out: list[str] = []
    for w in _dedup(candidates):
        if len(out) >= max_n:
            break
        if len(w) > TG_MAX_WORD or "," in w or "\n" in w:
            continue
        if tg_len(out + [w]) <= max_total:
            out.append(w)
    return out


@dataclass
class Keywords:
    telegram: list[str]  # for InputSticker.keywords / setStickerKeywords
    index: dict[str, str]  # our FTS columns: kw, emo, pack, who (space-joined tokens, no length limit)
    emoji: list[str]  # normalised emoji (emoji_search_key) for the sticker_emoji table


def build_keywords(
    set_title: str | None,
    set_name: str | None,
    emoji_list: list[str] | str | None,
    caption: str | None,
    adder_name: str | None,
    *,
    ew: "EmojiWords | None" = None,
    tags: list[str] | None = None,  # manual tags from the gallery
    bot_usernames: tuple[str, ...] = (),
    extra_stop: frozenset[str] = frozenset(),
) -> Keywords:
    ew = ew or emoji_words()
    bots = frozenset(b.lstrip("@").casefold() for b in bot_usernames)
    stop = STOP_GENERIC | extra_stop
    emojis = split_emoji(emoji_list) if isinstance(emoji_list, str) or emoji_list is None else [
        e for item in emoji_list for e in split_emoji(item)
    ]
    emojis = [e for e in _dedup(emojis) if ew.is_emoji(e)]

    def clean(text: str | None) -> list[str]:
        """Word tokens without links, @handles, /commands, emoji and bot names."""
        if not text:
            return []
        plain, _ = ew.segment(_HANDLE_OR_URL.sub(" ", text))
        return _dedup([t for t in tokens(plain) if not _is_botname(t, bots)])

    tag_t = _dedup([t for tag in (tags or []) for t in tokens(tag)])
    cap_all = clean(caption)  # the index keeps every caption word ("no", "why", "1984" can be the joke)
    cap_t = [t for t in cap_all if t not in stop and not t.isdigit()] or [t for t in cap_all if not t.isdigit()]
    title_t = [t for t in clean(set_title) if t not in stop | STOP_PACK and not t.isdigit()]
    name_t = [
        t for t in set_name_tokens(set_name)
        if t not in stop | STOP_PACK and not t.isdigit() and not _is_botname(t, bots) and t not in title_t
    ]
    who_t = _dedup(tokens(adder_name))
    emo_name = _dedup([w for e in emojis for w in ew.name_words(e)])
    emo_all = _dedup([w for e in emojis for w in ew.words(e)])
    emo_rest = _round_robin([[w for w in ew.words(e) if w not in emo_name and w not in GENERIC_EMOJI_WORDS] for e in emojis])

    # Telegram-side keywords (a publicly readable pack): manual tags, emoji names, source-pack title
    # words, then the rest of the emoji words. NEVER captions or people's names (those stay in our own
    # index only). A long title must not push the emoji names out, so they go in front of it.
    order = tag_t + emo_name + title_t + emo_rest
    telegram = fit_telegram_keywords([w for w in order if not w.isdigit()])

    index = {
        "kw": " ".join(_dedup(tag_t + cap_all)),
        "emo": " ".join(emo_all),
        "pack": " ".join(_dedup(title_t + name_t)),
        "who": " ".join(who_t),
    }
    return Keywords(telegram=telegram, index=index, emoji=_dedup([emoji_search_key(e) for e in emojis]))


def telegram_emoji_list(raw: str | None, ew: "EmojiWords | None" = None, default: str = "🙂") -> list[str]:
    """InputSticker.emoji_list (1-20 single emoji) from a source sticker's `.emoji` string."""
    ew = ew or emoji_words()
    out = [e for e in _dedup(split_emoji(raw)) if ew.is_emoji(e)][:20]
    return out or [default]




@lru_cache(maxsize=1)
def emoji_words() -> EmojiWords:
    """The vendored emoji word table, loaded once."""
    return EmojiWords.load()
