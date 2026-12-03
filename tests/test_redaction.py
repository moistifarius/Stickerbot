import io
import logging

from stickerbot import redact
from stickerbot.bot import MemoryLogHandler
from helpers import TOKEN, H, run
from fakebot import bad

SHAPE = redact.TOKEN_RE


def test_token_shaped_text_is_masked_everywhere():
    assert redact.redact(f"GET https://api.telegram.org/bot{TOKEN}/getMe failed") == \
        "GET https://api.telegram.org/bot<token>/getMe failed"
    assert redact.redact("file/bot987654321:AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/x") == "file/bot<token>/x"
    assert redact.redact("nothing to hide: 12:34") == "nothing to hide: 12:34"


def test_no_log_line_contains_the_token_shape_even_in_tracebacks_and_replies(tmp_path, caplog):
    redact.install(TOKEN)
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(redact.RedactingFormatter("%(message)s"))
    mem = MemoryLogHandler()
    log = logging.getLogger("stickerbot")
    log.addHandler(handler)
    log.addHandler(mem)
    t = H(tmp_path)
    try:
        async def go():
            await t.h.start()
            log.warning("plain %s", TOKEN)
            log.warning(f"fstring {TOKEN}")
            try:
                raise RuntimeError(f"HTTP 401 for https://api.telegram.org/bot{TOKEN}/sendMessage")
            except RuntimeError:
                log.exception("call failed")
            # an error whose text carries the token must not reach /status or the user either
            t.fake.fail_next["add"] = [bad(f"weird {TOKEN}")]
            await t.send(t.msg(user=hp_owner(), **t.sticker("a")))
            await t.drain()
            await t.dm(hp_owner(), "/status")
            await t.dm(hp_owner(), "/logs 50")

        with caplog.at_level(logging.INFO, logger="stickerbot"):
            run(go())
    finally:
        log.removeHandler(handler)
        log.removeHandler(mem)
    assert not SHAPE.search(buf.getvalue()), buf.getvalue()
    assert not SHAPE.search("\n".join(mem.logs))
    assert not SHAPE.search(caplog.text) and TOKEN not in caplog.text
    assert not [m for m in t.fake.messages if SHAPE.search(m[1]) or TOKEN in m[1]]
    assert "<token>" in buf.getvalue() and "<token>" in caplog.text


def hp_owner():
    from helpers import OWNER
    return OWNER
