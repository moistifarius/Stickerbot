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
| 10 | Does an upload of the same bytes (or an add by `file_id`) into another pack give the copy its own `file_unique_id`? | copies are told apart from the main sticker by uid | the copy is the same document: `drop_copy` refuses to delete it from Telegram and alerts (`test_the_same_document_switch_blocks_the_delete_and_raises_an_alert`); usage still counts for the original |
| 11 | Does `replaceStickerInSet` change the sticker's `file_unique_id` (and keep its position)? | `replace_in` sees the uid set change and treats the send as applied | a replace with an identical document looks like "no trace" and is simply resent (harmless) |
| 12 | May a custom emoji set mix static / animated / video stickers? Is the cap 200? | one `emoji` kind pack serves every format | the emoji feature must keep one kind per format (`PackKind` takes any `cap`); a "too many" reply rolls to the next pack either way |
| 13 | Does Telegram refuse to delete (or silently delete the set of) the LAST sticker of a custom emoji / kind pack? | the `unlink` guard is merely cautious | unchanged: a copy that is its pack's last sticker is kept until the pack has another (up to 14 days) |
| 14 | Does `getUpdates` keep succeeding while the worker is stuck? | `app.poll_ok_at` and the heartbeat tell the two apart | n/a |

Settings read by the foundation: `LATE_SECONDS` (default 300: a message older than this when processed is `ctx.late`) and
`HEARTBEAT_STUCK` (default 600: a single job running longer stops the heartbeat file).
