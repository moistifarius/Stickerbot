# Live checks: foundation

Facts that only a run against live Telegram can prove. Each has a safe fallback for both outcomes.

| # | Question | If yes | If no (what the code does now) |
|---|---|---|---|
| 1 | After our own successful write, does `getStickerSet` show it at once? | trace detection after a lost reply is reliable | a stale re-read shows no trace and the add is resent: a possible duplicate (see `test_known_limit_stale_listing_without_merging_can_double_add`) |
| 2 | Does `addStickerToSet` with an identical sticker merge silently? | a resend after an unseen success changes nothing | the resend duplicates only if question 1 is also "no" |
| 3 | Does adding by `file_id` keep the source's `file_unique_id`? | aliases are learned at once | `sticker_uids` learns the pack uid from the re-read; uid dedup of the source still works through `seen` |
| 4 | Does a delete of a pack's LAST sticker fail, or delete the pack? | deferral is merely cautious | unchanged: the delete waits until the pack's next add (never risks the pack) |
| 5 | Exact error text for an owner who never pressed Start | matched by `errors.is_owner_unreachable` | an unknown 400/403 fails the job with the text shown; add the string to `errors.py` |
| 6 | Does `createNewStickerSet` on a deleted name say "already occupied"? | the name is burned and the next index is used | any other text fails the job; add the string to `errors.py` |
| 7 | Do edit methods (keywords, emoji, position) change `file_id`? | a stored `pack_file_id` can go stale after an edit; the removal and backfill code already look the id up again from the pack listing by uid | same: nothing relies on a stored file id alone (no feature edits stickers yet; the edit helper is `hoover.edit`) |
| 8 | Is the bot allowed to react with every emoji in `app.REACTION_EMOJI`? | none needed | `app.react` returns False and logs; nothing breaks |
| 9 | Does the bot see all group messages (privacy mode off) so `members` fills? | roles work as designed | members only appear when they use a command or tap a button; set TRUST_MEMBERS=0 and use ALLOWED_USERS |
