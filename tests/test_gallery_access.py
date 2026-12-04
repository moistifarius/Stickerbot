"""Gallery: the Cloudflare Access token verifier (RS256, standard library only). Tokens are signed here with test
keys; nothing talks to Cloudflare."""
import asyncio
import base64
import hashlib
import hmac
import json

import pytest

from helpers import run
from stickerbot.features.gallery import access
from stickerbot.features.gallery.access import AccessDenied, AccessVerifier

import support_gallery as sg
from support_gallery import AUD, ISS, Jwks, Key, b64

K1, K2, EVIL = Key.get("k1"), Key.get("k2"), Key.get("evil")
NOW = [1_700_000_000.0]


def now():
    return NOW[0]


def make(*keys, **kw):
    jwks = Jwks(*keys)
    events = []
    v = AccessVerifier(ISS, [AUD], jwks, now=now, on_keys=lambda ok, have: events.append((ok, have)), **kw)
    return v, jwks, events


def tok(key=K1, **kw):
    return key.token(now(), **kw)


def denied(v, token):
    async def go():
        with pytest.raises(AccessDenied):
            await v.verify(token)
    run(go())


def test_valid_token_returns_claims_and_keys_are_cached():
    v, jwks, ev = make(K1)

    async def go():
        c = await v.verify(tok(email="a@example.com"))
        assert c["email"] == "a@example.com"
        await v.verify(tok())
        assert jwks.calls == 1 and ev == [(True, True)]
    run(go())


def test_audience_may_be_a_string_or_a_list_and_must_match():
    v, _, _ = make(K1)

    async def go():
        assert await v.verify(tok(aud=AUD))
        assert await v.verify(tok(aud=["other", AUD]))
    run(go())
    for bad in ("b" * 64, ["x", "y"], [], 5, None, {"a": AUD}):
        denied(v, tok(aud=bad))


@pytest.mark.parametrize("over", [
    {"iss": "https://other.cloudflareaccess.com"}, {"iss": ISS + "/"}, {"iss": None},
    {"exp": 1_699_999_000}, {"exp": None}, {"exp": "soon"}, {"exp": True},
    {"nbf": 1_700_001_000}, {"iat": 1_700_001_000}, {"iat": None},
])
def test_wrong_issuer_expiry_and_time_claims_are_refused(over):
    v, _, _ = make(K1)
    denied(v, tok(**over))


def test_leeway_is_sixty_seconds():
    v, _, _ = make(K1)

    async def go():
        assert await v.verify(tok(exp=int(now()) - 30))              # expired 30 s ago: inside the leeway
    run(go())
    denied(v, tok(exp=int(now()) - 61))


def test_alg_none_and_hs256_and_unsigned_are_refused():
    v, _, _ = make(K1)
    denied(v, tok(alg="none"))
    h = b64(json.dumps({"alg": "HS256", "kid": "k1"}).encode())
    p = b64(json.dumps({"aud": [AUD], "iss": ISS, "exp": int(now()) + 300, "iat": int(now()), "email": "a@example.com"}).encode())
    # classic confusion attack: HMAC "signed" with the public modulus as the secret
    secret = K1.n.to_bytes(256, "big")
    sig = b64(hmac.new(secret, f"{h}.{p}".encode(), hashlib.sha256).digest())
    denied(v, f"{h}.{p}.{sig}")
    denied(v, f"{h}.{p}.")
    denied(v, "")
    denied(v, None)


def test_signature_forgery_and_tampering_are_refused():
    v, _, _ = make(K1)
    denied(v, tok(EVIL, kid="k1"))                                   # attacker's key claiming to be kid k1
    good = tok(email="a@example.com")
    h, p, s = good.split(".")
    evil_payload = b64(json.dumps({**json.loads(base64.urlsafe_b64decode(p + "==")), "email": "admin@example.com"}).encode())
    denied(v, f"{h}.{evil_payload}.{s}")
    denied(v, f"{h}.{p}.{s[:-4]}AAAA")
    sig = bytearray(base64.urlsafe_b64decode(s + "=="))
    sig[0] ^= 1
    denied(v, f"{h}.{p}.{b64(bytes(sig))}")
    denied(v, f"{h}.{p}.{b64(b'x' * 10)}")


def test_malformed_tokens_never_raise_anything_but_access_denied():
    v, _, _ = make(K1)
    junk = ["a.b.c", "....", "x" * 9000, "a.b", "a.b.c.d", "é.é.é", ".." , "e30.e30.e30",
            b64(b"[]") + "." + b64(b"{}") + ".x", b64(b'{"alg":"RS256"}') + ".e30.AAAA",
            b64(b'{"alg":"RS256","kid":5}') + ".e30.AAAA"]
    for j in junk:
        denied(v, j)


def test_unknown_kid_refreshes_once_then_cools_down():
    v, jwks, _ = make(K1, refresh_cooldown=30.0)

    async def go():
        await v.verify(tok())
        for i in range(5):
            with pytest.raises(AccessDenied):
                await v.verify(tok(kid=f"junk-{i}"))              # garbage kids must not hammer Cloudflare
        assert jwks.calls == 1                                      # inside the cool-down: no refetch at all
        NOW[0] += 31
        for i in range(5):
            with pytest.raises(AccessDenied):
                await v.verify(tok(kid=f"junk-b{i}"))
        assert jwks.calls == 2                                      # after it: exactly ONE refresh, then cool-down
        NOW[0] += 31
        jwks.keys = [K1, K2]
        assert await v.verify(K2.token(now()))                      # a rotated-in key is found
        assert jwks.calls == 3
    run(go())


