"""Gallery: media, lottie and thumbnails come only from the archive by id, with containment, caching and Range."""
import gzip
import os
import shutil
import subprocess

import pytest
from PIL import Image

import helpers as hp
from helpers import run
from stickerbot.features.gallery import files

import support_gallery as sg
from support_gallery import client, hoover, make, password_env, password_session, sid


def archive_of(t, i):
    return t.cfg.archive_dir / t.store.sticker(i)["archive"]


def test_media_is_served_from_the_archive_with_the_right_type_range_and_etag(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a")
        await hoover(t, "b", animated=True)
        await hoover(t, "c", video=True)
        async with client(t) as c:
            s = await password_session(c, t)
            for uid, ctype in (("a", "image/webp"), ("b", "application/x-tgsticker"), ("c", "video/webm")):
                i = sid(t, uid)
                r = await s.get(f"/media/{i}")
                assert r.status == 200 and r.headers["Content-Type"] == ctype
                assert await r.read() == archive_of(t, i).read_bytes()
                assert r.headers["X-Content-Type-Options"] == "nosniff"
            i = sid(t, "a")
            full = archive_of(t, i).read_bytes()
            r = await s.get(f"/media/{i}", headers={"Range": "bytes=0-9"})
            assert r.status == 206 and await r.read() == full[:10] and r.headers["Content-Range"].startswith("bytes 0-9/")
            r = await s.get(f"/media/{i}")
            etag = r.headers["ETag"]
            r = await s.get(f"/media/{i}", headers={"If-None-Match": etag})
            assert r.status == 304 and "Content-Security-Policy" in r.headers        # headers also land on a 304
            r = await c.request("HEAD", f"/media/{i}")
            assert r.status == 200 and (await r.read()) == b""
    run(go())


def test_cache_headers_depend_on_the_version_tag_and_the_row_state(tmp_path):
    t = make(tmp_path, password_env(GALLERY_DELETE_GRACE="0"))

    async def go():
        await t.h.start()
        await hoover(t, "a", "b")
        i = sid(t, "a")
        async with client(t) as c:
            s = await password_session(c, t)
            item = await (await s.get(f"/api/stickers/{i}")).json()
            assert (await s.get(item["media"])).headers["Cache-Control"] == "private, max-age=31536000, immutable"
            assert (await s.get(item["thumb"])).headers["Cache-Control"] == "private, max-age=31536000, immutable"
            assert (await s.get(f"/media/{i}")).headers["Cache-Control"] == "private, no-cache"
            assert (await s.get(f"/media/{i}?v=00000000")).headers["Cache-Control"] == "private, no-cache"
            await s.bulk("delete", [i])
            await t.drain()
            assert (await s.get(item["media"])).headers["Cache-Control"] == "private, no-store"
    run(go())


@pytest.mark.parametrize("poison", ["../../../etc/passwd", "/etc/passwd", "ab/../../outside.webp", "", "..", ".",
                                    "a\x00b.webp", "link/secret.webp", "dir"])
def test_a_poisoned_archive_value_never_serves_anything_outside_the_archive(tmp_path, poison):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a")
        i = sid(t, "a")
        outside = tmp_path / "outside.webp"
        outside.write_bytes(b"SECRET-OUTSIDE")
        root = t.cfg.archive_dir
        (root / "link").mkdir(exist_ok=True)
        os.symlink(outside, root / "link" / "secret.webp")
        (root / "dir").mkdir(exist_ok=True)
        t.store.db.execute("UPDATE stickers SET archive=?, thumb=NULL WHERE id=?", (poison, i))
        async with client(t) as c:
            s = await password_session(c, t)
            for path in (f"/media/{i}", f"/media/{i}/lottie", f"/thumb/{i}"):
                r = await s.get(path)
                assert r.status == 404, (poison, path)
                assert b"SECRET" not in await r.read() and b"root:" not in await r.read()
            item = await (await s.get(f"/api/stickers/{i}")).json()
            assert item["media"] is None and item["thumb"] is None                    # the page shows "not archived yet"
    run(go())


def test_lottie_is_sent_gzip_to_browsers_and_inflated_for_others(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a", animated=True)
        await hoover(t, "b")
        i = sid(t, "a")
        raw = archive_of(t, i).read_bytes()
        async with client(t) as c:
            s = await password_session(c, t)
            item = await (await s.get(f"/api/stickers/{i}")).json()
            assert item["lottie"].startswith(f"/media/{i}/lottie?v=") and item["thumb"] is None and item["format"] == "animated"
            r = await c.get(item["lottie"], headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
            assert r.status == 200 and r.headers["Content-Type"] == "application/json"
            assert r.headers["Content-Encoding"] == "gzip" and r.headers["Vary"] == "Accept-Encoding"
            assert await r.read() == raw
            r = await c.get(item["lottie"], headers={"Accept-Encoding": "identity"})
            assert r.status == 200 and "Content-Encoding" not in r.headers
            assert (await r.json())["layers"] == []
            assert (await s.get(f"/media/{sid(t, 'b')}/lottie")).status == 404            # not a .tgs
            assert (await s.get(f"/thumb/{i}")).status == 404                              # the page renders lottie itself
    run(go())


def test_a_gzip_bomb_in_the_archive_is_not_inflated(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a", animated=True)
        i = sid(t, "a")
        archive_of(t, i).write_bytes(gzip.compress(b"0" * (9 * 1024 * 1024)))
        async with client(t) as c:
            s = await password_session(c, t)
            r = await c.get(f"/media/{i}/lottie", headers={"Accept-Encoding": "identity"})
            assert r.status == 404
            archive_of(t, i).write_bytes(b"not gzip at all")
            assert (await c.get(f"/media/{i}/lottie", headers={"Accept-Encoding": "identity"})).status == 404
    run(go())


def test_static_thumbnail_is_made_once_cached_outside_the_archive_and_small(tmp_path, monkeypatch):
    t = make(tmp_path, password_env())
    calls = []
    real = files.static_thumb
    monkeypatch.setattr(files, "static_thumb", lambda p: calls.append(p) or real(p))

    async def go():
        await t.h.start()
        await hoover(t, "a")
        i = sid(t, "a")
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.get(f"/thumb/{i}")
            assert r.status == 200 and r.headers["Content-Type"] == "image/webp"
            body = await r.read()
            img = Image.open(__import__("io").BytesIO(body))
            assert img.format == "WEBP" and max(img.size) <= 160 and img.mode in ("RGB", "RGBA")
            await s.get(f"/thumb/{i}")
            assert len(calls) == 1
            png = tmp_path / "t.png"
            Image.new("RGBA", (300, 200), (255, 0, 0, 100)).save(png)
            small = Image.open(__import__("io").BytesIO(files.static_thumb(png)))
            assert small.size == (160, 107) and small.convert("RGBA").getpixel((5, 5))[3] < 255      # alpha survives
            cached = list((tmp_path / "gallery" / "thumbs").rglob("*.webp"))
            assert len(cached) == 1 and not str(cached[0]).startswith(str(t.cfg.archive_dir))
            assert t.store.sticker(i)["thumb"] is None                         # the catalogue column is not ours to write
    run(go())


def test_an_unreadable_image_gives_404_and_is_not_retried(tmp_path, monkeypatch):
    t = make(tmp_path, password_env())
    calls = []
    real = files.static_thumb
    monkeypatch.setattr(files, "static_thumb", lambda p: calls.append(p) or real(p))

    async def go():
        await t.h.start()
        await hoover(t, "a")
        i = sid(t, "a")
        archive_of(t, i).write_bytes(b"RIFF\x00\x00\x00\x00WEBPjunkjunk")
        async with client(t) as c:
            s = await password_session(c, t)
            assert (await s.get(f"/thumb/{i}")).status == 404
            assert (await s.get(f"/thumb/{i}")).status == 404
            assert len(calls) == 1
            assert (await s.get(f"/media/{i}")).status == 200                  # the original is still served
    run(go())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_video_thumbnail_is_the_first_frame_with_alpha(tmp_path):
    t = make(tmp_path, password_env())
    webm = tmp_path / "v.webm"
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red@0.6:s=128x128:d=0.2:r=10",
                        "-pix_fmt", "yuva420p", "-c:v", "libvpx-vp9", "-auto-alt-ref", "0", str(webm)], capture_output=True)
    if r.returncode != 0 or not webm.exists():
        pytest.skip("this ffmpeg cannot encode VP9 with alpha")

    async def go():
        await t.h.start()
        await hoover(t, "a")
        i = sid(t, "a")
        t.store.db.execute("UPDATE stickers SET fmt='video' WHERE id=?", (i,))
        data = webm.read_bytes()
        rel = t.store.sticker(i)["archive"].rsplit(".", 1)[0] + ".webm"
        (t.cfg.archive_dir / rel).write_bytes(data)
        t.store.db.execute("UPDATE stickers SET archive=? WHERE id=?", (rel, i))
        async with client(t) as c:
            s = await password_session(c, t)
            r = await s.get(f"/thumb/{i}")
            assert r.status == 200
            img = Image.open(__import__("io").BytesIO(await r.read())).convert("RGBA")
            assert max(img.size) <= 160 and img.getpixel((10, 10))[0] > 200
            assert (await s.get(f"/media/{i}")).headers["Content-Type"] == "video/webm"
    run(go())


def test_a_missing_ffmpeg_or_broken_video_gives_404_not_a_crash(tmp_path, monkeypatch):
    t = make(tmp_path, password_env())

    async def go():
        await t.h.start()
        await hoover(t, "a", video=True)
        i = sid(t, "a")
        async with client(t) as c:
            s = await password_session(c, t)
            assert (await s.get(f"/thumb/{i}")).status == 404                    # junk bytes: ffmpeg fails
            monkeypatch.setattr(files, "_run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("ffmpeg")))
            files_failed = t.app  # noqa: F841
            assert (await s.get(f"/thumb/{i}")).status == 404
    run(go())


def test_ids_that_are_not_stickers_give_404_everywhere(tmp_path):
    t = make(tmp_path, password_env())

    async def go():
        async with client(t) as c:
            s = await password_session(c, t)
            for path in ("/media/1", "/media/1/lottie", "/thumb/1", "/media/abc", "/media/1/extra", "/media/-1",
                         "/media/1234567890123", "/media/../etc/passwd", "/thumb/"):
                assert (await s.get(path)).status == 404, path
    run(go())
