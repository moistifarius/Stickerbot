# Emoji: custom emoji copies of stickers

`/emoji` (trusted users and the owner) turns one of the bot's stickers into a 100x100 custom emoji.

## What the user sees

| You send | What happens |
|---|---|
| `/emoji` as a reply to a sticker | An emoji copy is made. The command gets a 👀, then a 👍. The link to the emoji pack comes to you as a private message (in a private chat: as a reply). |
| `/emoji remove` as a reply to a sticker | The sticker's emoji copy is dropped at once; Telegram's delete follows in the background. |
| `/emoji` anywhere else, or with other words | A short usage hint (private message, else a silent note that deletes itself after 60 seconds). |

Rules:

* The sticker must already be in the bot's packs (reply to a sticker the bot hoovered, one from its packs, or a look-alike that was skipped).
  An unknown sticker gets "Add it first with /steal".
* One emoji per sticker. Asking again answers with the existing link and changes nothing.
* A removed sticker cannot become an emoji; removing a sticker also drops its emoji copy. Restoring it does not bring the emoji back: send `/emoji` again.
* Emoji live in their own packs, `emoji_<n>_by_<bot>`, 200 to a pack, opened at `https://t.me/addemoji/<name>`. The title is `<EMOJI_PACK_TITLE or "<Pack title> Emoji"> <n>`.
* The group stays quiet: the only group message is ONE link per emoji pack ever created (silent). With no group bound that link goes to the owner.
* If the requester never opened a private chat with the bot, failure texts appear as a silent reply that deletes itself after 60 seconds.
* The emoji keeps the sticker's emoji list and search keywords as they were when it was made (it is not synchronised later).
* `/emoji remove` on the only emoji of a pack: Telegram will not delete a pack's last sticker, so it stays visible until the next emoji is added to that pack, then the delete runs.

## Formats

| Source | Emoji |
|---|---|
| static | lossless WEBP, exactly 100x100, centred on a transparent canvas, at most 120 KB (a worst-case noise image is about 30 KB) |
| video | VP9 WEBM with transparency, exactly 100x100, 30 fps, at most 88 frames (under 3 s), encoded down a quality ladder until it is at most about 60 KB (the stricter of the two byte limits Telegram documents, 64 KB and 256 KB) |
| animated (.tgs) | never rendered: the unchanged file is offered to Telegram. If Telegram refuses it, the user is told "Animated stickers cannot become emoji" and nothing else happens |

The converters live in `stickerbot/features/emoji/convert.py` and are the only place the dimensions and byte limits are enforced.

## Who can use the emoji (Premium)

Only Telegram Premium users can send custom emoji in chats. Everybody can see them; anybody can use them in their own Saved Messages.
The one exception: a supergroup that has reached the boost level for a group emoji pack, where an admin chooses the bot's emoji pack as
the group's emoji pack by hand in a Telegram app; then every member can use them in that group. The Bot API has no method for that step
and the bot never attempts it. The bot never puts a custom emoji into its own messages. This is repeated in the usage text and the new-pack message.

## Settings

See `docs/env/emoji.env`: `EMOJI_PACK_TITLE`. `FEATURES_DISABLED=emoji` switches the feature off (the command is not registered; existing
emoji stay, and removing a sticker still drops its copies).

## How it works

`/emoji` only enqueues a job (dedup key per sticker) and reacts; the worker op `emoji_copy` does the Telegram work, so it is serialised with adds.
The op converts the archived original (or downloads it once), uploads the bytes inside the add (no separate upload call), and adds them with
`Hoover.add_to_kind("emoji", ...)`, which is look-first (a lost reply never adds twice) and rolls over to a new pack when one is full. The
result is stored in the job state before the catalogue row is written, so a retry after a crash repeats only the row. If the sticker was
removed while the add was in flight, the orphan emoji is queued for unlinking instead of being recorded.

Definite refusals: an emoji-list error retries once with the default emoji; any other non-file error retries once without keywords; a file error
ends the job (`Telegram refused that emoji.`, owner alert `emoji-refused`, resolved by the next accepted static or video emoji; for animated
stickers there is no alert, the outcome is stored as `emoji:tgs` and shown in `/status`).

Tests: `tests/test_emoji.py` (dispatcher level), `tests/test_emoji_convert.py` (converters; needs ffmpeg).
