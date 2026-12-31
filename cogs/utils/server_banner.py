"""The server banner: its settings, what it shows, the fingerprint that says whether it changed, and the picture.

Pure apart from Pillow, so the banner cog (cogs/server_banner.py), its preview, the dashboard and the checks draw the same picture from the same `BannerData`. The backdrops (assets/cards/server_banner_0.png to _3.png, 240 x 135, one per number of leaderboard panels) are drawn by Botzilla's tools/draw_wordcounter_art.py like every other card, and enlarged four times to 960 x 540, the 16:9 size Discord shows a server banner at. The panel positions below are the art tool's, in its small pixels. Discord lays the server's name over the top of the banner, so nothing is written in the top CLEAR rows. Drawing is synchronous; callers run `render` in a thread.
"""

from __future__ import annotations
import hashlib
import json
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from PIL import Image, ImageDraw

from cogs.utils import cards
from cogs.utils.components import one_line
from cogs.utils.rules import TIMEFRAMES

WIDTH, HEIGHT = 960, 540
# The art tool's layout in its small pixels (WordCounter draws at cards.SCALE times that). CLEAR is about 12% of the height: Discord's server name and its arrow sit over it.
CLEAR = 17
PANELS = (36, 110)
MARGIN, GAP = 9, 6
SOLO = (80, 230)
STRIP = (9, 114, 230, 131)
# How thick the dark outline around the writing is, in pixels of the finished picture.
OUTLINE = 3
# How many members each leaderboard panel shows.
PER_BLOCK = 3
# The time frames a banner can cover, from the lookups' (rules.TIMEFRAMES).
BANNER_TIMEFRAMES = {key: TIMEFRAMES[key] for key in ("today", "7d", "30d", "month", "all")}
# What the text leaderboard ranks.
TEXT_METRICS = {"messages": "Messages", "words": "Words"}
# The accent colours a server can pick for headings and numbers.
ACCENTS: dict[str, tuple[str, tuple[int, int, int]]] = {
    "orange": ("Orange", (255, 176, 102)),
    "cyan": ("Cyan", (103, 232, 249)),
    "green": ("Green", (134, 239, 172)),
    "pink": ("Pink", (249, 168, 212)),
    "gold": ("Gold", (253, 230, 138)),
}
# Minutes between updates: Discord limits how often a server can be edited, and a banner changing more often than this gains nothing.
REFRESH_CHOICES = (15, 30, 60, 180, 360, 720, 1440)
TITLE_MAX = 40
# The name drawn for someone whose name has nothing the font can draw (only emoji, say).
NO_NAME = "Member"
# Why an enabled banner isn't being updated: the server lost Discord's BANNER feature (Server Boost Level 2), WordCounter lost Manage Server, or the server's tracking is off.
PAUSED_FEATURE = "feature"
PAUSED_PERMISSION = "permission"
PAUSED_TRACKING = "tracking"
PAUSE_TEXT = {
    PAUSED_FEATURE: "Paused: this server can't have a banner right now. Discord gives banners to servers at Server Boost Level 2 (7 boosts); it starts again by itself once the server is back at Level 2.",
    PAUSED_PERMISSION: "Paused: WordCounter doesn't have the Manage Server permission, which Discord asks for to change the banner. It starts again by itself once the permission is back.",
    PAUSED_TRACKING: "Paused: tracking is off in this server, so there are no new numbers to show. It starts again by itself once tracking is back on.",
}
PUBLIC_NOTE = "Anyone can see a server's banner, so it only counts messages and voice time in channels that @everyone can see. In a server that shows its channels only to a role, that leaves it empty."
LEVEL_TWO = "Discord only lets a server show a banner from Server Boost Level 2 (7 boosts). You can set it up and preview it now; it goes up once the server reaches Level 2."
TURN_ON_NOTE = "Turning it on replaces the server's banner with WordCounter's; turning it off leaves the last one up until someone changes it."


def gate(guild: Any) -> str:
    """Why WordCounter can't set this server's banner now (PAUSED_FEATURE or PAUSED_PERMISSION), or '' when it can. Without WordCounter's own member in the cache its permissions can't be read, which counts as not having them."""
    if "BANNER" not in guild.features:
        return PAUSED_FEATURE
    if guild.me is None or not guild.me.guild_permissions.manage_guild:
        return PAUSED_PERMISSION
    return ""


