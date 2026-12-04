"""v2.1 live behaviour that must survive the v2.2 features."""
import threading

from helpers import OWNER, H, photo, png_bytes, run
from stickerbot import media


def test_image_conversion_runs_off_the_event_loop(tmp_path, monkeypatch):
    """Pillow work on a big photo blocked the loop for a third of a second; it belongs in a thread."""
    seen = []
    real = media.to_static

    def spy(data):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(data)

    monkeypatch.setattr(media, "to_static", spy)
    h = H(tmp_path)
    h.fake.files["PH1"] = png_bytes(size=(800, 600))

    async def go():
        await h.h.start()
        await h.send(h.msg(user=OWNER, chat=OWNER, **photo()))
        await h.drain()

    run(go())
    assert seen == [False]
    assert sum(len(s["stickers"]) for s in h.fake.sets.values()) == 1
