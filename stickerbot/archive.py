"""Content-addressed archive of sticker files (`<dir>/<sha[:2]>/<sha>.<ext>`)."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

log = logging.getLogger("stickerbot")


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ext_of(data: bytes) -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if data[:2] == b"\x1f\x8b":
        return "tgs"
    return "bin"


FMT_BY_EXT = {"webp": "static", "png": "static", "webm": "video", "tgs": "animated"}


class Archive:
    def __init__(self, root: Path):
        self.root = Path(root)

    def rel(self, sha: str, data: bytes) -> str:
        return f"{sha[:2]}/{sha}.{ext_of(data)}"

    def put(self, data: bytes) -> tuple[str, str]:
        """Write the bytes once; return (sha256, relative path). Raises OSError on disk problems."""
        sha = sha256_of(data)
        rel = self.rel(sha, data)
        path = self.root / rel
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        return sha, rel

    def read(self, rel: str) -> bytes | None:
        try:
            return (self.root / rel).read_bytes()
        except OSError:
            return None

    def format_of(self, rel: str | None) -> str | None:
        return FMT_BY_EXT.get(rel.rsplit(".", 1)[-1]) if rel else None
