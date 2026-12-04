# Best-of pack

A pack of the stickers the group uses most, kept up to date by the bot. The stickers in it are copies: the
originals stay where they are in the main "Stickies" packs.

## What you see

* `/bestof` (any member of the group; in the group or in a private chat): the pack link, how many of the
  `BESTOF_SIZE` places are filled, how long ago it was refreshed, and the ten most used stickers
  (emoji and count). In the group the answer is one silent reply, and at most one per minute; a repeat inside
  the minute only gets a 👌 reaction. Anything typed after `/bestof` is ignored.
* The first time the pack holds a sticker, its link is posted once (silently) in the group, or to the owner when
  no group is bound.
* The owner's `/status` has a `bestof:` line: places filled, pack, age of the last refresh, changes made,
  changes still due, skipped stickers, and `PAUSED (same document)` when the refresh is paused.
* Owner alerts: refresh failed; stickers that could not be copied (skipped for 7 days); the pack vanished and a new
  one is being built; the refresh is paused because Telegram kept a copy's sticker id.

## How it works

* Ranking: how often each sticker (and its copies) was sent in the group. A sticker needs `BESTOF_MIN_USES`
  uses. Ties favour stickers already in the pack, then the most recently used. Counts start when the bot started
  counting; there is no history before that.
* Membership only. A timer queues one low-priority refresh job every `BESTOF_INTERVAL_HOURS`. Each run makes at
  most `BESTOF_MAX_CHANGES` changes and continues after `BESTOF_STEP_PAUSE_SECONDS` while more are due:
  a leaver (a copy that no longer ranks) is replaced by an entrant in one `replaceStickerInSet`; free places
  are filled with `addStickerToSet`; a surplus (the size was lowered) is dropped. Then the most used sticker is
  moved to position 0. Nothing else is ordered, so the pack is NOT in rank order.
* Copies are uploaded from the archived original, never by the main sticker's file id. A sticker whose archive file
  is not there yet waits.
* The pack is never deleted, and never loses its last sticker (the foundation defers that delete).
* A sticker that is removed (veto, `/undo`, `/remove`, gallery) loses its copy at once; the hole is filled at the
  next refresh. `/restore` and `/steal` do not recreate the copy; it returns when it ranks again.
* A copy deleted from the pack by hand is forgotten and added again if it still ranks. A sticker added to the
  pack by hand is left alone (it takes one of the places).
* A pack that vanishes is waited for (`BESTOF_REBUILD_AFTER_HOURS`, default 24), then a new pack with the next
  name is built and its link posted.
* A crash or network error during a refresh resumes from the saved job state; the look-first helpers never add
  or replace twice.
* `FEATURES_DISABLED=bestof` leaves the pack completely alone; queued refresh jobs wait.

## Settings

See `docs/env/bestof.env`. Live-only facts and their fallbacks: `docs/live-checks/bestof.md`.

## Data

No tables. kv prefix `bestof`: `refreshed_at`, `last` (summary for `/status`), `skip` (entrants that failed twice,
until when), `announced`, `lost`, `paused`, `said_at` (cooldown). Pack kind `bestof` (infix `best`, names
`best_<n>_by_<bot>`, title "Best of").
