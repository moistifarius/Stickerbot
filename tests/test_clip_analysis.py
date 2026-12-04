"""clip_analysis: scoring on synthetic frames (no ffmpeg), then on real ffmpeg-made clips."""
import asyncio
import functools
import random
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from stickerbot import clip_analysis as ca
from stickerbot import media

from helpers import run

N = ca.SIDE * ca.SIDE


# --------------------------------------------------------------------------- synthetic frames
def still(seed=1) -> bytes:
    rng = random.Random(seed)
    return bytes(rng.randrange(90, 110) for _ in range(N))


def noise_frame(seed) -> bytes:
    rng = random.Random(seed)
    return bytes(rng.randrange(0, 256) for _ in range(N))


def with_box(base: bytes, x: int) -> bytes:
    """A bright 8x8 box at column x (wraps) on a copy of `base`."""
    b = bytearray(base)
    for y in range(12, 20):
        for dx in range(8):
            b[y * ca.SIDE + (x + dx) % ca.SIDE] = 250
    return bytes(b)


def timeline(seconds: float, bursts=(), fps=ca.ANALYSE_FPS, noise=True, base=None, t0=0.0) -> list[bytes]:
    """still frames with a box sweeping during each (t0, t1) burst (times relative to t0)."""
    base = base or still()
    out = []
    for i in range(int(seconds * fps) + 1):
        t = i / fps
        f = base
        for a, b in bursts:
            if a <= t < b:
                f = with_box(base, int(ca.SIDE * (t - a) / (b - a)))
        if noise:   # sensor-like noise that must not count as motion
            r = random.Random(i)
            f = bytes(min(255, max(0, v + (r.choice((-1, 1)) if r.random() < 0.06 else 0))) for v in f)
        out.append(f)
    return out


def pick(frames, want=2.95):
    return ca.pick_window_from(ca.score_frames(frames), want)


def test_burst_in_the_middle_is_found_and_centred():
    start, why = pick(timeline(15, [(6, 9)]))
    assert 5.6 <= start <= 6.4 and "most motion" in why


def test_a_still_clip_starts_at_zero():
    assert pick(timeline(12)) == (0.0, "nothing moves anywhere")


def test_a_clip_shorter_than_the_window_starts_at_zero():
    assert pick(timeline(2.0, [(0.2, 1.5)]))[0] == 0.0


def test_a_busy_opening_is_kept():
    start, why = pick(timeline(15, [(0, 4), (6, 9)]))      # the opening is as lively as anything later
    assert start == 0.0 and "opening" in why


def test_one_second_of_motion_ends_up_inside_the_window():
    start, _ = pick(timeline(15, [(6, 7)]))
    assert 4.0 <= start <= 6.1


def test_a_lone_scene_cut_is_not_mistaken_for_motion():
    a, b = still(1), noise_frame(9)
    frames = [a] * 40 + [b] * 60                                  # one hard cut at frame 40, then static
    an = ca.score_frames(frames)
    assert an.cuts == [39]
    assert pick(frames) == (0.0, "nothing moves anywhere")


def test_a_cut_inside_the_better_window_is_penalised():
    # a 3 s sweep with a hard cut halfway (3-6 s, cut at 4.5), then an uncut 2 s sweep at 10-12 s
    a = timeline(4.5, [(3, 4.5)])
    b = timeline(8.0, [(0, 1.5), (5.5, 7.5)], base=noise_frame(5))
    frames = a[:-1] + b
    an = ca.score_frames(frames)
    assert an.cuts                                            # the cut is seen
    start, _ = ca.pick_window_from(an)
    assert 8.8 <= start <= 10.5       # the clean 2 s sweep beats the 3 s sweep that has a cut inside



def test_the_cut_penalty_is_what_decides_that_case(monkeypatch):
    monkeypatch.setattr(ca, "CUT_PENALTY", 1.0)
    a = timeline(4.5, [(3, 4.5)])
    b = timeline(8.0, [(0, 1.5), (5.5, 7.5)], base=noise_frame(5))
    start, _ = ca.pick_window_from(ca.score_frames(a[:-1] + b))
    assert 2.5 <= start <= 4.2        # without the penalty the sweep with the cut inside wins

