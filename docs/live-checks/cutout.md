# Live checks: cutout

Everything here was tested only against a fake ComfyUI. Facts that need a real one, and what the bot does
in both outcomes:

| Check | If it holds | If it does not (fallback) |
|---|---|---|
| The core nodes `LoadBackgroundRemovalModel` / `RemoveBackground` exist and the model is listed (look for "cutout: ready" in the start-up log and `/status`) | cuts work | start-up says "model missing"; the first photo gets `uncut:model`, is added uncut, owner alert after the hold |
| `/upload/image` with `type=temp` and a `PreviewImage` result in the temp folder behave like the fake | cut-outs arrive | `uncut:failed`, photo added uncut, `/steal cut` refuses with "Not added" |
| Result alpha is a proper subject mask (InvertMask correct for the node version) | sticker is the subject | an inverted mask keeps almost nothing or almost everything: `uncut:mask`; a wrong-but-plausible mask would be wrong. Check one cut by eye after install |
| Scrub: the overwritten temp file is 1x1 and the history entry gone | no pictures left on the server | files remain until ComfyUI restarts (privacy note) |
| A cut within `BG_REMOVE_TIMEOUT` on the GPU, including a cold model load | cut | `uncut:timeout`, uncut add; raise the timeout |
| Telegram: a PNG with alpha is accepted as a static sticker | transparent sticker | the add fails like any bad media; set CUTOUT_AUTO=0 |
| `/steal raw` and `/steal cut` as new stickers (job key `#cut=0` / `#cut=1`) | variant added beside the plain one | none needed |
