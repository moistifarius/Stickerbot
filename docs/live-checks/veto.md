# Live checks: veto

Facts only a run against live Telegram can prove. Each has a safe fallback for both outcomes.

| # | Check | If yes | If no (what the code does) | Switch |
|---|---|---|---|---|
| V1 | Post a sticker: does the silent panel raise a notification or only the unread counter? With `VETO_REPLY=1` does the sticker's author get a reply notification or badge, also in a muted chat? | keep `VETO_REPLY=0` | set `VETO_REPLY=1`: the panel is anchored to the newest offered message (`allow_sending_without_reply`) | `VETO_REPLY` |
| V2 | Panels with 1, 4, 12 and 24 buttons on iOS, Android, Desktop: are `❌ <emoji>` labels readable at 8 per row? Does `VETO_BUTTON_STYLE=danger` get accepted? | defaults | lower `VETO_PER_ROW`; leave the style empty. If Telegram refuses the style the send fails, `veto-unseen` fires: set it empty | `VETO_PER_ROW`, `VETO_BUTTON_STYLE` |
| V3 | 10 stickers in 30 s, then 3 vetoes: any 429 on send / edit / delete / reaction, and its `retry_after`? | nothing to change | the panel holds its calls for `retry_after` and is merely late; raise the sweep period | `VETO_SWEEP_SECONDS` |
| V4 | Tap at 30 s and at 61 s; stop the bot, tap, start it: is the update delivered, and what does a late `answerCallbackQuery` say? | our deadline decides either way (late taps answer `Too late`) | an answer that fails ("query is too old") is swallowed and the veto still counts | none |
| V5 | Forward the panel to another chat; tap from an account that left the group | no buttons / no effect | a tap from any chat other than the bound group is answered `Too late` and does nothing | none |
| V6 | Veto once: does 🙈 replace 👍 on the sticker message? Does the group restrict reactions? | the reaction replaces 👍 | `app.react` returns False; the veto still counts | none |
| V7 | Delete the panel by hand, then add a sticker: does a new panel appear at the next tick? Record the exact error text of the edit. | the text contains "message to edit not found" and a new panel is sent | any other text leaves the record; the panel is replaced when it is `VETO_PANEL_SECONDS` old; add the text to `panel.is_gone` | `panel.is_gone` |
| V8 | With `VETO_REPLY=1`: delete the sticker before the panel is sent: is it sent without a reply header? | `VETO_REPLY=1` is safe | keep `VETO_REPLY=0` | `VETO_REPLY` |
| V9 | A second sticker 20 s after the first: do people notice a button added by edit, higher up? | keep 60 | lower `VETO_PANEL_SECONDS` so new buttons arrive on a new message more often | `VETO_PANEL_SECONDS` |
| V10 | A non-trusted member vetoes 6 times in 10 minutes | pop-up on the 6th, one owner alert, resolved 10 minutes after the last refused tap | adjust `VETO_LIMIT` / window | `VETO_LIMIT` |
| V11 | Veto the first sticker of a new pack | gone from search after the worker ran, still in the pack until the next sticker lands | unchanged: the delete is deferred, never empties a pack | none |
| V12 | `/steal` in the group: where does 🙈 land (command message) and is 👍 still on the replied-to message? | as built | the engine puts 👍 on the replied-to message, 🙈 goes on the command message; adjust `message_id` choice in `on_added` | none |
