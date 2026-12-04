# clip: the best 3 seconds of a video

Telegram video stickers last at most 3 seconds. Before, the bot always took the first 3 seconds of a video or
GIF (or sped it up). Now it looks at the video and takes the liveliest 3 seconds. Code:
`stickerbot/features/clip.py` (hook and command) and `stickerbot/clip_analysis.py` (the maths).

## What the user sees

* Send the bot (in a DM, trusted users) or `/steal` a video or GIF: the sticker starts where the most happens.
  Nothing is said about it; the sticker just is better.
* `/clip 4.5` as a reply to a video or GIF (trusted users): make the sticker start at 4.5 seconds. Accepted forms:
  `4.5`, `4,5`, `4.5s`, `1:05` or `1:05.5` (minutes:seconds). Plain `/clip` lets the bot pick.
  The bot reacts with 👀 and sends the finished sticker back, like `/steal`.
* `/clip 4.5` in the caption of a video you DM to the bot works as well (trusted users only, DM only; a caption in
  a message somebody else wrote and you `/steal` is ignored on purpose).
* If the start is past the end of the video the user is told "That video is only X s long" and nothing is added.
* Usage and refusal texts stay in a DM; in a group they go to the user's DM or delete themselves after 60 s.
* `/clip` on something that is already in the packs says so; remove it first (`/undo` or `/remove`) and run `/clip`
  again. If the removal could not be carried out yet (it was the last sticker of its pack), `/clip` just puts the old
  sticker back unchanged.
* Members and strangers: `/clip` does nothing for them and is not in their `/help`.

## The rules

1. **Short clips are used whole.** A clip up to about 4.4 s is sped up by at most 1.5x so all of it fits in 2.95 s;
   a longer clip is cut at 2.95 s, never sped up more. (`media.SPEEDUP_LIMIT`, trunk commit.) Clips this short are not
   analysed. Because the converter works on "what is left after the start", a picked start that leaves 4.4 s or less
   also gets a mild speed-up of that remainder.
2. **Longer clips are analysed:** one ffmpeg pass decodes at most the first 60 s at 8 frames per second, 32x32 grey.
   Pure Python measures how much each frame differs from the last (the average brightness change is removed first, so
   fades and flashes count little; scene cuts are not rewarded and a window with a cut inside is penalised), slides a
   2.95 s window over it and takes the window with the most motion. If the opening is at least 60 % as lively as the
   best window, or nothing moves at all, the start stays 0. Equally good windows: the middle one.
3. **Limits:** only the first 60 s count (`CLIP_ANALYSE_SECONDS`, never above 60), the analysis has a time limit
   (`CLIP_TIMEOUT`), and ffmpeg is killed when it is over or the job is cancelled.
4. **Failure is quiet:** if the analysis fails, times out or the file cannot be read, the start is 0 and the sticker is
   added as before. The decision is kept in `ctx.notes["clip"]` (`mode` is `auto`, `explicit`, `whole` or `fallback`)
   and logged.
5. **Transparent WebM:** a VP9 source is decoded with `-c:v libvpx-vp9` before `-i` (ffmpeg's built-in vp9 decoder
   drops the alpha plane), and for analysis the picture is composited on mid grey so colour hidden under transparent
   pixels does not look like motion.
6. **Silent loops (optional, `CLIP_LOOPS=1`):** after the window is chosen, a second short pass (30 fps) looks within
   0.35 s of it for a stretch whose last frame matches its first to within half an ordinary frame step. If there is
   one (at least 60 % of 2.95 s long), the clip is cut to exactly that many frames, so it repeats without a jump. No
   message is sent. Not used for transparent sources. Off by default because it re-encodes the clip once more.

## Settings

See `docs/env/clip.env`: `CLIP_SMART`, `CLIP_LOOPS`, `CLIP_TIMEOUT`, `CLIP_ANALYSE_SECONDS`. Disable the whole
feature with `FEATURES_DISABLED=clip`.

## Cost

Measured by the prototype on this kind of host: 60 s of 720p takes 0.4-0.6 s of ffmpeg, scoring a few milliseconds
(run in a thread). No numpy or new package is needed.

## Needs from the integrator

* Nothing new in the Dockerfile or requirements (ffmpeg with libvpx is already there; `media.decoder_args` checks for
  the libvpx-vp9 decoder and does without it).
* `docs/features/README.md`: change the `clip` row from planned to done.
* Trunk change (separate commit): `media.SPEEDUP_LIMIT` 3.0 to 1.5 and `media.decoder_args()` used by `to_video`.
  Anything else that wants the old 3x speed-up must say so.

## Tests

`tests/test_clip_analysis.py` (scoring on synthetic frames, command lines, runner timeout and cancellation, real
ffmpeg clips: burst, GIF, still, 90 s clip, alpha WebM, loops), `tests/test_clip.py` (through the dispatcher: auto
pick, short clips, `/clip` in all its forms, roles, abuse, fallbacks, loops, end to end with the real converter),
`tests/test_clip_media.py` (speed-up versus cut, alpha).