def refresh_label(minutes: int) -> str:
    """'15 minutes', 'hour', '6 hours': the words after "every"."""
    if minutes % 60:
        return f"{minutes} minutes"
    hours = minutes // 60
    return "hour" if hours == 1 else f"{hours} hours"


def status_text(
    guild: Any,
    settings: BannerSettings,
    uploaded_at: float | None,
    *,
    discord_time: bool = True,
    tracking: bool = True,
) -> str:
    """One paragraph on where the banner stands, for /banner (with a Discord timestamp) and the dashboard (with the time in UTC). `tracking` is whether the server counts anything now."""
    if not settings.enabled:
        return "Off." + (f" {LEVEL_TWO}" if "BANNER" not in guild.features else "")
    reason = gate(guild) or ("" if tracking else PAUSED_TRACKING)
    if reason:
        return PAUSE_TEXT[reason]
    if not uploaded_at:
        when = " The first one goes up within a minute or two."
    elif discord_time:
        when = f" Last sent <t:{int(uploaded_at)}:R>."
    else:
        sent = datetime.fromtimestamp(uploaded_at, UTC)
        when = f" Last sent {sent:%B} {sent.day}, {sent:%Y at %H:%M} UTC."
    return f"On. It's updated every {refresh_label(settings.refresh_minutes)} when the numbers change.{when}"


@dataclass(frozen=True)
class BannerSettings:
    """A server's banner settings, as `server_banners` keeps them. Off until someone with Manage Server turns it on."""

    enabled: bool = False
    show_text: bool = True
    show_voice: bool = True
    show_overall: bool = True
    show_counters: bool = True
    text_metric: str = "messages"
    timeframe: str = "7d"
    refresh_minutes: int = 30
    accent: str = "orange"
    title: str = ""

    def heading(self) -> str:
        """The title the banner gets: the server's own, or the usual one when it has none or the font can't write any of it."""
        return self.title if cards.drawable(self.title) else f"Top members · {BANNER_TIMEFRAMES[self.timeframe]}"


def title_note(title: str) -> str:
    """What to tell whoever set a title that the banner's font can't write as it is, or ''."""
    drawn = cards.drawable(title)
    if drawn == " ".join(unicodedata.normalize("NFC", title).split()):
        return ""
    if not drawn:
        return "The banner's font can't write this title, so the banner shows the usual one."
    return "The banner's font can't write some of this title, so the banner leaves those characters out."


def _clean_title(title: str) -> str:
    """A title on one line without characters that can't be seen, cut to TITLE_MAX."""
    seen = "".join(char for char in title if char.isspace() or unicodedata.category(char) not in ("Cc", "Cs"))
    return one_line(seen)[:TITLE_MAX].rstrip()


def checked(settings: BannerSettings) -> BannerSettings:
    """The settings with every value inside what's allowed: an unknown choice goes back to its default, the refresh to the nearest of REFRESH_CHOICES, the title cleaned and trimmed to TITLE_MAX characters on one line."""
    base = BannerSettings()
    return replace(
        settings,
        text_metric=settings.text_metric if settings.text_metric in TEXT_METRICS else base.text_metric,
        timeframe=settings.timeframe if settings.timeframe in BANNER_TIMEFRAMES else base.timeframe,
        accent=settings.accent if settings.accent in ACCENTS else base.accent,
        refresh_minutes=min(REFRESH_CHOICES, key=lambda minutes: abs(minutes - settings.refresh_minutes)),
        title=_clean_title(settings.title),
    )


@dataclass(frozen=True)
class Entry:
    """One ranked member: `face` is the avatar's own key (Discord's hash), so a new avatar changes the fingerprint while the picture bytes stay out of it."""

    user_id: int
    name: str
    value: str
    face: str = ""


@dataclass(frozen=True)
class Block:
    heading: str
    entries: tuple[Entry, ...] = ()


@dataclass(frozen=True)
class BannerData:
    """Everything the banner shows. Two equal BannerData draw the same picture, so the fingerprint of this decides whether Discord is sent a new banner."""

    title: str
    blocks: tuple[Block, ...] = ()
    counters: tuple[tuple[str, str], ...] = ()
    accent: str = "orange"

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def drawn(self, faces: Faces) -> BannerData:
        """This as `render` draws it with these avatars: a member whose avatar is missing gets a plain tile, so no avatar is named for them."""
        blocks = tuple(
            replace(
                block,
                entries=tuple(
                    entry if faces.by_user.get(entry.user_id) else replace(entry, face="") for entry in block.entries
                ),
            )
            for block in self.blocks
        )
        return replace(self, blocks=blocks)


