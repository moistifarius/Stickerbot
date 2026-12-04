# Live checks: run once when the bot is live

Everything below is something the offline tests cannot prove, because it is about what Telegram, a phone client or an
outside service actually does. The list merges the per-unit files in `docs/live-checks/` (their own numbering is kept
in brackets so a detail can be looked up) and adds the points found while reviewing every Telegram call against the
research notes. Duplicates are merged into one item.

How to use it
- Use a test bot or a throwaway pack where a step says so. The owner account must have pressed Start. Privacy mode must
  be off (item 34) before the group items mean anything.
- Each item gives: what to do, what to record, and "if not" = the safe fallback (what the code already does, or the
  one setting to change). No item needs a code change to stay safe; a "no" only changes wording or a setting.
- `/logs` and `/status` (owner) show the log lines and counters mentioned. Log every `retry_after` from the first day.
- Tick as you go. Items marked (first) should be done before the others: they decide how the rest reads.

## A. Sticker identity and copies

1. (first) Does a sticker added by `file_id` keep the source's `file_unique_id`? Create/extend a throwaway pack with a
   sticker taken from a public set; read both ids from the log or `getStickerSet`. Then send the sticker FROM our pack
   into a chat with the bot and compare `set_name` and `file_unique_id`. [foundation 3; research L1]
   - Same id: pack and source are the same document; usage counting and dedup work on either id.
   - New id: the catalogue stores both (`uid` and `pack_uid`) and the alias table maps the pack id back to the row.
     Nothing to change either way. Record which one it is.
2. Does an UPLOAD of the same bytes (or an add by `file_id`) into a SECOND pack/kind pack give the copy its own
   `file_unique_id`? Check with one Best-of copy and one custom emoji copy. [foundation 10; bestof 1; emoji E7; gallery 1]
   - Own id: copies are told apart from the main sticker, drops and replaces behave as designed.
   - Same id: `drop_copy` refuses to delete the copy from Telegram (it would delete the main sticker) and alerts; the
     Best-of refresh pauses with `bestof-same-document`. `BESTOF_ALLOW_SAME_DOCUMENT=1` resumes it (a leaver is then
     only forgotten, never deleted). Usage still counts for the original.
3. Does adding an identical sticker to the same pack merge silently (answer ok, count unchanged), and does it add a
   duplicate to a second pack? Add X twice to pack 1, then once to pack 2. [foundation 2; gallery 6; research L2/L3]
   - Merges: a resend after a lost reply is harmless.
   - Duplicates: the resend is still guarded by the look-first rule (the pack is re-read, nothing is resent when the
     listing shows a new sticker). Known limit (see review note R1): a 429 on an add is resent without a look.
4. Does `replaceStickerInSet` change the sticker's `file_unique_id` and keep its position? [foundation 11; bestof 2]
   - New id and same position: `replace_in` sees the uid set change and treats the send as applied.
   - Same id: an identical-document replace looks like "no trace" and is simply resent (harmless). If the position is
     lost, the position step may move the most-used sticker to the top once per run.
5. Do the edit methods (keywords, emoji, position, title, thumbnail) change `file_id`? Call each once and re-read the
   pack. [foundation 7; bestof 3; gallery 2; packmeta P9; search 14]
   - Ids stay: nothing to do.
   - Ids change: nothing relies on a stored file id alone; removal, backfill, retag and the Best-of refresh look the
     id up again by uid; the inline suspect rules bound the damage of one stale id.
6. When a friend sends a sticker out of one of OUR packs, does its `file_unique_id` equal the listed one? [packmeta P11]
   - Yes: `/cover` and usage counting find the row by uid.
   - No: `/cover` answers "not in one of my packs" for such a message (reply to the originally posted sticker;
     `reset` still works through the set name).

## B. Reading packs (`getStickerSet`) and look-first

7. Is a fresh add visible in `getStickerSet` at once, and is the new sticker always last? After each of ten adds, re-read
   and compare. Also read a pack right after `createNewStickerSet`. [foundation 1; bestof 4; gallery 5; research L4]
   - Immediate and last: trace detection after a lost reply is reliable; undo/veto ids are recorded.
   - Lags: a recorded sticker has empty ids (`_refresh` returns nothing, the pack is marked "unsure" and re-read before
     the next add). Veto offers are NOT made for such a sticker (a tap could only record a removal that deletes
     nothing); `/undo` says "Nothing to undo". A move/copy whose listing lags ends `add ... not visible in the listing
     yet` and the retry looks first before it sends. A created pack that cannot be read at once is retried through the
     look-first re-read; if you see it, tell the maintainer (research suggests 5 reads 0.5 s apart).
