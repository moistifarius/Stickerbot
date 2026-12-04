# Live checks: clip

Facts that only a run against live Telegram (or real phone footage) can prove. Each has a safe fallback for both outcomes.

| # | Question | If yes | If no (what the code does now) |
|---|---|---|---|
| 1 | Does Telegram deliver a video's `file_unique_id` and a download of the original for videos up to the bot download limit (20 MB)? | the analysis sees the whole upload | a larger file cannot be downloaded: the job fails as before ("Couldn't add") and `/clip` reports the same; nothing about clip changes |
| 2 | Does the caption of a media message reach the bot with a `/clip 4.5` in it, and is it NOT treated as a command by anything else? | the caption form works | the caption form is simply ignored and the reply form `/clip 4.5` (always works: a text command) is the way; the sticker is still added from the automatic pick |
| 3 | Are real phone videos (vertical, HEVC, variable frame rate, a rotation tag) analysed and cut at the same place? | picked starts look right | the analysis falls back to start 0 on any ffmpeg error or timeout (`CLIP_TIMEOUT`); if picks look wrong for a kind of footage, set `CLIP_SMART=0` (explicit `/clip` still works) |
| 4 | Does the auto pick agree with what people consider "the good part" on a handful of real clips? | keep as is | thresholds are constants at the top of `stickerbot/clip_analysis.py` (`START_BIAS`, `PLATEAU`, `STATIC_FLOOR`); `CLIP_SMART=0` restores the old "always the beginning" |
| 5 | Is the re-encoded loop (CLIP_LOOPS=1) really seamless on the phone and within the size cap? | leave loops on | `CLIP_LOOPS=0` (the default); the window pick is unaffected |
| 6 | Is a transparent VP9 WebM given to the bot as a document/video kept transparent after conversion? | the alpha rule works end to end | the sticker is opaque black behind the subject: check that the Docker image's ffmpeg has the `libvpx-vp9` decoder (`ffmpeg -decoders`); without it `media.decoder_args` returns nothing and the built-in decoder drops alpha |
| 7 | Does `getFile` on a video give the same bytes each time (so a retried job re-analyses to the same start)? | deterministic picks | a changed file gives at worst another start; the added sticker is archived as converted, so dedup is by that |
