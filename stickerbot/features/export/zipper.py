"""Builds one export zip. Runs in a worker thread: receives plain data only, never the store or the app."""
from __future__ import annotations

import json
import os
import time
import zipfile
from pathlib import Path


def _date(at: float) -> tuple:
    return time.gmtime(max(at, 315_532_800))[:6]       # zip dates start in 1980


def build(dest: Path, files: list[tuple[int, str, str]], head: dict, metas: list[dict], at: float) -> tuple[int, list[int]]:
    """Write `<dest>.tmp`, then rename to `dest`. `files`: (sticker_id, arcname, absolute path) in order, stored
    uncompressed. A file that cannot be read is skipped: its meta gets file=None, not_archived="missing-file".
    The last entry is manifest.json (deflated). Returns (size of dest, ids skipped)."""
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".tmp")
    skipped: list[int] = []
    by_id = {m["id"]: m for m in metas}
    date = _date(at)
    with zipfile.ZipFile(tmp, "w", allowZip64=True) as zf:
        for sid, arc, path in files:
            try:
                data = Path(path).read_bytes()
            except OSError:
                skipped.append(sid)
                m = by_id.get(sid)
                if m is not None:
                    m.update(file=None, not_archived="missing-file", size=None)
                continue
            zi = zipfile.ZipInfo(arc, date_time=date)
            zi.compress_type = zipfile.ZIP_STORED
            zi.external_attr = 0o644 << 16
            zf.writestr(zi, data)
        manifest = dict(head)
        manifest["stickers"] = metas
        manifest["not_archived"] = [{"id": m["id"], "pack": m["pack"], "pos": m["pos"], "why": m["not_archived"]}
                                    for m in metas if m.get("not_archived")]
        zi = zipfile.ZipInfo("manifest.json", date_time=date)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = 0o644 << 16
        zf.writestr(zi, json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8"))
    os.replace(tmp, dest)
    return dest.stat().st_size, skipped