8. Staleness of foreign edits: delete a sticker from a test pack IN THE TELEGRAM APP, then poll the bot's view (the
   gallery pack count or `/packs`) every minute; later make any write through the bot and read again. [research L5]
   - Shows after 10-15 minutes, a write refreshes it: expected (server cache). The gallery and `/rebuild` verification
     say so; counts are re-read after the next write.
   - Never shows: rows absent from a listing are only marked `missing_since`; nothing is
     deleted on the basis of a stale listing.
9. Does a lost reply (network drop) on an add leave exactly one sticker? Cut the network for the add call
   (for example block the host briefly while one sticker is queued). [foundation 1/2]
   - One sticker: look-first works. Two: record the pack, the file ids and the log lines `Looked at ... -> no trace` and
     report; the fix is in `engine.place`.

## C. Flood control and limits

10. (first) How big are the real `retry_after` values on adds, and is a refused add really not applied? Hoover 100+
    stickers (a `/grab` of a big pack, 1 per second) into packs of one owner. Log each `retry_after`, the call time and
    the number of adds before the first 429. After EVERY 429 read the pack: is the refused sticker there anyway?
    [research L8, B2; review note R1]
    - Not applied (the Bot API server's own code says a 429 is a refusal): the resend after the wait is correct.
    - Applied anyway (two other bots report this): the bot would add the same sticker twice if adds go by `file_id`
      and Telegram does not merge (item 3). Apply review fix R1 (make a 429 on add/create/replace "ambiguous").
    - Waits of ~40 minutes are plausible: the single worker sits in the wait (the heartbeat stays green because a flood is
      not "stuck"; `/status` shows flood waits; alert `alerts-flood` after `ALERT_FLOOD_SECONDS`). Chat-side work that
      does not use the worker (inline answers, veto taps, panel) keeps running.
11. Are slow sticker calls hidden flood waits (up to 8 s absorbed inside the call)? Compare call durations in the log
    with 429s. If calls over a few seconds precede 429s, slow the pace (`BULK_PACE` is 1 s for background work). [research V2]
12. Does a reaction on every add trigger 429s in a busy group (bursts of 10+ stickers)? Does a reaction 429 stall the
    queue (the worker waits it out inside the call)? Record `retry_after` of `setMessageReaction`, `sendMessage` and
    `editMessageReplyMarkup`. [veto V3; ignore 1]
    - No 429: nothing to do.
    - 429s: reactions are best effort but wait inside the worker (review note R2); consider reacting only on problems for
      bursts, or lower the veto sweep period (`VETO_SWEEP_SECONDS`). The veto panel and the title sweeper never wait out a
      flood (they hold their calls); `sendDocument` (export) defers the export job.
13. Pack caps: add until a regular pack is full (120) and a custom emoji pack is full (200). Exact error text, and that
    the next sticker rolls into a new pack. [research V5; `errors.is_full`]
    - `STICKERS_TOO_MUCH`: rolls over (`mark_full`). Another text containing TOO_MUCH/TOO_MANY works too; anything else
      fails the job with the text shown. Add the string to `errors.py`.
14. Export: one `sendDocument` of about 45 MiB works and how long it takes; then one manual 51 MB send to see the HTTP status,
    body shape and description; several parts with `EXPORT_PART_PAUSE=0`: any 429, and is the refused part delivered
    anyway? [export 2/3/4/7]
    - Accepted: keep `EXPORT_PART_MB=45`, `EXPORT_SEND_TIMEOUT=300`. Refused as too large: a 413 or a 400 "file is too big"
      halves the part at once and alerts `export-too-large`; set `EXPORT_PART_MB` lower. A 429 that delivered anyway means
      the requester gets that part twice (marked "Sent again"); at most 6 sends per part. Keep `EXPORT_SEND_TIMEOUT` below
      about 570 s (`HEARTBEAT_STUCK` is 600 s).

## D. Error strings the code matches

15. Owner never pressed Start: exact text of `uploadStickerFile`/`createNewStickerSet`/`addStickerToSet` with an account that
    never started the bot (use a second account as `user_id` in a scratch run) and after blocking the bot.
    [foundation 5; research L9]
    - One of `user not found`, `have no access to the user`, `PEER_ID_INVALID`, `USER_ID_INVALID`, `bot was blocked by the
      user`: jobs stay queued and retry every 5 minutes, alert "Owner has not started the bot".
    - Another text: the job fails with the text shown; add the string to `errors.is_owner_unreachable`.
16. Creating a pack on a name that exists/was deleted: exact text, and that the next index is used. Create then delete a
    scratch pack and try the same name at once and after 20 minutes. [foundation 6; research L7]
    - `sticker set name is already occupied` (or HTTP 500 `created sticker set not found` right after a delete): the name is
      burned, the next index is tried (`burned_names`); never reuse a name.
    - Another text: the job fails; add the string to `errors.is_name_taken`.
17. Delete errors: delete the same sticker twice and delete one with a stale/foreign `file_id`. Expect
    `STICKERSET_NOT_MODIFIED` / `STICKER_INVALID`. [research recommendation 15; review note R3]
    - Today these two propagate out of `remove_row` as an error text to the caller after the removal is already recorded
      (the sticker may stay in the pack). Apply review fix R3 (treat NOT_MODIFIED as gone, defer on STICKER_INVALID).
18. File errors: send a 513 px PNG, a 300 KB webm, a 3.5 s webm, a 29.97 fps `-t 3` webm, a 511x512 webm, a `yuv420p` webm
    to the bot as media (DM). Record the exact `description` of each refusal or success. [research L9; clip; cutout]
    - Accepted: nothing to change. Refused: the job retries once by upload when the first try was by `file_id`, then
      fails with the text shown ("Couldn't add that one"). The converters stay at 512 px, 2.95 s, 30 fps, 255 KiB (video),
      500 KiB (static); odd sizes are produced on purpose.
19. A mask sticker (type `mask`) posted in the group: is it accepted into a regular pack by `file_id`? [review]
    - Accepted: fine. Refused with a file error: re-uploaded as an image; any other refusal fails that one job (👎).
      If masks are unwanted, filter on `sticker.type == "mask"` in `bot.sticker_job`.
20. Emoji with a variation selector: does Telegram report `⭐` where `⭐️` was sent (or the reverse)? [research B3]
    - Matters only to the emoji column the search index shows; the index compares with U+FE0F stripped.

## E. Pack structure, titles, covers, keywords

21. Does a pack survive emptying? Delete the last sticker of a throwaway pack through the bot's `deleteStickerFromSet` (a
    scratch run, not through the veto), then read the set, then add one; look at the pack on a phone that had installed it.
    [foundation 4/13; gallery 3; veto V11; research L6]
    - Survives empty and can be refilled: the guard is merely cautious. Dies or refuses: unchanged, the code never
      deletes a pack's last sticker (the delete waits for the next add; copies wait up to 14 days, then stay).
