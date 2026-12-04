"""Shared small pieces: the error type, the typed keys on the web app and request, role helpers."""
from __future__ import annotations

from typing import Any

from aiohttp import web

LISTEN_PORT = 8790          # fixed inside the container; read from no setting (tests patch this to 0)
BODY_MAX = 64 * 1024
MAX_PENDING = 2000
MAX_IDS = {"retag": 500, "move": 500, "delete": 100, "restore": 100}

APP = web.AppKey("app", object)             # the bot's App
ST = web.AppKey("state", object)            # GalleryState
RATE = web.AppKey("rate", object)
THROTTLE = web.AppKey("throttle", object)
COOKIE_KEY = web.AppKey("cookie_key", bytes)
VERIFIER = web.AppKey("verifier", object)
IDENT = web.RequestKey("identity", object)  # str | None
ROLE = web.RequestKey("role", str)          # admin | viewer | none


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


class GalleryConfigError(Exception):
    """The gallery cannot be built; `str(e)` is a short code."""


def json_error(status: int, message: str, **extra: Any) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


def role_of(cfg, identity: str | None) -> str:
    if identity is None:
        return "none"
    if cfg.auth == "password":
        return "admin"
    return "admin" if identity in cfg.admins else "viewer"


def can(cfg, role: str) -> dict[str, bool]:
    admin = role == "admin"
    tagger = admin or (role == "viewer" and cfg.viewers_can_tag and bool(cfg.admins))
    return {"retag": tagger, "delete": admin, "move": admin, "restore": admin}
