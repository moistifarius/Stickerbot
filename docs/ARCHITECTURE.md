# Architecture

How the bot is put together and how a feature plugs in. Features live in their own files and use the
small API below; they do not edit the foundation files.

## Moving parts

| Piece | File | Job |
|---|---|---|
| `Config` | `config.py` | Environment settings. `cfg.env(name, default, cast)` is for a feature's own settings. |
| `Store` | `store.py` | SQLite: packs, catalogue, members, usage, job queue, key/value. Additive, idempotent migrations. |
| `Hoover` | `engine.py` | The one worker: takes jobs off the queue, adds stickers to packs, waits out flood control. |
| `Catalog` | `catalog.py` | Catalogue logic: import of existing packs, recording adds, lasting removal, usage counts. |
| `Archive` | `archive.py` | Content-addressed files: `<ARCHIVE_DIR>/<sha[:2]>/<sha>.<ext>`. |
| `Hooks` | `hooks.py` | The hook registry (below). |
| `ops.py` | `ops.py` | Core request ops: `remove`, `restore`, `move`, `retag`, batches, grace delay, cancel. |
| `App` | `app.py` | What features get: wiring, roles, commands, routers, ops, periodic tasks, alerts, chat helpers. |
| `bot.py` | | Built-in commands and intake, split into routers; the entry point. |
| `features/` | | One module per feature, auto-loaded. |
| `keywords.py` | | Emoji splitting, emoji words (vendored CLDR table in `data/`), Telegram keyword building. |
| `errors.py` | | The ONE place that matches Telegram error text. |
| `redact.py` | | Bot-token redaction for every log line. |

Flow of a sticker: a handler turns the message into a job dict (with an explicit `origin`) and runs the
`admit` guards, then queues it. The worker runs `admit` again right before the add, downloads the
original once, checks for duplicates (uid, then sha256), runs `identify` and `transform` hooks, adds it
to the current pack (looking before it ever resends), records the catalogue row, archives the file and
fires `added` / `archived` / `outcome`.

## Writing a feature

```python
# stickerbot/features/hello.py
def setup(app):                      # called once at start-up; raise = the feature is skipped and rolled back
    r = app.router("hello")          # an aiogram Router (priority 50; lower runs first; fallback is 99)

    @app.command("hello", "Say hello", "trusted")      # name, one-line description (feeds /help), minimum role
    async def hello(msg):
        await app.respond(msg, "hi")                    # obeys the noise rule

    async def tick(): ...
    app.every(60, tick, "hello-tick")                  # exception-safe periodic task

    async def op(payload: dict) -> tuple[str, str]:    # a job kind the worker can run
        return "ok", "did it"
    app.op("hello-op", op, priority=3)
    app.enqueue("hello-op", {"n": 1}, dedup="hello:1")

    app.hooks.on("added", lambda row, ctx: None)       # see Hooks
    app.ensure("CREATE TABLE IF NOT EXISTS hello_log(id INTEGER PRIMARY KEY, note TEXT);")   # names must start with the feature name
    app.services["hello"] = object()                   # feature-to-feature calls
```

Features load in sorted order. `FEATURES_DISABLED=a,b` skips them. A feature whose import or `setup` raises
is logged and skipped, and its hooks, commands, ops, routers, periodic tasks, shutdown callbacks, alert sinks
and services are rolled back (also status lines, callback / inline / kv claims, op owners and pack kinds). Routers are attached to the dispatcher only after every `setup` returned.

### `App`

`cfg`, `store`, `bot`, `dp`, `hoover`, `hooks`, `catalog`, `members`, `services`, `clock` (injectable: `clock.now()`),
`rng` (a `random.Random`; tests seed it), `poll_ok_at` (time of the last successful `getUpdates`, or None),
`router(name, priority=50)`, `command(name, desc, role, hidden=False)`, `every(seconds, fn, name)`,
`op(kind, handler, priority=0)`, `enqueue(kind, payload, priority=None, dedup=None, delay=0)`,
`alert(title, body, key=None, *, priority="default")`, `resolve(key)`, `say(chat, text)`, `react(chat, msg_id, emoji)`,
`respond(msg, text, output=True)`, `explain(msg, text)`, `dm(user_id, text)`, `shutdown(fn)`, `group_id()`,
`role_of(user_id)`, `can(user_id, role)`, and the extension API below (`status`, `callbacks`, `inline`, `kv`, `ensure`,
`pack_kind`, `request`, `batch_info`, `cancel_batch`, `save_job`, `registry`).