22. Does Telegram accept a regular sticker pack with static, animated and video stickers mixed (main packs and Best of)?
    [bestof 5; foundation 12]
    - Accepted: one pack serves all. Refused for some format: the Best-of copy fails twice, is skipped for 7 days, the
      owner is told; the main stream falls back to upload and then fails that one job.
23. May one custom emoji set mix formats, and is its cap 200? Create a custom emoji set (owner without Premium), add a
    static, a video and an animated emoji. [foundation 12; emoji E5/E3/E4/E6]
    - Accepted: one `emoji` kind pack serves every format. Refused: the unit alerts `emoji-refused` with Telegram's text
      (animated: "Animated stickers cannot become emoji", no alert); no pack row is left behind. `PackKind` takes any cap.
24. Custom emoji files: is the 100x100 lossless WEBP accepted inside `addStickerToSet`/`createNewStickerSet` (no separate
    upload), the 100x100 VP9 WEBM with alpha (cap 64 KB in Telegram's source, 256 KB in its docs), and an unchanged `.tgs`?
    Are keywords and `emoji_list` accepted for emoji? Does `https://t.me/addemoji/<name>` open the pack? [emoji E1-E4, E6, E8, E9]
    - Accepted: copy recorded. Refused: static/video fail with the user text and the alert; a refusal with "EMOJI" retries
      once with the default emoji; a refusal that is not file/emoji retries once without keywords; the link constant `LINK`
      is the one place to change.
25. Who can USE custom emoji in the group? As a non-Premium member try the pack in the group and in Saved Messages; check
    the group's boost level. [research L12 / V8]
    - Usable only by Premium members or via a boosted group's emoji pack: the feature serves Premium members only;
      nothing in the bot changes.
26. Pack titles: let one sweep set a `pretty` title (dot and en dash); set by hand a 64-character title whose UTF-8 length
    is over 64 bytes; send the same title twice; run a batch of 10 titles. [packmeta P4-P7]
    - Accepted: `PACKMETA_TITLE_STYLE=pretty` stays; the byte rule is merely stricter than needed. `STICKERSET_NOT_MODIFIED`
      counts as success. Refused: the job fails, the title is remembered 24 h, one alert `packmeta-title`; set
      `PACKMETA_TITLE_STYLE=ascii`. 429s on a batch: lower `PACKMETA_TITLE_BATCH`, raise `PACKMETA_TITLE_MINUTES`.
27. Pack covers: `/cover` on a static-only pack, on a mixed pack, on a video-only pack; `/cover reset` with and without a
    custom cover; `/cover`, remove position 0, `/cover reset` (which picture shows). The code sends `format=static`, a
    100x100 lossless WEBP (at most 128 KiB). [packmeta P1-P3, P10; research L14]
    - Accepted: cover set, `/status` says ok. Refused: ONE attempt, the caller is told the refusal code, no retry, the pack
      keeps its cover. `reset` answering ok or `STICKERSET_NOT_MODIFIED` are both success.
28. Telegram-side keywords: set keywords totalling exactly 64 and 65 characters (and 20 vs 21 keywords) with
    `setStickerKeywords`; then search a keyword in the app's own sticker search on each client. [research L15; search 13]
    - 64 accepted, 65 refused: the code's budget (UTF-16 units plus one per separator, at most 64) is right and slightly
      conservative. If the limit counts differently the fitter is the one place (`keywords.fit_telegram_keywords`).
      A refusal is flagged by the core; our own search index is unaffected.
29. How long do title, cover, add, delete and reorder take to show for a second account that installed the pack? [packmeta P8;
    research L11]
    - Up to an hour is expected; only the wording of the texts changes.
30. Does the pack link of a freshly created pack (`t.me/addstickers/<name>`, announced at once) open right away, and does the
    custom emoji link form (`addemoji`) too (item 24)?
    - Opens: fine. Lags: a friend who taps at once sees "not found" for a minute; only the wording of the announcement changes.

## F. Media conversion that Telegram judges

31. Does a very flat static sticker (a one-line quote is 512 x ~130) get accepted? [quote 2]
    - Accepted: nothing to do. Refused: the job fails (👎); set `QUOTE_MIN_HEIGHT` to the smallest accepted height.
32. Is a PNG with alpha (cut-out) accepted as a static sticker, and a transparent VP9 WebM kept transparent after
    conversion? [cutout "Telegram"; clip 6]
    - Accepted: transparent stickers. Opaque black behind the subject: the image's ffmpeg lacks `libvpx-vp9` decoding
      (`ffmpeg -decoders`); the built-in decoder drops alpha. For the cut-out failing, set `CUTOUT_AUTO=0`.
33. Look-alike dedup on real uploads: add one known picture and read both signatures; are copies from another pack still
    within `block` 12 after Telegram's re-encode? Does Telegram keep `.webm`/`.tgs` bytes? Do real video stickers decode
    with `-c:v libvpx-vp9`? [lookalike 1-6]
    - Within: copies are skipped (`auto`). Outside: they are added with a "similar to #id" link, never a wrong skip; start
      with `LOOKALIKE=flag` for a few days if the group's art is unlike the calibration set.

## G. Group behaviour, privacy, reactions

34. (first) `getMe` flags after the BotFather setup: `can_read_all_group_messages` true (privacy off) and
    `supports_inline_queries` true. Then remove and re-add the bot to the group and post a sticker. [alerts 1, 7; ignore 6;
    search 11; foundation 9]
    - Both true and the sticker arrives: members fill (`members` table); roles work as designed.
    - Privacy still on (or flag missing): the alert `alerts-privacy` fires (unless the bot is a group admin); only
      commands arrive and members appear only through commands: turn privacy off, re-add the bot; meanwhile use
      `ALLOWED_USERS` and `TRUST_MEMBERS=0`. Commands then arrive as `/cmd` and `/cmd@bot`.
35. Is the bot allowed to react with every emoji it uses? It uses 👍 👌 👎 👀 🙈 🤔 (and the veto emoji). Post a sticker, an
    exact duplicate, a removed one. Also: does the group restrict reactions to a chosen list? [foundation 8; ignore 1; veto V6]
    - All shown: nothing to do. A reaction is refused (`REACTION_INVALID` and friends): `app.react` returns False and logs
      at debug level; nothing else changes (the DM line or hint is the only feedback).
    - The bot sends the exact strings of the Bot API list (no U+FE0F); a test checks this.
36. Do a bot's reactions notify the author, and does the unread-reaction badge light? Test with a member whose
    Reactions notification setting is "everyone", "contacts", "off". [research L13]
    - Quiet enough: keep reacting on every add. Notifies: make "react on every add" react only on problems for the group
      (or tell members to mute reaction notifications); this is a one-line policy change in `engine._feedback`.
37. Does `setMessageReaction` with an empty list clear the bot's reaction on a command message (quote duplicate, emoji
    skipped job)? [quote 8; emoji E11]
    - Clears: the 👀 disappears. Does not: the 👀 stays; harmless.
