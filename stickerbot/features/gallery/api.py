"""JSON handlers. Reads come straight from SQLite on the event-loop thread; mutations are only ever queued through
`app.request` (the one worker runs them), inside one transaction together with the audit row. No handler waits for a
job and none calls Telegram."""
from __future__ import annotations

import hmac
import json
import logging
import re
import sqlite3
from typing import Any

from aiohttp import web

from ... import ops
from ...keywords import emoji_words, split_emoji, tokens
from ...ops import parse_tags
from ...redact import redact
from . import auth, files
from .common import (APP, COOKIE_KEY, MAX_IDS, MAX_PENDING, RATE, ST, THROTTLE, ApiError, IDENT, ROLE, can)

log = logging.getLogger("stickerbot.gallery")

DDL = """
CREATE TABLE IF NOT EXISTS gallery_audit (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    identity TEXT NOT NULL,
    role     TEXT NOT NULL,
    op       TEXT NOT NULL,
    batch    INTEGER,
    n        INTEGER NOT NULL DEFAULT 0,
    ids      TEXT NOT NULL DEFAULT '[]',
    args     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS gallery_audit_ts ON gallery_audit(ts);
"""
SEARCH_MAX = 1000
CURSOR = re.compile(r"^(?:k:(-?\d{1,15}):(\d{1,15})|o:(\d{1,7}))$")
FORMATS = ("static", "video", "animated")
VIEWS = ("active", "similar", "removed")
_warned: set[str] = set()


# --------------------------------------------------------------------------- helpers
def app_of(request: web.Request):
    return request.app[APP]


def need(request: web.Request, perm: str) -> None:
    """403 unless the caller's role grants `perm` (retag | delete | move | restore | admin)."""
    role = request[ROLE]
    ok = role == "admin" if perm == "admin" else can(request.app[ST].cfg, role).get(perm, False)
    if not ok:
        raise ApiError(403, "not allowed")


def visible(row: sqlite3.Row | None, role: str) -> bool:
    """One rule for every route that takes an id: a viewer cannot tell a removed sticker from one that never was."""
    if row is None:
        return False
    if row["status"] == "removed":
        return role == "admin"
    return row["status"] == "active"


def audit(app, identity: str, role: str, op: str, *, batch: int | None = None, n: int = 0, ids=(), args=None) -> None:
    app.store.db.execute(
        "INSERT INTO gallery_audit(ts,identity,role,op,batch,n,ids,args) VALUES(?,?,?,?,?,?,?,?)",
        (app.clock.now(), identity, role, op, batch, n, json.dumps(list(ids)), json.dumps(args or {})))


def _removed_by(value: str | None) -> str | None:
    if not value:
        return None
    if value.startswith("web:"):
        return value[4:]
    if re.search(r"\d{5,}", value):
        return "a member"             # never show a numeric Telegram user id
    return value if re.fullmatch(r"[\w .:-]{1,40}", value) else "system"


def public(app, row: sqlite3.Row, role: str) -> dict:
    """What the browser may know about a sticker: no file ids, uids, hashes, paths or numeric user ids."""
    sid = row["id"]
    admin = role == "admin"
    fmt = row["fmt"] or app.hoover.archive.format_of(row["archive"])
    has_file = files.archive_file(app, row["archive"]) is not None
    v = files.vtag(row["archive"]) if has_file else ""
    sim = row["similar_to"]
    if sim is not None and not visible(app.store.sticker(sim), role):
        sim = None
    try:
        keywords = app.requests.keywords(row)
    except Exception:  # noqa: BLE001 - a display field must never break the listing
        keywords = []
    out: dict[str, Any] = {
        "id": sid, "status": row["status"], "pack": row["pack_name"], "format": fmt,
        "emoji": split_emoji(row["emoji"]), "tags": parse_tags(row["tags"]), "keywords": keywords,
        "source_set": row["set_name"], "source_title": row["set_title"], "added_by": row["adder_name"],
        "added_at": app.store.known_added_at(row), "uses": row["use_count"], "origin": row["origin"],
        "pending": row["pending"], "similar_to": sim,
        "media": f"/media/{sid}?v={v}" if has_file else None,
        "thumb": f"/thumb/{sid}?v={v}" if has_file and fmt != "animated" else None,
        "lottie": f"/media/{sid}/lottie?v={v}" if has_file and fmt == "animated" else None,
    }
    if admin:
        out.update(caption=row["caption"], dup_of=row["dup_of"], removed_at=row["removed_at"],
                   removed_reason=row["removed_reason"], removed_by=_removed_by(row["removed_by"]),
                   lingering=row["status"] == "removed" and app.catalog.has_pending_delete(sid))
    return out


