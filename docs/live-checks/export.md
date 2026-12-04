# Live checks: export

Facts only a run against live Telegram can prove. Each has a safe fallback for both outcomes.

| # | What to check | If yes / works | If no (what the code does now) |
|---|---|---|---|
| export-1 | `/export` of a real pack typed in the group: the zip arrives silently in the requester's DM, opens on phone and desktop, `.webp` / `.webm` / `.tgs` intact, `manifest.json` readable; the group shows only the two reactions | acceptance | any other result: read the log line `export refused:` and fix the cause |
| export-2 | A part of about 45 MiB (`/export all` on the full archive, or step `EXPORT_PART_MB` up): accepted? How many seconds per part? | keep `EXPORT_PART_MB=45`, `EXPORT_SEND_TIMEOUT=300` | refused as too large: a 413 with a JSON body or a 400 "file is too big" halves the part at once and alerts (`export-too-large`); a non-JSON 413 or a timeout counts as "no answer" and halves after two tries. Set `EXPORT_PART_MB` lower permanently. Slow uplink: raise `EXPORT_SEND_TIMEOUT` or lower the part size |
| export-3 | One manual `sendDocument` of a 51 MB file: HTTP status, whether the body is JSON, the description | tells which of the three refusal shapes above is real | all three are handled |
| export-4 | Several parts with `EXPORT_PART_PAUSE=0`: does a 429 appear on `sendDocument`? Is the refused part delivered anyway? | refused: the resend after the wait delivers the only copy | delivered anyway: the requester gets that part twice, the second one marked "Sent again"; at most 6 sends per part |
| export-5 | `/export` in the group by a trusted user who never pressed Start: the error text; the group note names the bot and is gone after 60 s. Same with the owner after blocking the bot | any 403, and a 400 containing "chat not found" / "user not found", ends the job as `dm-closed` with the note | an unrecognised 400 ends the job with "Telegram refused the file, so the export stopped." (the log has the text; add it to `export/__init__.py`) |
| export-6 | Post a sticker in the group while a large part uploads: seconds until its 👍 | the worker-hold note in `docs/features/export.md` holds | lower `EXPORT_PART_MB` |
| export-7 | Does `request_timeout` on `sendDocument` cover the whole multipart upload (aiogram's default session timeout is 60 s total)? | uploads up to `EXPORT_SEND_TIMEOUT` complete | a part that needs longer than the timeout is "no answer", then halved |

Note on export-4: `sendDocument` goes straight through the bot (not through `Hoover.tg`), so a 429 only defers the export
job. If Telegram's upload limit turns out to be bot-wide, sticker uploads take their own 429 and wait it out; nothing
breaks. Keep `EXPORT_SEND_TIMEOUT` below about 570 s: a longer upload would outlast `HEARTBEAT_STUCK` (600 s) and turn
the Docker health check red.
