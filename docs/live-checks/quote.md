# Live checks: quote (`/quote`, `/text`)

Facts that only a run against live Telegram can prove. Each has a safe fallback for both outcomes.

| # | Question | If yes | If no (what the code does now) |
|---|---|---|---|
| 1 | Does `getChat(user_id)` answer for a group member who never started the bot, and does it carry `photo` and `accent_color_id`? | the avatar photo and the real name colour are used (cached 24 h) | any error, a missing photo or no answer: the avatar is a gradient disc with initials, the colour comes from the user id (`id % 7`); the job is never delayed or failed for it. `QUOTE_AVATAR=0` stops the calls altogether |
| 2 | Does Telegram accept a very flat static sticker (a one-line quote is 512 x about 130)? | nothing to do | the add is refused (file error) and the job fails (👎, nothing posted). Set `QUOTE_MIN_HEIGHT` to the smallest accepted height (try 200, 256); the canvas is padded with transparent rows above the content |
| 3 | Can `sendSticker` use the `file_id` of a pack copy added seconds ago? | the quote is posted as a silent reply | the send is refused: nothing is recorded or retried; asking for the same quote again posts it (the existing sticker) |
| 4 | Does Telegram deliver `spoiler` entities inside `message.quote.entities` of a manual selection? | they are masked | not needed: the mask is also taken from the original message's own spoiler entities at every place the selection occurs (a selection cannot un-spoiler) |
| 5 | Does a reply written as `/quote` carry `message.quote` with `is_manual` (and does an automatic reply quote appear without it)? | a manual selection is quoted alone | the whole text is quoted |
| 6 | Can the bot delete its own group message after 48 h? | n/a | not attempted: posts older than 48 h are left in the chat, only the sticker leaves the pack |
| 7 | Does Telegram re-encode small text in a sticker into blur? | fine | raise `quote_render.FS_MIN` (a constant in this feature) |
| 8 | Does `setMessageReaction` with an empty list clear the bot's reaction? | a duplicate quote in the group ends with no reaction | the 👀 stays on the command; harmless |
