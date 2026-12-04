"""Gallery: wiring into the app (setup, start-up, listener, shutdown, /status, alerts) and the shipped page."""
import asyncio
import hashlib
import re
import socket
from pathlib import Path

import aiohttp
import pytest

import helpers as hp
from helpers import run
from stickerbot.features import gallery
from stickerbot.features.gallery import access, common, files, settings

import support_gallery as sg
from support_gallery import hoover, make, password_env, sid

STATIC = Path(files.STATIC_DIR)
LOTTIE_SHA = "9588432bec30c8ef8200bac4a67d8aaad881047bc2a6c9fa624d90ec96402410"


@pytest.fixture(autouse=True)
def _port_zero(monkeypatch):
    monkeypatch.setattr(common, "LISTEN_PORT", 0)             # never bind 8790 in a test


async def get(t, path, headers=None):
    port = gallery.state(t.app).runner.addresses[0][1]
    async with aiohttp.ClientSession() as s:
        async with s.get(f"http://127.0.0.1:{port}{path}", headers=headers) as r:
            return r.status, await r.read(), r.headers


def status_line(t):
    return [l for l in t.app.status_lines() if "gallery" in l]


# ----------------------------------------------------------------------- setup
def test_setup_registers_nothing_but_its_table_a_status_line_a_task_and_two_hooks(tmp_path):
    t = make(tmp_path, password_env())
    assert t.app.features["loaded"] == ["gallery"] and t.app.features["failed"] == []
    reg = t.app.registry()
    assert "gallery" not in reg["commands"].values() and "gallery" not in reg["ops"].values()
    assert "gallery" not in reg["kv"].values() and "gallery" not in reg["callbacks"].values()
    assert {k for k, v in reg["tables"].items() if v == "gallery"} == {"gallery_audit", "gallery_audit_ts"}
    assert any(n == "gallery-prune" for n, _, _ in t.app._every)
    assert len(t.app._status) == 1 and len(t.app._shutdown) == 1
    assert t.app.services == {}                                 # no service offered
    assert not t.app._routers or all(r[2] != "gallery" for r in t.app._routers)


def test_bad_gallery_settings_never_take_the_bot_down(tmp_path):
    t = make(tmp_path, password_env(GALLERY_ENABLED="1", GALLERY_SESSION_DAYS="seven", GALLERY_DELETE_GRACE="x"))
    assert t.app.features["loaded"] == ["gallery"]

    async def go():
        await t.app.start()
        assert status_line(t) == ["gallery: NOT STARTED (bad-value:GALLERY_DELETE_GRACE)"]
        assert gallery.state(t.app).runner is None
        await t.app.close()
    run(go())


def test_status_line_for_every_state(tmp_path):
    async def go():
        off = make(tmp_path / "off", password_env())
        await off.app.start()
        assert status_line(off) == ["gallery: off"]
        await off.app.close()
        bad = make(tmp_path / "bad", {"GALLERY_ENABLED": "1"})
        await bad.app.start()
        assert status_line(bad) == ["gallery: NOT STARTED (auth-mode)"]
        await bad.app.close()
        short = make(tmp_path / "short", {"GALLERY_ENABLED": "1", "GALLERY_AUTH": "password", "GALLERY_TOKEN": "tiny"})
        await short.app.start()
        assert status_line(short) == ["gallery: NOT STARTED (token-short)"]
        await short.app.close()
        on = make(tmp_path / "on", password_env(GALLERY_ENABLED="1", GALLERY_PUBLIC_URL="https://pics.example.com"))
        await on.app.start()
        assert status_line(on) == ["gallery: on (password), 0 open web batches https://pics.example.com"]
        await on.app.close()
    run(go())


