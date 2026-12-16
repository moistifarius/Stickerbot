"""Small ComfyUI client: upload a picture, run the core background-removal nodes, fetch the RGBA result, scrub.

Core nodes only (LoadBackgroundRemovalModel, RemoveBackground), one model file, no custom node.
Every failure is an `Uncut(reason)`; the caller then adds the photo as it is.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

import aiohttp

MODEL_DEFAULT = "birefnet.safetensors"
CLIENT_ID = "stickerbot"
OUTPUT_NODE = "6"
POLL = 0.5
TIMEOUTS = {"probe": 5.0, "queue": 3.0, "upload": 15.0, "prompt": 15.0, "history": 10.0, "view": 30.0, "clean": 3.0}
CLEAN_BUDGET = 15.0
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_FRAMES = 40
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

# 1x1 transparent PNG: ComfyUI has no endpoint that deletes temp files, so ours are overwritten with this.
BLANK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


class Uncut(Exception):
    """No cut-out was made. reason: busy | down | model | failed | timeout"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason, detail)
        self.reason, self.detail = reason, detail


@dataclass
class Ticket:
    """One request of ours and the temp files it may have left on the server."""
    id: str
    files: list[str] = field(default_factory=list)

    @classmethod
    def new(cls, rng) -> "Ticket":
        i = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        return cls(i, [f"sb_{i}.png"])

    @classmethod
    def from_state(cls, d: object) -> "Ticket | None":
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("files"), list):
            return None
        try:
            if str(uuid.UUID(d["id"])) != d["id"]:
                return None
        except ValueError:
            return None
        return cls(d["id"], [f for f in d["files"] if isinstance(f, str) and NAME_RE.match(f)])

    def as_state(self) -> dict:
        return {"id": self.id, "files": list(self.files)}

    @property
    def upload_name(self) -> str:
        return f"sb_{self.id}.png"


def build_video_workflow(video_ref: str, model: str) -> dict:
    """The same graph fed with every frame of an uploaded clip as one image batch."""
    g = build_workflow(video_ref, model)
    g["1"] = {"class_type": "LoadVideo", "inputs": {"file": video_ref}}
    g["7"] = {"class_type": "GetVideoComponents", "inputs": {"video": ["1", 0]}}
    g["3"]["inputs"]["image"] = g["5"]["inputs"]["image"] = ["7", 0]
    return g


def build_workflow(image_ref: str, model: str) -> dict:
    """RemoveBackground returns a FOREGROUND mask; JoinImageWithAlpha wants its inverse (node 4)."""
    return {
        "1": {"class_type": "LoadImage", "inputs": {"image": image_ref}},
        "2": {"class_type": "LoadBackgroundRemovalModel", "inputs": {"bg_removal_name": model}},
        "3": {"class_type": "RemoveBackground", "inputs": {"bg_removal_model": ["2", 0], "image": ["1", 0]}},
        "4": {"class_type": "InvertMask", "inputs": {"mask": ["3", 0]}},
        "5": {"class_type": "JoinImageWithAlpha", "inputs": {"image": ["1", 0], "alpha": ["4", 0]}},
        "6": {"class_type": "PreviewImage", "inputs": {"images": ["5", 0]}},
    }


