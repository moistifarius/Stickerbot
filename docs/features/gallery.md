# Gallery

A web page to browse, search, retag, delete (with undo), restore and move the stickers in our packs. It runs inside
the bot process (same event loop and database), is **off by default**, and sends nothing to Telegram itself: every
change is queued through `app.request`, so the one worker does it, in order with everything else.

Code: `stickerbot/features/gallery/`. Settings: [`docs/env/gallery.env`](../env/gallery.env). Facts that only a live run
can prove: [`docs/live-checks/gallery.md`](../live-checks/gallery.md).

## What the user sees

In Telegram: nothing. The gallery registers no command, router, callback, op, service or alert sink. `/status` gets one
line: `gallery: off`, `gallery: NOT STARTED (<reason>)`, `gallery: NOT LISTENING`, or
`gallery: on (<mode>), <n> open web batches` (plus the public URL when set).

In the browser, one page:

* A header with a search box (emoji, tag, pack, person), a pack filter, a kind filter (static, video, animated) and a view
  (`Stickers`, `Look-alikes`, and for admins `Removed`), a queue indicator, and for admins an `Activity` button.
* A grid, newest first, with infinite scroll. Static stickers show a small cached WEBP thumbnail, video stickers their
  first frame, animated stickers play with a vendored lottie-web (only near the viewport). A sticker with no archived
  file yet shows its emoji and `not archived yet`.
* A details dialog (`⤢`): emoji, tags, the Telegram keywords the bot computes, pack, source pack, who added it, when
  (`unknown` when the date is not known), kind, use count, a button to the look-alike; admins also see the caption and,
  for removed stickers, who removed it and why.
* Selection (click, shift-click for a range, `Escape` clears) and a bar with the actions the role may use:
  * `Retag`: one sticker replaces its emoji and tags; several add and remove tags relative to each sticker.
  * `Move`: into an existing pack that has room (never creates a pack).
  * `Delete`: asks first, then waits `GALLERY_DELETE_GRACE` seconds (default 60) with an `Undo` button. After that the
    sticker is removed and **blocked from being hoovered again**. It may stay in people's "recently used" stickers.
  * `Restore` (Removed view, admins): brings a removed sticker back.
* Progress: after a request the page polls the batch and shows `<op>: <n> of <total> done`, with the failure reasons.

## Auth: exactly one mode per process

| `GALLERY_AUTH` | For | How |
|---|---|---|
| `password` | the LAN phase | `GALLERY_TOKEN` (16+ characters) signs in; a signed session cookie (`HttpOnly`, `SameSite=Strict`, `GALLERY_SESSION_DAYS`). 5 wrong passwords lock the login for 5 minutes (alert `gallery-login`). Every signed-in user is an admin. Refuses any request carrying a Cloudflare header, and any `Host` that is a DNS name (IP literals and `localhost` pass; `GALLERY_HOSTS` adds names). |
| `access` | the public phase | Verifies the Cloudflare Access JWT (`Cf-Access-Jwt-Assertion`): RS256 only, signature against the team's published keys, issuer, audience (`CF_ACCESS_AUD`), expiry. Verified with the standard library only (no new dependency). Identity = the token's e-mail, lower-cased. A token without an e-mail (service token) gets 403. |

The gallery does not start when its settings are incomplete or wrong (bad mode, short token, missing team or AUD tag,
unparsable number, bad URL): it raises the alert `gallery-config` with a short code and the bot carries on.

### Roles

* admin: any password login; in access mode an e-mail in `GALLERY_ADMINS`.
* viewer: any other authenticated identity. Read-only; never sees removed stickers, captions, flags, removal details,
  the activity list or other people's batches. A removed sticker answers 404 exactly like an id that never existed.
* `GALLERY_VIEWERS_CAN_TAG=1` lets viewers retag, but only while `GALLERY_ADMINS` is not empty. With no admin listed in
  access mode every write is refused for everybody.

### Request checks (every request, in this order)

Cloudflare-header tripwire and host check (password mode), cross-site fetch refusal (`Sec-Fetch-Site`), authentication,
then for every write: `X-Requested-With: stickerbot-gallery`, `Content-Type: application/json`, `Sec-Fetch-Site` same-origin
when present, an `Origin` equal to `Host` (or to the authority of `GALLERY_PUBLIC_URL`), a per-identity rate limit (5 per
second, burst 20), then the role. Bodies are limited to 64 KiB. Every answer carries a strict CSP, `nosniff`, no-referrer
and frame denial; the `Server` header is removed; the access log is off and no header is ever logged.

## Operating it

LAN phase (compose or `.env`):

```
GALLERY_ENABLED=1
GALLERY_AUTH=password
GALLERY_TOKEN=<a long password>
GALLERY_BIND=0.0.0.0          # only because the container port mapping needs it; see the next line
```

The port inside the container is fixed (8790). Publish it only on a trusted interface, for example the compose mapping
`"${GALLERY_BIND_ADDR:-127.0.0.1}:${GALLERY_HOST_PORT:-8790}:8790"` (a compose change the integrator applies). Never publish it
to the internet and never put a public hostname in front of password mode.

Public phase (only after the operator approves the hostname and the Access policy): switch to `GALLERY_AUTH=access` and set
`CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `GALLERY_ADMINS`, `GALLERY_PUBLIC_URL`. Never both modes. Suggested Access
application settings: HttpOnly cookie on, SameSite Lax, binding cookie on, "Protect with Access" on the tunnel hostname.
This unit does not change any hostname, DNS or Cloudflare setting.

The activity log (`gallery_audit`, every accepted write and every login attempt, who and when) is pruned after
`GALLERY_AUDIT_DAYS`.

## Notes

* Thumbnails are made on first request (Pillow off the event loop, ffmpeg under a 20 s timeout, two at a time) and cached under
  `<data dir>/gallery/thumbs/`, never inside the archive. A file that cannot be thumbnailed answers 404 once and is not retried
  until restart. The catalogue's `thumb` column is not written.
* Media is served only from the archive by sticker id; the stored relative path is resolved and must stay inside
  `ARCHIVE_DIR` (a poisoned value gives 404). Files support `Range`, `ETag` and `If-None-Match`.
* A one-letter tag is dropped (the same tokeniser as the search index), and a tag never contains a comma.
* The page is three own files (`index.html`, `app.js`, `app.css`) plus the vendored `lottie_light.min.js` (lottie-web 5.13.0 light
  build, MIT, sha256 `9588432bec30c8ef8200bac4a67d8aaad881047bc2a6c9fa624d90ec96402410`, pinned by a test). No inline script or
  style, no `innerHTML`, no external URL, no browser storage.
* Search: if another feature publishes `app.services["search"]` as a callable `search(query, limit=...)` returning ranked sticker
  ids, the gallery uses it for the search box; absent, raising or malformed, it falls back to plain matching on emoji, tags, pack
  title, pack name, who added it (and the caption for admins).
