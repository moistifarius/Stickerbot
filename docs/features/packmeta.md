# packmeta: pack titles and covers

Code: `stickerbot/features/packmeta/` (`titles.py`, `cover.py`, `texts.py`). Settings: `docs/env/packmeta.env`.
Live-only facts: `docs/live-checks/packmeta.md`. Tests: `tests/test_packmeta_titles.py`, `tests/test_packmeta_cover.py`
(support in `tests/support_packmeta.py`).

## What the user sees

### Titles (automatic, silent)

Every main pack (`<base>_<n>_by_<bot>`) gets a title built from the dates its stickers were ADDED. Best-of and
emoji packs are not touched. A title change sends no message and no reaction.

| Form | When | `pretty` (default) | `ascii` |
|---|---|---|---|
| F1 | no sticker with a known date | `Stickies 3` | `Stickies 3` |
| F2 | some stickers dated, some not (for example a v1 pack that got new stickers) | `Stickies 3 · until Jan 2027` | `Stickies 3 - until Jan 2027` |
| F3 | all dated, one month | `Stickies 7 · Nov 2026` | `Stickies 7 - Nov 2026` |
| F4 | all dated, several months | `Stickies 7 · Nov 2026 – Jan 2027` | `Stickies 7 - Nov 2026 to Jan 2027` |

Rules:

* T1. The only date source is the catalogue's `added_at`. Imported stickers have none (0 = unknown), so a pack of
  imported stickers shows no date. Never `first_seen`, `ord`, the import time or the clock.
* T2. Counted: `status = 'active'` and `missing_since IS NULL`. A removed sticker stops counting at once; a moved sticker
  counts in its new pack with its old date.
* T3. Month labels are English, UTC, from a fixed table (no locale, no time-zone setting).
* T4. The decorated title is used only if it is at most 64 UTF-8 bytes; otherwise the plain title is used. A date suffix is
  never cut in half.
* T5. The number in the title comes from the pack NAME, so v1 titles with a wrong number are corrected.
* T6. Batching: Telegram apps can take up to an hour to show a new title, so a sweep runs every `PACKMETA_TITLE_MINUTES`
  and queues at most `PACKMETA_TITLE_BATCH` edits, newest pack first, as a low-priority job (after adds and requests). An
  add never causes a title call.
* T7. Skipped: frozen packs (a rebuild is running; a job queued before the freeze waits), and a pack that has stickers
  Telegram knows about but the catalogue does not (never guess a title from nothing).
* T8. A title changed by hand in a Telegram app is not noticed; it is overwritten the next time the computed title differs
  from the title the bot stored.
* T9. A refused title is remembered for 24 hours (the same title is not sent again meanwhile), the owner gets ONE alert
  (`packmeta-title`, resolved when a title succeeds), then it is tried once more. `STICKERSET_NOT_MODIFIED` counts as success.
  If the dot or the dash is the problem, set `PACKMETA_TITLE_STYLE=ascii`.
* `PACKMETA_TITLE_MINUTES=0`: the bot never changes a title.

### `/cover` (trusted)

| Syntax | Meaning |
|---|---|
| `/cover` as a reply to a sticker | a 100x100 picture of that sticker becomes the custom cover of the main pack the sticker is in |
| `/cover reset` as a reply | the custom cover of that sticker's main pack is dropped (Telegram shows the first sticker again) |
| `/cover reset <n>` | same for main pack number `n` (1 to 6 digits); no reply needed |

The replied sticker is resolved through the uid alias table, so the sticker that was hoovered, a sticker sent from one of
our packs and a sticker sent from a copy (best-of, emoji) all find the row's main pack. `reset` also works for a sticker
of one of our packs whose uid is unknown (the pack is taken from its set name).

Feedback follows the noise rule. The command gets 👀 when queued, then 👍 or 👎 when the job finished. Texts: a success
goes to the caller's DM only (dropped when the DM is closed, never a group message); a failure goes to the DM, else to a
silent group reply that deletes itself after 60 seconds. Refusals up front (👎 and a text): no reply or not a sticker or bad
arguments (usage), sticker not in one of our packs or removed, no such pack number, animated sticker, pack frozen, sticker
marked missing, a cover job for that pack already queued. After the job: Telegram refused the cover (the text names
Telegram's code), the sticker or pack is gone, the picture could not be made. Network trouble or a flood wait keeps the 👀
until the job ran; after the retries are used up the command gets 👎 and no text.

Details:

* A static sticker: the whole picture scaled to fit 100x100 (never cropped), transparent padding, lossless WEBP. A video
  sticker: its FIRST frame (decoded with libvpx-vp9 so transparency is kept). An animated sticker (`.tgs`) is refused.
* The cover is always uploaded (never a `file_id`) as `format="static"`.
* ONE attempt per command. After a refusal nothing else is sent: the pack keeps the cover it had (an earlier custom cover or
  Telegram's default) and the caller is told once.
* Nothing about covers is automatic. A custom cover stays when its sticker is later moved, removed or vetoed, until
  somebody sends `/cover reset`. `/status` lists such a cover.
* The bot never reorders a pack (`setStickerPositionInSet` is never sent). "Position 0 / first sticker as cover" is only
  Telegram's own default when no custom cover exists, or when a cover was refused.
* `/cover reset` on a pack without a custom cover is sent anyway (a hand-made one may exist); "not modified" is success.
* A cover job queued just before a rebuild froze the pack waits (retried every 5 minutes) and runs after the unfreeze.

### `/status` lines (owner)

`packmeta: <c> custom covers, <r> titles refused`; one line per custom cover whose sticker is no longer active; and the last
result of a static cover on a static-only pack and on a mixed pack (evidence for live checks P1 and P2).

## What it never does

Change which stickers a pack holds or their order; set or drop a cover on its own; touch best-of / emoji packs; post into the
group (except the self-deleting failure note); call a sticker-set method outside its two worker ops.

## How it is built

* Ops (run by the one worker): `packmeta_title {pack, title}` (priority 8) and `packmeta_cover {pack, action, sticker_id,
  by, user_id, chat_id, message_id, private}` (priority 4; dedup `packmeta_cover:<pack>`). Both use `hoover.edit`
  (idempotent edits, flood waits waited out). A title edit also updates the stored pack title.
* The `outcome` hook writes the reaction of a finished cover job and remembers refused titles. It makes no Telegram call
  apart from the reaction.
* The sweep (`packmeta_titles`) reads the database and enqueues; it makes no Telegram call. It does nothing while a flood
  wait is running.
* Private tables: `packmeta_cover(pack, sticker_id, set_by, set_at)`, `packmeta_title_refused(pack, title, error, at)`;
  kv prefix `packmeta` (`cover_static_pack`, `cover_mixed_pack`: `{result, kind, pack, at}`).
* Pillow 13 and ffmpeg are already in the image; no new dependency.
