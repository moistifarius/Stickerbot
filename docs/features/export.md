# /export

Zips a sticker pack from the bot's own on-disk archive and sends it to the requester's private chat. It never asks
Telegram for sticker files, so it works while a pack is frozen by `/rebuild` or missing on Telegram.

## What the user sees

| Command | Who | Exports |
|---|---|---|
| `/export` | trusted (owner, `ALLOWED_USERS`, or all members with `TRUST_MEMBERS=1`) | the newest pack |
| `/export 3` | trusted | pack number 3 (the number in `/packs`) |
| `/export <name>` or a `t.me/addstickers/` link | trusted | that pack |
| `/export all` | owner only | every pack, as one export |

Members and strangers are ignored silently. In the group the command gets a 👀 reaction, then 👍 or 👎 when it ended;
nothing else is posted there. The zip arrives in the requester's DM, silently. Usage hints and failure explanations go
to the DM too. If the requester never pressed Start, one silent reply appears in the group and deletes itself after 60 s.

One export per person at a time ("Your previous export is still running").

### The zip

* `<pack name>/<nnn>_<sticker id>.<webp|png|webm|tgs>`: the sticker file exactly as it was added to the pack (for a
  photo or video turned into a sticker that is the converted sticker; no original is kept). Stored uncompressed.
* `manifest.json` last: format, time, scope, label, part, the packs in the part and one entry per sticker
  (emoji, tags, source pack, who added it as a display name, when, origin, sha256, size, `dup_of`, `missing_in_pack`).
  Unknown values are `null`. Every part has its own manifest and is a complete zip.
* Removed stickers are never exported. Stickers whose file is not archived yet (old packs still being indexed, or a
  failed download) are left out at once and listed under `not_archived` with `pending`, `failed` or `missing-file`; the
  export never waits for or re-prioritises the background archiving.
* Parts: the file name is `<pack>.zip`, or `<pack>.partNN.zip` when split. The caption says `part n of N` and the last
  part names the totals and how many stickers were left out.

### Limits

| Limit | Value |
|---|---|
| part size | `EXPORT_PART_MB` (default 45 MiB, never above 48,000,000 bytes); a finished file above 49,000,000 bytes is never sent |
| parts per export | `EXPORT_MAX_PARTS` (default 10), checked before anything is sent |
| stickers per part | 2000 |
| sends of one part | 6; two tries without an answer halve the part size, at most twice |
| live exports per person | 1 |

## Behaviour worth knowing

* The export is a job (op `export`, priority 3: after every sticker add, before background archiving). It does one
  plan slice or one part per worker run and then yields, so stickers posted meanwhile are added between parts. While
  one part uploads the single worker is busy (up to `EXPORT_SEND_TIMEOUT` plus the backstop of 30 s): lower
  `EXPORT_PART_MB` if sticker adds feel delayed during an export.
* It is not a snapshot: stickers added or removed while a multi-part export runs may be missing or appear twice; each
  manifest matches its own zip.
* A part that may already have been delivered (lost answer, a 429, a restart mid-send) is sent again with the caption
  note "Sent again ..." (a duplicate in your own chat is harmless; a missing part is not).
* After a restart the job resumes at the part it was at; leftover temp files under `<DATA_DIR>/work/export-<job>` are
  removed at start-up and when the job ends.
* A 429 on `sendDocument` makes this job wait (retry_after + 1 s) without blocking the worker. The foundation has no
  shared upload gate, so sticker uploads are not held back by it.
* An alert (`export-too-large`, owner DM, once an hour) is raised when Telegram refuses a part as too large; it
  clears at the next start. Lower `EXPORT_PART_MB` then.

## Settings

See `docs/env/export.env`: `EXPORT_PART_MB`, `EXPORT_MAX_PARTS`, `EXPORT_SEND_TIMEOUT`, `EXPORT_PART_PAUSE`.
Switch the feature off with `FEATURES_DISABLED=export`.

## Differences from the original design

The manifest has no `keywords` or `kind` fields (the v2.2 catalogue stores neither), `pos` is the place in export order
(catalogue order, since packs have no stored position), and `/export all` includes frozen packs.
