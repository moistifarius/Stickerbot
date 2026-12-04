# Veto

A one-tap cross button for about a minute after each add. Anyone in the friend group may tap it.

## What the user sees

* After a sticker is added from the group (a hoovered sticker, or a `/steal`), the bot shows ONE silent message in the
  group: `Tap ❌ to remove` with a cross button per recent add (`❌ 😂`, the sticker's first emoji), oldest first.
  At most 24 buttons (3 rows of 8); beyond that the oldest lose their button early.
* Further adds put their button on the same message at the next tick (at most `VETO_SWEEP_SECONDS` later). A panel
  older than `VETO_PANEL_SECONDS` takes no new button: the next one posts a fresh panel with every open button and the
  old message is deleted, so there is still one panel.
* A tap answers in a pop-up only the tapper sees: `Removed 🙈`, `Already removed 🙈`, `Too late ⏱`, or
  `Limit reached: 5 removals per 10 min. Try again later.` (an alert). A successful tap puts 🙈 on the message of the add
  (for `/steal`: on the command message) and queues the core `remove` (priority 0): the sticker leaves the packs and
  search, and is NOT hoovered again. The owner's `/restore <n>` (see `/removed`) or a trusted user's `/steal` brings it back.
* The panel is deleted at the first tick with no open button; the autodelete table removes it after
  `VETO_PANEL_SECONDS + VETO_SECONDS + 60` s whatever happens.
* No button for stickers sent to the bot in private, `/grab` batches, gallery adds, restores, rebuild copies, imports,
  duplicates, look-alike skips, blocked stickers, or adds whose message is older than `LATE_SECONDS`.
* Non-trusted members may veto `VETO_LIMIT` times per `VETO_LIMIT_WINDOW`; owner and trusted users (everyone with
  `TRUST_MEMBERS=1`) are not limited. The first refused tap alerts the owner once (alert key `veto-limit`, resolved when the
  window has passed). Offers that expire without any panel ever showing them raise `veto-unseen`.
* `/status` gets one line: `veto: <open> open, panel <yes|no>, <n> vetoed in 24 h, <w> waiting for a busy row`.

## How it works

* Hook `added` writes an offer (`veto_offers`, deadline in SQLite, survives restarts) BEFORE any Telegram call; the panel
  is sent right away when none is live, else the tick (`veto`, every `VETO_SWEEP_SECONDS`) edits the buttons in.
  At most one edit per tick, only when a button was added or a sticker went; expiry alone never edits.
* The tap handler (callback prefix `v`, data `v:<offer id>`) is one atomic claim (`UPDATE ... WHERE open`), checks that the
  tap came from the bound group, and enqueues the removal in the same transaction. If another core request holds the row
  (retag, move, a pending remove) the tick requests it as soon as the row is free.
* Hook `removed` closes an open offer when the sticker is removed another way (`/undo`, `/remove`); hook `outcome` re-sets 🙈
  after the engine's own 👍 when a tap came in first.
* Panel calls never wait out flood control: a flood or error holds panel calls (15 s after a failed send) and the panel is
  merely late. The add never depends on the panel.
* Veto of a pack's only sticker: the row is removed and blocked at once; the Telegram delete waits for the next add to that pack.

## Settings

See `docs/env/veto.env`: `VETO_SECONDS`, `VETO_MAX_OFFERS`, `VETO_PER_ROW`, `VETO_PANEL_SECONDS`, `VETO_SWEEP_SECONDS`,
`VETO_LIMIT`, `VETO_LIMIT_WINDOW`, `VETO_REPLY`, `VETO_TEXT`, `VETO_BUTTON_STYLE`. A value out of range makes the feature fail
to load (logged, named) instead of running with a wrong value.

Files: `stickerbot/features/veto/{__init__,offers,panel}.py`, tests `tests/test_veto*.py`, `tests/support_veto.py`.