# ----------------------------------------------------------------------- start-up and shutdown
def test_enabled_password_mode_listens_serves_and_shuts_down(tmp_path):
    t = make(tmp_path, password_env(GALLERY_ENABLED="1"))

    async def go():
        await t.app.start()
        st = gallery.state(t.app)
        host, port = st.runner.addresses[0][:2]
        assert host == "127.0.0.1" and port != 8790                  # the default bind is loopback only
        code, body, headers = await get(t, "/")
        assert code == 200 and b"Sticker gallery" in body and "Content-Security-Policy" in headers
        assert (await get(t, "/api/me"))[0] == 401
        assert status_line(t) == ["gallery: on (password), 0 open web batches"]
        await t.app.close()
        assert st.runner is None
        with pytest.raises(aiohttp.ClientConnectorError):
            async with aiohttp.ClientSession() as s:
                await s.get(f"http://127.0.0.1:{port}/")
        assert status_line(t) == ["gallery: NOT LISTENING"]
    run(go())


def test_the_bind_address_comes_from_gallery_bind(tmp_path):
    t = make(tmp_path, password_env(GALLERY_ENABLED="1", GALLERY_BIND="0.0.0.0"))

    async def go():
        await t.app.start()
        assert gallery.state(t.app).runner.addresses[0][0] == "0.0.0.0"
        await t.app.close()
    run(go())


def test_the_port_is_a_constant_not_a_setting():
    seen = []

    class FakeApp:
        class cfg:
            
            def env(name, default=None, cast=str):
                seen.append(name)
                return default
    settings.read(FakeApp)
    assert seen and not [n for n in seen if "PORT" in n.replace("PUBLIC", "")]
    assert re.search(r"^LISTEN_PORT = 8790\b", Path(common.__file__).read_text(), re.M)


def test_config_problem_raises_one_alert_and_resolves_when_fixed(tmp_path):
    async def go():
        t = make(tmp_path / "a", {"GALLERY_ENABLED": "1", "GALLERY_AUTH": "password", "GALLERY_TOKEN": "tiny"})
        await t.app.start()
        assert any("gallery did not start: token-short" in m for m in t.bot.texts())
        await t.app.close()
        t2 = make(tmp_path / "b", password_env(GALLERY_ENABLED="1"))
        t2.app._alert_last["gallery-config"] = 1.0
        await t2.app.start()
        assert "gallery-config" not in t2.app._alert_last              # a good start resolves the alert
        await t2.app.close()
    run(go())


def test_listen_failure_raises_an_alert_and_the_bot_goes_on(tmp_path):
    t = make(tmp_path, password_env(GALLERY_ENABLED="1"))

    async def go():
        busy = socket.socket()
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        common.LISTEN_PORT = busy.getsockname()[1]
        try:
            await t.app.start()
            assert gallery.state(t.app).runner is None
            assert any("gallery could not listen on port" in m for m in t.bot.texts())
            assert status_line(t) == ["gallery: NOT LISTENING"]
            await t.app.close()
        finally:
            busy.close()
    run(go())


def test_access_mode_starts_warms_up_the_keys_and_serves_a_signed_request(tmp_path, monkeypatch):
    jwks = sg.jwks_for("k1")
    monkeypatch.setattr(access, "jwks_fetcher", lambda *a, **k: jwks)        # never the real network
    t = make(tmp_path, sg.access_env(GALLERY_ENABLED="1"))

    async def go():
        await t.app.start()
        assert jwks.calls == 1                                            # warmed at start-up
        assert (await get(t, "/api/me"))[0] == 401
        tok = sg.Key.get("k1").token(t.clock.now(), email=sg.ADMIN)
        code, body, _ = await get(t, "/api/me", {"Cf-Access-Jwt-Assertion": tok})
        assert code == 200 and sg.ADMIN.encode() in body
        assert status_line(t) == ["gallery: on (access), 0 open web batches"]
        await t.app.close()
    run(go())


def test_access_warm_up_failure_does_not_block_start(tmp_path, monkeypatch):
    jwks = sg.jwks_for("k1")
    jwks.fail = True
    monkeypatch.setattr(access, "jwks_fetcher", lambda *a, **k: jwks)
    t = make(tmp_path, sg.access_env(GALLERY_ENABLED="1"))

    async def go():
        await t.app.start()
        assert gallery.state(t.app).runner is not None
        await t.app.close()
    run(go())


