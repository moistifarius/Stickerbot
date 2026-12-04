# Live checks: emoji

Nothing here has run against live Telegram. Each row has a safe behaviour for both outcomes. The owner's account does not need Premium to create the packs (check 4).

| # | Question | If yes | If no (what the code does) |
|---|---|---|---|
| E1 | Does `https://t.me/addemoji/<name>` open an emoji pack? | links work | change the one constant `LINK` in `stickerbot/features/emoji/__init__.py` |
| E2 | Is the 100x100 lossless WEBP accepted as a static custom emoji when sent inside `addStickerToSet` / `createNewStickerSet`? | copy recorded | a file error ends the job: the user sees "Telegram refused that emoji.", the owner gets alert `emoji-refused`, no pack row is left behind, the sticker is untouched |
| E3 | Is the 100x100 VP9 WEBM with alpha accepted (the emoji video cap is 64 KB in Telegram's source, 256 KB in its documentation)? Our files are at most about 60 KB, valid under both | copy recorded | as E2 for video; static emoji are unaffected |
| E4 | Is an unchanged 512-canvas `.tgs` accepted in a custom emoji set? | copy recorded, `/status` shows `animated ok` | refused: "Animated stickers cannot become emoji", `/status` shows `animated refused`, no alert |
| E5 | May a custom emoji set be created by an owner without Premium? | packs are created | the create is refused: handled as E2 (or E3/E4 by format); the owner alert text carries Telegram's reply, so it is visible whether Premium is the cause. Index is not burned (a refused create leaves no pack) |
| E6 | Does the bot accept the bytes inline in `InputSticker` for a custom emoji set (no `uploadStickerFile` call)? | as designed | a file error as E2: the unit would need to upload first with `uploadStickerFile` and attach the returned id |
| E7 | Does an emoji copy get its own `file_unique_id`? (foundation check 10) | copies are told apart by uid | the foundation links the uid to the original; `drop_copy` refuses to delete a same-document copy and alerts. Emoji copies are always fresh uploads, so they are never the main sticker's document |
| E8 | Do `emoji_list` values of a regular sticker work unchanged for custom emoji? | the emoji copy keeps its emoji | a refusal with "EMOJI" in the text retries once with the default emoji |
| E9 | Are search keywords accepted on custom emoji? | kept | a refusal that is not a file or emoji error retries once without keywords |
| E10 | Does the last sticker of a custom emoji pack refuse deletion? (foundation check 13) | the guard is merely cautious | unchanged: the delete waits (up to 14 days) until the pack has another emoji |
| E11 | Does clearing a reaction with an empty list work on the command message? | the 👀 disappears when a job ends without an emoji | the 👀 stays; harmless |
