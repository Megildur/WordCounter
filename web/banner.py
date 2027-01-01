"""Dashboard server banner page (`/banner`) and preview image (`/banner.png`). Shares settings, `save_banner_settings` and `ServerBanner.picture` with Discord's `/banner`.

`dashboard_guard` verifies Manage Server access and POST CSRF tokens first, and each handler rechecks access via `manager_access`. The dashboard script saves the form and swaps the page in place, while browsers without JS submit a normal POST; both reload the preview with a fresh query token so it reflects the saved settings.
"""

from __future__ import annotations
import logging
import secrets
from dataclasses import replace
from typing import Any

from aiohttp import web

from cogs.utils.rules import whole_number
from cogs.utils.server_banner import (
    ACCENTS,
    BANNER_TIMEFRAMES,
    PUBLIC_NOTE,
    REFRESH_CHOICES,
    TEXT_METRICS,
    TITLE_MAX,
    TURN_ON_NOTE,
    BannerSettings,
    gate,
    refresh_label,
    status_text,
    title_note,
)
from web.core import RateLimit, done, limit_all, post_form, render
from web.dashboard import guild_context, manager_access, require_user

log = logging.getLogger(__name__)
routes = web.RouteTableDef()
# Per-user preview limit on top of the general dashboard limit, since each render can hit the database, fetch avatars and draw an image.
PREVIEWS = RateLimit(10, 30.0)

TOGGLES = (
    ("enabled", "Show the banner", "WordCounter keeps the server's banner up to date. " + TURN_ON_NOTE),
    ("show_text", "Text leaderboard", "The top three by messages or words."),
    (
        "show_voice",
        "Voice time",
        "The top three by time in voice, once the server counts voice time (Voice time settings).",
    ),
    ("show_overall", "Overall", "The top three by a point per message and per whole minute in voice."),
    ("show_counters", "Server totals", "Members, and the messages or words and voice time over the time frame."),
)


def banner_fields(settings: BannerSettings) -> list[dict[str, Any]]:
    """The banner's fields in the shape `ui.setting_field` draws."""
    fields: list[dict[str, Any]] = [
        {"name": name, "kind": "bool", "label": label, "help": hint, "value": getattr(settings, name)}
        for name, label, hint in TOGGLES
    ]
    for name, label, hint, choices in (
        (
            "timeframe",
            "Time frame",
            "The stretch the leaderboards and totals cover. Days are in the server's time zone, months in UTC.",
            BANNER_TIMEFRAMES,
        ),
        ("text_metric", "Text leaderboard", "What the text leaderboard and its total count.", TEXT_METRICS),
        (
            "refresh_minutes",
            "Updates",
            "How often WordCounter looks again. It only sends a new banner when the numbers changed.",
            {str(m): f"Every {refresh_label(m)}" for m in REFRESH_CHOICES},
        ),
        ("accent", "Colour", "For the headings and numbers.", {key: value[0] for key, value in ACCENTS.items()}),
    ):
        fields.append(
            {
                "name": name,
                "kind": "choice",
                "label": label,
                "help": hint,
                "value": str(getattr(settings, name)),
                "choices": tuple(choices.items()),
            }
        )
    fields.append(
        {
            "name": "title",
            "kind": "text",
            "label": "Title",
            "help": f"Up to {TITLE_MAX} characters. Leave it empty for “{replace(settings, title='').heading()}”. {title_note(settings.title)}".rstrip(),
            "value": settings.title,
            "max_length": TITLE_MAX,
        }
    )
    return fields


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/banner")
async def banner_page(request: web.Request) -> web.Response:
    guild, _ = await manager_access(request)
    bot = request.app["bot"]
    row = await bot.db.banner(guild.id)
    tracking = await bot.db.has_tracking_enabled(guild.id)
    return render(
        request,
        "server_banner.html",
        "dashboard",
        fields=banner_fields(row.settings),
        banner_status=status_text(guild, row.settings, row.uploaded_at, discord_time=False, tracking=tracking),
        public_note=PUBLIC_NOTE,
        preview=bot.get_cog("ServerBanner") is not None,
        # A page redrawn in place keeps showing a picture it already has at the same address, even a no-store one.
        version=secrets.token_hex(4),
        **guild_context(guild, True, "banner"),
    )


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/banner")
async def banner_save(request: web.Request) -> web.Response:
    guild, _ = await manager_access(request)
    bot = request.app["bot"]
    form = await post_form(request)
    # Plain ASCII digits only (`whole_number`): superscript digits pass `str.isdigit()` and huge numbers make `int()` raise ValueError. Saving snaps any out-of-list choice to the nearest option.
    refresh = whole_number(form.get("refresh_minutes"))
    settings = BannerSettings(
        *(name in form for name, _, _ in TOGGLES),
        text_metric=form.get("text_metric", ""),
        timeframe=form.get("timeframe", ""),
        refresh_minutes=refresh if refresh is not None else BannerSettings().refresh_minutes,
        accent=form.get("accent", ""),
        title=form.get("title", ""),
    )
    await bot.db.save_banner_settings(guild.id, settings)
    cog = bot.get_cog("ServerBanner")
    if cog is not None:
        cog.refresh_soon(guild.id)
    updating = settings.enabled and not gate(guild) and await bot.db.has_tracking_enabled(guild.id)
    return done(request, guild.id, "banner", "banner_saved" if updating else "banner_kept")


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/banner.png")
async def banner_preview(request: web.Request) -> web.Response:
    """Renders a live preview PNG using the server's saved banner settings. Never cached by browsers (`site_middleware` sets no-store on all dashboard routes since it contains member data). HEAD returns headers without rendering."""
    guild, _ = await manager_access(request)
    bot = request.app["bot"]
    cog = bot.get_cog("ServerBanner")
    if cog is None:
        raise web.HTTPNotFound()
    if request.method == "HEAD":
        return web.Response(content_type="image/png")
    limit_all((PREVIEWS, int(require_user(request)["id"])))
    row = await bot.db.banner(guild.id)
    png = await cog.picture(guild, row.settings)
    return web.Response(body=png, content_type="image/png")