def _int_param(request: web.Request, name: str, default: int, lo: int, hi: int) -> int:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        raise ApiError(400, f"{name} must be a number")
    return max(lo, min(hi, int(raw)))


async def _body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "body is not valid JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    return body


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# --------------------------------------------------------------------------- session
async def login(request: web.Request) -> web.Response:
    app, st = app_of(request), request.app[ST]
    throttle = request.app[THROTTLE]
    wait = throttle.retry_after()
    if wait > 0:
        raise ApiError(429, "too many attempts", retry_after=int(wait) + 1)
    body = await _body(request)
    token = body.get("token")
    if not isinstance(token, str) or not hmac.compare_digest(token.encode(), st.cfg.token.encode()):
        locked = throttle.failure()
        audit(app, "anon", "none", "login-failed")
        if locked:
            await app.alert("gallery-login", "gallery: 5 failed logins, login locked for 300 s", key="gallery-login")
        raise ApiError(401, "wrong password")
    throttle.success()
    await app.resolve("gallery-login")
    audit(app, "password", "admin", "login")
    resp = web.json_response({"ok": True})
    resp.set_cookie(auth.COOKIE, auth.make_cookie(request.app[COOKIE_KEY], app.clock.now(), st.cfg.session_days),
                    max_age=st.cfg.session_days * 86400, httponly=True, samesite="Strict", path="/",
                    secure=bool(request.secure))
    return resp


async def logout(request: web.Request) -> web.Response:
    audit(app_of(request), request[IDENT], request[ROLE], "logout")
    resp = web.json_response({"ok": True})
    resp.del_cookie(auth.COOKIE, path="/")
    return resp


async def me(request: web.Request) -> web.Response:
    st = request.app[ST]
    return web.json_response({"user": request[IDENT], "auth": st.cfg.auth, "role": request[ROLE],
                              "can": can(st.cfg, request[ROLE]), "grace": st.cfg.grace,
                              "search": callable(app_of(request).services.get("search"))})


# --------------------------------------------------------------------------- reads
async def list_packs(request: web.Request) -> web.Response:
    store = app_of(request).store
    frozen = store.frozen_names()
    return web.json_response({"packs": [
        {"name": p["name"], "title": p["title"], "count": p["count"], "full": bool(p["full"]), "index": p["idx"],
         "frozen": p["name"] in frozen} for p in store.packs()]})


def _filters(request: web.Request, role: str, view: str, words: bool = True) -> tuple[list[str], list[Any]]:
    q = request.query.get("q", "").strip()[:100]
    pack, fmt = request.query.get("pack") or None, request.query.get("format") or None
    if fmt not in (None, *FORMATS):
        raise ApiError(400, "format must be static, video or animated")
    where = ["status=?"]
    args: list[Any] = ["removed" if view == "removed" else "active"]
    if view == "similar":
        where.append("similar_to IS NOT NULL")
    if pack:
        where.append("pack_name=?")
        args.append(pack)
    if fmt:
        where.append("fmt=?")
        args.append(fmt)
    cols = ["emoji", "tags", "set_title", "set_name", "adder_name"] + (["caption"] if role == "admin" else [])
    for word in (q.split()[:8] if words else []):
        where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in cols) + ")")
        args += [_like(word)] * len(cols)
    return where, args


