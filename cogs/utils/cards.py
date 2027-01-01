"""Puts avatars, names and numbers onto the pre-drawn card art in `assets/cards/` with Pillow.

Draws the leaderboard podium, the /stats card, the swear jar card and the live stats panel's card, and returns PNG bytes. The art itself is drawn by a script in the Botzilla project, and the layout constants below (PODIUM_BLOCKS, STATS_*, JAR_PANEL, BOT_STATS_*) are pixel positions on that art, so changing the art means updating them. Drawing is synchronous, so callers run it in a thread with `asyncio.to_thread`.
"""

from __future__ import annotations
from collections import OrderedDict
import io
import logging
import math
import re
import threading
import unicodedata
from pathlib import Path
from collections.abc import Sequence
import discord
from PIL import Image, ImageDraw, ImageFont, ImageOps
from cogs.utils import http
from cogs.utils.discord_shims import cdn_asset_url

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent.parent.parent / "assets"
CARDS = ASSETS / "cards"
FONTS = ASSETS / "fonts"
# The art is small pixel art, 240 pixels wide. Positions below are in those pixels and are multiplied by SCALE for the final picture, and the podium file is already stored at that size.
SCALE = 4
INK = (8, 13, 26)
NAVY = (29, 51, 91)
WHITE = (255, 255, 255)
SOFT = (203, 213, 225)
ORANGE_LIT = (255, 176, 102)
GOLD = (253, 230, 138)
PINK = (252, 165, 165)
AVATAR_WAIT = 1.5
# A still avatar of 256 pixels a side is 256 KB before it is even compressed, so anything near this isn't one.
AVATAR_MAX_BYTES = 2 * 1024 * 1024

PODIUM_FILE = "wordcounter_podium.png"
STATS_FILE = "wordcounter_stats.png"
JAR_FILE = "wordcounter_jar.png"
BOT_STATS_FILE = "wordcounter_bot_stats.png"

# Place to (left edge, top edge, right edge, frame colour) of that block on the podium art.
PODIUM_BLOCKS = {1: (96, 58, 144, (245, 184, 46)), 2: (44, 64, 92, (201, 211, 224)), 3: (148, 70, 196, (217, 131, 58))}

# On the stats art: the avatar as (x, y, size), the name's (x, y), the first flip counter digit and the step between digits, and the three chips for messages, attachments and emojis.
STATS_AVATAR = (12, 12, 40)
STATS_NAME = (60, 12)
STATS_CARD_X, STATS_CARD_Y, STATS_CARD_STEP = 64, 49, 11
STATS_DIGITS = 8
STATS_CHIPS = ((60, 80), (120, 80), (180, 80))
JAR_LEVELS = 9
# The panel on the jar art that holds the text, as (left, top, right, bottom).
JAR_PANEL = (70, 8, 232, 92)
# On the live stats panel's art: the glass panel (left, top, right, bottom), the plaques' width, height and gap, the first plaque's corner, and where the title sits.
BOT_STATS_PANEL = (84, 3, 237, 101)
BOT_STATS_TILE = (47, 37, 3)
BOT_STATS_TILES_AT = (87, 23)
BOT_STATS_TITLE = (89, 5)
LIVE_GREEN = (34, 197, 94)

# Whether the font has a glyph for a character, per (bold, character), for the GLYPHS_KEPT asked about last.
_glyphs: OrderedDict[tuple[bool, str], bool] = OrderedDict()
GLYPHS_KEPT = 5000
_glyph_lock = threading.Lock()
# Control and formatting characters, half pairs and private-use ones, which nobody is meant to see. The font has marks for some, such as the joiner that holds 👩‍💻 together.
UNSEEN = ("Cc", "Cf", "Cs", "Co")
_base_images: dict[str, Image.Image] = {}
_scaled_images: dict[str, Image.Image] = {}
_image_lock = threading.Lock()


def _base_image(name: str) -> Image.Image:
    with _image_lock:
        cached = _base_images.get(name)
        if cached is not None:
            return cached.copy()
    with Image.open(CARDS / name) as img:
        decoded = img.convert("RGBA")
    with _image_lock:
        cached = _base_images.setdefault(name, decoded)
        return cached.copy()


