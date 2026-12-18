# talk: ask in plain words

Mention the bot, reply to it, or DM it: "@bot make all those photos I just sent into stickers".

Off unless `ANTHROPIC_API_KEY` is set (`/status` says `talk: on` or `off`). Uses `claude-opus-5-5`, one request per
message, with no conversation memory.

## What it can do
- Sticker the photos, GIFs and videos posted recently in the chat (yours or everyone's, last N, up to 30). Removed stickers stay removed.
- Sticker the message you reply to, and the rest of its album.
- Fix a sticker: "you didnt include the caption", "make it say monday again", "keep the background". Reply to the
  sticker, or it takes your newest. It redoes it from the original picture and removes the old one only after the
  new one is in. You can fix your own; the owner can fix any. Words go on still pictures only, in capitals like
  `/text`. "sticker these with their captions" writes each photo's posted caption on it.
- "you missed the other guy on the right": the cutout model only picks the main subject, so the bot shows it that half of
  the photo by itself (or both halves and the middle if no side is given) and merges what it finds. Photos only.
- `/help`, `/packs`, `/bestof`, `/grab`, `/undo`, `/remove`.
- Otherwise it just answers in a line or two.

Permissions are those of the commands: a person who may not `/steal` cannot have the bot sticker things for them.
Any member of a bound group (anyone who has posted there) can talk to it and make stickers. Removed stickers stay removed unless a trusted user (`ALLOWED_USERS`, or `TRUST_MEMBERS=1`) asks.

"Recent" means posted since the bot started noting them, at most 24 hours back.

## What leaves the server
The addressed message's text (first 1000 characters), the sender's role, the kind of message replied to and two
counts. No pictures, names or ids. Messages that do not address the bot are never sent.
The bot also keeps a local note (file reference, sender id and posted caption) of each photo/GIF/video for 2 days
(albums 90). The caption is drawn by the bot itself and is not sent to the API.

## Limits
`CHAT_DAILY_CAP=100` messages a day in total, `CHAT_USER_DAILY_CAP=30` per person; past that it reacts 🥱.
If a request fails or is refused it reacts 🤷. Server-side refusal fallback is on.