def test_brightness_wobble_alone_does_not_win():
    base = still()
    wobble = [bytes(min(255, max(0, v + (12 if i % 2 else -12))) for v in base) for i in range(60)]
    box = timeline(10, [(5, 8)])
    start, _ = pick(wobble + box[1:])
    assert 11.8 <= start <= 13.0      # the box (12.5-15.5 in the joined timeline), not the wobble before it


def test_window_never_runs_past_the_analysed_frames():
    frames = timeline(20, [(17, 20)])
    start, _ = pick(frames)
    assert start + 2.95 <= len(frames) / ca.ANALYSE_FPS


# --------------------------------------------------------------------------- loops (synthetic, 30 fps)
def looping_frames(period: int, n: int, seed=3) -> list[bytes]:
    base = still(seed)
    return [with_box(base, (i % period) * (ca.SIDE // period)) for i in range(n)]


def test_a_periodic_sticker_gives_a_loop_of_whole_periods():
    loop = ca.loop_from_frames(looping_frames(24, 120), seek=0.0, start=0.3)
    assert loop is not None and loop.frames % 24 == 0 and 2.0 <= loop.length <= 2.95
    assert loop.cost <= loop.limit and loop.frames == round(loop.length * 30)


def test_a_sweep_that_never_repeats_gives_no_loop():
    base = still(4)
    frames = [with_box(base, int(i * 0.2)) for i in range(120)]       # drifts, never returns
    assert ca.loop_from_frames(frames, 0.0, 0.3) is None


def test_too_few_frames_give_no_loop():
    assert ca.loop_from_frames([still()], 0.0, 0.0) is None


# --------------------------------------------------------------------------- command lines
def test_the_analysis_is_capped_at_sixty_seconds_whatever_is_asked():
    cmd = ca.analyse_cmd("x.mp4", max_seconds=600)
    assert cmd[cmd.index("-t") + 1] == "60.0" and cmd.index("-t") < cmd.index("-i")
    assert int(cmd[cmd.index("-frames:v") + 1]) <= 482
    assert "fps=8.0" in " ".join(cmd) and "scale=32:32" in " ".join(cmd)


def test_vp9_source_is_decoded_with_libvpx_and_composited_on_grey():
    cmd = ca.analyse_cmd("x.webm", dec=["-c:v", "libvpx-vp9"], canvas=(63, 63))
    assert cmd.index("libvpx-vp9") < cmd.index("-i")
    assert "overlay" in " ".join(cmd) and "0x808080" in " ".join(cmd)


# --------------------------------------------------------------------------- the runner
def test_a_slow_process_is_killed_at_the_timeout():
    async def go():
        t0 = time.perf_counter()
        with pytest.raises(asyncio.TimeoutError):
            await ca.run_frames(["sleep", "30"], ca.SIDE, timeout=0.3)
        assert time.perf_counter() - t0 < 3
    run(go())


def test_cancellation_kills_the_process():
    async def go():
        task = asyncio.ensure_future(ca.run_frames(["sleep", "30"], ca.SIDE, timeout=30))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(go())


def test_a_failing_ffmpeg_is_an_analysis_error(tmp_path):
    bad = tmp_path / "x.mp4"
    bad.write_bytes(b"not a video")
    with pytest.raises(ca.AnalysisError):
        run(ca.analyse(bad))


# --------------------------------------------------------------------------- real clips
def ff(args: list[str]) -> None:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=300)


X264 = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-an"]


@functools.lru_cache(maxsize=None)
def make_burst(dur: float, bursts: tuple, size="320x240", fmt="mp4") -> bytes:
    """A still test card with sensor-like noise; a white box sweeps across during each (t0, t1)."""
    w, h = map(int, size.split("x"))
    xexpr = "+".join(f"between(t,{a},{b})*({w}*(t-{a})/({b}-{a}))" for a, b in bursts)
    moving = "+".join(f"between(t,{a},{b})" for a, b in bursts)
    fc = (f"color=c=0x203040:s={size}:r=25:d={dur}[bg];color=c=white:s={h // 4}x{h // 4}:r=25:d={dur}[box];"
          f"[bg][box]overlay=x='if({moving},{xexpr}-{h // 8},-{h})':y='{h // 3}+{h // 6}*sin(8*t)',noise=alls=6:allf=t")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / f"o.{fmt}"
        extra = X264 if fmt == "mp4" else []
        fc += ",fps=12,scale=160:-1" if fmt == "gif" else ""
        ff(["-filter_complex", fc, "-t", str(dur), *extra, str(p)])
        return p.read_bytes()


def analyse_bytes(data: bytes, suffix=".mp4", **kw):
    async def go():
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / f"in{suffix}"
            p.write_bytes(data)
            an = await ca.analyse(p, **kw)
            return an, ca.pick_window_from(an)
    return run(go())


def test_real_clip_with_a_burst_at_6_to_9_seconds():
    an, (start, _) = analyse_bytes(make_burst(15, ((6, 9),)))
    assert 5.6 <= start <= 6.4 and 14 <= an.seconds <= 16


def test_real_gif_burst():
    _, (start, _) = analyse_bytes(make_burst(15, ((6, 9),), fmt="gif"), ".gif")
    assert 5.4 <= start <= 6.4


def test_real_still_clip_starts_at_zero():
    _, (start, why) = analyse_bytes(make_burst(12, ((100, 101),)))     # a burst that never happens
    assert start == 0.0


def test_only_the_first_sixty_seconds_are_looked_at():
    an, (start, _) = analyse_bytes(make_burst(90, ((20, 21), (70, 73)), size="160x120"))
    assert an.seconds <= 60.5
    assert 18.4 <= start <= 19.6      # the 1 s burst at 20 s, centred; the better burst at 70 s is never seen


def test_alpha_webm_is_composited_so_a_transparent_background_is_quiet():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.webm"
        # a white box sweeping during 5-8 s on a fully transparent canvas, with rewritten colour underneath
        fc = ("color=c=black:s=160x160:r=25:d=12,format=rgba,noise=alls=40:allf=t[bg];color=c=white:s=40x40:r=25:d=12,format=rgba[box];"
              "[bg][box]overlay=x='if(between(t,5,8),160*(t-5)/3-20,-60)':y=60,"
              "geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='if(gt(r(X,Y),200),255,0)'")
        ff(["-filter_complex", fc, "-t", "12", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "0", "-crf", "30", str(p)])

        async def go():
            dec = await media.decoder_args(p)
            assert dec == ["-c:v", "libvpx-vp9"]
            an = await ca.analyse(p, dec=dec, canvas=(160, 160))
            raw = await ca.analyse(p, dec=dec)          # without compositing: the colour hidden under alpha counts
            return ca.pick_window_from(an), sum(an.energy[:32]), sum(raw.energy[:32])
        (start, _), quiet, noisy = run(go())
    assert 4.8 <= start <= 5.8
    assert quiet < 1.0 < noisy      # summed energy of the first 4 s: composited is silent, raw is not


def test_real_loop_found_for_a_circling_box_and_none_for_a_sweep():
    fc = ("color=c=0x203040:s=320x320:r=30:d=11[bg];color=c=white:s=60x60:r=30:d=11[box];"
          "[bg][box]overlay=x='if(gte(t,3),130+100*cos(PI*(t-3)),230)':y='if(gte(t,3),130+100*sin(PI*(t-3)),130)',"
          "noise=alls=6:allf=t")
    with tempfile.TemporaryDirectory() as td:
        circ, sweep = Path(td) / "c.mp4", Path(td) / "s.mp4"
        ff(["-filter_complex", fc, "-t", "11", *X264, str(circ)])
        sweep.write_bytes(make_burst(15, ((6, 9),)))
        got = run(ca.find_loop(circ, 6.0))          # one turn every 2.0 s
        none = run(ca.find_loop(sweep, 6.0))
    assert got is not None and 1.9 <= got.length <= 2.1
    assert none is None