# FreeType faces hold mutable per-glyph C state and are not safe to share across worker threads, so each thread keeps its own bounded font cache and missing-glyph reference.
_thread_fonts = threading.local()
_FONT_CACHE_SIZE = 32


def font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    cache: OrderedDict[tuple[bool, int], ImageFont.FreeTypeFont] = getattr(_thread_fonts, "fonts", None)
    if cache is None:
        cache = OrderedDict()
        _thread_fonts.fonts = cache
    key = (bold, size)
    cached = cache.get(key)
    if cached is not None:
        cache.move_to_end(key)
        return cached
    path = FONTS / ("Poppins-Bold.ttf" if bold else "Poppins-Regular.ttf")
    try:
        face = ImageFont.truetype(str(path), size)
    except OSError:
        log.warning("Font %s is missing; using Pillow's default font", path)
        face = ImageFont.load_default(size=size)
    cache[key] = face
    if len(cache) > _FONT_CACHE_SIZE:
        cache.popitem(last=False)
    return face


def _glyph(face: ImageFont.FreeTypeFont, char: str) -> tuple[tuple[int, int], bytes]:
    left, top, right, bottom = face.getbbox(char)
    size = (max(right - left, 0), max(bottom - top, 0))
    if size[0] == 0 or size[1] == 0:
        return (0, 0), b""
    image = Image.new("L", size, 0)
    ImageDraw.Draw(image).text((-left, -top), char, font=face, fill=255)
    return size, image.tobytes()


def _missing_glyph(bold: bool) -> tuple[tuple[int, int], bytes]:
    missing: dict[bool, tuple[tuple[int, int], bytes]] = getattr(_thread_fonts, "missing", None)
    if missing is None:
        missing = {}
        _thread_fonts.missing = missing
    cached = missing.get(bold)
    if cached is None:
        cached = _glyph(font(bold, 48), "\uffff")
        missing[bold] = cached
    return cached


def _has_glyph(bold: bool, char: str) -> bool:
    key = (bold, char)
    with _glyph_lock:
        cached = _glyphs.get(key)
        if cached is not None:
            _glyphs.move_to_end(key)
            return cached
    if char.isspace():
        result = True
    elif unicodedata.category(char) in UNSEEN:
        result = False
    else:
        face = font(bold, 48)
        if unicodedata.category(char).startswith("M"):
            # Raqm, where Pillow has it, draws a dotted circle under an accent or other mark on its own, so one the font lacks would look like one it has.
            face = face.font_variant(layout_engine=ImageFont.Layout.BASIC)
        pixels = _glyph(face, char)
        # A character the font lacks is drawn as the same placeholder box that U+FFFF gets, so a glyph that matches that box counts as missing.
        result = pixels[0] != (0, 0) and pixels != _missing_glyph(bold)
    with _glyph_lock:
        _glyphs[key] = result
        while len(_glyphs) > GLYPHS_KEPT:
            _glyphs.popitem(last=False)
    return result


def drawable(text: str, bold: bool = True) -> str:
    """Returns the text without characters the card font can't draw, such as emoji, with runs of spaces collapsed. A letter typed as a base and a separate accent becomes the one letter the font has for both. The result can be empty, and the callers that draw a name then use a default."""
    kept = "".join(char for char in unicodedata.normalize("NFC", text) if _has_glyph(bold, char))
    return re.sub(r"\s+", " ", kept).strip()


def fit_font(text: str, bold: bool, start: int, minimum: int, width: int) -> tuple[ImageFont.FreeTypeFont, str]:
    """Returns (font, text) so the text fits in `width` pixels: tries sizes from `start` down to `minimum` in steps of 4, then cuts the text and adds "..." at the smallest size."""
    size = start
    while size > minimum:
        face = font(bold, size)
        if face.getlength(text) <= width:
            return face, text
        size -= 4
    face = font(bold, minimum)
    if face.getlength(text) <= width:
        return face, text
    # The longest start that fits lies between these two, and halving finds it in a few measurements however long the text is.
    fits, too_long = 0, len(text)
    while too_long - fits > 1:
        middle = (fits + too_long) // 2
        if face.getlength(text[:middle] + "...") <= width:
            fits = middle
        else:
            too_long = middle
    return face, text[:fits].rstrip() + "..."


