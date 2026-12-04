"""Pure logic of /export: argument parsing, names, costs, captions, the manifest, the zip builder."""
import json
import random
import zipfile
from pathlib import Path

import pytest

from stickerbot.features.export import plan, zipper
from stickerbot.features.export.plan import Entry


def entry(i, size=1000, archived=True, pack="p"):
    meta = plan.sticker_meta(id=i, pack=pack, pos=i, file=f"{pack}/{i:03d}_{i}.webp" if archived else None,
                             why=None if archived else "pending", fmt="static", emoji=["😂"], tags=[], set_name=None,
                             set_title=None, added_at=None, added_by=None, caption=None, origin=None, sha256=None,
                             size=size if archived else None, dup_of=None, missing_in_pack=False)
    return Entry(i, pack, meta["file"], "/x" if archived else None, size if archived else 0,
                 None if archived else "pending", meta, plan.meta_len_of(meta))


def test_parse_args_forms():
    p = plan.parse_args
    assert p(None) == ("newest", None) and p("  ") == ("newest", None)
    assert p("all") == ("all", None) and p("ALL") == ("all", None)
    assert p("3") == ("index", 3) and p("999999") == ("index", 999999)
    assert p("1234567") == ("name", "1234567")                       # too long for an index, still a valid name
    assert p("cats_1_by_bot") == ("name", "cats_1_by_bot")
    assert p("https://t.me/addstickers/Cats_1") == ("name", "Cats_1")
    assert p("HTTP://T.ME/addstickers/x") == ("name", "x") and p("t.me/addstickers/x") == ("name", "x")
    for bad in ("a b", "3 4", "../x", "a/b", "x" * 65, "t.me/addstickers/", "t.me/addstickers/a/b", "é", "-1"):
        assert p(bad) == ("usage", None), bad
    assert p("x" * 64)[0] == "name"


def test_arcname_is_flat_safe_and_unique():
    a = plan.arcname("../evil/../p", 1, 7, ".WEBP")
    assert ".." not in a and not a.startswith("/") and a.count("/") == 1 and a.endswith("/001_7.webp")
    assert plan.arcname("p", 2, 9, ".exe").endswith(".bin") and plan.arcname("p", 2, 9, "").endswith(".bin")
    assert len({plan.arcname("p", s, i, "png") for s, i in ((1, 1), (2, 2), (3, 3))}) == 3
    assert plan.arcname("p", 1000, 5, "tgs") == "p/1000_5.tgs"


