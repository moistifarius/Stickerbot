"""Pick the liveliest stretch of a video, and (optionally) a stretch that loops cleanly.

One ffmpeg pass decodes at most the first 60 s, drops to 8 frames per second and shrinks every frame to
32x32 grey, written raw to a pipe (1024 bytes a frame, 480 frames at most). Pure-Python code measures how
much each frame differs from the one before ("motion energy") and slides a window over those numbers.
No Pillow, no numpy. Everything that scores is a pure function of the frames (tested without ffmpeg);
`analyse()` / `find_loop()` are the async ffmpeg runners.

Ported from the research prototype; the thresholds are its measured ones.
"""
from __future__ import annotations

import asyncio
import logging
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("stickerbot")

ANALYSE_SECONDS = 60.0   # never look past this point of the input (hard cap, whatever the setting says)
ANALYSE_FPS = 8.0
SIDE = 32                # analysis frame is SIDE x SIDE grey
STATIC_FLOOR = 0.25      # mean grey-level change per step below which a window counts as "nothing moves"
CUT_ABS = 25.0           # a step this large (0..255) ...
CUT_RATIO = 5.0          # ... and this many times its neighbourhood is a scene cut, not motion
CUT_PENALTY = 0.25       # score multiplier for a window with a cut inside it
START_BIAS = 0.60        # start at 0 unless a later window has more than 1/0.6 = 1.67x the motion of the opening
PLATEAU = 0.97           # windows this close to the best count as equally good
LOOP_FPS = 30.0          # the loop search looks at every frame a 30 fps sticker would have
LOOP_NOISE = 1.0         # two frames whose worst block differs by less than this are the same picture
LOOP_STEP_SHARE = 0.5    # the wrap-around jump may be at most this share of an ordinary frame step
LOOP_MIN_SHARE = 0.6     # a loop may not be shorter than this share of the wanted length


class AnalysisError(Exception):
    pass


@dataclass
class Analysis:
    fps: float
    frames: list[bytes]             # SIDE*SIDE grey bytes each
    energy: list[float]             # energy[i] = movement between frame i and i+1
    cuts: list[int]                 # indexes into energy that are scene cuts

    @property
    def seconds(self) -> float:     # how much of the input was analysed
        return len(self.frames) / self.fps


@dataclass
class Loop:
    start: float     # seconds in the source
    length: float    # seconds
    frames: int      # the same length in 30 fps frames (cut with -frames:v: -t would be a frame off)
    cost: float      # how different the frame after the last one is from the first (worst block, 0..255)
    limit: float     # what was allowed: an ordinary frame-to-frame step inside the loop


# ------------------------------------------------------------------------- ffmpeg
def analyse_cmd(path: str | Path, max_seconds: float = ANALYSE_SECONDS, fps: float = ANALYSE_FPS,
                side: int = SIDE, seek: float = 0.0, dec: list[str] | None = None,
                canvas: tuple[int, int] | None = None) -> list[str]:
    """`dec`: input options for the decoder (media.decoder_args: libvpx-vp9 keeps alpha). `canvas` (w, h): given
    for a source that may be transparent, which is then composited on mid grey so the colour stored under the
    transparent pixels (encoders rewrite it) does not count as motion."""
    max_seconds = min(float(max_seconds), ANALYSE_SECONDS + 1.0 if seek else ANALYSE_SECONDS)
    tail = f"fps={fps},scale={side}:{side}:flags=area,format=gray"
    if canvas:
        w, h = canvas
        graph = ["-filter_complex",
                 f"color=c=0x808080:s={w}x{h}:r={fps},format=rgba[bg];[0:v:0]format=rgba[fg];"
                 f"[bg][fg]overlay=shortest=1:format=auto,{tail}[o]", "-map", "[o]"]
    else:
        graph = ["-map", "0:v:0", "-vf", tail]
    frames_cap = int(max_seconds * fps) + 2
    return [
        "ffmpeg", "-v", "error", "-nostdin",
        *(["-ss", f"{seek:.3f}"] if seek > 0 else []),
        "-t", f"{max_seconds}", *(dec or []), "-i", str(path),   # -t BEFORE -i: stop reading the input there
        *graph, "-an", "-sn", "-dn", "-frames:v", str(frames_cap),
        "-f", "rawvideo", "-",
    ]


