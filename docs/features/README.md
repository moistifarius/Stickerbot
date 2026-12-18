# Features

One document per feature lives here (`docs/features/<name>.md`), next to its code in `stickerbot/features/<name>.py`,
its settings in `docs/env/<name>.env` and its live-only facts in `docs/live-checks/<name>.md`.
How a feature plugs in: see [../ARCHITECTURE.md](../ARCHITECTURE.md).

| Feature | Status | What it does |
|---|---|---|
| search | built, not run live | Inline search over every hoovered sticker, keyword filling |
| bestof | built, not run live | A top-120 pack from how often each sticker is sent |
| packmeta | built, not run live | Better pack titles and covers |
| lookalike | built, not run live | Detect the same picture re-posted from another pack |
| emoji | built, not run live | Custom emoji copies of favourites |
| veto | built, not run live | One-tap undo for a minute after an add |
| ignore (+ trolls) | built, not run live | Ignore lists, pause switch, capped troll lines |
| quote | built, not run live | Quote stickers and `/text` captions |
| cutout | built, not run live | Background removal for photos |
| talk | tried against the real API with a fake Telegram | Ask for things in plain words |
| clip | built, not run live | Best 3 seconds of a video, `/clip` |
| export | built, not run live | `/export` a pack as a zip |
| gallery | built, not run live | Web gallery |
| alerts | built, not run live | Alert sinks, heartbeat, self-checks |

"Built, not run live" means the code and its tests exist and pass against the fake Telegram, but nothing has run
against the real service. Each feature's `docs/live-checks/<name>.md` lists what has to be proven live, with a safe
fallback for both outcomes. The foundation's list is [../live-checks/foundation.md](../live-checks/foundation.md).

Settings of every feature are collected in `.env.example` (generated from `docs/env/*.env`).
Features can be switched off with `FEATURES_DISABLED=name,name` (the troll lines belong to `trolls`; the rest match the table).
