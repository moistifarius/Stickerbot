# Look-alike dedup

The same picture posted again from another pack (a different Telegram file, so a different id) is not added a
second time.

## What the group sees

* A look-alike of a sticker we hold is skipped and the message gets a 🤔 reaction (an identical file keeps the
  engine's 👌). Nothing is posted.
* A look-alike of a sticker that was removed earlier is not added either: the usual 🙈. `/steal` (reply to the
  sticker) overrides both: it is added, and linked to the look-alike as "similar to #id".
* Near misses (same character, other face or caption) are added as before. The catalogue row keeps
  `similar_to`, so a gallery can show variants side by side.
* Video stickers are only ever flagged (added, linked, logged), never skipped. `.tgs` stickers are matched on
  their drawing only (names, generator metadata, key order and number formatting are ignored).

## Owner view

`/lookalikes` (owner only; answers in the owner's DM when typed in the group) shows the mode, how many stickers are
signed or waiting, and the last ten decisions with their numbers (`dhash`, `amask`, `block`). `/status` has a
one-line summary. The log is the data for adjusting the thresholds.

## How it decides

1. Exact: same bytes (`raw:` sha256), and for `.tgs` the same canonical drawing (`tgs:`). No false positives.
2. Candidate: dHash distance <= 12, alpha-mask distance <= 6, aspect ratio within 3 %. Cheap, NOT a verdict.
3. Verdict: the worst 4x4-block difference of the two 64 px thumbnails (cut-outs composited on grey, cropped to
   the alpha bounding box) must be <= 12 (0-255 scale). Only this stage may skip a sticker.
4. Video: first, middle and last frame (full canvas) must all pass 2 and 3; the result is never used to skip.

`blocked` (a look-alike of a removed sticker) wins over `same`. All numbers live in `Thresholds`
(`stickerbot/lookalike_hash.py`). `block` must not be raised: real copies reach 13-22, but the nearest pair of
different stickers measured was 20 on synthetic art (37 on real art). The candidate stage is the widened one
recommended by the calibration (it recovers copies the strict one lost and changed no verdict on 4.4 million real
pairs).

## Signing and back-processing

Every sticker is signed when its file is archived (`archived` hook), so two look-alikes queued back to back cannot
both pass (the worker is sequential). Rows archived before the feature existed (including the imported ones, once
their file is downloaded) are signed by bulk jobs, one per second, `LOOKALIKE_BACKFILL` per ten minutes. A file
that cannot be read is marked unreadable once and not retried. Storage is about 4.7 KB per static sticker (three A row whose archive file is missing on disk is retried at most once a day, so it never blocks the rows behind it.
times that per video), in the `lookalike_*` tables.

## Known blind spots

Edits under about 6 px or of faint contrast are merged. Recoloured, mirrored, cropped and hairline-edged copies
(whiskers define the crop box) may be added as new stickers; so are re-timed video copies and re-exported `.tgs`
files. These are misses (a duplicate gets added), never wrong skips. A phone video (`/steal` of a video) is not
compared; a photo is, on its original bytes against the stored stickers.

## Settings

See `docs/env/lookalike.env`: `LOOKALIKE=auto|flag|off`, `LOOKALIKE_BACKFILL`, `LOOKALIKE_LOG_KEEP`.

## Failure behaviour

Everything fails open: a file that cannot be decoded (corrupt, truncated, over 25 megapixels, a video over
2048 px or 3600 frames, a `.tgs` that inflates past 16 MB, ffmpeg taking over 30 s) is added without a check. A
crashing check is logged and the add goes on.
