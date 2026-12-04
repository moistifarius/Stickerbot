# Alerts

Tells the owner when the bot is failing, without spamming. Code: `stickerbot/features/alerts/`. Settings:
`docs/env/alerts.env`. Live-only facts: `docs/live-checks/alerts.md`.

## What the user sees

Only the owner ever sees anything. Nothing is posted in the friend group.

* **Push (ntfy)**, when `NTFY_URL` and `NTFY_TOPIC` are set: one notification when something goes wrong, at most
  one reminder every `ALERT_REMIND_HOURS` while the same alert is raised again, and one "recovered" notification
  when it is over.
* **Owner DM**, when ntfy is not set or did not deliver (server down, refused, slower than 8 s): the same
  message as a Telegram DM. At most 5 such DMs per 10 minutes, the rest is only logged. The owner must have
  pressed Start in the bot's DM.
* **`/alerts`** (owner): ntfy state, heartbeat state, which watchers are on, and the open alerts with their age.
  **`/alerts test`** sends one push and one heartbeat ping right now (outside the gate, so it can be repeated)
  and says whether they worked. Typed in the group the answer still goes to the owner's DM and the command gets
  a thumbs-up. Anybody below owner is ignored.
* **`/status`** gets one line: `alerts: ntfy <off|idle|ok|failing>, heartbeat <off|idle|ok|failing|paused>, open <n>`.

The gate replaces the foundation's default owner-DM sink: it remembers what it already told you in the database
(table `alerts_gate`), so a restart repeats nothing. A reminder only happens when the condition raises the alert
again; a one-off alert is never repeated, and its row is forgotten 7 days after its last delivery. An alert that
could not be delivered anywhere is not counted as delivered and is tried again at its next occurrence. "Recovered"
is only announced for alerts that were delivered.

ntfy keeps messages in memory for 12 hours and drops them when it restarts, and it cannot tell whether the phone
is online: a delivered push is not a read push.

## Alerts it raises

Keys start with `alerts-`. Texts hold only counts, kinds, class names and setting names: never message text,
names, ids, URLs, the topic or a token.

| Key | Meaning | What to do |
|---|---|---|
| `alerts-privacy` | the bot's privacy mode is on (or `getMe` did not say it is off) and it is not a group admin, so it sees no stickers | In BotFather: `/setprivacy` > Disable, then remove the bot from the group and add it again. Alert clears at the next start. |
| `alerts-inline` | inline mode is off while the search feature is loaded | In BotFather: `/setinline`. Clears at the next start. |
| `alerts-config-ntfy` / `alerts-config-heartbeat` | a setting is missing or invalid, so that part is off (names the setting) | Fix the setting. |
| `alerts-adds` | `ALERT_FAILED_ADDS` adds in a row failed (members of a `/grab` batch and background jobs do not count) | `/logs`; the text says the kind: `rejected` (Telegram refused), `network`, `internal`. Closes on the next successful add. |
| `alerts-errors` | `ALERT_ERRORS_MIN` ERROR log lines within 10 minutes | `/logs`. Closes after a 10 minute window with no ERROR line. |
| `alerts-polling` | `getUpdates` has been failing for `ALERT_POLL_SECONDS` (second poller with the same token, Telegram unreachable); names the exception class | Find the second instance or the network fault. Closes at the next good poll. |
| `alerts-flood` | Telegram asked the bot to wait at least `ALERT_FLOOD_SECONDS` | Nothing is lost; the worker waits it out. Closes when the wait is over. |

Alerts raised by the foundation itself (owner never pressed Start, removed from the group, archive failures, ...)
go through the same gate and the same channels.

## Heartbeat

With `HEARTBEAT_URL` set the bot calls it every `HEARTBEAT_INTERVAL` seconds **only while it makes progress**:
polling answered in the last 90 s and the worker's liveness file is fresh (an idle or flood-waiting worker counts as
alive, a stuck one does not). It sends `status=up` with the message `ok queue <n> gates <0|1>` and never reports
"down": silence is the signal. A failing ping is recorded (see `/alerts`) but never alerts, so the daily
stop/start of every container does not page anyone.

## Set-up

1. Subscribe to your ntfy topic in the ntfy app. Pick a long random topic (`stickerbot-<16 random characters>`):
   without a login anybody who knows the topic can read it.
2. Create a push monitor in Uptime Kuma (type Push, heartbeat interval 60 s, retries 3 to 5 so a short restart does
   not alert) and paste its push URL into `HEARTBEAT_URL`. The `?status=up&msg=OK&ping=` tail it shows is fine: the
   bot replaces those three parameters.
3. Put the settings in the `.env`, restart, run `/alerts test`.

First-run checklist: press Start in the bot's DM; BotFather `/setprivacy` > Disable and re-add the bot to the group;
BotFather `/setinline`; post one sticker in the group and expect a thumbs-up (the `getMe` flag alone does not prove
group messages arrive).

## Limits

* A monitor on the same machine does not notice the machine dying.
* The start-up checks read the BotFather flags once per start; a fix shows as "recovered" at the next start.
* The error watcher reads only the logger name, level and the message template of a log record; it never formats
  one, so it sees how many errors happened, not what they said.
* The polling watcher depends on aiogram logging `Failed to fetch updates - <Class>: <text>` (a test fails on an
  upgrade that changes it; the heartbeat still covers a dead poller). The flood watcher depends on the foundation's
  `Flood control on ...` warning (same canary test).
* Tests use loopback servers; no test sends anything to a real ntfy or monitor.
