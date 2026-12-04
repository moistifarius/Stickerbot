"""The aiohttp app, its one middleware (`guard`) and the listener. Runs in the bot's event loop."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from aiohttp import web

from . import access, api, auth, files, settings
from .common import (APP, BODY_MAX, COOKIE_KEY, IDENT, ROLE, RATE, ST, THROTTLE, VERIFIER, ApiError,
                     GalleryConfigError, json_error, role_of)

log = logging.getLogger("stickerbot.gallery")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; media-src 'self'; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
PROXY_ALERT_EVERY = 3600.0


def _is_public(request: web.Request) -> bool:
    """Password mode: what is served without a session (the page shell, which shows the sign-in box)."""
    p, m = request.path, request.method
    return (m in auth.SAFE_METHODS and (p == "/" or (p.startswith("/static/") and p[8:] in files.STATIC))) \
        or (m == "POST" and p == "/api/login")


async def _authenticate(request: web.Request, app, st) -> str | None:
    cfg = st.cfg
    if cfg.auth == "access":
        try:
            claims = await request.app[VERIFIER].verify(request.headers.get(access.HEADER))
        except Exception:  # noqa: BLE001 - AccessDenied or anything else: no entry
            raise ApiError(401, "not signed in", auth=cfg.auth) from None
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise ApiError(403, "no e-mail in the Access token")       # service tokens, other identity providers
        return email.strip().lower()
    if _is_public(request):
        return None
    if auth.check_cookie(request.app[COOKIE_KEY], request.cookies.get(auth.COOKIE), app.clock.now()):
        return "password"
    raise ApiError(401, "not signed in", auth=cfg.auth)


@web.middleware
async def guard(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    app, st = request.app[APP], request.app[ST]
    cfg = st.cfg
    try:
        if cfg.auth == "password":
            if auth.has_cloudflare_marker(request.headers):
                now = app.clock.now()
                if now - st.proxied_alert_at >= PROXY_ALERT_EVERY:
                    st.proxied_alert_at = now
                    await app.alert("gallery-proxied", "gallery is in password mode and refused a request that "
                                    "came through Cloudflare", key="gallery-proxied")
                raise ApiError(403, "gallery is in LAN mode")
            if not auth.host_allowed(request.headers.get("Host", ""), cfg.hosts):
                raise ApiError(403, "unknown host")
        if auth.cross_site_fetch(request.method, request.headers):
            raise ApiError(403, "cross-site request")
        identity = await _authenticate(request, app, st)
        request[IDENT], request[ROLE] = identity, role_of(cfg, identity)
        if request.method not in auth.SAFE_METHODS:
            problem = auth.csrf_problem(request.method, request.headers, request.content_type,
                                        settings.public_authority(cfg.public_url))
            if problem:
                raise ApiError(403, problem)
            wait = request.app[RATE].take(identity or "anon")
            if wait:
                raise ApiError(429, "slow down", _retry=int(wait) + 1)
            if cfg.auth == "access" and not cfg.admins:
                raise ApiError(403, "not allowed")                      # no admin listed: read-only for everybody
        return await handler(request)
    except ApiError as e:
        extra = dict(e.extra)
        retry = extra.pop("_retry", None) or extra.get("retry_after")
        resp = json_error(e.status, e.message, **extra)
        if retry:
            resp.headers["Retry-After"] = str(retry)
        return resp
    except web.HTTPException as e:
        if e.status < 400:
            raise
        resp = json_error(e.status, e.reason)
        if "Allow" in e.headers:
            resp.headers["Allow"] = e.headers["Allow"]
        return resp
    except Exception:  # noqa: BLE001
        log.exception("gallery: handler crashed: %s %s", request.method, request.path)
        return json_error(500, "internal error")


async def add_headers(request: web.Request, response: web.StreamResponse) -> None:
    """Runs for every response (files, errors and 304s included)."""
    st = request.app[ST]
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if st.cfg.csp:
        response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.pop("Server", None)


def build_web(app, st, *, fetch_jwks: Callable[[str], Awaitable[dict]] | None = None) -> web.Application:
    """Build the web app (opens no socket, ignores GALLERY_ENABLED). Raises GalleryConfigError(code)."""
    cfg = st.cfg
    code = settings.problem(cfg)
    if code:
        raise GalleryConfigError(code)
    if files.missing_static():
        raise GalleryConfigError("static-missing")
    web_app = web.Application(middlewares=[guard], client_max_size=BODY_MAX)
    web_app[APP], web_app[ST] = app, st
    web_app[RATE] = auth.RateLimiter(app.clock)
    if cfg.auth == "password":
        web_app[THROTTLE] = auth.LoginThrottle(app.clock)
        web_app[COOKIE_KEY] = auth.cookie_key(cfg.token)
    else:
        def on_keys(ok: bool, have_keys: bool) -> None:
            if ok:
                _spawn(st, app.resolve("gallery-jwks"))
            elif not have_keys:
                _spawn(st, app.alert("gallery-jwks", "gallery cannot fetch the Cloudflare Access signing keys; "
                                     "nobody can sign in", key="gallery-jwks"))

        web_app[VERIFIER] = access.AccessVerifier(settings.team_issuer(cfg.team), cfg.aud,
                                                  fetch_jwks or access.jwks_fetcher(), now=app.clock.now,
                                                  on_keys=on_keys)
    web_app.on_response_prepare.append(add_headers)
    r = web_app.router
    r.add_get("/", files.index)
    r.add_get("/static/{name}", files.static)
    r.add_get("/api/me", api.me)
    r.add_get("/api/packs", api.list_packs)
    r.add_get("/api/stickers", api.list_stickers)
    r.add_post("/api/stickers/bulk", api.bulk)
    r.add_get(r"/api/stickers/{id:\d{1,12}}", api.get_sticker)
    r.add_patch(r"/api/stickers/{id:\d{1,12}}", api.patch_sticker)
    r.add_get(r"/api/batches/{id:\d{1,12}}", api.get_batch)
    r.add_post(r"/api/batches/{id:\d{1,12}}/cancel", api.cancel_batch)
    r.add_get("/api/queue", api.queue)
    r.add_get("/api/audit", api.audit_list)
    r.add_get(r"/media/{id:\d{1,12}}", files.media)
    r.add_get(r"/media/{id:\d{1,12}}/lottie", files.lottie)
    r.add_get(r"/thumb/{id:\d{1,12}}", files.thumb)
    if cfg.auth == "password":
        r.add_post("/api/login", api.login)
        r.add_post("/api/logout", api.logout)
    return web_app


def _spawn(st, coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    st.tasks.add(task)
    task.add_done_callback(st.tasks.discard)


async def start_listener(web_app: web.Application, host: str, port: int) -> web.AppRunner:
    """Listen on the CURRENT event loop (the bot's). Never `web.run_app`."""
    runner = web.AppRunner(web_app, handle_signals=False, access_log=None, shutdown_timeout=2.0)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
    except OSError:
        await runner.cleanup()
        raise
    return runner