@dataclass
class Faces:
    """The avatars to draw, by user id (picture bytes, or None for a plain tile)."""

    by_user: dict[int, bytes | None] = field(default_factory=dict)


def panels(count: int) -> list[tuple[int, int]]:
    """The left and right edge, in small pixels, of each of `count` panels, as the art tool draws them."""
    if count == 1:
        return [SOLO]
    if count <= 0:
        return []
    column = (240 - 2 * MARGIN - GAP * (count - 1)) // count
    start = (240 - (count * column + (count - 1) * GAP)) // 2
    return [(start + k * (column + GAP), start + k * (column + GAP) + column - 1) for k in range(count)]


def _write(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    size: int,
    width: int,
    fill: Any,
    *,
    bold: bool = True,
    anchor: str = "la",
) -> None:
    # A name shrinks a little and is then cut, so the names in a panel stay about one size.
    # The outline takes up some of the width on both sides.
    face, fitted = cards.fit_font(text, bold, size, max(16, size - 4), width - 2 * OUTLINE)
    draw.text(xy, fitted, font=face, fill=fill, anchor=anchor, stroke_width=OUTLINE, stroke_fill=cards.INK)


def _round(picture: Image.Image) -> Image.Image:
    mask = Image.new("L", picture.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, picture.width - 1, picture.height - 1), fill=255)
    out = Image.new("RGBA", picture.size, (0, 0, 0, 0))
    out.paste(picture, (0, 0), mask)
    return out


def render(data: BannerData, faces: Faces | None = None) -> bytes:
    """The banner as PNG bytes, 960 x 540: the title under the clear band, up to three leaderboard panels with each member's avatar, name and value, and up to three counters along the bottom. A name the font can't draw at all (only emoji) is drawn as NO_NAME, and a long one is shrunk, then cut with "..."."""
    faces = faces or Faces()
    blocks = data.blocks[:3]
    s = cards.SCALE
    image = cards.scaled(f"server_banner_{len(blocks)}.png")
    draw = ImageDraw.Draw(image)
    accent = ACCENTS.get(data.accent, ACCENTS["orange"])[1]
    _write(
        draw,
        (WIDTH // 2, CLEAR * s + 10),
        cards.drawable(data.title) or "Top members",
        44,
        WIDTH - 2 * MARGIN * s,
        cards.WHITE,
        anchor="ma",
    )

    top, bottom = PANELS[0] * s, PANELS[1] * s
    small = len(blocks) == 3
    picture_size = 60 if not small else 52
    row_height = (bottom - top - 52) // PER_BLOCK
    for (left, right), block in zip(panels(len(blocks)), blocks):
        x0, x1 = left * s, (right + 1) * s
        middle = (x0 + x1) // 2
        _write(draw, (middle, top + 8), cards.drawable(block.heading) or "Top", 28, x1 - x0 - 24, accent, anchor="ma")
        if not block.entries:
            _write(draw, (middle, top + 120), "Nobody yet", 26, x1 - x0 - 24, cards.SOFT, bold=False, anchor="ma")
        for rank, entry in enumerate(block.entries[:PER_BLOCK]):
            y = top + 56 + rank * row_height
            picture = _round(cards.square_picture(faces.by_user.get(entry.user_id), picture_size))
            image.paste(picture, (x0 + 14, y), picture)
            text_x = x0 + 14 + picture_size + 12
            room = x1 - 14 - text_x
            name = cards.drawable(entry.name) or NO_NAME
            _write(draw, (text_x, y), f"{rank + 1}. {name}", 22 if small else 26, room, cards.WHITE)
            _write(
                draw, (text_x, y + picture_size // 2 + 2), entry.value, 20 if small else 24, room, accent, bold=False
            )
    counters = data.counters[:3]
    if counters:
        sx0, sy0, sx1, _ = (value * s for value in STRIP)
        width = (sx1 - sx0) // len(counters)
        for index, (label, value) in enumerate(counters):
            cx = sx0 + index * width + width // 2
            _write(draw, (cx, sy0 + 6), value, 28, width - 24, accent, anchor="ma")
            _write(draw, (cx, sy0 + 38), label, 16, width - 24, cards.SOFT, bold=False, anchor="ma")
    return cards.png_bytes(image)
