"""A fake ComfyUI (aiohttp, in the running loop) for the cutout tests. The real one is never contacted."""
from __future__ import annotations

import asyncio
import io
import json
import uuid

from aiohttp import web
from PIL import Image, ImageDraw


def subject_png(size, share="mid") -> bytes:
    """What the model returns: the picture with alpha. mid = a centred block, none = all clear, all = all opaque."""
    w, h = size
    im = Image.new("RGBA", size, (200, 30, 30, 255))
    a = Image.new("L", size, 0 if share != "all" else 255)
    if share == "mid":
        ImageDraw.Draw(a).rectangle((w // 4, h // 4, 3 * w // 4, 3 * h // 4), fill=255)
    im.putalpha(a)
    buf = io.BytesIO()
    im.save(buf, "PNG", pnginfo=None)
    return buf.getvalue()


class FakeComfy:
    """mode: ok | busy | model_missing | prompt_error | job_error | slow | no_output | junk_png | mask_none |
    mask_all | bad_name | http500"""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.requests: list[tuple[str, str]] = []
        self.files: dict[str, bytes] = {}
        self.history: dict[str, dict] = {}
        self.uploads: list[tuple[str, bytes]] = []
        self.prompts: list[dict] = []
        self.runner = None
        self.url = ""

    async def start(self):
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_get("/queue", self.queue)
        app.router.add_post("/queue", self.ok_json)
        app.router.add_post("/interrupt", self.ok_json)
        app.router.add_get("/object_info/LoadBackgroundRemovalModel", self.object_info)
        app.router.add_post("/upload/image", self.upload)
        app.router.add_post("/prompt", self.prompt)
        app.router.add_get("/history/{pid}", self.hist)
        app.router.add_post("/history", self.hist_delete)
        app.router.add_get("/view", self.view)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self

    async def stop(self):
        await self.runner.cleanup()

    def paths(self):
        return [p for _, p in self.requests]

    # ---- handlers
    async def ok_json(self, req):
        self.requests.append((req.method, req.path))
        body = await req.json()
        self.last_body = body
        return web.json_response({})

    async def queue(self, req):
        self.requests.append(("GET", "/queue"))
        busy = self.mode == "busy"
        return web.json_response({"queue_running": [[0, "other"]] if busy else [], "queue_pending": []})

    async def object_info(self, req):
        self.requests.append(("GET", req.path))
        if self.mode == "model_missing":
            return web.json_response({})
        return web.json_response({"LoadBackgroundRemovalModel": {"input": {"required": {
            "bg_removal_name": [["birefnet.safetensors"], {}]}}}})

    async def upload(self, req):
        self.requests.append(("POST", "/upload/image"))
        if self.mode == "http500" and not self.uploads:
            return web.Response(status=500)
        form = await req.post()
        f = form["image"]
        data = f.file.read()
        self.uploads.append((f.filename, data))
        assert form["type"] == "temp"
        self.files[f.filename] = data
        return web.json_response({"name": f.filename, "subfolder": "", "type": "temp"})

    async def prompt(self, req):
        self.requests.append(("POST", "/prompt"))
        body = await req.json()
        self.prompts.append(body)
        if self.mode == "prompt_error":
            return web.json_response({"error": {"type": "prompt_outputs_failed_validation"},
                                      "node_errors": {"2": {"errors": [{"extra_info": {"input_name": "bg_removal_name"}}]}}},
                                     status=400)
        pid = body["prompt_id"]
        if self.mode == "slow":
            return web.json_response({"prompt_id": pid})
        inputs = body["prompt"]["1"]["inputs"]
        if "file" in inputs:                                  # a clip: one result picture per frame
            assert self.files[inputs["file"].split(" [")[0]][4:8] == b"ftyp"
            names = [f"ComfyUI_temp_v{i}_{uuid.uuid4().hex[:6]}_.png" for i in range(4)]
            share = {"mask_none": "none", "mask_all": "all"}.get(self.mode, "mid")
            for n in names:
                self.files[n] = subject_png((64, 48), share)
            self.history[pid] = {"status": {"status_str": "success"}, "outputs": {"6": {"images": [
                {"filename": n, "subfolder": "", "type": "temp"} for n in names]}}}
            return web.json_response({"prompt_id": pid})
        ref = inputs["image"].split(" [")[0]
        size = Image.open(io.BytesIO(self.files[ref])).size
        if self.mode == "job_error":
            self.history[pid] = {"status": {"status_str": "error", "messages": []}, "outputs": {}}
            return web.json_response({"prompt_id": pid})
        out_name = f"ComfyUI_temp_{uuid.uuid4().hex[:6]}_00001_.png"
        share = {"mask_none": "none", "mask_all": "all"}.get(self.mode, "mid")
        self.files[out_name] = b"not a png" if self.mode == "junk_png" else subject_png(size, share)
        images = [] if self.mode == "no_output" else [{"filename": "../../etc/x" if self.mode == "bad_name" else out_name,
                                                       "subfolder": "", "type": "temp"}]
        self.history[pid] = {"status": {"status_str": "success"}, "outputs": {"6": {"images": images}}}
        return web.json_response({"prompt_id": pid})

    async def hist(self, req):
        self.requests.append(("GET", "/history/<id>"))
        pid = req.match_info["pid"]
        return web.json_response({pid: self.history[pid]} if pid in self.history else {})

    async def hist_delete(self, req):
        self.requests.append(("POST", "/history"))
        for pid in (await req.json()).get("delete", []):
            self.history.pop(pid, None)
        return web.json_response({})

    async def view(self, req):
        self.requests.append(("GET", "/view"))
        name = req.query["filename"]
        if self.mode == "http500":
            return web.Response(status=500)
        if self.mode == "chunked" and name in self.files:      # a real server sends a big body in pieces
            resp = web.StreamResponse()
            await resp.prepare(req)
            data = self.files[name]
            step = max(1, len(data) // 8)
            for i in range(0, len(data), step):
                await resp.write(data[i:i + step])
                await asyncio.sleep(0.02)
            await resp.write_eof()
            return resp
        return web.Response(body=self.files[name]) if name in self.files else web.Response(status=404)