def test_failed_refresh_keeps_serving_with_cached_keys_and_reports():
    v, jwks, ev = make(K1, refresh_cooldown=1.0, max_key_age=100.0)

    async def go():
        await v.verify(tok())
        NOW[0] += 200                                               # keys are now stale
        jwks.fail = True
        assert await v.verify(tok())                                # still served
        assert ev[-1] == (False, True)                              # failed, but keys are cached: no alert needed
    run(go())


def test_no_keys_at_all_reports_and_refuses():
    v, jwks, ev = make(K1)
    jwks.fail = True
    denied(v, tok())
    assert ev == [(False, False)]


def test_weak_or_broken_keys_are_skipped_not_fatal():
    jwks = Jwks(K1)
    good = jwks.keys[0].jwk
    bad_small = dict(good, kid="small", n=b64((2 ** 1500 + 1).to_bytes(188, "big")))
    bad_e = dict(good, kid="even", e=b64((4).to_bytes(1, "big")))
    broken = {"kid": "broken", "kty": "RSA", "n": "!!!", "e": "AQAB"}
    async def fetch(url):
        return {"keys": [bad_small, bad_e, broken, {"kty": "EC", "kid": "ec"}, "junk", good]}
    v = AccessVerifier(ISS, [AUD], fetch, now=now)

    async def go():
        assert await v.verify(tok())
        for k in ("small", "even", "broken"):
            with pytest.raises(AccessDenied):
                await v.verify(tok(kid=k))
    run(go())


def test_empty_issuer_or_audience_is_refused_at_construction():
    with pytest.raises(ValueError):
        AccessVerifier("", [AUD], Jwks(), now=now)
    with pytest.raises(ValueError):
        AccessVerifier(ISS, [""], Jwks(), now=now)
    with pytest.raises(ValueError):
        AccessVerifier(ISS, [], Jwks(), now=now)


def test_rs256_verify_rejects_a_padding_forgery():
    # a signature block with extra garbage in the padding must not verify (the whole block is compared)
    n, e = K1.n, K1.e
    msg = b"abc"
    k = (n.bit_length() + 7) // 8
    t = access._SHA256_DIGESTINFO + hashlib.sha256(msg).digest()
    forged = b"\x00\x01" + b"\xff" * 8 + b"\x00" + t + b"\x00" * (k - len(t) - 11)
    s = pow(int.from_bytes(forged, "big"), K1.d, n).to_bytes(k, "big")
    assert not access.rs256_verify(msg, s, n, e)
    assert access.rs256_verify(msg, K1.sign(msg), n, e)
    assert not access.rs256_verify(msg, b"\x00" * k, n, e)


def test_concurrent_requests_share_one_fetch():
    jwks = Jwks(K1)
    slow = {"n": 0}

    async def fetch(url):
        slow["n"] += 1
        await asyncio.sleep(0.01)
        return await jwks(url)
    v = AccessVerifier(ISS, [AUD], fetch, now=now)

    async def go():
        await asyncio.gather(*(v.verify(tok()) for _ in range(10)))
    run(go())
    assert slow["n"] == 1


# ----------------------------------------------------------------------- the production fetcher (against a local server)
def _serve(handler):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    app = web.Application()
    app.router.add_get("/cdn-cgi/access/certs", handler)
    return TestServer(app)


def _fetch_from(handler):
    async def go():
        async with _serve(handler) as srv:
            url = str(srv.make_url("/cdn-cgi/access/certs"))
            return await access.jwks_fetcher()(url)
    return run(go())


def test_the_real_fetcher_reads_a_body_that_arrives_in_two_chunks():
    from aiohttp import web
    doc = json.dumps({"keys": [K1.jwk]}).encode()

    async def handler(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        await resp.write(doc[:40])
        await asyncio.sleep(0.05)                        # the rest arrives later: one read() would see half
        await resp.write(doc[40:])
        return resp
    assert _fetch_from(handler) == {"keys": [K1.jwk]}


def test_the_real_fetcher_refuses_redirects_errors_and_oversized_bodies():
    from aiohttp import web

    async def redirect(request):
        raise web.HTTPFound("http://127.0.0.1:1/elsewhere")

    async def broken(request):
        return web.Response(status=500, text="boom")

    async def huge(request):
        return web.Response(body=b'{"keys": [], "pad": "' + b"x" * 300_000 + b'"}', content_type="application/json")

    async def junk(request):
        return web.Response(body=b"not json")
    for handler in (redirect, broken, huge, junk):
        with pytest.raises(Exception):
            _fetch_from(handler)


def test_a_failing_real_fetcher_ends_in_access_denied_not_a_crash():
    async def fetch(url):
        return await access.jwks_fetcher(timeout=0.5)("http://127.0.0.1:1/cdn-cgi/access/certs")   # nothing listens
    v = AccessVerifier(ISS, [AUD], fetch, now=now)
    denied(v, tok())
