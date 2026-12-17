# talk: ask in plain words

Mention the bot, reply to it, or DM it: "@bot make all those photos I just sent into stickers".

Off unless `ANTHROPIC_API_KEY` is set (`/status` says `talk: on` or `off`). Uses `claude-opus-5-5`, one request per
message, with no conversation memory.

## What it can do
- Sticker the photos, GIFs and videos posted recently in the chat (yours or everyone's, last N, up to 30). Removed stickers stay removed.
- Sticker the message you reply to, and the rest of its album.
- `/help`, `/packs`, `/bestof`, `/grab`, `/undo`, `/remove`.
- Otherwise it just answers in a line or two.

Permissions are those of the commands: a person who may not `/steal` cannot have the bot sticker things for them.
`ALLOWED_USERS` (or `TRUST_MEMBERS=1`) decides who is trusted. Anyone in a bound group can talk to it.

"Recent" means posted since the bot started noting them, at most 24 hours back.

## What leaves the server
The addressed message's text (first 1000 characters), the sender's role, the kind of message replied to and two
counts. No pictures, names or ids. Messages that do not address the bot are never sent.
The bot also keeps a local note (file reference and sender id) of each photo/GIF/video for 2 days (albums 90).

## Limits
`CHAT_DAILY_CAP=100` messages a day in total, `CHAT_USER_DAILY_CAP=30` per person; past that it reacts 🥱.
If a request fails or is refused it reacts 🤷. Server-side refusal fallback is on.