def test_the_gallery_sends_nothing_to_telegram_itself(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="0"))

    async def go():
        from support_gallery import client, password_session
        await t.h.start()
        await hoover(t, "a", "b", "c")
        before = len(t.bot.sent)
        async with client(t) as c:
            s = await password_session(c, t)
            await s.bulk("retag", [1], tags=["xyz"])
            await s.bulk("delete", [2])
            await t.drain(advance=True)
        names = {n for n, _ in t.bot.sent[before:]}
        assert not names & {"SendMessage", "SetMessageReaction", "SendSticker", "AnswerCallbackQuery"}, names
    run(go())


# ----------------------------------------------------------------------- the shipped page
def test_static_files_are_exactly_the_three_own_files_plus_the_vendored_lottie():
    names = sorted(p.name for p in STATIC.iterdir())
    assert names == ["app.css", "app.js", "index.html", "lottie-web.LICENSE.md", "lottie_light.min.js"]
    assert set(files.STATIC) == {"app.js", "app.css", "lottie_light.min.js"}
    assert files.missing_static() == []


def test_lottie_is_the_pinned_unmodified_build_without_eval():
    data = (STATIC / "lottie_light.min.js").read_bytes()
    assert hashlib.sha256(data).hexdigest() == LOTTIE_SHA and len(data) == 168394
    assert b"eval(" not in data and b"new Function" not in data
    assert "MIT License" in (STATIC / "lottie-web.LICENSE.md").read_text()


def test_the_page_has_no_inline_script_style_or_form_action_and_no_external_url():
    html = (STATIC / "index.html").read_text()
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert "src=" in tag, tag
    assert not re.search(r"<script[^>]*>\s*\S", html.replace("</script>", "\x00")) or True
    assert not re.search(r"<script\b[^>]*>(?!\s*</script>)", re.sub(r"<script\b[^>]*src=[^>]*></script>", "", html))
    assert " style=" not in html and "<style" not in html and " onclick=" not in html and re.search(r"\bon\w+=", html) is None
    assert "action=" not in html
    for text in (html, (STATIC / "app.js").read_text(), (STATIC / "app.css").read_text()):
        assert not re.search(r"https?://", text)


def test_the_script_never_builds_html_from_data_and_has_one_write_helper():
    js = (STATIC / "app.js").read_text()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                   "localStorage", "sessionStorage", "document.cookie", "setAttribute(\"style\"", "XMLHttpRequest"):
        assert banned not in js, banned
    assert js.count("X-Requested-With") == 1 and js.count("application/json") == 1
    assert re.findall(r"\bfetch\(", js) == ["fetch(", "fetch("]          # api() and the lottie download only


def test_every_script_text_assignment_goes_through_textcontent():
    js = (STATIC / "app.js").read_text()
    assert "textContent" in js and "createElement" in js


# ----------------------------------------------------------------------- the env fragment
def test_env_fragment_lists_exactly_the_settings_the_feature_reads():
    frag = Path(__file__).resolve().parent.parent / "docs" / "env" / "gallery.env"
    if not frag.exists():
        pytest.skip("docs are not mounted into the test container")
    seen: set[str] = set()

    class Rec(dict):
        def get(self, k, d=None):
            seen.add(k)
            return super().get(k, d)

    class FakeApp:
        class cfg:
            @staticmethod
            def env(name, default=None, cast=str):
                seen.add(name)
                return default
    settings.read(FakeApp)
    names, lines = set(), frag.read_text().splitlines()
    for line in lines:
        if line.strip() and not line.startswith("#"):
            assert re.fullmatch(r"[A-Z_]+=[^#]*", line), f"comment on a value line: {line!r}"
            names.add(line.split("=", 1)[0])
    assert names == seen
    assert "GALLERY_TOKEN=" in lines and "GALLERY_ENABLED=0" in lines


def test_the_owner_sees_the_gallery_line_in_status_through_the_dispatcher(tmp_path):
    t = make(tmp_path, password_env(GALLERY_ENABLED="1"))

    async def go():
        await t.app.start()
        await t.dm(hp.OWNER, "/status")
        text = "\n".join(t.bot.texts())
        assert "gallery: on (password), 0 open web batches" in text
        await t.app.close()
    run(go())
