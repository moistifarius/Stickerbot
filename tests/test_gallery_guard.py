"""Gallery: the request guard in both modes (headers, host, CSRF, login, cookie, throttle, roles, rate limit)."""
import json

import helpers as hp
from helpers import run
from stickerbot.features import gallery
from stickerbot.features.gallery import common

import support_gallery as sg
from support_gallery import (ADMIN, PASSWORD, VIEWER, Session, access_session, client, hoover, make, password_env,
                             password_session, sid)


def alerts(t):
    return [m for m in t.bot.texts() if "gallery" in m]


# ----------------------------------------------------------------------- password mode
def test_password_mode_public_shell_and_everything_else_needs_a_session(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            for path in ("/", "/static/app.js", "/static/app.css", "/static/lottie_light.min.js"):
                assert (await c.get(path)).status == 200, path
            for path in ("/api/me", "/api/stickers", "/api/packs", "/api/queue", "/media/1", "/thumb/1", "/nope",
                         "/static/../../etc/passwd", "/static/index.html", "/api/audit"):
                r = await c.get(path)
                assert r.status == 401, path
                assert (await r.json())["error"] == "not signed in"
            r = await c.post("/api/login", json={"token": "x"}, headers=sg.WRITE | {"Origin": f"http://{c.host}:{c.port}"})
            assert r.status == 401 and (await r.json()) == {"error": "wrong password"}
    run(go())


def test_login_sets_a_strict_httponly_cookie_and_opens_the_api(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = Session(c, t)
            r = await s.post("/api/login", {"token": PASSWORD})
            assert r.status == 200 and await r.json() == {"ok": True}
            cookie = r.headers["Set-Cookie"]
            assert "sbg=v1." in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
            assert "Max-Age=604800" in cookie and "Secure" not in cookie
            me = await (await c.get("/api/me")).json()
            assert me["user"] == "password" and me["role"] == "admin" and me["auth"] == "password"
            assert me["can"] == {"retag": True, "delete": True, "move": True, "restore": True}
            assert (await c.get("/api/stickers")).status == 200
            assert (await s.post("/api/logout")).status == 200
            c.session.cookie_jar.clear()
            assert (await c.get("/api/me")).status == 401
    run(go())


def test_session_cookie_expires_with_the_clock_and_a_forged_one_is_refused(tmp_path):
    t = make(tmp_path, password_env(GALLERY_SESSION_DAYS="2"))

    async def go():
        async with client(t) as c:
            await password_session(c, t)
            assert (await c.get("/api/me")).status == 200
            t.clock.advance(2 * 86400 + 1)
            assert (await c.get("/api/me")).status == 401
            c.session.cookie_jar.update_cookies({"sbg": "v1.9999999999.AAAA"})
            assert (await c.get("/api/me")).status == 401
    run(go())


def test_login_throttle_locks_for_five_minutes_alerts_once_and_skips_the_audit(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        async with client(t) as c:
            s = Session(c, t)
            codes = [(await s.post("/api/login", {"token": f"bad{i}"})).status for i in range(5)]
            assert codes == [401, 401, 401, 401, 401]
            r = await s.post("/api/login", {"token": PASSWORD})                  # locked: even the right one waits
            assert r.status == 429 and int(r.headers["Retry-After"]) >= 299
            assert (await r.json())["error"] == "too many attempts"
            assert len([m for m in alerts(t) if "failed logins" in m]) == 1
            rows = t.store.db.execute("SELECT op FROM gallery_audit").fetchall()
            assert [r["op"] for r in rows] == ["login-failed"] * 5               # nothing is written while locked
            t.clock.advance(301)
            assert (await s.post("/api/login", {"token": PASSWORD})).status == 200
    run(go())


def test_login_body_abuse(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = Session(c, t)
            for body in ({"token": 5}, {"token": None}, {}, {"token": ["x"]}):
                assert (await s.post("/api/login", body)).status == 401
            h = sg.WRITE | {"Origin": f"http://{c.host}:{c.port}"}
            assert (await c.post("/api/login", data="not json", headers=h)).status == 400
            assert (await c.post("/api/login", data="[1]", headers=h)).status == 400
    run(go())


def test_cloudflare_headers_are_refused_in_password_mode_even_with_a_valid_cookie(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        async with client(t) as c:
            s = await password_session(c, t)
            for h in ("Cf-Ray", "Cdn-Loop", "CF-Connecting-IP", "Cf-Visitor", "Cf-Access-Jwt-Assertion"):
                for path in ("/", "/api/me", "/static/app.js"):
                    r = await c.get(path, headers={h: "x"})
                    assert r.status == 403 and (await r.json()) == {"error": "gallery is in LAN mode"}, (h, path)
            r = await c.post("/api/login", json={"token": PASSWORD}, headers=sg.WRITE | {"Cf-Ray": "1"})
            assert r.status == 403
            assert len([m for m in alerts(t) if "came through Cloudflare" in m]) == 1     # one alert, not one per request
    run(go())


def test_password_mode_refuses_dns_names_in_host_unless_listed(tmp_path):
    async def go(env, host, status):
        t = make(tmp_path / f"{host}{len(env)}", env)
        async with client(t) as c:
            r = await c.get("/", headers={"Host": host})
            assert r.status == status, (host, env)
    run(go(password_env(), "pics.example.com", 403))
    run(go(password_env(), "127.0.0.1:8790", 200))
    run(go(password_env(), "localhost", 200))
    run(go(password_env(GALLERY_HOSTS="pics.local:8790"), "pics.local:8790", 200))
    run(go(password_env(GALLERY_HOSTS="pics.local:8790"), "evil.example.com", 403))


def test_cross_site_requests_are_refused_but_navigation_is_not(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = await password_session(c, t)
            for site in ("cross-site", "same-site"):
                r = await c.get("/api/me", headers={"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "cors"})
                assert r.status == 403 and (await r.json())["error"] == "cross-site request"
            nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
            assert (await c.get("/", headers=nav)).status == 200
            assert (await c.get("/api/me", headers={"Sec-Fetch-Site": "same-origin"})).status == 200
    run(go())


def test_every_write_needs_the_csrf_headers(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a")
        async with client(t) as c:
            s = await password_session(c, t)
            origin = f"http://{c.host}:{c.port}"
            body = json.dumps({"op": "delete", "ids": [sid(t, "a")]})
            good = sg.WRITE | {"Origin": origin}
            cases = {
                "no X-Requested-With": ({k: v for k, v in good.items() if k != "X-Requested-With"}, "missing X-Requested-With header"),
                "form content type": (good | {"Content-Type": "application/x-www-form-urlencoded"}, "Content-Type must be application/json"),
                "text/plain": (good | {"Content-Type": "text/plain"}, "Content-Type must be application/json"),
                "cross-site": (good | {"Sec-Fetch-Site": "cross-site"}, "cross-site request"),
                "no origin": ({k: v for k, v in good.items() if k != "Origin"}, "missing Origin header"),
                "other origin": (good | {"Origin": "http://evil.example"}, "Origin does not match Host"),
            }
            for name, (headers, error) in cases.items():
                for method, path in (("POST", "/api/stickers/bulk"), ("PATCH", f"/api/stickers/{sid(t, 'a')}"),
                                     ("POST", "/api/batches/1/cancel"), ("POST", "/api/logout")):
                    r = await c.request(method, path, data=body, headers=headers)
                    assert r.status == 403 and (await r.json())["error"] == error, (name, path)
            assert t.store.sticker(sid(t, "a"))["pending"] is None                # nothing was queued
            assert t.store.db.execute("SELECT COUNT(*) FROM gallery_audit WHERE op<>'login'").fetchone()[0] == 0
    run(go())


def test_oversized_bodies_are_413_and_the_rate_limit_answers_429_with_retry_after(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = await password_session(c, t)
            big = {"op": "delete", "ids": [1], "pad": "x" * 70000}
            r = await s.post("/api/stickers/bulk", big)
            assert r.status == 413
            codes = [(await s.post("/api/stickers/bulk", {"op": "nope", "ids": [1]})).status for _ in range(30)]
            assert codes.count(400) >= 15 and 429 in codes
            r = await s.post("/api/stickers/bulk", {"op": "nope", "ids": [1]})
            assert r.status == 429 and int(r.headers["Retry-After"]) >= 1
            assert (await r.json())["error"] == "slow down"
            t.clock.advance(5)
            assert (await s.post("/api/stickers/bulk", {"op": "nope", "ids": [1]})).status == 400
    run(go())


def test_security_headers_on_every_answer_and_the_csp_switch(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = await password_session(c, t)
            for path in ("/", "/api/me", "/static/app.js", "/nope", "/api/stickers?format=bad"):
                r = await c.get(path)
                h = r.headers
                assert h["X-Content-Type-Options"] == "nosniff" and h["X-Frame-Options"] == "DENY", path
                assert h["Referrer-Policy"] == "no-referrer" and h["Cross-Origin-Resource-Policy"] == "same-origin"
                assert h["Cross-Origin-Opener-Policy"] == "same-origin" and "camera=()" in h["Permissions-Policy"]
                csp = h["Content-Security-Policy"]
                assert "script-src 'self'" in csp and "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
                assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
                assert "Server" not in h, path
            assert (await c.get("/")).headers["Cache-Control"] == "no-cache, no-transform"
            assert (await c.get("/api/me")).headers["Cache-Control"] == "no-store"
        t2 = make(tmp_path / "nocsp", password_env(GALLERY_CSP="0"))
        async with client(t2) as c2:
            r = await c2.get("/")
            assert "Content-Security-Policy" not in r.headers and r.headers["X-Frame-Options"] == "DENY"
    run(go())


def test_password_mode_has_no_access_routes_and_unknown_methods_are_refused(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = await password_session(c, t)
            assert (await s.send("DELETE", "/api/stickers/1")).status == 405
            assert (await s.get("/api/stickers/abc")).status == 404
            assert (await s.get("/api/stickers/99999999999999")).status == 404
    run(go())


# ----------------------------------------------------------------------- access mode
def test_access_mode_needs_a_verified_token_and_an_email(tmp_path):
    t = make(tmp_path, sg.access_env())

    async def go():
        jwks = sg.jwks_for("k1")
        async with client(t, jwks=jwks) as c:
            assert (await c.get("/")).status == 401                                  # even the page shell
            assert (await c.get("/static/app.js")).status == 401
            s = access_session(c, t)
            assert (await s.get("/")).status == 200
            me = await (await s.get("/api/me")).json()
            assert me["user"] == ADMIN and me["role"] == "admin" and me["auth"] == "access"
            now, k = t.clock.now(), sg.Key.get("k1")
            for h, status in ((k.token(now, exp=int(now) - 600), 401), ("garbage", 401),
                              (sg.Key.get("evil").token(now, kid="k1"), 401), (k.token(now, aud="zzz"), 401),
                              (k.token(now, alg="none"), 401), (k.token(now, email=None), 403),
                              (k.token(now, email="no-at-sign"), 403), (k.token(now, email=5), 403),
                              (k.token(now, email=None, common_name="svc"), 403)):
                r = await c.get("/api/me", headers={"Cf-Access-Jwt-Assertion": h})
                assert r.status == status, (h[:20], status)
            # a cookie, the e-mail header and a source address are never trusted
            r = await c.get("/api/me", headers={"Cf-Access-Authenticated-User-Email": ADMIN, "Cookie": "CF_Authorization=x"})
            assert r.status == 401
    run(go())


def test_access_mode_identity_is_lowercased_and_has_no_login_routes(tmp_path):
    t = make(tmp_path, sg.access_env())

    async def go():
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            s = Session(c, t, "Admin@Example.COM", sg.Key.get("k1"))
            me = await (await s.get("/api/me")).json()
            assert me["user"] == ADMIN and me["role"] == "admin"
            assert (await s.post("/api/login", {"token": "x"})).status == 404
            assert (await s.post("/api/logout")).status == 404
    run(go())


def test_access_mode_alerts_when_no_signing_key_can_be_fetched_and_resolves(tmp_path):
    t = make(tmp_path, sg.access_env())

    async def go():
        await t.h.start()
        jwks = sg.jwks_for("k1")
        jwks.fail = True
        async with client(t, jwks=jwks) as c:
            s = access_session(c, t)
            assert (await s.get("/api/me")).status == 401
            await __import__("asyncio").sleep(0.05)
            assert any("signing keys" in m for m in alerts(t))
            jwks.fail = False
            t.clock.advance(31)
            assert (await s.get("/api/me")).status == 200
    run(go())


# ----------------------------------------------------------------------- roles
def test_role_walk_viewer_is_refused_on_every_mutating_route_and_admin_is_not(tmp_path):
    t = make(tmp_path, sg.access_env(GALLERY_PUBLIC_URL="http://example.test"))

    async def go():
        await t.h.start()
        await hoover(t, "a", "b", "c", "d")
        ids = [sid(t, u) for u in "abcd"]
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            v = access_session(c, t, VIEWER)
            a = access_session(c, t, ADMIN)
            me = await (await v.get("/api/me")).json()
            assert me["role"] == "viewer" and not any(me["can"].values())
            writes = [("PATCH", f"/api/stickers/{ids[0]}", {"tags": ["x"]}),
                      ("POST", "/api/stickers/bulk", {"op": "retag", "ids": ids[:1], "tags": ["x"]}),
                      ("POST", "/api/stickers/bulk", {"op": "delete", "ids": ids[:1]}),
                      ("POST", "/api/stickers/bulk", {"op": "move", "ids": ids[:1], "to_pack": sg.PACK}),
                      ("POST", "/api/stickers/bulk", {"op": "restore", "ids": ids[:1]})]
            for method, path, body in writes:
                r = await v.send(method, path, body, headers={"Origin": "http://example.test"})
                assert r.status == 403 and (await r.json()) == {"error": "not allowed"}, (method, path, body)
            assert (await v.get("/api/audit")).status == 403
            assert t.store.db.execute("SELECT COUNT(*) FROM gallery_audit").fetchone()[0] == 0
            assert all(t.store.sticker(i)["pending"] is None for i in ids)
            # the admin is not refused on any of them
            for method, path, body in writes[:3]:
                r = await a.send(method, path, body, headers={"Origin": "http://example.test"})
                assert r.status in (202, 409), (method, path, await r.text())
            assert (await a.get("/api/audit")).status == 200
    run(go())


def test_viewers_can_tag_only_when_enabled_and_an_admin_exists(tmp_path):
    async def go(env, expect):
        t = make(tmp_path / expect[1], env)
        await t.h.start()
        await hoover(t, "a")
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            v = access_session(c, t, VIEWER)
            r = await v.patch(f"/api/stickers/{sid(t, 'a')}", {"tags": ["cat"]})
            assert r.status == expect[0], await r.text()
            me = await (await v.get("/api/me")).json()
            assert me["can"]["retag"] is (expect[0] == 202) and me["can"]["delete"] is False
            r = await v.bulk("delete", [sid(t, "a")])
            assert r.status == 403
    run(go(sg.access_env(GALLERY_VIEWERS_CAN_TAG="1"), (202, "on")))
    run(go(sg.access_env(), (403, "off")))
    run(go(sg.access_env(GALLERY_VIEWERS_CAN_TAG="1", GALLERY_ADMINS=""), (403, "noadmin")))


def test_with_no_admin_listed_every_write_is_refused_and_reads_work(tmp_path):
    t = make(tmp_path, sg.access_env(GALLERY_ADMINS=""))

    async def go():
        await t.h.start()
        await hoover(t, "a")
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            s = access_session(c, t, "someone@example.com")
            assert (await s.get("/api/stickers")).status == 200
            for r in (await s.bulk("delete", [sid(t, "a")]), await s.patch(f"/api/stickers/{sid(t, 'a')}", {"tags": ["x"]}),
                      await s.post("/api/batches/1/cancel")):
                assert r.status == 403
    run(go())


def test_viewers_never_see_removed_stickers_or_admin_fields(tmp_path):
    t = make(tmp_path, sg.access_env())

    async def go():
        await t.h.start()
        await hoover(t, "a", "b")
        a, b = sid(t, "a"), sid(t, "b")
        t.app.request("remove", [b], by="owner")
        await t.drain(advance=True)
        async with client(t, jwks=sg.jwks_for("k1")) as c:
            v, adm = access_session(c, t, VIEWER), access_session(c, t, ADMIN)
            assert (await v.get(f"/api/stickers/{b}")).status == 404                 # same answer as an id that never existed
            assert (await v.get("/api/stickers/99999")).status == 404
            assert (await v.get(f"/media/{b}")).status == 404 and (await v.get(f"/thumb/{b}")).status == 404
            assert (await v.get("/api/stickers?view=removed")).status == 403
            items = (await (await v.get("/api/stickers")).json())["items"]
            assert [i["id"] for i in items] == [a]
            for forbidden in ("caption", "dup_of", "removed_at", "removed_by", "removed_reason", "lingering"):
                assert forbidden not in items[0]
            assert (await adm.get(f"/api/stickers/{b}")).status == 200
            assert (await adm.get(f"/media/{b}")).status == 200
            assert (await (await adm.get(f"/media/{b}")).read())
            assert (await adm.get(f"/media/{b}")).headers["Cache-Control"] == "private, no-store"
            rm = (await (await adm.get("/api/stickers?view=removed")).json())["items"]
            assert [i["id"] for i in rm] == [b] and rm[0]["removed_by"] == "owner" and "caption" in rm[0]
    run(go())
