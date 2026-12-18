# Stickerbot

A Telegram "sticker hoover": every sticker posted where the bot can see it is
added to your own sticker packs, with no duplicates. It can also turn photos, GIFs and
videos into stickers, and grab whole packs.

## What it does

| | |
|---|---|
| **Hoover** | Any sticker in a group the bot is in (or sent to it in DM) goes into the current pack. Static, animated and video stickers share packs (Telegram allows mixed sets of up to 120). When a pack is full, a new one is created and its link posted. |
| **Feedback** | 👍 added · 👌 already had (DM only, to keep groups quiet) · 👎 failed (in DM you also get the reason) |
| **Make stickers** | Trusted users can DM a photo, image file, GIF or short video. Images are scaled so the long side is 512 px. Video is converted to VP9 WEBM: no audio, 512 px, ≤30 fps, ≤3 s (clips up to ~9 s are sped up, longer ones trimmed), ≤256 KB. An emoji at the start of the caption sets the sticker's emoji. |
| `/steal` | Reply to a photo, GIF, video or sticker in a group to add it. On a photo in an album it takes the whole album (albums posted since the bot started tracking them). |
| `/grab` | Reply to a sticker (or `/grab https://t.me/addstickers/NAME`) to hoover the whole pack. Reports a summary when finished. |
| `/packs` | Lists our packs with counts. |
| Owner | `/undo` removes the last added sticker, `/remove` (as a reply) removes that sticker from our pack, `/status`, `/logs [n]`. |

## Reliability (what v1 got wrong)

- **Flood control is waited out.** Telegram's `RetryAfter` used to 👎 and drop the sticker. Network and 5xx errors now back off and retry.
- **The queue is persistent** (SQLite in `/data`). A restart or crash loses nothing, and there is no 50-item cap.
- **Telegram is the source of truth.** At startup the bot finds existing `<base>_<n>_by_<bot>` packs, reads their real counts and stickers, and carries on in the newest pack that has room. If Telegram says a pack is full, the bot rolls over to a new pack.
- **Fixed:**
  - The first sticker of every new pack was added twice.
  - Switching between static and animated stickers started a new pack each time.
  - Failed resizes were marked 👍 and never retried.
  - The "circuit breaker" slowed every sticker forever once tripped.
  - Pack names could lose their `_by_<bot>` suffix.
- **Fallbacks:** if Telegram rejects reusing a sticker's `file_id`, the bot downloads, normalizes and re-uploads it. If it rejects an emoji, the bot uses the default emoji instead.
- **Migration:** a v1 `pack_state.json` in the data dir is imported once (its seen list and current pack).

## Run (Docker)

```bash
cp .env.example .env    # fill BOT_TOKEN, OWNER_ID and GROUP_ID
mkdir -p data && chown 99:100 data
docker compose up -d --build
docker compose logs -f
```

Requirements on the Telegram side:
1. Use the **same bot token** as before. Packs belong to the bot that created them.
2. The owner (`OWNER_ID`) must have opened a DM with the bot and pressed **Start**.
3. To see stickers in groups, turn off **Group Privacy** and enable inline mode in @BotFather (see "BotFather setup" below), and re-add the bot, or make it a group admin.

Configuration is documented in `.env.example`. The container runs as 99:100 and has
a heartbeat healthcheck.

## Develop

```bash
docker build -t stickerbot:local .
docker run --rm -u 0 -v "$PWD/tests:/app/tests:ro" stickerbot:local \
  sh -c 'pip install -q pytest && python -m pytest -q tests'
```

The tests use a fake Telegram bot (`tests/fakebot.py`) for the queue, pack and retry
logic, and real ffmpeg and Pillow for the media conversion.

## v2.2 foundation

- **Group binding (fail-closed):** set `GROUP_ID` (or send `/bind` in the group as the owner). `/bind` in further groups files their stickers too; `/unbind` removes one of those. Until then nothing is hoovered from groups. DMs are served to the owner, `ALLOWED_USERS` and people seen in the group.
- **Roles:** owner, trusted (`ALLOWED_USERS`, or all members with `TRUST_MEMBERS=1`), member (seen in the group), anyone. Commands are role-checked before they run; `/help` lists what your role can use.
- **Catalogue and archive:** every sticker in our packs is a database row (provenance, emoji, usage count). Every add downloads the original once and archives it (`ARCHIVE_DIR`); existing stickers are imported at start-up and archived slowly in the background.
- **Lasting removal:** `/undo` and `/remove` keep the row and block the sticker (reaction 🙈) until `/steal` or `/restore <n>`; `/removed` lists them. A pack's last sticker is never deleted on Telegram until the pack gets another one.
- **Safer adds:** after a network error the bot looks at the pack before it resends, so a lost reply does not double-add.
- **Quiet group:** reactions only; owner commands typed in the group answer in the owner's DM; failure notes go to the user's DM or delete themselves after a minute.
- **Features:** drop a module in `stickerbot/features/` (see `docs/ARCHITECTURE.md`).

## v2.2 features

