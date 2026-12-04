"""comfy.py against the fake server, no bot."""
import random

import aiohttp
import pytest

from stickerbot.features.cutout import comfy
from stickerbot.features.cutout.comfy import Comfy, Ticket, Uncut
from support_cutout import FakeComfy, subject_png
from helpers import run
from PIL import Image
import io


def png():
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "blue").save(buf, "PNG")
    return buf.getvalue()


async def with_server(mode, fn, url=None):
    fake = await FakeComfy(mode).start()
    async with aiohttp.ClientSession() as s:
        c = Comfy(lambda: s, None, url or fake.url)
        try:
            return await fn(fake, c)
        finally:
            await fake.stop()


def test_ticket_state_roundtrip_and_rejects_bad_state():
    t = Ticket.new(random.Random(1))
    assert Ticket.from_state(t.as_state()).id == t.id
    assert Ticket.from_state({"id": "nope", "files": []}) is None
    assert Ticket.from_state("x") is None
    t2 = Ticket.from_state({"id": t.id, "files": ["ok.png", "../x", "a/b"]})
    assert t2.files == ["ok.png"]


def test_workflow_has_the_invert_node_and_core_nodes_only():
    wf = comfy.build_workflow("a.png [temp]", "m.safetensors")
    assert {n["class_type"] for n in wf.values()} == {"LoadImage", "LoadBackgroundRemovalModel", "RemoveBackground",
                                                       "InvertMask", "JoinImageWithAlpha", "PreviewImage"}


def test_cut_ok_then_cleanup_scrubs_everything():
    async def go(fake, c):
        t = Ticket.new(random.Random(2))
        opened = []
        out = await c.cut(png(), t, budget=5, opened=lambda: opened.append(1))
        assert out.startswith(b"\x89PNG") and opened == [1] and len(t.files) == 2
        assert await c.cleanup(t)
        assert t.id not in fake.history
        assert all(fake.files[n] == comfy.BLANK_PNG for n in t.files)
        forbidden = {"/free"}
        assert not forbidden & set(fake.paths())
        assert not [m for m, _ in fake.requests if m == "DELETE"]
    run(with_server("ok", go))


def test_busy_server_is_never_uploaded_to():
    async def go(fake, c):
        with pytest.raises(Uncut) as e:
            await c.cut(png(), Ticket.new(random.Random(3)), budget=5, opened=lambda: None)
        assert e.value.reason == "busy" and "/upload/image" not in fake.paths()
    run(with_server("busy", go))


@pytest.mark.parametrize("mode,reason", [("prompt_error", "model"), ("job_error", "failed"), ("http500", "failed"),
                                         ("no_output", "failed"), ("bad_name", "failed")])
def test_failures_map_to_reasons(mode, reason):
    async def go(fake, c):
        with pytest.raises(Uncut) as e:
            await c.cut(png(), Ticket.new(random.Random(4)), budget=5, opened=lambda: None)
        assert e.value.reason == reason
        if mode == "bad_name":
            assert "/view" not in fake.paths()          # a name that is not ours/not safe is never fetched
    run(with_server(mode, go))


def test_slow_job_times_out_cancels_only_its_own_prompt(monkeypatch):
    monkeypatch.setattr(comfy, "POLL", 0.05)

    async def go(fake, c):
        t = Ticket.new(random.Random(5))
        with pytest.raises(Uncut) as e:
            await c.cut(png(), t, budget=0.3, opened=lambda: None)
        assert e.value.reason == "timeout"
        assert fake.last_body in ({"delete": [t.id]}, {"prompt_id": t.id})
    run(with_server("slow", go))


def test_unreachable_server_is_down():
    async def go(fake, c):
        c2 = Comfy(c.http, None, "http://127.0.0.1:9")
        with pytest.raises(Uncut) as e:
            await c2.cut(png(), Ticket.new(random.Random(6)), budget=5, opened=lambda: None)
        assert e.value.reason == "down"
        assert await c2.cleanup(Ticket.new(random.Random(7)), budget=2) is False
    run(with_server("ok", go))


def test_model_probe():
    async def go(fake, c):
        assert await c.model_listed() is True
        c.model = "other.safetensors"
        assert await c.model_listed() is False
    run(with_server("ok", go))
    run(with_server("model_missing", lambda f, c: _false(c)))


async def _false(c):
    assert await c.model_listed() is False



def test_result_sent_in_pieces_is_read_completely():
    """Regression: the first live run lost the tail of every picture larger than a test image,
    because only the bytes that had arrived so far were read."""
    async def go(fake, c):
        t = Ticket.new(random.Random(3))
        out = await c.cut(png(), t, budget=10, opened=lambda: None)
        assert out == fake.files[t.files[-1]] and out.startswith(b"\x89PNG")
        Image.open(io.BytesIO(out)).load()          # a truncated PNG fails here
    run(with_server("chunked", go))
