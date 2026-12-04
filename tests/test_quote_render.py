"""Unit tests of the quote renderer: rich text, quote bubble, caption overlay (pure Pillow, no Telegram)."""
import io
import random
import re
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from stickerbot.features.quote import caption, quote_render as quote, richtext as rt

LOREM = ("Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et "
         "dolore magna aliqua. Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi ut aliquip "
         "ex ea commodo consequat. Duis aute irure dolor in reprehenderit in voluptate velit esse cillum dolore eu "
         "fugiat nulla pariatur. Excepteur sint occaecat cupidatat non proident, sunt in culpa qui officia "
         "deserunt mollit anim id est laborum. ") * 4


def fake_photo(seed: int = 7, size: int = 640) -> bytes:
    """A photo-like JPEG (gradient + blobs) standing in for a profile picture."""
    r = random.Random(seed)
    img = Image.linear_gradient("L").resize((size, size)).convert("RGB")
    d = ImageDraw.Draw(img)
    for _ in range(40):
        x, y, s = r.randrange(size), r.randrange(size), r.randrange(30, 200)
        d.ellipse((x - s, y - s, x + s, y + s), fill=(r.randrange(256), r.randrange(256), r.randrange(256)))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def fake_sticker(w: int = 512, h: int = 512) -> bytes:
    """A cut-out style RGBA image: a blob on a transparent background."""
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((w * 0.08, h * 0.05, w * 0.92, h * 0.95), fill=(250, 190, 60, 255), outline=(255, 255, 255, 255), width=8)
    d.ellipse((w * 0.28, h * 0.30, w * 0.40, h * 0.45), fill=(40, 40, 40, 255))
    d.ellipse((w * 0.60, h * 0.30, w * 0.72, h * 0.45), fill=(40, 40, 40, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def check_sticker(data: bytes, label: str) -> Image.Image:
    assert len(data) <= 512_000, f"{label}: {len(data)} bytes"
    img = Image.open(io.BytesIO(data))
    assert img.format in ("PNG", "WEBP"), f"{label}: {img.format}"
    w, h = img.size
    assert max(w, h) == 512 and min(w, h) <= 512, f"{label}: {img.size}"
    assert img.mode == "RGBA" or (img.format == "WEBP" and img.mode == "RGB"), f"{label}: mode {img.mode}"
    return img


QUOTES = [
    ("q01_short", "Bob", "ok", False, 1),
    ("q02_one_line", "Ann Example", "that's what she said", True, 2),
    ("q03_emoji", "Мария 🌸", "I can't even 😂😂😂 look at this 👉 🐈‍⬛ 👨‍👩‍👧 🇺🇦 👍🏽 1️⃣ ❤️", False, 3),
    ("q04_cyrillic", "Иван Петров", "Привет! Как дела? Сегодня отличная погода, пойдём гулять в парк после работы.", True, 4),
    ("q05_multiline", "Dave", "roses are red\nviolets are blue\n\nthe bot is watching\nand so are you", False, 5),
    ("q06_long", "Long-winded Larry", LOREM[:330], False, 6),
    ("q07_very_long", "Long-winded Larry", LOREM, True, 6),
    ("q08_long_word", "Tester", "Donaudampfschifffahrtsgesellschaftskapitän https://example.com/a/very/long/url/without/any/spaces/at/all/in/it?x=1", False, 7),
    ("q09_long_name", "Bartholomew Maximilian Fitzgerald-Montgomery III 🎩", "short", False, 8),
    ("q10_cjk", "田中さん", "こんにちは世界！今日はいい天気ですね。散歩に行きましょう。你好，世界 안녕하세요", False, 9),
    ("q11_arabic", "أحمد", "مرحبا بالعالم! كيف حالك اليوم؟ 😀", False, 10),
    ("q12_hebrew_mixed", "Noa", "שלום עולם, this is mixed text", False, 11),
    ("q13_symbols", "∆lex ★", "→ 5 € ≈ 5.4 $ ¯\\_(ツ)_/¯ ✓ done ಠ_ಠ", False, 12),
    ("q14_only_emoji", "🔥🔥", "😂", False, 13),
    ("q15_empty", "Ghost", "", False, 14),
    ("q16_zalgo_ctrl", "R‮evil", "tab\there​ zero﻿width é combining ñ", False, 15),
    ("q17_emoji_wall", "Spammer", "😀😃😄😁😆😅🤣😂🙂🙃😉😊😇🥰😍🤩😘😗☺️😚😙🥲😋😛😜🤪😝🤑🤗🤭🤫🤔", False, 16),
    ("q18_blocks", "Ann", "the code is " + "▒" * 8 + " ok", False, 2),
]

CAPTIONS = [
    ("c01_bottom", (512, 512), "WHEN THE BOT ADDS YOUR STICKER", "bottom"),
    ("c02_top", (512, 512), "NOBODY:", "top"),
    ("c03_cyrillic", (512, 512), "КОГДА ПЯТНИЦА НАКОНЕЦ НАСТУПИЛА", "bottom"),
    ("c04_long", (512, 512), "this caption is far too long to fit into three lines of meme text at any sane font size so it must "
                             "be cut off somewhere around here with an ellipsis", "bottom"),
    ("c05_emoji", (512, 512), "mood 😎🔥", "bottom"),
    ("c06_wide", (512, 256), "wide sticker", "bottom"),
    ("c07_tall", (300, 512), "tall one with words", "top"),
    ("c08_small_src", (120, 90), "tiny input", "bottom"),
    ("c09_center", (512, 512), "center", "center"),
    ("c10_longword", (512, 512), "Supercalifragilisticexpialidocious!!!", "bottom"),
]


# ------------------------------------------------------------------ rich text
def test_clusters_keep_emoji_sequences_whole():
    s = "a👨‍👩‍👧b🇺🇦👍🏽1️⃣é"
    assert rt.clusters(s) == ["a", "👨‍👩‍👧", "b", "🇺🇦", "👍🏽", "1️⃣", "é"]


def test_font_pick_and_coverage():
    chain = rt.FontChain.build("regular")
    assert chain.emoji_path, "colour emoji font missing (fonts-noto-color-emoji)"
    assert chain.pick("😀") == rt.EMOJI and chain.pick("❤️") == rt.EMOJI and chain.pick("1️⃣") == rt.EMOJI
    assert chain.pick("1") == 0 and chain.pick("#") == 0 and chain.pick("©") == 0 and chain.pick("я") == 0
    assert chain.missing("Привет hello 😀 → ★") == []


def test_tokens_break_opportunities():
    chain = rt.FontChain.build("regular")
    words = lambda s: ["".join(t for _f, t in tok.parts) for tok in rt.tokenize(chain, s, 30) if not tok.space]  # noqa: E731
    assert words("¯\\_(ツ)_/¯ ok") == ["¯\\_(ツ)_/¯", "ok"]
    assert words("日本語。abc") == ["日", "本", "語。", "abc"]
    assert words("hi😀😀") == ["hi", "😀", "😀"]


def test_clean_drops_invisibles():
    assert rt.clean("a‮b​c﻿d\x07") == "abcd"
    assert rt.clean("👨‍👩") == "👨‍👩"
    assert rt.clean("a" + chr(0x2029) + "b" + chr(0x2028) + "c\r\nd") == "a\nb\nc\nd"


def test_block_glyph_is_drawable():
    assert rt.FontChain.build("regular").missing("▒") == []


# ------------------------------------------------------------------ the quote bubble
def test_peer_colour_and_initials():
    assert quote.peer_color_index(7) == 0 and quote.peer_color_index(12) == 5
    assert quote.peer_color_index(-1001234567890) == 1234567890 % 7
    assert quote.name_color_for(accent_color_id=9) == "#C697FF"
    assert quote.initials("Иван Петров") == "ИП" and quote.initials("bob") == "B" and quote.initials("🔥🔥") == "🔥"


def test_quote_truncates_with_ellipsis():
    L = quote._best_layout("N", rt.clean(LOREM))
    assert L.truncated and L.height <= 512 and L.fs == quote.FS_MIN
    assert L.lines[-1].runs[-1][1].endswith("…")


def test_caption_max_three_lines():
    fit = caption._fit(caption._chain(), rt.clean(CAPTIONS[3][2]).upper(), 512, 512)
    assert len(fit.lines) <= 3 and fit.lines[-1].truncated


def test_quote_samples_are_valid_stickers():
    photo = fake_photo()
    for label, name, text, with_avatar, uid in QUOTES:
        img = check_sticker(quote.render_quote(name, text, photo if with_avatar else None, user_id=uid), label)
        assert img.size[0] == 512 and img.mode == "RGBA" and img.getpixel((0, 0))[3] == 0, label


def test_caption_samples_are_valid_stickers():
    for label, size, text, pos in CAPTIONS:
        img = check_sticker(caption.add_caption(fake_sticker(*size), text, pos), label)
        assert img.mode == "RGBA", label


def test_noisy_opaque_photo_still_fits_the_size_limit():
    noise = Image.frombytes("RGB", (512, 512), random.Random(1).randbytes(512 * 512 * 3))
    buf = io.BytesIO()
    noise.save(buf, "PNG")
    check_sticker(caption.add_caption(buf.getvalue(), "NOISE"), "noise")


def test_render_is_deterministic():
    photo = fake_photo()
    a = quote.render_quote("Ann", "same input 😀", photo, user_id=5)
    assert a == quote.render_quote("Ann", "same input 😀", photo, user_id=5)
    c = fake_sticker()
    assert caption.add_caption(c, "SAME", "top") == caption.add_caption(c, "SAME", "top")


def test_broken_avatar_bytes_give_initials():
    broken = quote.render_quote("Ann", "hi", b"not an image", user_id=3)
    assert broken == quote.render_quote("Ann", "hi", None, user_id=3)


def test_huge_avatar_is_drawn_as_initials(monkeypatch):
    monkeypatch.setattr(quote, "MAX_AVATAR_PIXELS", 100)
    assert quote.render_quote("Ann", "hi", fake_photo(), user_id=3) == quote.render_quote("Ann", "hi", None, user_id=3)


def test_min_height_pad_keeps_width_and_content():
    plain = Image.open(io.BytesIO(quote.render_quote("Ann", "hi", None, user_id=3)))
    padded = Image.open(io.BytesIO(quote.render_quote("Ann", "hi", None, user_id=3, min_height=400)))
    assert padded.size == (512, 400) and plain.width == 512 and plain.height < 400
    assert padded.crop((0, 400 - plain.height, 512, 400)).tobytes() == plain.tobytes()
    assert padded.getpixel((10, 10))[3] == 0
    tall = Image.open(io.BytesIO(quote.render_quote("Ann", LOREM, None, user_id=3, min_height=300)))
    assert tall.height <= 512


def test_caption_draws_text_as_given():
    src = fake_sticker()
    low, up = caption.add_caption(src, "hello"), caption.add_caption(src, "HELLO")
    assert low != up


def test_render_fuzz_is_bounded():
    rnd = random.Random(1234)
    alphabet = ("abc xyz  \n\t😀🇺🇦👍🏽‍‮ \u0000é日本語مرحبا▒.,!?-_/\\" + "W" * 5)
    for i in range(200):
        text = "".join(rnd.choice(alphabet) for _ in range(rnd.randrange(0, 400)))
        name = "".join(rnd.choice(alphabet) for _ in range(rnd.randrange(0, 120)))
        img = check_sticker(quote.render_quote(name, text, None, user_id=rnd.choice([None, 1, -100123456789])), f"fuzz q{i}")
        assert img.size[0] == 512
        check_sticker(caption.add_caption(fake_sticker(rnd.randrange(50, 700), rnd.randrange(50, 700)),
                                          caption.normalize(text, upper=bool(i % 2)), rnd.choice(caption.POSITIONS)),
                      f"fuzz c{i}")


def test_caption_refuses_a_bad_position_and_oversized_sources(monkeypatch):
    with pytest.raises(ValueError):
        caption.add_caption(fake_sticker(), "x", "diagonal")
    monkeypatch.setattr(caption, "MAX_SOURCE_PIXELS", 10)
    with pytest.raises(ValueError):
        caption.add_caption(fake_sticker(), "x")
    with pytest.raises(Exception):
        caption.add_caption(b"nope", "x")


# ------------------------------------------------------------------ fonts and configuration
def test_fonts_and_raqm_present_in_image():
    assert rt.health() == {"raqm": 1, "emoji": 1, "text": 1}


def test_configure_font_dirs_is_used(tmp_path):
    try:
        quote.render_quote("Ann", "hi", None)                       # fills the caches
        assert quote._chains.cache_info().currsize == 1
        fonts = tmp_path / "f"
        fonts.mkdir()
        (fonts / "Roboto-Regular.ttf").write_bytes(Path(rt.find_font(["DejaVuSans.ttf"])).read_bytes())
        rt.configure([str(fonts)])
        assert quote._chains.cache_info().currsize == 0 and caption._chain.cache_info().currsize == 0
        assert rt.font_dirs()[0] == str(fonts)
        assert rt.find_font(["Roboto-Regular.ttf"]).startswith(str(fonts))
        quote.render_quote("Ann", "hi", None)
    finally:
        rt.configure([])
    assert rt.font_dirs()[0] == "/usr/share/fonts" and "/f/" not in rt.find_font(["Roboto-Regular.ttf"])


def test_static_quote_package_reads_no_environ():
    root = Path(rt.__file__).parent
    for f in root.glob("*.py"):
        src = f.read_text()
        assert "os.environ" not in src and "getenv" not in src and not re.search(r"\btime\.", src), f.name
