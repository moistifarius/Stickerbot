# Live checks: alerts

Facts only a run against live services can prove. Each has a safe fallback for both outcomes.

| # | Question | If yes | If no (what the code does now) |
|---|---|---|---|
| 1 | Does `getMe` report `can_read_all_group_messages=false` / `supports_inline_queries=false` after the BotFather changes, and do group stickers arrive after remove + re-add? | `alerts-privacy` / `alerts-inline` fire on a fresh bot and show "recovered" at the next start after the fix | A missing flag counts as "off": the privacy alert fires (unless the bot is a group admin). The alert text and the first-run checklist demand the re-add; post a sticker and expect a thumbs-up |
| 2 | Does an anonymous JSON publish to the root of the installed ntfy reach the phone (`/alerts test`, title `stickerbot: test`)? | nothing to change | A refusal (401/403) shows as `FAILED (http-...)`: set `NTFY_TOKEN`. Until then every alert falls back to the owner's DM |
| 3 | Does the push monitor stay UP across the daily stop/start with retries 3 to 5, and go DOWN after 10 minutes of silence? | keep `HEARTBEAT_INTERVAL=30` | Raise the monitor's retries or lower `HEARTBEAT_INTERVAL`; the bot never sends `status=down` |
| 4 | Is ntfy still reachable after its stack is recreated (address / port binding)? | nothing to change | `/alerts` shows `FAILED`, alerts go to the DM; update `NTFY_URL` |
| 5 | Does a second `getUpdates` loop with the same token produce `alerts-polling` with `TelegramConflictError` after `ALERT_POLL_SECONDS` and recover afterwards? | nothing to change | The heartbeat still goes quiet when polling stops; adjust `ALERT_POLL_SECONDS` |
| 6 | With ntfy unset, do the alert DMs arrive (owner pressed Start), at most 5 per 10 minutes? | as designed | If the owner never pressed Start the alert exists only in `/logs` (`docker logs`) |
| 7 | Privacy mode on while the bot is a group admin: does `getChatMember` on itself say `administrator` and do stickers still arrive? | no `alerts-privacy` | The alert fires (conservative); make the bot not rely on admin or disable privacy mode |
| 8 | Does a pasted monitor URL ending `?status=up&msg=OK&ping=` show UP with the message `ok queue <n> gates <n>`? | nothing to change | Use the push URL without the query string |
| 9 | How many pushes per key in a week? | keep the thresholds | Tune `ALERT_ERRORS_MIN`, `ALERT_FAILED_ADDS`, `ALERT_REMIND_HOURS` |
| 10 | Does a real flood control of 10+ minutes produce one `alerts-flood` and one "recovered"? | nothing to change | The wait is still handled by the worker; only the alert is missing, check `ALERT_FLOOD_SECONDS` |