38. Do group commands arrive as `/ignore` and `/ignore@<bot>`; does the replied-to sticker carry `set_name` in
    `reply_to_message`; do mentions of members without a username arrive as `text_mention` with `user`? [ignore 2, 3, 6]
    - Yes: `/ignore` as a reply or mention picks pack/person. No: the usage hints appear; use `/ignore <pack>` or `/ignore
      user` as a reply.
39. Troll lines: does a silent message with a `tg://user?id=` link still notify the linked member, and how is the link shown
    when the user left or never talked to the bot? [ignore 4, 5]
    - Pings: that is the tease; set `TROLL_MENTION=0` to stop it. Refused: `app.say` returns None, the slot stays used.
40. Can the bot delete its own group message after 48 hours? [quote 6]
    - Not attempted: posts older than 48 h stay in the chat; only the sticker leaves the pack.
41. DMs and replies: does a DM reach a trusted user who never pressed Start (`app.dm`), and what exact error text does
    `getChat(user_id)` give for a member who never started the bot? [ignore 7; quote 1; export 5]
    - DM works / avatar fetched: used. Otherwise `app.dm` returns None: a failure explanation becomes a silent reply that
      deletes itself after 60 s; quote falls back to an initials disc (`QUOTE_AVATAR=0` stops the calls); export ends as
      `dm-closed` with a note naming the bot. An unrecognised 400 ends the export with "Telegram refused the file, so the
      export stopped." and the log has the text.

