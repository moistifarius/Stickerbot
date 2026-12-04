# Live checks: search

Needs the real bot, the owner's account and one account that is NOT in the group. Record each result here; the last
column says what to change when the answer is "no".

| # | What to do | If yes | If no (what the code does / what to change) |
|---|---|---|---|
| 1 | BotFather: `/setinline` (placeholder `cat, 😂, from:name, pack:title, new, top`), `/setinlinefeedback` to the highest probability offered; note which options exist; do NOT enable inline location. Then `/status` | the line says `inline mode on` | no inline queries arrive: finish BotFather setup |
| 2 | Isolation: a member types `@bot cat` and sees results; seconds later the outsider types the identical text; then the reverse order | the outsider sees no sticker (only the button), the member sees results both times (`is_personal` holds) | a leak: set `FEATURES_DISABLED=search` (the fallback answers every query empty) and keep `INLINE_CACHE_SECONDS=0` until understood |
| 3 | The denied answer on Android, iOS and Desktop | the button text shows above an empty list; tapping it opens the bot chat; the bot stays silent | invisible or refused (the refusal is logged and marks nothing): set `INLINE_DENY_TEXT=` |
| 4 | One static, one animated, one video sticker in one answer, on each client: shown, animate, send; the message shows "via @bot" | all three work | remove the failing format from `INLINE_FORMATS`; until then a refused page is bounded by the suspect rules |
| 5 | Paging: a query with more than 100 hits; scroll to pages 2 and 3 | offsets `50` and `100` arrive; no repeats | an unexpected offset gets an empty last page, never page 1 again |
| 6 | Delete one sticker of a test pack by hand, then within 15 minutes run a query whose first page holds it; repeat after 20 minutes. Record the error text from `/logs` | EITHER Telegram still accepts the dead `file_id` (page accepted; the next re-read of the pack hides the sticker) OR one blank answer, alert, the re-read removes the dead copy and the other stickers return | both outcomes are handled: if the page is refused the rejection text goes to `/logs`; tune `INLINE_SUSPECT_SECONDS` |
| 7 | `INLINE_CACHE_SECONDS=0`: open results, wait 3 minutes, tap one | it still sends | raise `INLINE_CACHE_SECONDS` (30 to 60); denied and empty answers stay uncached |
| 8 | Pick 20 results in a row; compare with the `search_picks` rows of that user | (nearly) all arrive | recents stay sparse; order degrades to "most used, then newest"; set `INLINE_RECENTS=0` to switch it off |
| 9 | Pick a rarely used sticker, clear the box, type `@bot ` again | the pick is first for the picker and not for another member | feedback is off in BotFather (check 1) |
| 10 | Type a query while the worker is busy (during a `/grab`) | results appear at once | search never uses the worker; a late answer is dropped silently |
| 11 | A person who never posted types `@bot cat`; then posts one message in the group and repeats | denied, then served | privacy mode is on, so the bot sees no group messages: members only appear through commands; add them to `ALLOWED_USERS` |
| 12 | Veto / remove a sticker, then search for it at once | absent | the view `search_live` hides it from the moment the row is `removed` |
| 13 | Keywords: add a sticker from a titled source pack, then search Telegram's own sticker search for a word of that title | found | keywords are set at add time through `createNewStickerSet` / `addStickerToSet`; if Telegram ignores them nothing else breaks |
| 14 | After an edit of a sticker's emoji or keywords (retag): query it | still sends, no refused page | a changed `file_id` is picked up from the next re-read; the suspect rules bound the damage |
