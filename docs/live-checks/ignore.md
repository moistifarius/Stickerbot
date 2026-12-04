# Live checks: ignore and trolls

Facts that only a run against live Telegram can prove, each with the behaviour for both outcomes.

| # | Question | If yes | If no (what the code does) |
|---|---|---|---|
| 1 | May the bot react with thumbs-up / thumbs-down on a command in the group? | the reaction is the group-side acknowledgement | `app.react` returns False and nothing breaks; the DM line (success) or the hint (failure) is the only feedback; `/ignored` shows the state |
| 2 | Does a replied-to sticker carry `set_name` in a command message's `reply_to_message`? | `/ignore` as a reply picks the pack | the hint "That sticker does not belong to a pack" is sent; use `/ignore <pack name>` |
| 3 | Does a picked mention of a member without username arrive as a `text_mention` entity with `user`? | `/ignore <mention>` picks the person | the text falls through to the usage hint; use `/ignore user` as a reply |
| 4 | Does a SILENT message with a `tg://user?id=` link still notify the linked member? | the line pings: that is the tease; set `TROLL_MENTION=0` to stop it | nothing to do |
| 5 | The link when the user left the group or never talked to the bot: rendered as plain text or refused? | plain text: harmless | `SendMessage` is refused: `app.say` returns None, the slot stays used (no retry), the add is untouched |
| 6 | Do commands arrive as `/ignore` and `/ignore@<bot>` in the group (privacy mode off)? | both are handled | with privacy mode on only the suffixed form is delivered: turn privacy mode off; nothing here works around it |
| 7 | Does a DM reach a trusted user who never pressed Start? | the confirmation arrives | `app.dm` returns None; the state change stands, the reaction is the only feedback (and a failure hint becomes a silent self-deleting group reply) |
