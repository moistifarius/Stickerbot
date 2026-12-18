# Cutout: background removal for photos

## What it does

A photo (or an image file without transparency) that becomes a sticker is first sent to a ComfyUI
instance, which removes the background. The sticker is the subject only, cropped with a small margin.

* A trusted user sends a photo to the bot in a DM: it is cut automatically (when `CUTOUT_AUTO=1`).
* `/steal` as a reply to a photo does the same, in the group or in a DM.
* `/steal raw` adds the photo as it is, never contacting ComfyUI. It is a separate sticker from a cut one.
* `/steal cut` cuts, also when `CUTOUT_AUTO=0`, also during a hold, and also an image that has transparency
  (flattened on white first). If no cut can be made, nothing is added and the sender is told why
  (in a DM, else a silent reply that deletes itself).
* In a DM, a caption that starts with the word `raw` or `cut` does the same as the `/steal` forms; the word
  is removed from the caption.
* GIFs and videos are cut the same way (`raw` keeps the background): the 3 s window that becomes the sticker is
  sent at 10 fps, so up to 30 frames go through the model. That takes about 60-90 s on an older GPU, and other adds
  wait behind it. If no clear subject is found, or anything fails, the clip is added uncut.
* Stickers are never cut. `/steal raw` / `/steal cut` on them is refused.

When ComfyUI is not set, down, busy, too slow, fails, or returns a useless mask (almost nothing or almost
everything kept), the photo is added uncut. If that was because of the server side, the sender gets one DM:
"Added without background removal: <reason>. Reply /steal cut to the picture to try again."
Nothing is ever posted in the group.

## What it needs

A ComfyUI with the core nodes `LoadBackgroundRemovalModel` and `RemoveBackground` and the model file
`birefnet.safetensors` in its `models/background_removal/` folder. No custom node. Reachable from the bot
container without authentication on a private network. The bot adds no dependency (aiohttp and Pillow are
already used).

## Settings

See `docs/env/cutout.env`: `COMFYUI_URL` (empty = off), `CUTOUT_AUTO`, `CUTOUT_MODEL`, `BG_REMOVE_TIMEOUT`.
A bad value stops the bot at start-up naming the variable. The feature can be switched off with
`FEATURES_DISABLED=cutout`.

## When a photo is not cut

`unset` (no URL), `manual` (`CUTOUT_AUTO=0`), `alpha` (already transparent), `big` (over 64 megapixels),
`hold` (3 real failures in a row pause automatic cuts for 5 minutes), `busy` (ComfyUI's queue was not
empty: nothing is uploaded), `down`, `timeout`, `failed`, `model` (model not listed), `mask` (no clear
subject). The reason is recorded in `ctx.notes["cutout"]` during the add and counted per reason since start-up (shown in `/status`).

Three failures in a row (or one missing model) alert the owner and hold automatic cuts for 5 minutes.
"Busy" never alerts. "Unreachable" alerts only after 30 minutes of it.

## Privacy

The upload is a copy of at most 1024 px as a plain PNG with no EXIF or colour profile. After every cut (also
on failure and when the bot stops) the client overwrites its temp files on ComfyUI with a 1x1 image and deletes
its history entry; ComfyUI has no delete endpoint, so the overwritten file names remain until ComfyUI
restarts. A cut interrupted by a crash is cleaned up when the job runs again. The client never calls
`/free`, never interrupts without its own prompt id, never reads a file name it did not create or that
ComfyUI returned outside its temp folder.

## The workflow

LoadImage -> LoadBackgroundRemovalModel + RemoveBackground -> InvertMask -> JoinImageWithAlpha ->
PreviewImage (temp folder). The InvertMask node is required: RemoveBackground returns a foreground mask.
Only one request of ours is ever in ComfyUI's queue, and a cut holds the bot's single worker for at most the
time budget. The cut also runs under a hard deadline of the hook limit minus 15 s, enforced inside the hook, so the
hook layer's own (fail-open) timeout never fires: a stall ends as `uncut:timeout` (refused with `/steal cut`).

## Somebody was missed
`/steal right`, `/steal left` or `/steal all` on a photo looks again for people the cutout dropped: the model also gets
that half (or both halves and the middle) as a picture of its own, and everything it finds is merged into one cutout.
It takes about 3 seconds more per part. Only on request, because on ordinary photos it would also keep furniture.