def _search_ids(app, q: str) -> list[int] | None:
    """Ranked ids from the optional `search` service, or None (absent, raising or malformed: use LIKE)."""
    svc = app.services.get("search")
    if not callable(svc) or not q.strip():
        return None
    try:
        ids = svc(q, limit=SEARCH_MAX)
        ids = [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]
    except Exception as e:  # noqa: BLE001
        if "search" not in _warned:
            _warned.add("search")
            log.warning("gallery: the search service failed (%s); using plain matching", type(e).__name__)
        return None
    return ids[:SEARCH_MAX]


async def list_stickers(request: web.Request) -> web.Response:
    app, role = app_of(request), request[ROLE]
    view = request.query.get("view", "active")
    if view not in VIEWS:
        raise ApiError(400, "unknown view")
    if view == "removed" and role != "admin":
        raise ApiError(403, "not allowed")
    limit = _int_param(request, "limit", 60, 1, 200)
    cursor = request.query.get("cursor")
    m = CURSOR.match(cursor) if cursor else None
    if cursor and not m:
        raise ApiError(400, "bad cursor")
    where, args = _filters(request, role, view)
    db = app.store.db
    q = request.query.get("q", "").strip()[:100]
    ids_ranked = _search_ids(app, q) if view != "removed" else None
    truncated = False
    if ids_ranked is not None:
        offset = int(m.group(3)) if m and m.group(3) else 0
        truncated = len(ids_ranked) >= SEARCH_MAX
        where, args = _filters(request, role, view, words=False)
        found = {r["id"] for r in db.execute(
            f"SELECT id FROM stickers WHERE {' AND '.join(where)} AND id IN ({','.join('?' * len(ids_ranked))})",
            (*args, *ids_ranked)).fetchall()} if ids_ranked else set()
        ordered = [i for i in ids_ranked if i in found]
        page_ids = ordered[offset:offset + limit]
        nxt = f"o:{offset + limit}" if len(ordered) > offset + limit else None
    elif view == "removed":
        offset = int(m.group(3)) if m and m.group(3) else 0
        page_ids = [r["id"] for r in db.execute(
            f"SELECT id FROM stickers WHERE {' AND '.join(where)} ORDER BY COALESCE(removed_at,0) DESC, id DESC "
            "LIMIT ? OFFSET ?", (*args, limit + 1, offset)).fetchall()]
        nxt = f"o:{offset + limit}" if len(page_ids) > limit else None
        page_ids = page_ids[:limit]
    else:
        if m and m.group(3):
            raise ApiError(400, "bad cursor")
        if m:
            where.append("(COALESCE(ord,id) < ? OR (COALESCE(ord,id) = ? AND id < ?))")
            args += [int(m.group(1)), int(m.group(1)), int(m.group(2))]
        rows = db.execute(
            f"SELECT id, COALESCE(ord,id) o FROM stickers WHERE {' AND '.join(where)} "
            "ORDER BY COALESCE(ord,id) DESC, id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        nxt = f"k:{rows[limit - 1]['o']}:{rows[limit - 1]['id']}" if len(rows) > limit else None
        page_ids = [r["id"] for r in rows[:limit]]
    items = []
    for i in page_ids:
        row = app.store.sticker(i)
        if visible(row, role):
            items.append(public(app, row, role))
    return web.json_response({"items": items, "next": nxt, "truncated": truncated})


def _sticker(request: web.Request) -> sqlite3.Row:
    row = app_of(request).store.sticker(int(request.match_info["id"]))
    if not visible(row, request[ROLE]):
        raise ApiError(404, "not found")
    return row


async def get_sticker(request: web.Request) -> web.Response:
    return web.json_response(public(app_of(request), _sticker(request), request[ROLE]))


# --------------------------------------------------------------------------- validation
def clean_emoji(value: Any) -> str:
    """A list of 1-20 emoji -> the joined string `op retag` takes (it splits it again)."""
    if not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise ApiError(400, "emoji must be a list of 1-20 emoji")
    ew, out = emoji_words(), []
    for e in value:
        parts = split_emoji(e) if isinstance(e, str) and len(e) <= 32 else []
        if len(parts) != 1 or not ew.is_emoji(parts[0]):
            raise ApiError(400, "emoji must be a list of 1-20 emoji")
        out.append(parts[0])
    return "".join(dict.fromkeys(out))


def clean_tags(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > 30 or not all(isinstance(t, str) and len(t) <= 64 for t in value):
        raise ApiError(400, "at most 30 tags of up to 32 characters")
    out: list[str] = []
    for entry in value:
        out += tokens(entry)           # splits on commas, spaces and punctuation: a tag never holds a comma
    out = list(dict.fromkeys(out))
    if len(out) > 30 or any(len(t) > 32 for t in out):
        raise ApiError(400, "at most 30 tags of up to 32 characters")
    return out


def _retag_args(body: dict, allowed: set[str]) -> dict:
    if set(body) - allowed:
        raise ApiError(400, "unknown field")
    args: dict[str, Any] = {}
    if "emoji" in body:
        args["emoji"] = clean_emoji(body["emoji"])
    for k in ("tags", "add_tags", "remove_tags"):
        if k in body:
            args[k] = clean_tags(body[k])
    if not args or ("tags" in args and ("add_tags" in args or "remove_tags" in args)):
        raise ApiError(400, "send emoji and tags, or emoji and add_tags / remove_tags")
    return args


def _ids(body: dict, op: str) -> list[int]:
    ids, mx = body.get("ids"), MAX_IDS[op]
    if (not isinstance(ids, list) or not 1 <= len(ids) <= mx
            or not all(isinstance(i, int) and not isinstance(i, bool) and 0 < i < 2 ** 53 for i in ids)
            or len(set(ids)) != len(ids)):
        raise ApiError(400, f"ids must be a list of 1-{mx} sticker ids")
    return ids


def _check_move(app, ids: list[int], to_pack: Any) -> list[int]:
    if not isinstance(to_pack, str):
        raise ApiError(400, "unknown target pack")
    pack = app.store.pack(to_pack)
    if pack is None:
        raise ApiError(400, "unknown target pack")
    if to_pack in app.store.frozen_names():
        raise ApiError(409, "rebuild in progress")
    if pack["full"]:
        raise ApiError(409, "that pack is full")
    keep = []
    for i in ids:
        row = app.store.sticker(i)
        if row is None or row["pack_name"] != to_pack:
            keep.append(i)                  # unknown ids are reported by app.request
    if not keep:
        raise ApiError(400, "those stickers are already in that pack")
    room = app.cfg.pack_limit - pack["count"]
    if len(keep) > room:
        raise ApiError(409, f"that pack has room for {max(room, 0)} more")
    return keep


# --------------------------------------------------------------------------- mutations
def _run(request: web.Request, op: str, ids: list[int], args: dict) -> web.Response:
    app, st = app_of(request), request.app[ST]
    ident, role = request[IDENT], request[ROLE]
    if app.store.queue_size() + len(ids) > MAX_PENDING:
        raise ApiError(429, "the queue is busy; try again when it has drained")
    core = {"delete": "remove"}.get(op, op)
    delay = st.cfg.grace if op == "delete" else 0
    rargs = {"reason": "gallery"} if op == "delete" else dict(args)
    try:
        with app.store.tx():
            batch = app.request(core, ids, by="web:" + ident, args=rargs or None, priority=5, delay=delay)
            audit(app, ident, role, op, batch=batch, n=len(ids), ids=ids, args=rargs)
    except ops.Unknown as e:
        raise ApiError(404, "unknown sticker ids", ids=e.ids[:20]) from None
    except ops.Busy as e:
        raise ApiError(409, "already queued", ids=e.ids[:20]) from None
    except ValueError:
        log.warning("gallery: %s refused by the core (bad request)", op)
        raise ApiError(400, "bad request") from None
    log.info("gallery: %s n=%d batch=%d by=%s", op, len(ids), batch, auth.ident_tag(ident))
    out: dict[str, Any] = {"batch": batch, "queued": len(ids)}
    if op == "delete":
        out["grace"] = delay
    return web.json_response(out, status=202)


async def patch_sticker(request: web.Request) -> web.Response:
    need(request, "retag")
    sid = int(request.match_info["id"])
    body = await _body(request)
    args = _retag_args(body, {"emoji", "tags"})
    return _run(request, "retag", [sid], args)


async def bulk(request: web.Request) -> web.Response:
    body = await _body(request)
    op = body.get("op")
    if op not in MAX_IDS:
        raise ApiError(400, "op must be retag, delete, move or restore")
    need(request, op)
    ids = _ids(body, op)
    app = app_of(request)
    if op == "retag":
        args = _retag_args({k: v for k, v in body.items() if k not in ("op", "ids")},
                           {"emoji", "tags", "add_tags", "remove_tags"})
    elif op == "move":
        if set(body) - {"op", "ids", "to_pack"}:
            raise ApiError(400, "unknown field")
        ids = _check_move(app, ids, body.get("to_pack"))
        args = {"to_pack": body["to_pack"]}
    else:
        if set(body) - {"op", "ids"}:
            raise ApiError(400, "unknown field")
        args = {}
    return _run(request, op, ids, args)


# --------------------------------------------------------------------------- batches, queue, audit
def batch_json(info: dict, role: str) -> dict:
    out = {"id": info["id"], "op": info["op"], "total": info["total"], "ok": info["ok"], "dup": info["dup"],
           "failed": info["failed"], "cancelled": info["cancelled"], "done": info["finished"] is not None,
           "errors": [redact(str(e)) for e in info["errors"][:20]], "created": info["created"],
           "finished": info["finished"]}
    if role == "admin":
        out["by"] = (info["by"] or "")[4:]
    return out


def _batch_visible(info: dict | None, request: web.Request) -> bool:
    by = (info or {}).get("by") or ""
    return bool(info) and by.startswith("web:") and (request[ROLE] == "admin" or by == "web:" + request[IDENT])


async def get_batch(request: web.Request) -> web.Response:
    info = app_of(request).batch_info(int(request.match_info["id"]))
    if not _batch_visible(info, request):
        raise ApiError(404, "not found")
    return web.json_response(batch_json(info, request[ROLE]))


async def cancel_batch(request: web.Request) -> web.Response:
    app, bid = app_of(request), int(request.match_info["id"])
    if not _batch_visible(app.batch_info(bid), request):
        raise ApiError(404, "not found")
    with app.store.tx():
        n = app.cancel_batch(bid)
        audit(app, request[IDENT], request[ROLE], "cancel", batch=bid, n=n)
    return web.json_response({"cancelled": n})


async def queue(request: web.Request) -> web.Response:
    app = app_of(request)
    prog = app.hoover.progress()
    since = app.clock.now() - 600
    rows = app.store.db.execute(
        'SELECT id FROM batches WHERE "by" LIKE \'web:%\' AND (finished IS NULL OR finished>?) ORDER BY id DESC LIMIT 40',
        (since,)).fetchall()
    batches = []
    for r in rows:
        info = app.batch_info(r["id"])
        if _batch_visible(info, request):
            batches.append(batch_json(info, request[ROLE]))
    return web.json_response({"jobs": prog["queued"], "bulk": prog["bulk"], "running": prog["running_op"],
                              "flood_until": app.hoover.flood_until(),
                              "rebuild": bool(app.store.frozen_names()), "batches": batches[:20]})


async def audit_list(request: web.Request) -> web.Response:
    need(request, "admin")
    app = app_of(request)
    limit = _int_param(request, "limit", 50, 1, 200)
    rows = app.store.db.execute("SELECT * FROM gallery_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return web.json_response({"items": [{"ts": r["ts"], "who": r["identity"], "role": r["role"], "op": r["op"],
                                         "n": r["n"], "batch": r["batch"]} for r in rows]})