# The kinds of picture that websites and Discord send. Pillow unpacks some others, icon files among them, as it opens them, before their size can be checked.
WEB_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "AVIF")


def webp_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) that a WebP file's first bytes give, or None when they aren't a WebP's. Pillow sets memory aside for the whole picture as it opens a WebP, so its size has to be known before that. Botzilla's PixelArt.webp_size is the same."""
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    kind = data[12:16]
    if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        # The top two bits of each number are a scale for showing it, not part of the size.
        return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
    if kind == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if kind == b"VP8X":
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None


def open_image(
    data: bytes | None, *, max_pixels: int = 16_000_000, max_side: int = 8192, exif: bool = True
) -> Image.Image | None:
    """A picture that came from outside, unpacked as RGBA and turned upright (`exif`), or None when it can't be read or is over the limits. An animated one gives its first frame. Botzilla's PixelArt.open_image does the same.

    The size is checked before anything is unpacked: a file of a few kilobytes can hold a picture that takes hundreds of megabytes of memory.
    """
    if not data:
        return None

    def too_big(width: int, height: int) -> bool:
        if max(width, height) <= max_side and width * height <= max_pixels:
            return False
        log.debug("Left out a picture of %s x %s", width, height)
        return True

    try:
        if (size := webp_size(data)) and too_big(*size):
            return None
        with Image.open(io.BytesIO(data), formats=WEB_FORMATS) as picture:
            if too_big(*picture.size):
                return None
            picture.load()
            if exif:
                try:
                    ImageOps.exif_transpose(picture, in_place=True)
                except Exception:
                    log.debug("Could not read which way up a picture goes", exc_info=True)
            return picture.convert("RGBA")
    except Exception:
        log.debug("Could not read a picture", exc_info=True)
        return None


def square_picture(data: bytes | None, size: int) -> Image.Image:
    """Crops an avatar to a size by size square, using the first frame of an animated one. A missing, unreadable or oversized picture becomes a plain navy tile."""
    picture = open_image(data)
    if picture is None:
        return Image.new("RGBA", (size, size), NAVY + (255,))
    return ImageOps.fit(picture, (size, size), Image.Resampling.LANCZOS)


def png_bytes(card: Image.Image) -> bytes:
    out = io.BytesIO()
    # `optimize` packs a card five times slower to make it about 3% smaller.
    card.convert("RGB").save(out, "PNG", compress_level=6)
    return out.getvalue()


def scaled(name: str) -> Image.Image:
    """Loads and caches a card from `assets/cards/` enlarged by SCALE without smoothing, returning a fresh copy per render."""
    with _image_lock:
        cached = _scaled_images.get(name)
        if cached is not None:
            return cached.copy()
    with Image.open(CARDS / name) as small:
        small = small.convert("RGBA")
    enlarged = small.resize((small.width * SCALE, small.height * SCALE), Image.Resampling.NEAREST)
    with _image_lock:
        cached = _scaled_images.setdefault(name, enlarged)
        return cached.copy()


def picture_file(data: bytes, filename: str) -> discord.File:
    return discord.File(io.BytesIO(data), filename=filename)


def gallery(filename: str, description: str) -> discord.ui.MediaGallery:
    """A media gallery showing a picture attached to the same message, found by filename. The description is its alt text, cut to 1024 characters."""
    return discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{filename}", description=description[:1024]))


async def avatar(user: discord.abc.User | None, size: int = 128) -> bytes | None:
    """A user's avatar as PNG bytes, standing still even when it moves in Discord, or None when there is no user, Discord doesn't answer with a picture within AVATAR_WAIT seconds, or it is bigger than AVATAR_MAX_BYTES. The card draws a plain tile when it gets None."""
    if user is None:
        return None
    status, data = await http.get_bytes(
        cdn_asset_url(user.display_avatar, fmt="png", size=size),
        timeout=AVATAR_WAIT,
        max_bytes=AVATAR_MAX_BYTES,
        allowed_content_types=("image/",),
    )
    return data if status == 200 else None


def _label(
    draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, face: ImageFont.FreeTypeFont, fill, anchor: str
) -> None:
    draw.text(xy, text, font=face, fill=fill, anchor=anchor, stroke_width=2, stroke_fill=INK)


def podium(entries: Sequence[tuple[str, bytes | None, str]]) -> bytes:
    """Draws the top three onto the podium art and returns PNG bytes. `entries` holds (name, avatar bytes or None, caption) in rank order, and only the first three are used."""
    card = _base_image("podium.png")
    draw = ImageDraw.Draw(card)
    size = 28
    for place, (name, face, caption) in enumerate(entries[:3], start=1):
        left, top, right, color = PODIUM_BLOCKS[place]
        middle = (left + right) // 2
        x, y = (middle - size // 2) * SCALE, (top - size - 3) * SCALE
        edge = 2 * SCALE
        frame = Image.new("RGBA", (size * SCALE + 2 * edge, size * SCALE + 2 * edge), color)
        frame_draw = ImageDraw.Draw(frame)
        frame_draw.rectangle([0, 0, frame.width - 1, frame.height - 1], outline=INK, width=SCALE)
        light = tuple(min(255, round(c + (255 - c) * 0.45)) for c in color)
        frame_draw.rectangle([SCALE, SCALE, frame.width - 1 - SCALE, SCALE * 2 - 1], fill=light)
        card.alpha_composite(frame, (x - edge, y - edge))
        card.alpha_composite(square_picture(face, size * SCALE), (x, y))
        width = (right - left + 8) * SCALE
        label_font, shown = fit_font(drawable(name) or "Member", True, 24, 14, width)
        caption_font, caption = fit_font(drawable(caption, False), False, 18, 12, width)
        label_y = top - size - 6
        _label(draw, (middle * SCALE, (label_y - 8) * SCALE), shown, label_font, WHITE, "ms")
        _label(draw, (middle * SCALE, (label_y - 1) * SCALE), caption, caption_font, SOFT, "ms")
    return png_bytes(card)


def stats_card(
    name: str, server: str, face: bytes | None, words: int, messages: int, attachments: int, emojis: int
) -> bytes:
    """Draws a member's stats card and returns PNG bytes: their avatar, name and the server's name, the word count on the flip counter, and chips for messages, attachments and emojis."""
    small = _base_image("stats.png")
    digits = _base_image("digits.png")
    words, messages, attachments, emojis = (max(count, 0) for count in (words, messages, attachments, emojis))
    # The flip counter has STATS_DIGITS digits, so a bigger word count shows as all nines.
    shown = str(min(words, 10**STATS_DIGITS - 1)).rjust(STATS_DIGITS, "0")
    for i, digit in enumerate(shown):
        tile = digits.crop((int(digit) * 10, 0, int(digit) * 10 + 9, 13))
        small.alpha_composite(tile, (STATS_CARD_X + STATS_CARD_STEP * i, STATS_CARD_Y))
    card = small.resize((small.width * SCALE, small.height * SCALE), Image.Resampling.NEAREST)
    x, y, size = STATS_AVATAR
    card.alpha_composite(square_picture(face, size * SCALE), (x * SCALE, y * SCALE))
    draw = ImageDraw.Draw(card)
    nx, ny = STATS_NAME
    width = (232 - nx) * SCALE
    name_font, name = fit_font(drawable(name) or "Member", True, 44, 24, width)
    _label(draw, (nx * SCALE, ny * SCALE), name, name_font, WHITE, "lt")
    server_font, server = fit_font(drawable(server, False) or "this server", False, 26, 18, width)
    _label(draw, (nx * SCALE, (ny + 15) * SCALE), server, server_font, SOFT, "lt")
    for (ix, iy), value in zip(STATS_CHIPS, (messages, attachments, emojis)):
        number_font, number = fit_font(f"{value:,}", True, 36, 20, 38 * SCALE)
        _label(draw, ((ix + 21) * SCALE, (iy + 9) * SCALE), number, number_font, WHITE, "lm")
    return png_bytes(card)


def bot_stats_card(tiles: Sequence[tuple[str, str, str]]) -> bytes:
    """Draws the live stats panel's card and returns PNG bytes: the title with its LIVE tag and, on each of the six plaques, a label, a big number and a short caption. `tiles` is (label, value, caption) in reading order."""
    card = scaled("bot_stats.png")
    draw = ImageDraw.Draw(card)
    title_font = font(True, 40)
    tx, ty = BOT_STATS_TITLE
    left, top = tx * SCALE, ty * SCALE
    draw.text((left, top), "WordCounter", font=title_font, fill=WHITE, stroke_width=3, stroke_fill=INK)
    tag_font = font(True, 22)
    pill_x = left + int(title_font.getlength("WordCounter")) + 22
    pill_top = 7 * SCALE + 2
    draw.rounded_rectangle(
        [pill_x, pill_top, pill_x + int(tag_font.getlength("LIVE")) + 50, pill_top + 36],
        radius=18,
        fill=LIVE_GREEN,
        outline=INK,
        width=3,
    )
    draw.ellipse([pill_x + 13, pill_top + 12, pill_x + 25, pill_top + 24], fill=WHITE)
    draw.text((pill_x + 34, pill_top + 18), "LIVE", font=tag_font, fill=WHITE, anchor="lm")
    width, height, gap = BOT_STATS_TILE
    room = (width - 6) * SCALE
    for index, (label, value, caption) in enumerate(tiles[:6]):
        x = BOT_STATS_TILES_AT[0] + (index % 3) * (width + gap)
        y = BOT_STATS_TILES_AT[1] + (index // 3) * (height + gap)
        label_font, label = fit_font(drawable(label, False) or "?", False, 22, 14, (width - 20) * SCALE)
        _label(draw, ((x + 17) * SCALE, (y + 9) * SCALE + 2), label, label_font, SOFT, "lm")
        value_font, value = fit_font(value, True, 48, 22, room)
        _label(draw, ((x + 3) * SCALE, (y + 27) * SCALE), value, value_font, WHITE, "ls")
        caption_font, caption = fit_font(drawable(caption, False), False, 18, 12, room)
        _label(draw, ((x + 3) * SCALE, (y + 34) * SCALE), caption, caption_font, SOFT, "ls")
    return png_bytes(card)


def jar_level(units: int) -> int:
    """Picks which jar picture (0 to JAR_LEVELS - 1) fits an amount of units: 0 for none, then one level for each doubling, so it fills fast at first and tops out at the last level."""
    if units <= 0:
        return 0
    return max(1, min(JAR_LEVELS - 1, math.ceil(math.log2(units + 1))))


def jar_card(name: str, face: bytes | None, headline: str, lines: Sequence[str], debt: bool, units: int) -> bytes:
    """Draws a member's swear jar card and returns PNG bytes: the debt or saved jar picture at the level for `units`, their avatar and name, a headline and up to three detail lines."""
    card = scaled(f"jar_{'debt' if debt else 'saved'}_{jar_level(units)}.png")
    left, top, right, bottom = JAR_PANEL
    size = 24
    ax, ay = (left + 6) * SCALE, (top + 6) * SCALE
    card.alpha_composite(square_picture(face, size * SCALE), (ax, ay))
    draw = ImageDraw.Draw(card)
    draw.rectangle(
        [ax - SCALE, ay - SCALE, ax + size * SCALE + SCALE - 1, ay + size * SCALE + SCALE - 1], outline=INK, width=SCALE
    )
    text_x = left + 6 + size + 6
    width = (right - 6 - text_x) * SCALE
    name_font, name = fit_font(drawable(name) or "Member", True, 36, 22, width)
    _label(draw, (text_x * SCALE, (top + 7) * SCALE), name, name_font, WHITE, "lt")
    head_font, headline = fit_font(drawable(headline), True, 44, 26, width)
    _label(draw, (text_x * SCALE, (top + 19) * SCALE), headline, head_font, PINK if debt else GOLD, "lt")
    line_width = (right - left - 12) * SCALE
    for k, line in enumerate(lines[:3]):
        line_font, line = fit_font(drawable(line, False), False, 26, 18, line_width)
        _label(draw, ((left + 6) * SCALE, (top + 40 + k * 11) * SCALE), line, line_font, SOFT, "lt")
    return png_bytes(card)