## H. Inline search (BotFather first)

42. BotFather: `/setinline` (placeholder), `/setinlinefeedback` to the highest probability offered; no inline location.
    Then `/status` shows inline mode on. [search 1]
    - Off: no inline queries arrive; finish the BotFather setup (the alert `alerts-inline` says so).
43. (first) Isolation: a member types `@bot cat` and sees results; seconds later an outsider types the identical text; then
    the reverse. [search 2]
    - Outsider sees nothing but the button, member sees results both times: `is_personal` holds (the code sends it on every
      answer). A leak: set `FEATURES_DISABLED=search` and keep `INLINE_CACHE_SECONDS=0` until understood.
44. The denied answer on Android, iOS and Desktop: button text shows above an empty list, tapping opens the bot chat, the bot
    stays silent. [search 3]
    - Invisible or refused: set `INLINE_DENY_TEXT=` (the refusal is logged, nothing marked).
45. One static, one animated, one video sticker in one answer, on each client: shown, animated, sendable, "via @bot"; one
    `chosen_inline_result` per send (also for a repeated query inside `cache_time`)? [search 4; research L10]
    - All work: nothing to do. A format fails: remove it from `INLINE_FORMATS`; until then a refused page is bounded by the
      suspect rules (the whole page is hidden for `INLINE_SUSPECT_SECONDS`, the owner is alerted).
    - `chosen_inline_result` is not reliable even at 100 percent (Telegram says so): it only feeds recents; nothing
      functional depends on it.