async def run_frames(cmd: list[str], side: int, timeout: float) -> list[bytes]:
    """Run ffmpeg, return its raw grey frames. The process is killed on timeout and on cancellation."""
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:   # timeout, cancellation (hook time limit), anything: never leave ffmpeg running
        if proc.returncode is None:
            proc.kill()
        await asyncio.shield(proc.wait())
        raise
    if proc.returncode != 0:
        raise AnalysisError(f"ffmpeg failed: {err.decode(errors='replace')[-200:]}")
    n = side * side
    return [out[i:i + n] for i in range(0, len(out) - n + 1, n)]


# ------------------------------------------------------------------------- pure scoring
def _mad(a: bytes, b: bytes) -> float:
    """Mean absolute difference of two frames, 0..255."""
    return sum(map(abs, map(int.__sub__, a, b))) / len(a)


def _motion(a: bytes, b: bytes) -> float:
    """Like _mad, but the average brightness change is taken out first, so exposure drift, flashes and
    fades count for much less than things that actually move."""
    d = list(map(int.__sub__, a, b))
    m = sum(d) / len(d)
    return sum(abs(x - m) for x in d) / len(d)


def score_frames(frames: list[bytes], fps: float = ANALYSE_FPS) -> Analysis:
    energy = [_motion(frames[i], frames[i + 1]) for i in range(len(frames) - 1)]
    cuts = []
    for i, e in enumerate(energy):
        if e < CUT_ABS:
            continue
        around = energy[max(0, i - 3):i] + energy[i + 1:i + 4]
        if not around or e > CUT_RATIO * max(statistics.median(around), 1.0):
            cuts.append(i)
    return Analysis(fps, frames, energy, cuts)


def pick_window_from(an: Analysis, want: float = 2.95) -> tuple[float, str]:
    """(start_seconds, reason). 0.0 means "start at the beginning"."""
    steps = math.ceil(want * an.fps - 1e-9)      # energy samples a window covers (never fewer than `want` seconds)
    last_start = len(an.frames) - 1 - steps    # last start with a full window inside the analysed part
    if last_start <= 0:
        return 0.0, "clip is not longer than the window"
    cut_set = set(an.cuts)
    energy = list(an.energy)
    for i in an.cuts:                          # a cut is a jump, not movement: do not reward it
        around = [energy[j] for j in range(max(0, i - 3), min(len(energy), i + 4)) if j not in cut_set]
        energy[i] = statistics.median(around) if around else 0.0
    prefix = [0.0]
    for e in energy:
        prefix.append(prefix[-1] + e)
    cut_prefix = [0]
    for i in range(len(energy)):
        cut_prefix.append(cut_prefix[-1] + (i in cut_set))
    scores = []
    for s in range(last_start + 1):
        sc = prefix[s + steps] - prefix[s]
        if cut_prefix[s + steps] - cut_prefix[s]:
            sc *= CUT_PENALTY
        scores.append(sc)
    best = max(scores)
    if best <= STATIC_FLOOR * steps:
        return 0.0, "nothing moves anywhere"
    if scores[0] >= START_BIAS * best:
        return 0.0, f"the opening has {scores[0] / best:.0%} of the motion of the liveliest stretch"
    i = scores.index(best)
    lo = hi = i
    while lo > 0 and scores[lo - 1] >= PLATEAU * best:
        lo -= 1
    while hi < len(scores) - 1 and scores[hi + 1] >= PLATEAU * best:
        hi += 1
    start = (lo + hi) / 2 / an.fps
    return round(start, 3), f"most motion at {lo / an.fps:.2f}-{hi / an.fps:.2f} s (score {best:.1f}, {scores[0]:.1f} at 0)"