class Comfy:
    def __init__(self, http: Callable[[], aiohttp.ClientSession], clock, base_url: str,
                 model: str = MODEL_DEFAULT) -> None:
        self.http, self.clock, self.base, self.model = http, clock, base_url.rstrip("/"), model
        self.model_ok: bool | None = None

    # ------------------------------------------------------------- plumbing
    async def _req(self, method: str, path: str, kind: str, **kw):
        """-> (status, body bytes). Transport errors become Uncut('down'). No redirects, size-capped body."""
        try:
            async with self.http().request(method, self.base + path, allow_redirects=False,
                                           timeout=aiohttp.ClientTimeout(total=TIMEOUTS[kind]), **kw) as r:
                limit = MAX_RESULT_BYTES if kind == "view" else MAX_JSON_BYTES
                parts, total = [], 0
                async for chunk in r.content.iter_chunked(65536):    # read() alone returns only what has arrived so far
                    total += len(chunk)
                    if total > limit:
                        return r.status, b""
                    parts.append(chunk)
                return r.status, b"".join(parts)
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
            raise Uncut("down", type(e).__name__) from e

    @staticmethod
    def _json(body: bytes):
        try:
            j = json.loads(body)
        except ValueError:
            return {}
        return j if isinstance(j, dict) else {}

    # ---------------------------------------------------------------- calls
    async def model_listed(self) -> bool:
        st, body = await self._req("GET", "/object_info/LoadBackgroundRemovalModel", "probe")
        if st != 200:
            return False
        try:
            spec = self._json(body)["LoadBackgroundRemovalModel"]["input"]["required"]["bg_removal_name"]
            names = spec[0] if isinstance(spec[0], list) else spec[1].get("options", [])
            return self.model in names
        except (KeyError, IndexError, TypeError, AttributeError):
            return False

    async def queue(self) -> tuple[list, list]:
        st, body = await self._req("GET", "/queue", "queue")
        if st != 200:
            raise Uncut("failed", f"queue-{st}")
        j = self._json(body)
        run, pend = j.get("queue_running", []), j.get("queue_pending", [])
        if not isinstance(run, list) or not isinstance(pend, list):
            raise Uncut("failed", "queue-shape")
        return run, pend

    async def _upload(self, data: bytes, name: str, mime: str = "image/png") -> dict:
        form = aiohttp.FormData()
        form.add_field("image", data, filename=name, content_type=mime)
        form.add_field("type", "temp")
        form.add_field("overwrite", "true")
        return await self._req("POST", "/upload/image", "upload", data=form)

    async def cut(self, png: bytes, t: Ticket, *, budget: float, opened: Callable[[], None]) -> bytes:
        """RGBA PNG bytes of the cut-out, or Uncut. Whatever it leaves behind is listed in `t.files`."""
        names = await self._submit(png, t.upload_name, "image/png", build_workflow, t, budget=budget, opened=opened)
        return await self._fetch(names[0], t)

    async def cut_video(self, mp4: bytes, t: Ticket, *, budget: float, opened: Callable[[], None]) -> list[bytes]:
        """One RGBA PNG per frame of a short clip, in order, from a single batched prompt."""
        name = f"sb_{t.id}.mp4"
        t.files = [name]
        names = await self._submit(mp4, name, "video/mp4", build_video_workflow, t, budget=budget, opened=opened)
        t.files += names[1:]      # listed before fetching, so a failed download still gets them scrubbed
        return [await self._fetch(n, t) for n in names]

    async def _submit(self, data: bytes, upload_name: str, mime: str, workflow, t: Ticket, *, budget: float,
                      opened: Callable[[], None]) -> list[str]:
        """Upload, run the graph, wait; returns the names of the result files (all of them ours to scrub)."""
        deadline = time.monotonic() + budget
        run, pend = await self.queue()
        if run or pend:
            raise Uncut("busy", "preflight")
        opened()                                          # the caller records `t` BEFORE anything is uploaded
        st, body = await self._upload(data, upload_name, mime)
        if st != 200:
            raise Uncut("failed", f"upload-{st}")
        name = self._json(body).get("name")
        if name != upload_name:                           # never use a name that is not ours
            raise Uncut("failed", "upload-name")
        payload = {"prompt": workflow(f"{name} [temp]", self.model), "prompt_id": t.id, "client_id": CLIENT_ID}
        st, body = await self._req("POST", "/prompt", "prompt", json=payload)
        if st != 200:
            raise Uncut("model" if self._model_complaint(body) else "failed", f"prompt-{st}")
        entry = None
        while time.monotonic() < deadline:
            st, body = await self._req("GET", f"/history/{t.id}", "history")
            if st == 200:
                entry = self._json(body).get(t.id)
                if isinstance(entry, dict):
                    break
            await asyncio.sleep(POLL)
        if not isinstance(entry, dict):
            await self._cancel(t)
            run, pend = await self._safe_queue()
            raise Uncut("busy" if t.id in [self._qid(x) for x in pend] else "timeout", "no-result")
        status = entry.get("status") or {}
        if status.get("status_str") != "success":
            raise Uncut("failed", "job-error")
        imgs = ((entry.get("outputs") or {}).get(OUTPUT_NODE) or {}).get("images") or []
        names = []
        for img in imgs[:MAX_FRAMES]:
            img = img if isinstance(img, dict) else {}
            fname = img.get("filename")
            if not (isinstance(fname, str) and NAME_RE.match(fname) and img.get("type") == "temp"
                    and img.get("subfolder", "") == ""):
                raise Uncut("failed", "output-name")
            names.append(fname)
        if not names:
            raise Uncut("failed", "output-name")
        t.files.append(names[0])
        return names

    async def _fetch(self, fname: str, t: Ticket) -> bytes:
        if fname not in t.files:
            t.files.append(fname)
        st, data = await self._req("GET", "/view", "view",
                                   params={"filename": fname, "subfolder": "", "type": "temp"})
        if st != 200 or not data:
            raise Uncut("failed", f"view-{st}")
        return data

    @staticmethod
    def _qid(item) -> str | None:
        return item[1] if isinstance(item, list) and len(item) > 1 and isinstance(item[1], str) else None

    @staticmethod
    def _model_complaint(body: bytes) -> bool:
        text = body[:4000].decode("utf-8", "replace")
        return "bg_removal_name" in text or "LoadBackgroundRemovalModel" in text or "RemoveBackground" in text

    async def _safe_queue(self):
        try:
            return await self.queue()
        except Uncut:
            return [], []

    async def _cancel(self, t: Ticket) -> None:
        """Dequeue our prompt; interrupt only with OUR prompt id (an empty body would stop whatever is running)."""
        for path, body in (("/queue", {"delete": [t.id]}), ("/interrupt", {"prompt_id": t.id})):
            try:
                await self._req("POST", path, "clean", json=body)
            except Uncut:
                pass

    async def cleanup(self, t: Ticket, *, budget: float = CLEAN_BUDGET) -> bool:
        """Best effort: overwrite our temp files with a 1x1 PNG, drop our history entry. True when it all worked."""
        async def go() -> bool:
            ok = True
            await self._cancel(t)
            for n in dict.fromkeys(t.files):
                if not NAME_RE.match(n):
                    continue
                try:
                    st, _ = await self._upload(BLANK_PNG, n)
                    ok = ok and st == 200
                except Uncut:
                    ok = False
            try:
                st, _ = await self._req("POST", "/history", "clean", json={"delete": [t.id]})
                ok = ok and st == 200
            except Uncut:
                ok = False
            return ok
        try:
            return await asyncio.wait_for(go(), budget)
        except asyncio.TimeoutError:
            return False
