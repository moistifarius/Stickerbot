# Live checks: gallery

Facts only a live run can show, each with what the gallery does for both outcomes. The tests cover both outcomes with the fake's
switches (`copies_keep_uid`, `add_merges_silently`, `edits_change_ids`, `stale_get_set`).

## Telegram

| # | Question | If yes | If no (what the code does) |
|---|---|---|---|
| 1 | Does a copy keep its `file_unique_id` (the `move` op)? | nothing to do: the move uploads the archived bytes, not a file id, so it ends `ok` either way | same |
| 2 | Do the edit methods change `file_id` (the `retag` op)? | the core looks the id up again by uid; the gallery addresses stickers by catalogue id only | same |
| 3 | Is the LAST sticker of a pack deletable? | the core defers that delete anyway; an admin sees `Still in Telegram` on the removed sticker until the pack gets its next sticker | same |
| 4 | Does a deleted sticker leave friends' "recently used"? | the confirmation text says "may stay"; the sentence can be dropped | the sentence stays |
| 5 | Is `getStickerSet` stale right after a move? | the move ends `ok` | the move job fails with `add to <pack> not visible in the listing yet` and the page shows that text. The row stays in its old pack, but the add had already been sent, so an unseen copy may sit in the target pack. Asking again once the listing is current looks first, adopts that copy and finishes the move without adding a second (`test_a_move_that_fails_on_a_stale_listing...`). Until then the target pack holds an extra copy that the catalogue does not know about (core behaviour) |
| 6 | Does a repeated add of an identical sticker merge (restore, move)? | the batch ends `ok`; nothing is lost | same (the core owns the look-first rule) |
| 7 | How are the 64 keyword characters counted? | the core's fitter decides; the gallery shows the keywords the bot computes, labelled `Telegram keywords` | a refusal is the core's to flag; the tags stay in our own index |

## Not Telegram

| # | Question | If yes | If no (what the code does) |
|---|---|---|---|
| 8 | Are `Host` and `Origin` equal behind the tunnel? | writes pass | writes answer 403 `Origin does not match Host` until `GALLERY_PUBLIC_URL` is set to the public origin; reads work either way |
| 9 | Does the tunnel add Cloudflare marker headers (`Cf-Ray` ...)? | a password-mode gallery behind a tunnel refuses everything (403, alert `gallery-proxied`) | the `Host` check still refuses it, because a public name is a DNS name that is not in `GALLERY_HOSTS`. Never list a public name there |
| 10 | Does Cloudflare inject a script into the page? | the CSP refuses it (a console warning only); the page needs none | if the page breaks: turn the Cloudflare feature off for the hostname; last resort `GALLERY_CSP=0` |
| 11 | Does a real Access token carry an `email` claim? | that identity signs in | 403 `no e-mail in the Access token` for that user; nobody gets in on another claim |
| 12 | What does an expired Access session do to `fetch`? | a 401: the page reloads | a failed cross-origin redirect: the page shows `Connection lost. Reload the page to sign in again.` |
| 13 | Does the page work in a real browser (Chrome, Firefox, Safari)? Grid, infinite scroll, lottie, video, dialogs, selection, Undo | as designed | the page is checked by tests for what it must not do (no inline script, no `innerHTML`) and by one headless run in Chromium (sign-in, grid, details, retag, delete and undo, no CSP violation); other engines and a phone were not tried |
| 14 | Does `libvpx` decode the archived video stickers for thumbnails (Debian ffmpeg)? | a first-frame thumbnail with alpha | the thumbnail answers 404 and the tile shows a plain `▶` mark (the video still plays in the detail view) |
