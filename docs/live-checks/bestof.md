# Live checks: bestof

Facts that only a run against live Telegram can prove. Each has a safe fallback for both outcomes.
(Numbers 10, 11 and 13 of `foundation.md` apply here as well.)

| # | Question | If yes | If no (what the code does) |
|---|---|---|---|
| 1 | Does an uploaded copy get its own `file_unique_id`? (foundation 10) | copies are told apart from originals; drops and replaces behave as designed | the first copy whose id equals the original's pauses the refresh, alerts the owner (`bestof-same-document`) and sends nothing more. `BESTOF_ALLOW_SAME_DOCUMENT=1` resumes it: adds and replaces work, a leaver is only forgotten (the foundation refuses to delete it from Telegram) |
| 2 | Does `replaceStickerInSet` keep the position and change the sticker's id? (foundation 11) | the replaced slot keeps its place | the position step sees the wrong sticker first and moves the most used sticker to position 0 (one edit per run, only when it is clearly more used) |
| 3 | Do position edits change `file_id`? (foundation 7) | the stored copy id goes stale | every refresh starts by matching copies to the live listing by id, then by uid, and rewrites the stored id and position |
| 4 | Does `getStickerSet` show a fresh add at once? (foundation 1) | a copy is recorded with its ids | the ids come back empty: the copy is stored without ids and filled in at the next refresh when exactly one unclaimed sticker is left in the listing. A copy younger than 10 minutes is never called deleted-by-hand |
| 5 | Does Telegram accept a regular sticker pack with static, animated and video stickers mixed? (as the main packs) | one Best-of pack serves all formats | a refused copy fails twice, then the sticker is skipped for 7 days and the owner is told |
| 6 | Does the 120-sticker limit apply to the Best-of pack as to the main packs? | `BESTOF_SIZE` up to 120 | the refresh never rolls over to a second pack: it adds only while the current pack has room and otherwise stops that run ("full until pending deletes finish"), so a pack stays one pack |
| 7 | Is `setStickerPositionInSet` with position 0 allowed for any sticker in a pack? | the top sticker comes first | the call is refused: it is logged and ignored (the position is cosmetic); membership changes are unaffected |