### Roles and the group binding

Roles, lowest first: `anyone`, `member`, `trusted`, `owner`.

* `owner`: `OWNER_ID`.
* `trusted`: `ALLOWED_USERS`, or every member when `TRUST_MEMBERS=1`.
* `member`: seen in the bound group (the `members` table is fed by every group message, joins and leaves).
* `anyone`: everybody else.

The friend group is bound with `GROUP_ID` or by the owner sending `/bind` in the group (the environment wins).
Until a group is bound nothing is hoovered from groups. In DMs only owner, `ALLOWED_USERS` and members are
served. A group migration (`migrate_to_chat_id`) is followed. `app.command` enforces the role BEFORE the handler
runs; a denied command is ignored silently. A test walks every registered command with every lower role.

### Noise rule

The group stays quiet. `app.say` sends silently. `app.react` checks Telegram's 73 allowed reaction emoji.
`app.respond` answers a command: in a DM it replies; in the group an owner command answers in the owner's DM
(the command gets a reaction), other commands get a reaction unless their output IS the point. `app.explain`
sends a failure explanation to the user's DM, else a silent reply that deletes itself after 60 s (the
`autodelete` table and its sweeper).

### Hooks

All async (except `changed`), every call exception-isolated; the protective `admit` fails CLOSED.

