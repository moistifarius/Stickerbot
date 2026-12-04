"""Query language and ranked search over the FTS index (pure Python + SQL; no aiogram).

`parse_query` turns the text of an inline query into a `Query`; `build_sql` builds ONE statement whose
only user-derived pieces are FTS5 string literals made by `fts_term` and bound parameters; `run` executes it.
Every result row is joined to the view `search_live` (the searchable predicate), so a stale index can never
show a removed, duplicate or missing sticker.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ...keywords import EmojiWords, _dedup, emoji_search_key, tokens

PAGE = 50
MAX_OFFSET = 5000
QUERY_MAX = 256
MAX_TERMS = 8
MAX_TERM_LEN = 32
SERVICE_LIMIT_MAX = 1000

_QTOKEN = re.compile(r'(?:(from|pack):)?(?:"([^"]*)"?|(\S+))', re.I)
T_EMOJI, T_WORD, T_PREFIX, T_PACK, T_WHO = 0, 1, 2, 3, 4


@dataclass
class Query:
    words: list[str] = field(default_factory=list)
    emoji: list[str] = field(default_factory=list)          # emoji_search_key, distinct
    from_: list[list[str]] = field(default_factory=list)    # each from: value as tokens
    pack: list[list[str]] = field(default_factory=list)     # each pack: value as tokens
    me: bool = False                                        # from:me
    sort: str = "rank"                                      # rank | new | top

    @property
    def browse(self) -> bool:
        return not (self.words or self.emoji)


@dataclass(frozen=True)
class Hit:
    id: int
    file_id: str
    pack_name: str
    format: str
    tier: int


@dataclass(frozen=True)
class Page:
    hits: list[Hit]
    more: bool


def parse_query(text: str | None, ew: EmojiWords) -> Query:
    """`cat`, `🐱 funny`, `from:luke cat`, `from:me`, `pack:"cool cats"`, `new`, `top dog`.
    `new` / `top` are sort switches; quote them to search for the word itself."""
    q = Query()
    for m in _QTOKEN.finditer((text or "")[:QUERY_MAX]):
        op, quoted, bare = m.group(1), m.group(2), m.group(3)
        value = quoted if quoted is not None else bare
        if op:
            if quoted is None and op.lower() == "from" and value.lower() == "me":
                q.me = True
                continue
            toks = tokens(value.lstrip("@"))[:MAX_TERMS]
            if toks:
                target = q.from_ if op.lower() == "from" else q.pack
                if len(target) < MAX_TERMS:
                    target.append([t[:MAX_TERM_LEN] for t in toks])
            continue
        if quoted is None and bare.lower() in ("new", "top"):
            q.sort = bare.lower()
            continue
        if quoted is None and bare.lower() in ("from:", "pack:"):
            continue
        plain, emoji = ew.segment(value)
        q.emoji += [emoji_search_key(e) for e in emoji]
        q.words += [t[:MAX_TERM_LEN] for t in tokens(plain)]
    q.words = _dedup(q.words)[:MAX_TERMS]
    q.emoji = _dedup(q.emoji)[:MAX_TERMS]
    return q


def fts_term(tok: str, prefix: bool = False) -> str:
    """One token as an FTS5 string literal: operators, colons and minus signs lose their meaning inside
    double quotes; a double quote is escaped by doubling it."""
    return '"' + tok.replace('"', '""') + '"' + ("*" if prefix else "")


def fts_all(terms: list[str], cols: tuple[str, ...] | None = None) -> str:
    body = "(" + " AND ".join(terms) + ")"
    return "{" + " ".join(cols) + "} : " + body if cols else body


def build_sql(q: Query, ew: EmojiWords, *, limit: int, offset: int, user_id: int | None = None,
              recents: bool = True, formats: tuple[str, ...] | None = None,
              now: float | None = None, before: float | None = None) -> tuple[str, dict]:
    p: dict = {"limit": limit + 1, "offset": offset}
    arms: list[str] = []
    prefix_terms = [fts_term(w, True) for w in q.words]
    exact_terms = [fts_term(w) for w in q.words]
    emoji_names = [ew.name_words(e) for e in q.emoji]

    if q.emoji:      # tier 0: the sticker carries EVERY query emoji (and matches the words, if any)
        marks = []
        for i, e in enumerate(q.emoji):
            p[f"e{i}"] = e
            marks.append(f":e{i}")
        words_too = ""
        if prefix_terms:
            p["m_words"] = fts_all(prefix_terms)
            words_too = " AND sticker_id IN (SELECT rowid FROM search_fts WHERE search_fts MATCH :m_words)"
        arms.append(f"SELECT sticker_id AS sid, {T_EMOJI} AS tier FROM search_emoji WHERE emoji IN "
                    f"({', '.join(marks)}){words_too} GROUP BY sticker_id HAVING COUNT(*) = {len(q.emoji)}")
    if not q.browse and all(emoji_names):
        emoji_terms = [fts_term(w) for names in emoji_names for w in names]
        tiers = [(T_PREFIX, ("kw", "emo"), prefix_terms + emoji_terms),
                 (T_PACK, ("kw", "emo", "pack"), prefix_terms + emoji_terms),
                 (T_WHO, None, prefix_terms + emoji_terms)]
        if q.words:
            tiers.insert(0, (T_WORD, ("kw", "emo"), exact_terms + emoji_terms))
        for tier, cols, terms in tiers:
            p[f"m{tier}"] = fts_all(terms, cols)
            arms.append(f"SELECT rowid AS sid, {tier} AS tier FROM search_fts WHERE search_fts MATCH :m{tier}")
    if q.browse:
        arms.append(f"SELECT id AS sid, {T_EMOJI} AS tier FROM search_live")
    if not arms:     # an emoji without name words and no sticker can carry it: nothing to match
        arms.append("SELECT 0 AS sid, 0 AS tier WHERE 0")

    where: list[str] = []
    for name, col, values in (("from", "who", q.from_), ("pack", "pack", q.pack)):
        if values:
            alts = " OR ".join("(" + " AND ".join(fts_term(t, True) for t in v) + ")" for v in values)
            p[f"f_{name}"] = "{" + col + "} : (" + alts + ")"
            where.append(f"s.id IN (SELECT rowid FROM search_fts WHERE search_fts MATCH :f_{name})")
    if q.me:
        p["me"] = user_id if user_id is not None else -1
        where.append("s.added_by = :me")
    if formats is not None:
        marks = []
        for i, f in enumerate(formats):
            p[f"fmt{i}"] = f
            marks.append(f":fmt{i}")
        where.append(f"s.format IN ({', '.join(marks) or 'NULL'})")
    if now is not None:
        p["now"] = now
        where.append("s.id NOT IN (SELECT sticker_id FROM search_suspect WHERE until > :now)")
    if before is not None:
        p["before"] = before
        where.append("s.ord < :before")

    join = ""
    if q.sort == "new":
        order = "s.ord DESC, s.id DESC"
    elif q.sort == "top" or (q.browse and (user_id is None or not recents)):
        order = "s.use_count DESC, s.ord DESC, s.id DESC"
    elif q.browse:
        p["uid"] = user_id
        join = " LEFT JOIN search_picks p ON p.sticker_id = s.id AND p.user_id = :uid"
        order = "(p.ts IS NULL), p.ts DESC, s.use_count DESC, s.ord DESC, s.id DESC"
    else:
        order = "best.tier, s.use_count DESC, s.ord DESC, s.id DESC"

    sql = (f"WITH cand(sid, tier) AS (\n  " + "\n  UNION ALL\n  ".join(arms) + "\n),\n"
           "best AS (SELECT sid, MIN(tier) AS tier FROM cand GROUP BY sid)\n"
           "SELECT s.id, s.file_id, s.pack_name, s.format, best.tier\n"
           f"FROM best JOIN search_live s ON s.id = best.sid{join}\n"
           + (("WHERE " + " AND ".join(where) + "\n") if where else "")
           + f"ORDER BY {order}\nLIMIT :limit OFFSET :offset")
    return sql, p


def run(store, ew: EmojiWords, text: str | None, *, limit: int = PAGE, offset: int = 0,
        user_id: int | None = None, recents: bool = True, formats: tuple[str, ...] | None = None,
        now: float | None = None, before: float | None = None) -> Page:
    q = parse_query(text, ew)
    sql, params = build_sql(q, ew, limit=limit, offset=offset, user_id=user_id, recents=recents,
                            formats=formats, now=now, before=before)
    rows = store.db.execute(sql, params).fetchall()
    hits = [Hit(r["id"], r["file_id"], r["pack_name"], r["format"], r["tier"]) for r in rows[:limit]]
    return Page(hits, len(rows) > limit)