Every feature is a module in `stickerbot/features/` with its own page in `docs/features/`, settings in `.env.example`
and live-only facts in `docs/live-checks/`. Any of them can be switched off with `FEATURES_DISABLED`.

- **Inline search** (`search`): `@bot cat` in any chat searches every hoovered sticker by emoji, keyword, source pack and adder. Only people seen in the group (plus `ALLOWED_USERS` and the owner) get results. Also fills Telegram's own per-sticker search keywords.
- **Best-of pack** (`bestof`): counts how often each sticker is sent in the group and keeps an auto-refreshed top-120 pack.
- **Pack titles and covers** (`packmeta`): date-range titles, thumbnail covers, `/cover`.
- **Look-alike detection** (`lookalike`): the same picture re-posted from another pack is found by a perceptual hash (first frame for video). Mode `LOOKALIKE=auto|flag|off`.
- **Veto button** (`veto`): anyone in the group can undo an add with one tap for about a minute.
- **Ignore lists, pause, troll cap** (`ignore`, `trolls`): `/ignore`, `/unignore`, `/ignored`, `/pause`, `/resume`; teasing lines are off until `TROLL_USER_ID` and `TROLL_NAME` are set, and capped per day.
- **Quote stickers and captions** (`quote`): `/quote` on a message makes a sticker with the sender's name and avatar; `/text` adds a caption to a photo.
- **Plain words** (`talk`): "@bot make those photos I just sent into stickers". Needs `ANTHROPIC_API_KEY`; see docs/features/talk.md.
- **Background removal** (`cutout`): photos are cut out by a ComfyUI GPU box (`COMFYUI_URL`). If it is down the photo is added uncut.
- **Smarter clips** (`clip`): picks the best 3 seconds of a video; `/clip 4.5` chooses the start.
- **Custom emoji** (`emoji`): `/emoji` makes a 100x100 custom emoji copy of a sticker.
- **Export** (`export`): `/export` zips a pack and sends it to your DM.
- **Web gallery** (`gallery`): browse, retag, delete and move stickers. Password mode for the LAN; Cloudflare Access mode only after the operator approves it.
- **Alerts** (`alerts`): ntfy push, a heartbeat monitor, self-checks and `/alerts`.

## Commands by role

Roles: **owner**, **trusted** (`ALLOWED_USERS`, or all members with `TRUST_MEMBERS=1`), **member** (seen in the bound group) (anyone who has posted there), **anyone**. `/help` shows what your role may use.

| Role | Commands |
|---|---|
| anyone | `/help`, `/packs` |
| member | `/steal`, `/text`, `/clip`, `/quote`, `/bestof`, photos/GIFs/videos sent in a DM, inline search, the veto button, talking to the bot |
| trusted | `/grab`, `/emoji`, `/cover`, `/export`, `/ignore`, `/unignore`, `/ignored`, `/pause`, `/resume` |
| owner | `/bind`, `/unbind`, `/status`, `/logs`, `/undo`, `/remove`, `/removed`, `/restore`, `/rebuild`, `/reindex`, `/lookalikes`, `/alerts` |

The exact role of each command is in the registry (`app.command(name, desc, role)`); a test walks every command with a lower role.

## BotFather setup

1. Create the bot, put its token in `BOT_TOKEN`.
2. `/setprivacy` → **Disable** (and re-add the bot to the group, or make it an admin) so it sees group stickers.
3. `/setinline` → set a placeholder, for example "search stickers". Needed for inline search.
4. `/setinlinefeedback` → **Enabled** (100%). Needed for the recent-picks list.
5. Check with `/status` (search shows "inline mode on") and the start-up log; the alerts feature warns when privacy or inline mode is wrong.

## Security notes

- Group binding is fail-closed: nothing is hoovered from groups until `GROUP_ID` or `/bind` is set.
- Commands are role-checked before the handler runs; protective hooks (ignore, veto, look-alike) fail closed.
- The gallery has two auth modes, exactly one at a time. Password mode is for a trusted LAN only: publish its port on a trusted interface (see the commented `ports` lines in `docker-compose.yml`) and never put a public hostname in front of it. Access mode verifies the Cloudflare Access token itself.
- Tokens are redacted from every log line; the ntfy topic and ComfyUI URL are not logged. Keep `.env` out of git.
- Deleting a pack is never done without the owner's confirmation; removals keep the catalogue row.

## Live checks

Nothing in v2.2 has run against live Telegram. Each feature lists what to prove, with fallbacks, in `docs/live-checks/`:
[foundation](docs/live-checks/foundation.md), [search](docs/live-checks/search.md), [bestof](docs/live-checks/bestof.md),
[packmeta](docs/live-checks/packmeta.md), [lookalike](docs/live-checks/lookalike.md), [veto](docs/live-checks/veto.md),
[ignore](docs/live-checks/ignore.md), [quote](docs/live-checks/quote.md), [cutout](docs/live-checks/cutout.md),
[clip](docs/live-checks/clip.md), [emoji](docs/live-checks/emoji.md), [export](docs/live-checks/export.md),
[gallery](docs/live-checks/gallery.md), [alerts](docs/live-checks/alerts.md).