def _block_cost(a: bytes, b: bytes, side: int = SIDE, grid: int = 4) -> float:
    """Worst block of the absolute difference (mean within a side/grid square block)."""
    d = list(map(abs, map(int.__sub__, a, b)))
    bs = side // grid
    worst = 0
    for by in range(grid):
        for bx in range(grid):
            s = 0
            for y in range(by * bs, (by + 1) * bs):
                row = y * side + bx * bs
                s += sum(d[row:row + bs])
            if s > worst:
                worst = s
    return worst / (bs * bs)


def loop_from_frames(frames: list[bytes], seek: float, start: float, want: float = 2.95,
                     search: float = 0.35) -> Loop | None:
    """`frames`: 30 fps frames beginning at `seek` seconds. A stretch [s, e) is a clean loop when frame e looks
    like frame s to within HALF an ordinary frame-to-frame step of that stretch (worst 8x8 block of the 32x32
    frames): the wrap-around is then a smaller change than any other frame change in the sticker. The longest
    clean loop wins (the best-matching one among those within 0.1 s of the longest); nothing shorter than
    LOOP_MIN_SHARE * want is considered."""
    f = LOOP_FPS
    if len(frames) < 3:
        return None
    steps = [_block_cost(frames[i], frames[i + 1]) for i in range(len(frames) - 1)]
    max_len, min_len = int(want * f), int(want * LOOP_MIN_SHARE * f)
    slack = 3                                           # frames: 0.1 s
    cands: list[tuple[float, int, int, float]] = []     # (cost, length, start frame, limit)
    longest = 0
    for s in range(0, min(len(frames) - 1, round((start - seek + search) * f)) + 1):
        first = None
        for length in range(max_len, max(min_len, longest - slack) - 1, -1):
            e = s + length
            if e >= len(frames):
                continue
            if first is not None and length < first - slack:
                break
            limit = max(LOOP_NOISE, LOOP_STEP_SHARE * statistics.median(steps[s:e]))
            if _mad(frames[s], frames[e]) > limit:      # cheap test first: the mean never exceeds the worst block
                continue
            cost = _block_cost(frames[s], frames[e])
            if cost <= limit:
                cands.append((cost, length, s, limit))
                first = first or length
                longest = max(longest, length)
    cands = [c for c in cands if c[1] >= longest - slack]
    if not cands:
        return None
    cost, length, s, limit = min(cands, key=lambda c: (c[0], -c[1]))
    return Loop(round(seek + s / f, 4), round(length / f, 4), length, round(cost, 2), round(limit, 2))


# ------------------------------------------------------------------------- runners
async def analyse(path: str | Path, *, max_seconds: float = ANALYSE_SECONDS, timeout: float = 25.0,
                  dec: list[str] | None = None, canvas: tuple[int, int] | None = None) -> Analysis:
    frames = await run_frames(analyse_cmd(path, max_seconds, ANALYSE_FPS, SIDE, 0.0, dec, canvas), SIDE, timeout)
    if len(frames) < 2:
        raise AnalysisError("no frames decoded")
    return await asyncio.to_thread(score_frames, frames, ANALYSE_FPS)


async def find_loop(path: str | Path, start: float, want: float = 2.95, search: float = 0.35, *,
                    timeout: float = 15.0, dec: list[str] | None = None,
                    canvas: tuple[int, int] | None = None) -> Loop | None:
    seek = int(max(0.0, start - search) * LOOP_FPS) / LOOP_FPS   # on the 30 fps grid
    frames = await run_frames(
        analyse_cmd(path, want + (start - seek) + search, LOOP_FPS, SIDE, seek, dec, canvas), SIDE, timeout)
    return await asyncio.to_thread(loop_from_frames, frames, seek, start, want, search)
