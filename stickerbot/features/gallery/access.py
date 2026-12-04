"""Cloudflare Access application tokens (RS256 JWTs), verified with the standard library only.

Cloudflare puts a signed JWT in `Cf-Access-Jwt-Assertion`. The origin checks the signature (keys from
`<issuer>/cdn-cgi/access/certs`), issuer, audience and expiry. Verifying an RSA signature uses only the PUBLIC key,
so there is no secret to leak by timing. The padding check builds the expected EMSA-PKCS1-v1_5 block and compares
the WHOLE block (RFC 8017 8.2.2); it never parses the padding.

No network code is hard-wired: `fetch_jwks(url) -> dict` is injected (tests pass a fake; production uses
`jwks_fetcher()`). Keys are cached by `kid`; an unknown `kid` triggers ONE refresh, then a cool-down, so garbage
tokens cannot make us hammer Cloudflare.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
from typing import Any, Awaitable, Callable, Iterable

log = logging.getLogger("stickerbot.gallery")

HEADER = "Cf-Access-Jwt-Assertion"
MAX_TOKEN_CHARS = 8192
REQUIRED_CLAIMS = ("exp", "iat", "iss", "aud")
MIN_MODULUS_BITS = 2048
_SHA256_DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")


class AccessDenied(Exception):
    """The token is missing or not acceptable. `str(e)` is for logs only."""


def _b64d(part: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError) as e:
        raise AccessDenied("malformed token: bad base64") from e


def _json_obj(raw: bytes) -> dict:
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as e:
        raise AccessDenied("malformed token: bad JSON") from e
    if not isinstance(obj, dict):
        raise AccessDenied("malformed token: not an object")
    return obj


def rs256_verify(signing_input: bytes, signature: bytes, n: int, e: int) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_DIGESTINFO + hashlib.sha256(signing_input).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def _num(v: Any, name: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise AccessDenied(f"claim {name} is not a number")
    return float(v)


class StdlibBackend:
    def __init__(self, now: Callable[[], float]) -> None:
        self._now = now

    def load_key(self, jwk: dict) -> tuple[int, int]:
        n = int.from_bytes(_b64d(jwk["n"]), "big")
        e = int.from_bytes(_b64d(jwk["e"]), "big")
        if n.bit_length() < MIN_MODULUS_BITS or e < 3 or e % 2 == 0:
            raise ValueError("weak or malformed RSA key")
        return n, e

    def peek_header(self, token: str) -> dict:
        return _json_obj(_b64d(token.split(".", 1)[0]))

    def decode(self, token: str, key: tuple[int, int], *, issuer: str, audience: set[str], leeway: float) -> dict:
        try:
            h64, p64, s64 = token.split(".")
        except ValueError as e:
            raise AccessDenied("malformed token") from e
        if _json_obj(_b64d(h64)).get("alg") != "RS256":
            raise AccessDenied("unexpected alg")
        try:
            signing = f"{h64}.{p64}".encode("ascii", "strict")
        except UnicodeError as e:
            raise AccessDenied("malformed token") from e
        if not rs256_verify(signing, _b64d(s64), *key):
            raise AccessDenied("bad signature")
        claims = _json_obj(_b64d(p64))          # parsed only AFTER the signature holds
        for name in REQUIRED_CLAIMS:
            if name not in claims:
                raise AccessDenied(f"missing claim {name}")
        now = self._now()
        if _num(claims["exp"], "exp") <= now - leeway:
            raise AccessDenied("token expired")
        if "nbf" in claims and _num(claims["nbf"], "nbf") > now + leeway:
            raise AccessDenied("token not yet valid")
        if _num(claims["iat"], "iat") > now + leeway:
            raise AccessDenied("token issued in the future")
        if claims["iss"] != issuer:
            raise AccessDenied("wrong issuer")
        aud = claims["aud"]
        aud = [aud] if isinstance(aud, str) else aud
        if not isinstance(aud, list) or not audience.intersection(a for a in aud if isinstance(a, str)):
            raise AccessDenied("wrong audience")
        return claims


class AccessVerifier:
    def __init__(self, issuer: str, audience: Iterable[str], fetch_jwks: Callable[[str], Awaitable[dict]], *,
                 now: Callable[[], float], leeway: float = 60.0, refresh_cooldown: float = 30.0,
                 max_key_age: float = 3600.0,
                 on_keys: Callable[[bool, bool], None] | None = None) -> None:
        issuer = (issuer or "").rstrip("/")
        aud = {a for a in audience if a}
        if not issuer or not aud:
            raise ValueError("Access issuer and audience are both required")      # fail closed
        self.issuer, self.audience = issuer, aud
        self.certs_url = issuer + "/cdn-cgi/access/certs"
        self._fetch, self._backend, self._now = fetch_jwks, StdlibBackend(now), now
        self.leeway, self.refresh_cooldown, self.max_key_age = leeway, refresh_cooldown, max_key_age
        self._on_keys = on_keys
        self._keys: dict[str, Any] = {}
        self._fetched_at = float("-inf")
        self._last_attempt = float("-inf")
        self._lock = asyncio.Lock()
        self.fetches = 0

    async def verify(self, token: str | None) -> dict:
        if not token:
            raise AccessDenied("no token")
        if len(token) > MAX_TOKEN_CHARS or token.count(".") != 2:
            raise AccessDenied("malformed token")
        header = self._backend.peek_header(token)
        if header.get("alg") != "RS256":
            raise AccessDenied("unexpected alg")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessDenied("no kid")
        key = await self._key_for(kid)
        return self._backend.decode(token, key, issuer=self.issuer, audience=self.audience, leeway=self.leeway)

    async def warm_up(self) -> bool:
        await self._refresh()
        return bool(self._keys)

    async def _key_for(self, kid: str) -> Any:
        key = self._keys.get(kid)
        if key is None or self._now() - self._fetched_at > self.max_key_age:
            await self._refresh()
            key = self._keys.get(kid)
        if key is None:
            raise AccessDenied("unknown signing key")
        return key

    async def _refresh(self) -> None:
        async with self._lock:
            now = self._now()
            if now - self._last_attempt < self.refresh_cooldown:
                return
            self._last_attempt = now
            self.fetches += 1
            try:
                jwks = await self._fetch(self.certs_url)
                keys = {}
                for jwk in jwks["keys"]:
                    if isinstance(jwk, dict) and jwk.get("kty") == "RSA" and jwk.get("kid") \
                            and jwk.get("use", "sig") == "sig":
                        try:
                            keys[jwk["kid"]] = self._backend.load_key(jwk)
                        except (ValueError, KeyError, AccessDenied):
                            continue                   # one weak or broken key must not hide the others
                if not keys:
                    raise ValueError("JWKS has no usable RSA keys")
            except Exception as e:  # noqa: BLE001 - network, JSON, bad shape: keep what we have
                log.warning("gallery: could not refresh Access signing keys (%s)", type(e).__name__)
                if self._on_keys:
                    self._on_keys(False, bool(self._keys))
                return
            self._keys, self._fetched_at = keys, now
            if self._on_keys:
                self._on_keys(True, True)


def jwks_fetcher(timeout: float = 10.0, max_bytes: int = 256 * 1024) -> Callable[[str], Awaitable[dict]]:
    """Production `fetch_jwks`: one short-lived aiohttp session per fetch (a fetch is rare), no redirects, capped."""
    import aiohttp  # noqa: PLC0415

    async def fetch(url: str) -> dict:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(url, allow_redirects=False) as resp:
                if resp.status != 200:
                    raise ValueError(f"JWKS fetch: HTTP {resp.status}")
                body = b""
                while True:                          # read to EOF: one read() returns only what is buffered
                    chunk = await resp.content.read(65536)
                    if not chunk:
                        break
                    body += chunk
                    if len(body) > max_bytes:
                        raise ValueError("JWKS response too large")
                return json.loads(body)

    return fetch
