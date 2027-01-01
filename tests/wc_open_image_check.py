"""Avatars are opened by one helper, cards.open_image, that looks at their size before unpacking them, so a tiny file that unpacks to hundreds of megabytes becomes a plain tile instead of filling the memory. Offline. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_open_image_check.py
"""

import io
import os
import struct
import sys
import warnings
from unittest import mock

sys.path.insert(0, os.getcwd())
from PIL import Image, ImageFile  # noqa: E402
from cogs.utils import cards  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def saved(image, kind="PNG", **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def near(pixel, wanted, by=6):
    return all(abs(a - b) <= by for a, b in zip(pixel, wanted, strict=False))


RED, BLUE = (220, 30, 30), (30, 30, 220)
TILE = (*cards.NAVY, 255)
BOMB = saved(Image.new("1", (9000, 9000), 1))
# An icon file that says it holds a 32 x 32 picture and holds the big one.
ICO_BOMB = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", 32, 32, 0, 0, 1, 32, len(BOMB), 22) + BOMB
STRIP = saved(Image.new("1", (20_000, 4), 1))


def unpacked(work):
    """What `work` returns, and the sizes of the pictures from files that were unpacked meanwhile."""
    sizes = []
    load = ImageFile.ImageFile.load

    def noted(image, *args, **kwargs):
        sizes.append(image.size)
        return load(image, *args, **kwargs)

    with mock.patch.object(ImageFile.ImageFile, "load", noted), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        got = work()
    return got, sizes


def avatars():
    for name, data in (("PNG", BOMB), ("icon file", ICO_BOMB), ("20,000 pixel wide strip", STRIP)):
        got, sizes = unpacked(lambda data=data: cards.square_picture(data, 32))
        check(
            all(width * height <= 16_000_000 and max(width, height) <= 8192 for width, height in sizes),
            f"a {name} of {len(data):,} bytes that unpacks to a huge picture isn't unpacked ({sizes})",
        )
        check(got.size == (32, 32) and got.getpixel((16, 16)) == TILE, f"and the {name} becomes the plain tile")
    turned = Image.Exif()
    turned[0x0112] = 1
    for kind, options in ((b"VP8 ", {}), (b"VP8L", {"lossless": True}), (b"VP8X", {"exif": turned})):
        data = saved(Image.new("RGB", (9400, 9), RED), "WEBP", **options)
        with mock.patch.object(cards.Image, "open", side_effect=AssertionError) as opened:
            got = cards.open_image(data)
        check(
            data[12:16] == kind and got is None and not opened.called,
            f"a {kind} WebP that is too wide isn't opened at all, because Pillow sets memory aside for it as it opens ({data[12:16]})",
        )
        check(cards.open_image(data, max_side=9400).size == (9400, 9), f"and a {kind} one at the limit opens")
    for name, data in (("nothing", None), ("no bytes", b""), ("text", b"hello"), ("a cut-off file", BOMB[:40])):
        got = cards.square_picture(data, 32)
        check(got.size == (32, 32) and got.getpixel((16, 16)) == TILE, f"{name} becomes the plain tile")


def ordinary():
    for kind in ("PNG", "JPEG", "GIF", "WEBP", "AVIF"):
        got = cards.square_picture(saved(Image.new("RGB", (64, 48), RED), kind), 32)
        check(
            got.mode == "RGBA" and got.size == (32, 32) and near(got.getpixel((16, 16)), RED, 12),
            f"an ordinary {kind} is drawn ({got.mode}, {got.size}, {got.getpixel((16, 16))})",
        )
    frames = [Image.new("RGB", (64, 64), RED), Image.new("RGB", (64, 64), BLUE)]
    moving = saved(frames[0], "GIF", save_all=True, append_images=frames[1:], duration=100)
    check(near(cards.square_picture(moving, 32).getpixel((16, 16)), RED), "an animated one gives its first frame")
    clear = cards.square_picture(saved(Image.new("RGBA", (64, 64), (0, 0, 0, 0))), 32)
    check(clear.getpixel((16, 16))[3] == 0, "clear parts stay clear")
    side = Image.new("RGB", (64, 64), RED)
    side.paste(BLUE, (0, 32, 64, 64))
    turned = Image.Exif()
    turned[0x0112] = 6
    got = cards.square_picture(saved(side, "PNG", exif=turned), 32)
    check(
        near(got.getpixel((4, 16)), BLUE, 12) and near(got.getpixel((28, 16)), RED, 12),
        f"a photo that says it lies on its side is turned upright ({got.getpixel((4, 16))}, {got.getpixel((28, 16))})",
    )


avatars()
ordinary()
print(f"\n{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
