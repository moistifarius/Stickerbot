# Live checks: packmeta

Run on a throwaway pack. Each has a safe fallback for BOTH outcomes (the code behaves that way today, and tests cover both).

| # | What to do | Record | If yes | If no (what the code does now) |
|---|---|---|---|---|
| P1 | `/cover` on a pack that holds only static stickers | accepted? exact description otherwise | cover set, row in `packmeta_cover`, `/status`: `static cover on a static-only pack: ok` | ONE attempt, the caller is told `Telegram refused that cover (<code>)`, no retry, the pack keeps its cover; `/status` shows `refused [<code>]` |
| P2 | `/cover` on a mixed pack, and on a pack of only video stickers | accepted? exact description; the two `/status` lines | the docs can say covers work on mixed packs | same refusal path as P1, one attempt per command, never retried, never a reorder |
| P3 | `/cover reset` with and without a custom cover | ok / `STICKERSET_NOT_MODIFIED` / other | nothing to change (both ok and not-modified are success) | any other answer is shown as a refusal |
| P4 | let one sweep set a `pretty` title (dot and en dash) | accepted? description otherwise | `PACKMETA_TITLE_STYLE=pretty` stays | the job fails, the title is remembered 24 h, ONE alert `packmeta-title`; the operator sets `PACKMETA_TITLE_STYLE=ascii` |
| P5 | by hand, set a title of 64 characters whose UTF-8 length is over 64 bytes | accepted? | rule T4 (bytes) is stricter than needed, harmless | rule T4 is exactly right |
| P6 | send the same title twice | ok or `STICKERSET_NOT_MODIFIED` | nothing (both are success) | - |
| P7 | one sweep batch of 10 titles | any 429, each `retry_after` | keep `PACKMETA_TITLE_BATCH=10` | lower `PACKMETA_TITLE_BATCH`, raise `PACKMETA_TITLE_MINUTES`; a flood wait is waited out and the sweep queues nothing while one runs |
| P8 | a second account that installed the pack: minutes until a title and a cover change show, per app | minutes | the texts say "up to an hour" | only the wording of the texts and docs changes |
| P9 | `getStickerSet` before and after a title edit and a cover edit | do `file_id` / `file_unique_id` stay? | nothing to do | stored `pack_file_id`s can go stale; removal and backfill already look the id up again by uid (test: `test_title_and_cover_edits_that_change_file_ids_do_not_break_anything`, which makes the test double change ids on both edits) |
| P10 | `/cover`, then remove position 0, then `/cover reset` | which picture the pack shows at each step | docs of "custom cover stays" | adjust the docs |
| P11 | does the replied sticker's `file_unique_id` equal the listed one when sent from our pack? | match? | `/cover` finds the row by uid | `/cover` answers "not in one of my packs" for such a message (reply to the originally posted sticker); `reset` still works through the set name |

Open for the operator: whether mistitled v1 packs are corrected before a `/rebuild` (default yes, 10 per hour; set
`PACKMETA_TITLE_MINUTES=0` to wait), and whether a custom cover should be dropped automatically when its sticker is removed
(default: no).
