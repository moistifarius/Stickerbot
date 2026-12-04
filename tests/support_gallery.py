"""Helpers for the gallery tests: a pure-Python RSA signer (no `cryptography` / PyJWT in the image), an app with the
gallery loaded, stickers hoovered through the real dispatcher, and a test client that never binds port 8790."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import random

from aiohttp.test_utils import TestClient, TestServer

import helpers as hp
from helpers import RANDO, H, tgs_bytes, webp_bytes
from stickerbot.features import gallery
from stickerbot.features.gallery import server

TEAM = "testteam"
ISS = f"https://{TEAM}.cloudflareaccess.com"
AUD = "a" * 64
PACK = "stickies_1_by_hooverbot"
PACK2 = "stickies_2_by_hooverbot"
PASSWORD = "correct horse battery"
ADMIN, VIEWER = "admin@example.com", "viewer@example.com"
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# --------------------------------------------------------------------------- RSA (test keys only, made here)
def _is_prime(n: int, rnd: random.Random) -> bool:
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d, r = d // 2, r + 1
    for _ in range(12):
        x = pow(rnd.randrange(2, n - 1), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


_PRIMES: list[int] = []


def _primes() -> list[int]:
    if not _PRIMES:
        rnd = random.Random(20261203)           # deterministic: the same test keys every run
        while len(_PRIMES) < 3:
            c = rnd.getrandbits(1024) | (1 << 1023) | (1 << 1022) | 1
            if (c - 1) % 65537 and _is_prime(c, rnd):
                _PRIMES.append(c)
    return _PRIMES


class Key:
    """An RSA key pair with a JWK and a token signer. `a`, `b`, `c` pick which two of three shared primes to use."""
    _cache: dict[str, "Key"] = {}

    def __init__(self, kid: str, pair: tuple[int, int], e: int = 65537):
        p, q = (_primes()[i] for i in pair)
        self.kid, self.n, self.e = kid, p * q, e
        self.d = pow(e, -1, (p - 1) * (q - 1))
        self.jwk = {"kid": kid, "kty": "RSA", "alg": "RS256", "use": "sig",
                    "e": b64(e.to_bytes((e.bit_length() + 7) // 8, "big")),
                    "n": b64(self.n.to_bytes((self.n.bit_length() + 7) // 8, "big"))}

    @classmethod
    def get(cls, name: str) -> "Key":
        if name not in cls._cache:
            pair = {"k1": (0, 1), "k2": (0, 2), "evil": (1, 2)}[name]
            cls._cache[name] = cls(name if name != "evil" else "k1", pair)
        return cls._cache[name]

    def sign(self, signing_input: bytes) -> bytes:
        k = (self.n.bit_length() + 7) // 8
        t = _SHA256_PREFIX + hashlib.sha256(signing_input).digest()
        em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
        return pow(int.from_bytes(em, "big"), self.d, self.n).to_bytes(k, "big")

    def token(self, now: float, *, kid: str | None = None, alg: str = "RS256", **claims) -> str:
        body = {"aud": [AUD], "email": ADMIN, "exp": int(now) + 300, "iat": int(now), "nbf": int(now),
                "iss": ISS, "type": "app", "sub": "0000"}
        body.update(claims)
        body = {k: v for k, v in body.items() if v is not None}
        h = b64(json.dumps({"alg": alg, "kid": kid or self.kid, "typ": "JWT"}).encode())
        p = b64(json.dumps(body).encode())
        sig = self.sign(f"{h}.{p}".encode()) if alg == "RS256" else b""
        return f"{h}.{p}.{b64(sig)}"


class Jwks:
    """A fake certs endpoint."""

    def __init__(self, *keys: Key):
        self.keys, self.calls, self.fail = list(keys), 0, False

    async def __call__(self, url: str) -> dict:
        assert url == ISS + "/cdn-cgi/access/certs", url
        self.calls += 1
        if self.fail:
            raise OSError("network down")
        return {"keys": [k.jwk for k in self.keys]}


# --------------------------------------------------------------------------- the app
def password_env(**extra) -> dict:
    return {"GALLERY_AUTH": "password", "GALLERY_TOKEN": PASSWORD, **extra}


def access_env(**extra) -> dict:
    return {"GALLERY_AUTH": "access", "CF_ACCESS_TEAM_DOMAIN": TEAM, "CF_ACCESS_AUD": AUD, "GALLERY_ADMINS": ADMIN,
            **extra}


def make(tmp_path, env: dict | None = None, **cfg) -> H:
    """An app with ONLY the gallery loaded."""
    return H(tmp_path, features=["gallery"], environ=dict(env or {}), **cfg)


async def hoover(t: H, *uids: str, animated: bool = False, video: bool = False, set_name: str = "theirs") -> None:
    """Post stickers in the friend group and let the worker add and archive them (real files in the archive)."""
    for u in uids:
        if animated:
            data = tgs_bytes(ord(u[0]))
        elif video:
            data = b"\x1a\x45\xdf\xa3" + u.encode() * 20
        else:
            data = webp_bytes((ord(u[0]) * 37 % 256, ord(u[0]) * 91 % 256, 50, 255))
        t.fake.files["F" + u] = data
        await t.send(t.msg(user=RANDO, **t.sticker(u, set_name=set_name, animated=animated, video=video)))
    await t.drain(advance=True)


def sid(t: H, uid: str) -> int:
    return t.store.sticker_for_uid(uid)["id"]


@contextlib.asynccontextmanager
async def client(t: H, *, jwks: Jwks | None = None):
    """A test client on the gallery's web app. Never binds 8790; the guard sees the test server's host."""
    web_app = server.build_web(t.app, gallery.state(t.app), fetch_jwks=jwks)
    async with TestClient(TestServer(web_app)) as c:
        c.web_app = web_app
        yield c


WRITE = {"X-Requested-With": "stickerbot-gallery", "Content-Type": "application/json"}


class Session:
    """A signed-in browser: password cookie, or an Access token header per request."""

    def __init__(self, c: TestClient, t: H, who: str | None = None, key: Key | None = None):
        self.c, self.t, self.who, self.key = c, t, who, key

    def _h(self, extra: dict | None = None, write: bool = False) -> dict:
        h = {}
        if self.key is not None:
            h["Cf-Access-Jwt-Assertion"] = self.key.token(self.t.clock.now(), email=self.who)
        if write:
            h.update(WRITE)
            h["Origin"] = f"http://{self.c.host}:{self.c.port}"
        h.update(extra or {})
        return h

    async def get(self, path: str, **kw):
        return await self.c.get(path, headers=self._h(kw.pop("headers", None)), **kw)

    async def send(self, method: str, path: str, body=None, **kw):
        return await self.c.request(method, path, json=body if body is not None else {},
                                    headers=self._h(kw.pop("headers", None), write=True), **kw)

    async def post(self, path: str, body=None, **kw):
        return await self.send("POST", path, body, **kw)

    async def patch(self, path: str, body=None, **kw):
        return await self.send("PATCH", path, body, **kw)

    async def bulk(self, op: str, ids, **extra):
        return await self.post("/api/stickers/bulk", {"op": op, "ids": list(ids), **extra})


async def password_session(c: TestClient, t: H) -> Session:
    s = Session(c, t)
    r = await s.post("/api/login", {"token": PASSWORD})
    assert r.status == 200, await r.text()
    return s


def access_session(c: TestClient, t: H, who: str = ADMIN, key: str = "k1") -> Session:
    return Session(c, t, who, Key.get(key))


def jwks_for(*names: str) -> Jwks:
    return Jwks(*(Key.get(n) for n in names))