46. Paging: a query with more than 100 hits; scroll to pages 2 and 3. [search 5]
    - Offsets `50` and `100` arrive, no repeats. An unexpected offset gets an empty last page, never page 1 again. Each page
      has at most 50 results.
47. Delete one sticker of a test pack by hand, then within 15 minutes query for it; repeat after 20 minutes; record the text
    in `/logs`. [search 6]
    - Either Telegram still accepts the dead `file_id` (page accepted) or the page is refused once (blank answer, alert,
      re-read removes the copy, other stickers return). Both handled; tune `INLINE_SUSPECT_SECONDS`.
48. `INLINE_CACHE_SECONDS=0`: open results, wait 3 minutes, tap one: still sends? A late answer: is the text
    `query is too old` handled? [search 7; veto V4]
    - Sends: keep 0. Otherwise raise `INLINE_CACHE_SECONDS` (30 to 60); denied and empty answers stay uncached. A late answer
      is dropped silently.
49. Picks and recents: pick 20 results in a row and compare with the `search_picks` rows; pick a rare sticker, clear the box,
    type `@bot ` again. [search 8, 9]
    - Arrive and rank first for the picker only. Feedback off in BotFather: recents stay sparse (`INLINE_RECENTS=0` switches
      it off).
50. Type a query while the worker is busy (a `/grab`) and right after a veto/removal. [search 10, 12]
    - Results appear at once (search never uses the worker); the removed sticker is absent from that moment.
51. A person who never posted types `@bot cat`; then posts one message in the group and repeats. [search 11]
    - Denied, then served. If still denied: privacy mode is on (item 34); add them to `ALLOWED_USERS`.

## I. Veto button and callbacks

52. Post a sticker: does the silent panel notify or only raise the unread counter? With `VETO_REPLY=1` does the author get a
    reply notification? Panels with 1, 4, 12, 24 buttons on iOS, Android and Desktop: are `❌ <emoji>` labels readable at 8
    per row; is `VETO_BUTTON_STYLE=danger` accepted? [veto V1, V2]
    - Defaults fine. If Telegram refuses the style the send fails and `veto-unseen` fires: set the style empty. Lower
      `VETO_PER_ROW` if the labels crowd.
53. Tap at 30 s and at 61 s; stop the bot, tap, start it: is the update delivered and what does a late
    `answerCallbackQuery` say? Forward the panel elsewhere and tap from there or from an account that left. [veto V4, V5]
    - Our deadline decides; late or foreign taps answer "Too late" and do nothing. A failing answer ("query is too old") is
      swallowed and the veto still counts. Every tap, claimed or not, gets an answer (the fallback answers unclaimed ones).
54. Veto once: does 🙈 replace 👍; with `/steal` where does 🙈 land? Delete the panel by hand, then add a sticker: record the
    exact edit error text. [veto V6, V7, V12]
    - The text contains "message to edit not found": a new panel is sent. Another text: the panel is replaced when it is
      `VETO_PANEL_SECONDS` old; add the text to `panel.is_gone`.
55. A non-trusted member vetoes 6 times in 10 minutes; a veto of the first sticker of a new pack. [veto V10, V11]
    - Pop-up on the 6th, one owner alert, resolved 10 minutes after the last refused tap; the first sticker stays in the pack
      until the next one lands (the delete is deferred).

## J. Outside services (not Telegram)

56. ntfy: an anonymous JSON publish (`/alerts test`) reaches the phone; the push monitor stays UP across the daily
    stop/start and goes DOWN after 10 minutes of silence; the monitor URL form; ntfy reachable after its stack is recreated;
    with ntfy unset alert DMs arrive (at most 5 per 10 minutes). [alerts 2, 3, 4, 6, 8]
    - Refused 401/403: set `NTFY_TOKEN`; until then every alert falls back to the owner's DM. Otherwise raise the monitor's
      retries or lower `HEARTBEAT_INTERVAL`; update `NTFY_URL`; use the push URL without the query string.
57. A second `getUpdates` loop with the same token produces `alerts-polling` (`TelegramConflictError`) after
    `ALERT_POLL_SECONDS` and recovers; a real flood of 10+ minutes produces one `alerts-flood` and one "recovered"; count
    the pushes per key in a week. [alerts 5, 9, 10]
    - As designed; tune `ALERT_POLL_SECONDS`, `ALERT_FLOOD_SECONDS`, `ALERT_ERRORS_MIN`, `ALERT_FAILED_ADDS`,
      `ALERT_REMIND_HOURS`.
