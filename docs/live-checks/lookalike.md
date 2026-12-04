# Live checks: lookalike

| # | Question | If yes | If no (what the code does now) |
|---|---|---|---|
| 1 | After Telegram converts an uploaded static sticker (re-encode, rescale or pad), is the downloaded file still within block <= 12 of the original? Add one known picture, read both signatures (`/lookalikes` shows the numbers of the next copy) | copies from other packs are skipped (`auto`) | such copies fail the pixel check or the candidate stage and are ADDED, with the link "similar to #id" when they are candidates. Never a wrong skip. Re-measure with `proto/phash_realcal.py` on the archive and decide whether to raise `Thresholds.block` (do not go above 12 without evidence) |
| 2 | Does Telegram keep the bytes of an uploaded `.webm` / `.tgs`? | identical files are exact copies (`raw:` digest) and skipped in every mode | the canonical `.tgs` digest still catches the same drawing; video falls back to the three-frame flag |
| 3 | Is `Sticker.thumbnail` usable for `.tgs` / `.webm`? | optional later improvement (a "possibly the same" hint) | not used: `.tgs` is exact + canonical only, video uses three decoded frames |
| 4 | Do real video stickers decode with `-c:v libvpx-vp9` (alpha) in the production image? | flagged video look-alikes work | `video_signatures` raises, the sticker is added unchecked and its row is marked unreadable |
| 5 | Do a real group's look-alikes have `block` 13-22 often? Read the `none` / `similar` rows of the log | keep `block` 12 and rely on "similar to" | n/a: calibrate from the log, not from guesses |
| 6 | Does a skipped look-alike's 🤔 stick when the engine also reacted (👌 in a DM)? The outcome hook reacts after the engine | the group shows 🤔 | the reaction shown is the engine's 👌; behaviour is unchanged otherwise |

Start with `LOOKALIKE=flag` for a few days if the group's art is unlike the calibration set; `/lookalikes` then lists what
`auto` would have skipped ("flagged (would skip in auto)"), and `auto` can be turned on afterwards.
