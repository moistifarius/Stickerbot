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
    app.store.ensure("CREATE TABLE IF NOT EXISTS hello_log(id INTEGER PRIMARY KEY, note TEXT);")
    app.services["hello"] = object()                   # feature-to-feature calls
```

Features load in sorted order. `FEATURES_DISABLED=a,b` skips them. A feature whose import or `setup` raises
is logged and skipped, and its hooks, commands, ops, routers, periodic tasks, shutdown callbacks, alert sinks
and services are rolled back. Routers are attached to the dispatcher only after every `setup` returned.

### `App`

`cfg`, `store`, `bot`, `dp`, `hoover`, `hooks`, `catalog`, `members`, `services`, `clock` (injectable: `clock.now()`),
`router(name, priority=50)`, `command(name, desc, role, hidden=False)`, `every(seconds, fn, name)`,
`op(kind, handler, priority=0)`, `enqueue(kind, payload, priority=None, dedup=None)`,
`alert(title, body, key=None)`, `say(chat, text)`, `react(chat, msg_id, emoji)`, `respond(msg, text, output=True)`,
`explain(msg, text)`, `dm(user_id, text)`, `shutdown(fn)`, `group_id()`, `role_of(user_id)`, `can(user_id, role)`.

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
| `identify` | `(ctx) -> Verdict or None` | `Verdict("same"/"similar"/"blocked", row_id, detail)`; first non-None wins. May also set `ctx.keywords` / `ctx.emoji_list`. `/steal` (`force`) overrides `blocked` |
| `transform` | `(ctx)` | MEDIA jobs only, ordered by the integer `order`; may replace `ctx.data` / `ctx.clip_start` |
| `added` | `(row, ctx)` | after the catalogue row is written |
| `archived` | `(row, data)` | after the file is archived |
| `outcome` | `(job, outcome, detail)` | after any job finished (for ops `job["op"]` is the kind) |
| `startup` | `()` | once, after the hoover started |
| `changed` | `(sticker_id)` | SYNC, after any catalogue row change; no I/O |

Register with `app.hooks.on(name, fn, order=0)`. `Ctx` fields: `job, kind, fmt, data, sha256, emoji_list, keywords,
caption, source_set, source_title, adder_id, chat_id, message_id, force, clip_start, notes, row`.

Outcomes: `ok`, `dup`, `fail`, `blocked` (reaction 🙈), `skipped` (an `admit` refusal).

### Jobs, ops and priorities

The queue is SQLite. A job row has an `op` (`add` for stickers, or an op a feature registered), a `priority`
(lower first; 9 and up is BULK background work, paced to one per second), an optional `dedup` key and a JSON
payload. Sticker jobs carry an explicit `origin`: `hoover | dm | steal | grab | command | gallery | rebuild`.
`store.queue_size()` counts interactive jobs only; `store.bulk_size()` the background ones. An op handler gets the
payload dict and returns `(outcome, detail)`; raising `Transient` retries with backoff, `Permanent` fails it.
A job whose op is not registered (feature switched off) is kept and re-checked hourly.

### Look-first

`add` and `create` are never blindly resent after a network error, 5xx or timeout (the request may have been
applied): the pack is re-read and the request is resent only if there is no trace of it (a sticker whose id was
not in the listing last seen before the send). The send is recorded in a one-slot marker (`inflight`) BEFORE it is
made and cleared only on a definite result, so a job retried after a failed re-read (or a restart) looks first too.
A sticker added by hand between two of our adds can be mistaken for ours (rare; the marker's "before" list is
refreshed first when our last add could not be identified). Edits (keywords, emoji, title, thumbnail, position) are idempotent: use
`hoover.edit(lambda: bot.set_sticker_keywords(...), "what")`, which retries. Flood waits are logged with their
`retry_after`. A deleted pack name is never reused (`burned_names`, `store.next_pack_index()`). If the owner
never pressed Start, jobs stay queued and the owner gets one alert.

### Catalogue

The `stickers` table, one row per sticker in our packs: `id, source_uid, pack_name, pack_file_id, pack_uid,
added_at` plus `emoji, fmt, set_name, set_title, adder_id, adder_name, caption, tags, use_count, last_used,
archive, sha256, thumb, status, removed_at, origin, ord, missing_since, dup_of, similar_to`.
Conventions: unknown is NULL; `added_at` 0 means unknown (imported rows; use `store.known_added_at`); `origin`
is `hoover|dm|steal|grab|command|import|rebuild` (NULL for rows from before v2.2). `sticker_uids` maps every uid
(source, pack, learned alias) to a row; `usage` has one row per sticker message in the group. Removal sets
`status='removed'` and keeps the uids, so a removed sticker is not hoovered again until `/steal` or `/restore`.
Startup imports every sticker already in our packs and queues a paced backfill that archives them.

## Tests

`tests/helpers.py` is the shared harness: `RecBot` (a real `Bot` whose HTTP layer is the fake), update builders
(`message`, `photo`, `sticker`, `callback_query`, `inline_query`, `chosen_inline_result`, `join`, `left`,
`migrate`, `my_chat_member`), `H` (a whole app on a tmp dir with the group bound, a `ManualClock`, no real sleeps,
`drain(advance=True)`), and real bytes (`png_bytes`, `webp_bytes`, `tgs_bytes`). `tests/fakebot.py` is the Telegram
side: sticker sets, files, a chat with message ids, edits and deletes, `getChat` / `getChatMember`, and switches
for behaviour only a live run can prove: `copies_keep_uid`, `add_merges_silently`, `stale_get_set`,
`edits_change_ids`, `owner_started`, plus failure injection (`fail_next` raises before applying, `fail_after`
applies and then raises). `conftest.py` fails any test that calls `deleteStickerSet` unless it is marked
`@pytest.mark.allow_delete_set`. Run:

```bash
docker build -t stickerbot:test .
docker run --rm -u 0 -v "$PWD/tests:/app/tests:ro" -v "$PWD/requirements-dev.txt:/app/rd.txt:ro" stickerbot:test \
  sh -c 'pip install -q -r rd.txt; python -m pytest -q -p no:cacheprovider tests'
```
