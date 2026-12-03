# Features

One document per feature lives here (`docs/features/<name>.md`), next to its code in `stickerbot/features/<name>.py`,
its settings in `docs/env/<name>.env` and its live-only facts in `docs/live-checks/<name>.md`.
How a feature plugs in: see [../ARCHITECTURE.md](../ARCHITECTURE.md).

| Feature | Status | What it does |
|---|---|---|
| search | planned | Inline search over every hoovered sticker, keyword filling |
| bestof | planned | A top-120 pack from how often each sticker is sent |
| packmeta | planned | Better pack titles and covers |
| lookalike | planned | Detect the same picture re-posted from another pack |
| emoji | planned | Custom emoji copies of favourites |
| veto | planned | One-tap undo for a minute after an add |
| ignore | planned | Ignore lists, pause switch, troll cap |
| quote | planned | Quote stickers and `/text` captions |
| cutout | planned | Background removal for photos |
| clip | planned | Best 3 seconds of a video, `/clip` |
| export | planned | `/export` a pack as a zip |
| gallery | planned | Web gallery |
| alerts | planned | Alert sinks, heartbeat, self-checks |
