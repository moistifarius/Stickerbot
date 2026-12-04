"""Gallery settings. Every value is read as a string and parsed here, so a bad value never raises (a raise in
`cfg.env` would end the whole bot): it makes `problem()` return a code and the gallery does not start."""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

TRUE = {"1", "true", "yes", "on"}
FALSE = {"", "0", "false", "no", "off"}
MODES = ("access", "password")
TOKEN_MIN = 16


def _set(raw: str, lower: bool = True) -> frozenset[str]:
    return frozenset((p.strip().lower() if lower else p.strip()) for p in raw.split(",") if p.strip())


@dataclass(frozen=True)
class GalleryConfig:
    enabled: bool = False
    auth: str = ""
    token: str = field(default="", repr=False)
    team: str = ""
    aud: frozenset[str] = field(default=frozenset(), repr=False)
    admins: frozenset[str] = frozenset()
    viewers_can_tag: bool = False
    hosts: frozenset[str] = frozenset()
    public_url: str = ""
    grace: float = 60.0
    session_days: int = 7
    csp: bool = True
    audit_days: int = 90
    bind: str = "127.0.0.1"
    bad: tuple[str, ...] = ()          # names of settings whose value could not be parsed


def read(app) -> GalleryConfig:
    bad: list[str] = []
    env = app.cfg.env

    def raw(name: str, default: str = "") -> str:
        return str(env(name, default, str)).strip()

    def flag(name: str, default: bool) -> bool:
        v = raw(name, "1" if default else "0").lower()
        if v in TRUE:
            return True
        if v in FALSE:
            return False
        bad.append(name)
        return default

    def num(name: str, default: float, lo: float, hi: float, cast=float):
        v = raw(name)
        if not v:
            return default
        try:
            return max(lo, min(hi, cast(v)))
        except ValueError:
            bad.append(name)
            return default

    return GalleryConfig(
        enabled=flag("GALLERY_ENABLED", False),
        auth=raw("GALLERY_AUTH").lower(),
        token=str(env("GALLERY_TOKEN", "", str)),
        team=raw("CF_ACCESS_TEAM_DOMAIN"),
        aud=_set(raw("CF_ACCESS_AUD"), lower=False),
        admins=_set(raw("GALLERY_ADMINS")),
        viewers_can_tag=flag("GALLERY_VIEWERS_CAN_TAG", False),
        hosts=_set(raw("GALLERY_HOSTS")),
        public_url=raw("GALLERY_PUBLIC_URL"),
        grace=num("GALLERY_DELETE_GRACE", 60.0, 0.0, 3600.0),
        session_days=int(num("GALLERY_SESSION_DAYS", 7, 1, 90, int)),
        csp=flag("GALLERY_CSP", True),
        audit_days=int(num("GALLERY_AUDIT_DAYS", 90, 1, 3650, int)),
        bind=raw("GALLERY_BIND", "127.0.0.1"),
        bad=tuple(bad),
    )


def team_issuer(team: str) -> str | None:
    """`<team>`, `<team>.cloudflareaccess.com` or `https://<team>.cloudflareaccess.com` -> the issuer URL, else None."""
    v = (team or "").strip().rstrip("/")
    if v.lower().startswith("https://"):
        v = v[len("https://"):]
    v = v.lower()
    if v and "." not in v:
        v += ".cloudflareaccess.com"
    if not re.fullmatch(r"[a-z0-9-]+\.cloudflareaccess\.com", v):
        return None
    return "https://" + v


def public_authority(url: str) -> str | None:
    """`host[:port]` of GALLERY_PUBLIC_URL, lower case, or None when it is empty or malformed."""
    if not url:
        return None
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname or p.path not in ("", "/") or p.query or p.fragment \
            or p.username or p.password:
        return None
    host = p.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def problem(cfg: GalleryConfig) -> str | None:
    """Why the gallery cannot start (a short code), or None. Fails closed."""
    if cfg.bad:
        return "bad-value:" + cfg.bad[0]
    if cfg.auth not in MODES:
        return "auth-mode"
    if cfg.auth == "password" and len(cfg.token) < TOKEN_MIN:
        return "token-short"
    if cfg.auth == "access" and (team_issuer(cfg.team) is None or not cfg.aud):
        return "access-settings"
    if cfg.public_url and public_authority(cfg.public_url) is None:
        return "public-url"
    if cfg.bind != "localhost":
        try:
            ipaddress.ip_address(cfg.bind)
        except ValueError:
            return "bind-address"
    return None