def test_cost_is_an_upper_bound_of_zip_growth(tmp_path):
    rng = random.Random(5)
    files, metas, total = [], [], 0
    for i in range(1, 40):
        size = rng.randint(1, 5000)
        f = tmp_path / f"f{i}"
        f.write_bytes(bytes(rng.getrandbits(8) for _ in range(min(size, 300))) * (size // 300 + 1))
        e = entry(i, size=f.stat().st_size, pack=f"pack_{i % 3}_by_somebot")
        files.append((i, e.arcname, str(f)))
        metas.append(dict(e.meta))
        total += e.cost
    head = {"format": plan.FORMAT, "exported_at": plan.iso(1.7e9), "scope": "all", "label": "x", "part": 1,
            "last": True, "packs": []}
    size, skipped = zipper.build(tmp_path / "out.zip", files, head, metas, 1.7e9)
    assert not skipped and size <= total + 2000


def test_fits_admits_first_entry_and_respects_limit_and_max_entries():
    big = entry(1, size=10_000_000)
    assert plan.fits(0, 0, big, 100)                                   # the first entry always fits
    assert not plan.fits(10, 1, entry(2, 500), 700) and plan.fits(10, 1, entry(2, 100), 10_000)
    assert not plan.fits(0, plan.MAX_ENTRIES, entry(2, 1), 10**9) and plan.fits(0, plan.MAX_ENTRIES - 1, entry(2, 1), 10**9)
    assert entry(3, archived=False).cost == plan.meta_len_of(entry(3, archived=False).meta) < entry(3).cost


def test_plan_and_send_split_identically():
    rng = random.Random(1)
    entries = [entry(i, size=rng.randint(100, 9000), archived=rng.random() > 0.2) for i in range(300)]
    limit = 20_000

    def planner():                                                    # the P2 loop
        parts, cost, n, out = 0, 0, 0, []
        for e in entries:
            if not plan.fits(cost, n, e, limit):
                parts, cost, n = parts + 1, 0, 0
            cost += e.cost
            n += 1
            out.append(parts)
        return parts + 1, out

    from stickerbot.features.export import select_part

    class A:                                                           # select_part over a fake app
        pass
    import stickerbot.features.export as ex
    orig = ex.pack_entries
    ex.pack_entries = lambda app, name: entries
    try:
        total, marks = planner()
        pi = oi = 0
        got, parts = [], 0
        while True:
            chosen, (pi, oi), last = select_part(A(), ["p"], pi, oi, limit)
            got += [parts] * len(chosen)
            parts += 1
            if last:
                break
        assert parts == total and got == marks
    finally:
        ex.pack_entries = orig


def test_part_filename_and_caption_rules():
    assert plan.part_filename("s_1", 1, False) == "s_1.zip"
    assert plan.part_filename("s_1", 1, True) == "s_1.part01.zip" and plan.part_filename("s_1", 12, True) == "s_1.part12.zip"
    assert plan.part_filename("s_1", 100, True) == "s_1.part100.zip" and plan.part_filename("a/../b", 1, False) == "a____b.zip"
    c = plan.caption
    assert c("T", 1, 1, 5, True, total_files=5) == "T: 5 files."                                      # C1 one part
    assert c("T", 1, 3, 5, False) == "T, part 1 of 3: 5 files."
    assert c("T", 2, 3, 5, False, halvings=1) == "T, part 2: 5 files."                                # plan is not exact
    assert c("T", 3, 3, 5, True, total_files=15).endswith("Last part; 15 files in 3 parts.")          # C2
    assert "7 stickers are not in the archive yet" in c("T", 1, 1, 5, True, total_missing=7)           # C3
    assert c("T", 1, 1, 5, True, resend=True).endswith("so you may have this part twice.")             # C4
    assert c("<&>", 1, 1, 0, True) == "&lt;&amp;&gt;: 0 files."
    assert "Last part" not in c("T", 1, 1, 1, True)


def test_manifest_keys_nulls_and_not_archived_list(tmp_path):
    e = entry(4, archived=False)
    assert set(e.meta) >= {"id", "file", "not_archived", "added_at", "added_by", "size"}
    assert e.meta["added_at"] is None and e.meta["added_by"] is None and e.meta["size"] is None
    assert plan.iso(0) is None and plan.iso(None) is None and plan.iso(86400) == "1970-01-02T00:00:00Z"
    size, skipped = zipper.build(tmp_path / "m.zip", [], {"format": plan.FORMAT}, [dict(e.meta)], 1.7e9)
    man = json.loads(zipfile.ZipFile(tmp_path / "m.zip").read("manifest.json"))
    assert man["not_archived"] == [{"id": 4, "pack": "p", "pos": 4, "why": "pending"}] and man["stickers"][0]["file"] is None


def test_build_writes_stored_files_and_a_deflated_manifest_atomically(tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"A" * 5000)
    e = entry(1, size=5000)
    size, skipped = zipper.build(tmp_path / "o.zip", [(1, e.arcname, str(f))], {"format": plan.FORMAT}, [dict(e.meta)], 1.7e9)
    zf = zipfile.ZipFile(tmp_path / "o.zip")
    assert zf.namelist() == [e.arcname, "manifest.json"] and skipped == [] and size == (tmp_path / "o.zip").stat().st_size
    assert zf.getinfo(e.arcname).compress_type == zipfile.ZIP_STORED and zf.getinfo(e.arcname).file_size == 5000
    assert zf.getinfo("manifest.json").compress_type == zipfile.ZIP_DEFLATED and zf.testzip() is None
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_build_skips_an_unreadable_file_and_reports_it(tmp_path):
    e = entry(1, size=10)
    size, skipped = zipper.build(tmp_path / "o.zip", [(1, e.arcname, str(tmp_path / "gone"))], {"format": "f"},
                                 [dict(e.meta)], 1.7e9)
    zf = zipfile.ZipFile(tmp_path / "o.zip")
    man = json.loads(zf.read("manifest.json"))
    assert skipped == [1] and zf.namelist() == ["manifest.json"]
    assert man["stickers"][0]["not_archived"] == "missing-file" and man["stickers"][0]["file"] is None
    assert man["not_archived"][0]["why"] == "missing-file"


def test_part_limit_clamp_and_failure_texts():
    assert plan.part_limit(0) == 65_536 and plan.part_limit(45) == 47_185_920 and plan.part_limit(500) == 48_000_000
    st = {"plan": {"stickers": 9, "parts": 4}, "sent": {"parts": 2}, "limit0": 47_185_920, "max_parts": 3,
          "cur": {"n": 3}}
    for code in plan.KNOWN_ERRORS + ("internal", None, "garbage"):
        t = plan.failure_text(code, st, "bot")
        assert t and "{" not in t
    assert plan.failure_text("too-big", st) == ("That export needs 4 files of up to 45 MB; the limit is 3 files. "
                                                "Export single packs with /export and a pack number.")
    assert plan.failure_text("send-unconfirmed", st).startswith("I could not confirm that part 3 arrived. 2 parts")
    assert plan.failure_text("nothing-archived", None).startswith("Nothing to send yet: none of the 0 stickers")
    assert plan.failure_text("dm-closed", None, "my_bot") == "Open a private chat with @my_bot, press Start, then send /export again."