58. ComfyUI: core background-removal nodes exist and the model is listed ("cutout: ready" at start-up and in `/status`);
    `/upload/image` with `type=temp`; the mask is a proper subject mask (look at one cut by eye); the scrub leaves 1x1 files;
    a cut within `BG_REMOVE_TIMEOUT` including a cold model load; `/steal raw` and `/steal cut` as separate stickers.
    [cutout]
    - Any failure: the photo is added uncut (`uncut:model|failed|mask|timeout`), an owner alert after the hold; raise the
      timeout if needed.
59. Clip: is a video up to the 20 MB bot download limit delivered; does a `/clip 4.5` in a media caption arrive and not get
    taken as a command by anything else; are real phone videos (vertical, HEVC, variable frame rate, rotation tag) cut at the
    right place; is a loop seamless; does `getFile` give the same bytes each time? [clip 1-5, 7]
    - Larger files fail as before ("Couldn't add"); the reply form `/clip 4.5` always works; wrong picks: `CLIP_SMART=0`
      (explicit `/clip` still works); loops stay off (`CLIP_LOOPS=0`).
60. Gallery behind the tunnel: `Host` and `Origin` equal (else writes 403 until `GALLERY_PUBLIC_URL` is set); Cloudflare
    marker headers (`gallery-proxied` refuses a password-mode gallery behind a tunnel; never list a public name in
    `GALLERY_HOSTS`); no injected script (CSP); the Access token carries an `email` claim; an expired Access session shows
    "Connection lost. Reload the page to sign in again."; Chrome, Firefox, Safari and a phone; `libvpx` decodes archived
    video stickers for thumbnails. [gallery 8-14]
    - Each failure has its own explicit fallback in `docs/live-checks/gallery.md` (thumbnail 404 shows a plain `▶` mark;
      `GALLERY_CSP=0` is the last resort).

## Review notes: found while checking every Telegram call (not live facts; fixes for the maintainer)

- R1 (major, not fixed here: touches `engine.tg`): `Hoover.tg` waits out a `TelegramRetryAfter` and then calls the SAME
  `make()` again even for `retry_net=False` calls (add, create, replace). Research 09 B2 says two bots saw an add APPLIED
  although a 429 came back, and its recommendation 6 is to read the pack after a 429 as after a 5xx. Fix: in `tg`, when
  `retry_net` is False, after sleeping the flood wait raise `Ambiguous(f"{what}: flood control, waited ...")` instead of
  looping; every caller already looks first on `Ambiguous` and then resends only when there is no trace. Update
  `test_flood_control_is_waited_out_not_dropped` / `test_retry_after_is_logged_and_waited_out` to expect one get_sticker_set
  between the 429 and the resend. Item 10 decides whether it is needed; it is cheap insurance either way.
- R2 (minor): reactions and silent sends wait out flood control inside the worker (`_feedback` -> `app.react` -> `tg`, up to
  30 tries). A reaction 429 therefore stalls the add queue. Fix: a `best_effort` flag for `tg` that gives up after
  one wait of at most ~10 s (reactions, panel, announcements).
- R3 (minor): `Hoover._delete_from_listing` and `_drop` do not treat `STICKERSET_NOT_MODIFIED` / `STICKER_INVALID` as "already
  gone" (research rec. 15). The first is harmless but surfaces as an error text from `/undo` / veto; the second (a stale id in
  a cached listing) leaves the row `removed` while the sticker may remain. Fix: catch `TelegramBadRequest` there:
  `errors.is_not_modified` -> treat as gone; `STICKER_INVALID` -> `_defer_delete` (retried after the next add).
- R4 (minor): `add_into_pack` treats a silently merged add (success, count unchanged) as "not visible in the listing yet"
  and ends as a failure after the retries; research says an ok with an unchanged count is a merge and should be recorded as a
  duplicate. Only reachable when the same bytes are added twice to one kind pack.
- R5 (minor): a row recorded with empty ids (item 7, listing lags after an add) gets a twin `origin='import'` row at the
  next start-up if the pack uid differs from the source uid (the import cannot match it by uid). The veto no longer offers a
  button for it; a fix is to match unresolved rows by "the one sticker of the pack no row owns" at import time.
