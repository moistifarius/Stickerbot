# ignore (and trolls)

Two features in `stickerbot/features/ignore.py` and `stickerbot/features/trolls.py`. They never import each other,
so a bug in the teasing lines can not switch hoovering off.

## Commands (trusted users; with `TRUST_MEMBERS=1` every member)

| Command | Does |
|---|---|
| `/ignore` (reply to a sticker) | stop hoovering that sticker's pack |
| `/ignore user` (reply to a message, in the group) | stop hoovering that person |
| `/ignore @name` | the same by username (the person must have been seen by the bot) |
| `/ignore <pack name or t.me/addstickers link>` | stop hoovering that pack |
| `/unignore ...` | the same five forms, plus `/unignore <number>` (the number shown by `/ignored`) |
| `/ignored` | the pause state and the list, with numbers |
| `/pause [minutes]` | pause automatic hoovering until `/resume`, or for 1 to 43200 minutes |
| `/resume` | end a pause (also repairs an unreadable pause value) |

A picked mention of a person without a username (a `text_mention`) also works: `/ignore <mention>`.

Refused: bots, the bot's own packs, the owner (unless the owner or the person themselves asks), a 501st entry.
`/unignore` has no such checks, so every entry can always be removed. A pack name is only checked by its spelling
(a name that does not exist simply never matches). Matching is case-insensitive for packs.

## What the group sees

Nothing is written into the group. A successful command gets a thumbs-up reaction and one line in the caller's
private chat. A refused command gets a thumbs-down and the explanation in the caller's DM (or, when the DM is not
possible, a silent reply that deletes itself after 60 s). `/ignored` is the one command that answers in the chat.
A sticker dropped by the pause or by the list gets no reaction, no message and no job.

## Rules

* Only automatic hoovering of the group (job origin `hoover`) is affected. Stickers and media sent to the bot in private,
  `/steal`, `/grab`, `/quote`, `/text`, `/clip`, `/emoji`, veto taps, removals, inline search, usage counting and
  member tracking are not.
* Forward only: nothing already in a pack is removed and no block entry is made. The same sticker is hoovered when a
  person who is not ignored posts it from a pack that is not ignored.
* A sticker posted while paused is never queued and is NOT recovered later (use `/steal`).
* The check runs when the sticker is queued AND again in the worker right before the add, with the state of that moment:
  a job queued before the pause that runs during it is dropped; a job still waiting when a timed pause has ended is added.
* Fail closed: an unreadable pause value (also not-a-number / infinity), a missing table or a database error refuses the
  job and logs the error. `/pause` or `/resume` repairs the value. `/ignored` shows `state unreadable, send /resume`.
* A pause without an end that has lasted `PAUSE_ALERT_HOURS` (default 24) raises the alert `ignore-paused` (checked every
  5 minutes); `/resume` clears it. A timed pause never alerts. `/status` shows one line of counts.
* If the `ignore` feature fails to load (for example a broken table) nothing is registered and every group sticker is
  hoovered, as with `FEATURES_DISABLED=ignore`.

Setting: `PAUSE_ALERT_HOURS` (see `docs/env/ignore.env`).

# trolls

After SOME automatic adds in the group the bot posts one silent, plain teasing line about one configured friend.
Off until `TROLL_USER_ID` and `TROLL_NAME` are set. A line is sent only when all hold: the add is automatic (origin
`hoover`), fresh (not `late`) and in the bound group; fewer than `TROLL_DAILY_CAP` (default 3) lines were sent in the
current local calendar day; `TROLL_MIN_GAP` seconds (default 3600) passed since the last one; and a dice roll under
`TROLL_CHANCE` (default 0.25) succeeds. It is never the same line twice in a row (16 lines). Duplicates, blocked, failed
and ignored stickers, DMs, `/steal`, `/grab` and every other origin never get one.

The day is the container's `TZ` (UTC when unset). The slot is taken before the send and not given back, so the cap is a
hard upper bound, across restarts as well; a line whose send fails is lost. With `TROLL_MENTION=1` some lines link the
name to the user (`tg://user?id=`). State is one kv value `trolls:state`; an invalid value is deleted (that add gets no
line). `/status` shows `trolls: n of cap lines today`.

Migration: the engine no longer sends trolls (done in the foundation). The old friend-id setting is not read; set
`TROLL_USER_ID` and `TROLL_NAME`. The old `TROLL_CHANCE` default of 1.0 is now 0.25.
