# Search

Inline search over every sticker the bot has collected, plus the Telegram-side keywords that make the same
stickers findable in Telegram's own sticker search. Code: `stickerbot/features/search/`.

## What you see

Type `@<botname>` and a query in any chat. A grid of stickers appears above the text box (only you see it);
tap one and it is sent as you, marked "via @<botname>". That mark is Telegram's, not ours. The bot sends
nothing into the group, ever.

Who may search: the owner, people in `ALLOWED_USERS`, and anyone the bot has seen in the friend group. Everyone
else gets an empty list with one button (`INLINE_DENY_TEXT`) that opens the bot's chat. With no group bound only
the owner and `ALLOWED_USERS` are served.

An empty query lists your own recent picks first, then the most used stickers, then the newest.

### Query language

| You type | Meaning |
|---|---|
| `cat` | the word, or any word starting with it, in the tags, caption, emoji words, source-pack title or adder's name |
| `🐱` | stickers carrying that emoji (skin tone, variation selector and gender sign are ignored); stickers whose emoji is called "cat" follow |
| `cat🐱` | the same as `cat 🐱` |
| `from:luke`, `from:"luke s"`, `from:@luke` | added by a person whose first name, last name or username starts with these words; several `from:` are alternatives |
| `from:me` | added by you |
| `pack:cats`, `pack:"cool cats"` | the source pack's title or short name has these words; several `pack:` are alternatives |
| `new` | newest first |
| `top` | most used first (the last of `new` / `top` wins) |
| `"new"`, `"top"` | the word itself |

Everything is ANDed. Search operators (`OR`, `NOT`, `*`, `kw:`) are plain words. At most 8 words, emoji, `from:` and
`pack:` values count; each word is cut to 32 characters and the whole query to 256. A query with no word and no
emoji (empty, punctuation, only filters) lists everything.

Order for a query with words or emoji: exact emoji first, then whole words in tags / emoji words, then prefixes, then a
match in the source-pack title, then the adder's name; within a rank, most used, then newest. Results come 50 at a time
(paging stops after 5000).

### Owner commands

| Command | Role | Does |
|---|---|---|
| `/reindex` | owner | Rebuilds the whole index from the catalogue (answer in the owner's DM; 👀 then 👍/👎 on the command) |

The index also rebuilds at every start, so a renamed person is found under the new name after a restart.

## Telegram-side keywords

When a sticker is added, the `prepare` hook sets its Telegram search keywords from the emoji names and the source pack's
title words (at most 20 words, 64 characters). Captions and people's names are never sent to Telegram; they exist only in
the local index.

## How it stays right

* The index (`search_fts`, `search_emoji`) is derived and follows every catalogue change through the `changed` hook. A
  row whose indexing fails is flagged in `search_dirty` and retried every 10 minutes (alert `search-index` if it keeps failing).
* Every query joins the view `search_live` (active, not a duplicate, not missing, has a copy in a pack), so a stale index
  can never offer a removed sticker.
* One unusable `file_id` makes Telegram refuse a whole page and it does not say which. The page's stickers are hidden for
  `INLINE_SUSPECT_SECONDS` (doubling on each repeat, at most a day), a re-read of the pack is queued (op `search-resync`)
  and releases a first offence early; the owner gets one alert with numbers only.
* Picks (`chosen_inline_result`) are remembered per person (`INLINE_RECENTS`), never count as usage and hold no query text.
* Query text is never logged.

## Settings

See `docs/env/search.env`: `INLINE_FORMATS`, `INLINE_DENY_TEXT`, `INLINE_RECENTS`, `INLINE_SUSPECT_SECONDS`,
`INLINE_CACHE_SECONDS`.

## One-time BotFather steps

1. `/setinline` with the placeholder `cat, 😂, from:name, pack:title, new, top`.
2. `/setinlinefeedback` to the highest probability offered (without it picks never arrive and recents stay empty).
3. Do not enable inline location.

`/status` shows `inline mode on` or `OFF` once the bot has started.

## For other features

`app.services["search"](query, *, limit=50, offset=0, before=None, user_id=None) -> list[int]` returns catalogue row ids
in the order of the inline answer. Synchronous, never raises, writes nothing; `INLINE_FORMATS` and the suspect list do not
apply. Ask for `limit + 1` to learn whether more exist. `limit` is clamped to 1..1000.