| Hook | Signature | When |
|---|---|---|
| `admit` | `(msg, job) -> reason or None` | at enqueue (`msg` given) AND in the worker right before the add (`msg` None) |
| `identify` | `(ctx) -> Verdict or None` | `Verdict("same"/"similar"/"blocked", row_id, detail)`; first non-None wins. VERDICTS ONLY: keep keyword code out of it (a `similar` verdict from one feature would stop the others). `/steal` (`force`) overrides `blocked` |
| `render` | `(ctx) -> bytes or None` | jobs with `job["render"]` set (a picture a feature draws; kind `media`, `media: "image"`, a `uid` of the feature's choosing, no `file_id`): the first callback that returns bytes supplies `ctx.data` instead of a download. Not exception-isolated (`Permanent` fails the job, `Transient` retries it); `identify` is skipped for these jobs; `transform`, `prepare` and the sha256 check still run |
| `prepare` | `(ctx)` | EVERY callback runs (by `order`), after `identify` and before `transform`, for sticker and media jobs. This is where `ctx.keywords` and `ctx.emoji_list` are set. `HookAbort` ends the job |
| `transform` | `(ctx)` | MEDIA jobs only, ordered by the integer `order`; may replace `ctx.data` / `ctx.clip_start`. Fail-open, except `HookAbort` |
| `added` | `(row, ctx)` | after the catalogue row is written |
| `archived` | `(row, data)` | after the file is archived |
| `outcome` | `(job, outcome, detail)` | after any job finished (for ops `job["op"]` is the kind) |
| `removed` | `(row, by, reason)` | after a sticker is marked removed (row already `removed`), before the Telegram delete; `Hoover.remove_row(row_id, by="owner", reason="manual")` is the one caller (undo, remove, veto, gallery all arrive there) |
| `startup` | `()` | once, after the hoover started |
| `changed` | `(sticker_id)` | SYNC, after any catalogue row change; no I/O |

Register with `app.hooks.on(name, fn, order=0, owner="", timeout=None)`. EVERY hook list is sorted by `order` (stable: ties keep
registration order; load order is alphabetical by feature name, so use `order` when it matters).

`Ctx` fields: `job, kind, fmt, data, sha256, emoji_list, keywords, caption, source_set, source_title, adder_id, chat_id,
message_id, force, clip_start, notes, row, late` and the property `origin` (`job["origin"]`). `late` is True when the triggering
group message is older than `LATE_SECONDS` (env, default 300; compared with the job's `msg_date`, which `with_origin` sets from
the message; False when there is none): after downtime or a backlog a feature should not offer a veto button or a troll.
`/steal` stamps the command message's date, not the old message it replies to.

**Time limits.** `asyncio.wait_for` wraps every async hook: `transform` 120 s, `startup` 30 s, `added` / `outcome` / `removed` 15 s,
the rest none (`DEFAULT_TIMEOUTS`; override per hook with `timeout=`). A timeout cancels the hook (its `finally` runs), is logged as an
error and is treated like an exception: fail-open, except `admit`, which refuses. A hanging `startup` hook cannot block `start()`.

**Abort.** `errors.HookAbort` raised in `transform` or `prepare` ends the job as `fail` with the message as detail and adds NOTHING
(`/text` whose caption cannot be drawn, a forced cutout that finds no cut). Every other exception stays fail-open.

Outcomes: `ok`, `dup`, `fail`, `blocked` (reaction 🙈), `skipped` (an `admit` refusal).

### Jobs, ops and priorities

The queue is SQLite. A job row has an `op` (`add` for stickers, or an op a feature registered), a `priority`
(lower first; 9 and up is BULK background work, paced to one per second), an optional `dedup` key and a JSON
payload. Sticker jobs carry an explicit `origin`: `hoover | dm | steal | grab | command | gallery | rebuild`.
`store.queue_size()` counts interactive jobs only; `store.bulk_size()` the background ones. An op handler gets the
payload dict and returns `(outcome, detail)`; raising `Transient` (or `Ambiguous`) retries with backoff, `Permanent` fails it,
`engine.Defer(seconds)` runs it again later without counting an attempt.
A job whose op is not registered (feature switched off) is kept and re-checked hourly.
`app.enqueue(..., delay=seconds)` queues a job that is not due until then (`store.enqueue(not_before=...)`).

**Per-job state.** Before the handler runs, `run_once` adds `job["_id"]`, `job["_attempts"]` and `job["_state"]` (a JSON dict, `{}` at
first). `_state` is saved when the job is deferred (Transient, Ambiguous, Defer, OwnerUnreachable, a crash) and the handler sees it
again on the retry; `app.save_job(job)` saves it at once (write-through) after each step of a multi-step op. This is how an export
sends each part once, an emoji op keeps its uploaded ids, a refresh keeps its frozen target.

**Op names are owned.** `app.op(kind, ...)` raises `ValueError` if another owner registered the kind (core ops belong to `core`).

### Look-first

`add` and `create` are never blindly resent after a network error, 5xx or timeout (the request may have been
applied): the pack is re-read and the request is resent only if there is no trace of it (a sticker whose id was
not in the listing last seen before the send). The send is recorded in a marker BEFORE it is
made and cleared only on a definite result, so a job retried after a failed re-read (or a restart) looks first too.
There is one marker PER mutation (kv `inflight:<op>:<key>`, e.g. `inflight:add:<uid>`), so other jobs running in between cannot
overwrite it; markers older than 7 days are swept at start-up (and the old single `inflight` slot is converted).
A sticker added by hand between two of our adds can be mistaken for ours (rare; the marker's "before" list is
refreshed first when our last add could not be identified). Edits (keywords, emoji, title, thumbnail, position) are idempotent: use
`hoover.edit(lambda: bot.set_sticker_keywords(...), "what")`, which retries. Flood waits are logged with their
`retry_after`. A deleted pack name is never reused (`burned_names`, `store.next_pack_index()`). If the owner
never pressed Start, jobs stay queued and the owner gets one alert.

**Removal is the same story.** `remove_row` records the removal first, then deletes on Telegram. A network error that outlasts the
retries, or a pack's last sticker, puts a `pending_deletes` row instead of raising; the delete is retried after the next add to that
pack, at start-up, and every 5 minutes (`flush-deletes` task). A pending delete only runs while its row is still `removed`: a
row that was restored meanwhile has it cancelled. `/restore` of such a row just cancels the delete (the sticker never left the pack,
so a re-add would duplicate it); `/steal` does the same.

### Catalogue

The `stickers` table, one row per sticker in our packs: `id, source_uid, pack_name, pack_file_id, pack_uid,
added_at` plus `emoji, fmt, set_name, set_title, adder_id, adder_name, caption, tags, use_count, last_used,
archive, sha256, thumb, status, removed_at, origin, ord, missing_since, dup_of, similar_to`.
Conventions: unknown is NULL; `added_at` 0 means unknown (imported rows; use `store.known_added_at`); `origin`
is `hoover|dm|steal|grab|command|import|rebuild` (NULL for rows from before v2.2). `sticker_uids` maps every uid
(source, pack, learned alias) to a row; `usage` has one row per sticker message in the group. Removal sets
`status='removed'` and keeps the uids, so a removed sticker is not hoovered again until `/steal` or `/restore`.
Startup imports every sticker already in our packs and queues a paced backfill that archives them.

More columns: `removed_by`, `removed_reason` (who / why, from `remove_row(row_id, by, reason)`; shown by `/removed`) and `pending`
(`remove|restore|move|retag` while a request for the row is queued or running, else NULL). `tags` is a comma-separated lowercase list.
`pending_deletes(sticker_id, pack_name)`: the row's own deferred Telegram delete (only runs while the row is still `removed`).

Convenience for features (`app.catalog`): `update(row_id, **cols)` (validated against `store.CATALOGUE_COLS`, fires `changed` once;
use it instead of `store.update_sticker`, which does not), `by_uid(uid)` (source, pack, alias or copy uid), `archive_path(row) -> Path | None`
(None when the file is missing), `top(n=120, min_uses=1)` (active, `use_count` desc, `last_used` desc, id), `page(limit, offset, status)`.

### Extension API (what lets features be written without touching foundation files)

**`app.status(fn)`**: `fn() -> str | list[str]`, one or more plain-text lines for `/status` (HTML-escaped for you). A raising `fn`
prints `<feature>: error (ValueError)`; the rest of `/status` is unaffected. Rolled back with a failed feature.

**Alerts.** `app.alert(title, body, key=None, *, priority="default" | "low" | "high")` and `await app.resolve(key)`. The owner-DM sink
sends one DM per key per hour until the key is resolved; every other sink sees EVERY call. Sink protocol:
`async (title, body, key, priority) -> bool` (an old 3-argument sink still works); a sink may have an optional `resolve(key)`
attribute (sync or async), which `app.resolve` calls so e.g. an ntfy notification can be closed. Add a sink with
`app.alert_sinks.append(fn)` inside `setup` (rolled back on failure).

**Progress.** `hoover.progress()` returns `{last_done_at, running_op, running_since, oldest_due_age, queued, bulk}`
(`oldest_due_age`: how long the oldest due INTERACTIVE job has waited). `hoover.flood_until()` is the time a Telegram flood wait ends, or None. The heartbeat file is written every 20 s only while no single
job has been running longer than `HEARTBEAT_STUCK` seconds (env, default 600; time spent waiting out a flood control does not count),
so a hung ffmpeg or ComfyUI call turns the Docker health check red. `app.poll_ok_at` is the time of the last successful `getUpdates`
(`app.watch_polling(bot)` installs the session middleware; `bot.main` does it).

**Callbacks and inline.** `app.callbacks(prefix, priority=40) -> Router`: `prefix` matches `[a-z]{1,4}`, is unique (a duplicate raises,
naming both features), and only buttons whose `callback_data` starts with `<prefix>:` reach the router's handlers. Unclaimed taps are
answered by the fallback. `app.inline(priority=40) -> Router` is THE inline-query router: only one feature may claim it (search).

**Namespaces.** `app.op` raises on a kind another owner registered. `app.ensure(ddl, extra=())` (`store.ensure(ddl, owner, extra)`):
every table, index, view or trigger the DDL creates, alters or drops must be named `<feature>_...` or be listed in `extra`
(e.g. `("sticker_fts",)`), checked BEFORE anything runs; an empty owner is the unchecked core / legacy path. `app.kv(prefix)` returns a
`KV` facade (`get/put/delete/keys`, stored as `<prefix>:<key>`); the prefix matches `[a-z][a-z0-9_]*`, must be unique and not one of
`store.RESERVED_KV` (`listing, batch, inflight, legacy*, group_*, rebuild, backfill_failed, core, kind`). A duplicate command raises and
names both features. `app.registry()` lists who owns each op, command, table, kv prefix, callback prefix and pack kind (the uniqueness
test walks it). Anything that raises in `setup` rolls the whole feature back, so a clash fails exactly one feature, clearly.

**Pack kinds and copies.** For a secondary pack that is NOT the main stream (best-of, custom emoji):

```python
app.pack_kind(PackKind(kind="bestof", infix="best", title=lambda n: f"Best of {n}", cap=120, sticker_type="regular"))
added = await app.hoover.add_to_kind("bestof", inp, key)               # -> Added(pack, created, file_id, file_unique_id, count)
await app.hoover.replace_in(pack, old_file_id, inp, key)               # -> Added  (replaceStickerInSet, look-first)
ok = await app.hoover.drop_from(pack, file_id)                         # -> bool (False: already gone, or the pack's only sticker)
sset = await app.hoover.get_set(name)                                  # public getStickerSet (None if missing)
cid = app.catalog.add_copy(sticker_id, "bestof", added, pos=None)       # -> copy id
app.catalog.copies(sticker_id) / copies_in(pack) / copy(id) / set_copy(id, uid=..., file_id=..., pos=...)
app.catalog.drop_copy(copy_id)                                         # row gone + BULK `unlink` op queued
```

* Kind packs live in `kind_packs(kind, name, idx, title, count, full, missing_since)`, NOT in `packs`, so the main stream, `/packs`,
  `/rebuild` and `discover()` never see them. Names are `<infix>_<n>_by_<bot>`; `register_kind` raises `ValueError` on a duplicate kind,
  a duplicate infix, an infix equal to `PACK_BASENAME`, or a malformed infix. A name is never reused (`burned_names`; a name Telegram says
  is occupied is burned and the next index tried). At start-up known kind packs are re-read (a vanished one is forgotten and its copies
  marked missing) and packs of our naming found on Telegram are adopted.
* `key` names ONE mutation (e.g. `"bestof:<sticker_id>:<n>"`): it keys the look-first marker (`inflight:kadd|kcreate|krepl:<key>`), so
  a retry of the same job never adds twice, and other jobs cannot clobber it. Rolls over on a full pack. `OwnerUnreachable`, `Transient`
  and `Permanent` mean what they mean for the main stream. `add_to_kind` never returns an unidentified sticker: if the send worked but
  the listing does not show it yet it raises `Transient`; the marker is then flagged `sent`, so every retry only looks and NEVER resends
  (after 8 retries the job fails, with the sticker in the pack). `replace_in` counts the send as
  applied when the pack's uid SET differs from the set before it (replacing a sticker with an identical document is a harmless no-op).
* Upload copies from archive bytes (`BufferedInputFile`), never by the main copy's file_id. Whether Telegram gives a copy its own
  `file_unique_id` is unverified (live check 10): `add_copy` links the copy's uid to the original in `sticker_uids` either way, so a
  member sending the copy counts toward the original's `use_count` and is never hoovered as a new sticker. If the copy IS the same
  document (copy uid == the main `pack_uid`), `drop_copy` refuses to delete it from Telegram (it could take the main one) and raises an
  alert instead.
* `Hoover.remove_row` drops every copy of the row (queueing the `unlink` ops, which never delete a pack's last sticker: they wait, up to 14 days, and wake as soon as
  the pack gets another add) and fires `removed`.
* Custom-emoji packs: `sticker_type="custom_emoji"`, `cap=200`. The fake records the type and its 200 limit.

**Requests (`stickerbot/ops.py`).** Core ops, run by the one worker so they are serialised with adds:

| Op | Payload | Does |
|---|---|---|
| `remove` | `sticker_id, by, reason` | `Hoover.remove_row` (copies, deferred last sticker, `removed` hook) |
| `restore` | `sticker_id, by` | cancel a pending delete, else re-add from the archive with `force` |
| `move` | `sticker_id, by, to_pack` | upload from the archive into an EXISTING main pack (look-first), repoint the row, queue a BULK `unlink` of the old copy (it waits while that copy is its pack's last sticker, and runs as soon as the pack gets another add); never creates a pack |
| `retag` | `sticker_id, by, emoji?, tags?, add_tags?, remove_tags?` | catalogue (`catalog.update`) + Telegram emoji list and keywords |

* `app.request(op, ids, *, by, args=None, priority=5, delay=0) -> batch_id`: ONE transaction. Raises `ops.Unknown(ids)` (no such row, or
  wrong status for the op) or `ops.Busy(ids)` (a request is already queued: `stickers.pending` is set, dedup key `<op>:<id>`), both
  `ValueError`s with `.ids`; and plain `ValueError` for bad args (a move into a full or unknown pack: the whole request is refused,
  nothing is marked). `args` of `remove`: `reason` (default `"manual"`).
* `app.batch_info(id) -> {id, op, total, ok, dup, failed, cancelled, done, errors[<=20], by, created, finished} | None`. `dup` counts
  no-ops (already removed, already there, blocked). The `outcome` hook sees every job with `job["op"]` set (veto learns the result there).
* `app.cancel_batch(id) -> int`: deletes the jobs that never started (not the running one, not ones already retrying) and clears their
  `pending` marks. `delay` is the grace period for "delete with undo".
* A `pending` mark with no job behind it (crash) is cleared at start-up.
* Tables: `batches(id, op, "by", total, created, finished, ok, dup, failed, cancelled, errors)`; jobs got `state` and `batch` columns.
  `/restore` is a `restore` request.

**Trolls** are no longer sent by the engine (the `troll` job flag, `TROLLS` and the per-add line are gone).
The old friend-id and chance config fields are gone (the ignore feature reads `TROLL_USER_ID`, `TROLL_NAME`, `TROLL_CHANCE` itself); use `app.rng` so the cap and chance are testable.

## Tests

`tests/helpers.py` is the shared harness: `RecBot` (a real `Bot` whose HTTP layer is the fake), update builders
(`message`, `photo`, `sticker`, `callback_query`, `inline_query`, `chosen_inline_result`, `join`, `left`,
`migrate`, `my_chat_member`), `H` (a whole app on a tmp dir with the group bound, a `ManualClock`, no real sleeps,
`drain(advance=True)`), and real bytes (`png_bytes`, `webp_bytes`, `tgs_bytes`). `tests/fakebot.py` is the Telegram
side: sticker sets, files, a chat with message ids, edits and deletes, `getChat` / `getChatMember`, and switches
for behaviour only a live run can prove: `copies_keep_uid`, `add_merges_silently`, `stale_get_set`,
`edits_change_ids`, `owner_started`, `custom_limit` (stickers per custom emoji set), set `sticker_type` (recorded from
`createNewStickerSet`), `replaceStickerInSet`, plus failure injection (`fail_next` raises before applying, `fail_after`
applies and then raises). `conftest.py` fails any test that calls `deleteStickerSet` unless it is marked
`@pytest.mark.allow_delete_set`. Run:

```bash
docker build -t stickerbot:test .
docker run --rm -u 0 -v "$PWD/tests:/app/tests:ro" -v "$PWD/requirements-dev.txt:/app/rd.txt:ro" stickerbot:test \
  sh -c 'pip install -q -r rd.txt; python -m pytest -q -p no:cacheprovider tests'
```
