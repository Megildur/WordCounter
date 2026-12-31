"""The dashboard's server banner page (`/banner`) and its preview picture (`/banner.png`): the same settings as /banner in Discord, saved through the same `save_banner_settings`, and the same picture as its Preview (`ServerBanner.picture`).

`dashboard_guard` has already checked that the person may manage the server and, for a POST, its CSRF token; each handler checks Manage Server again from `member_access`, as every dashboard page does. The dashboard's script saves the form and redraws the page in place, and without the script it is an ordinary form post. Either way the preview is asked for again at a new address, so it always shows what was saved.
"""

from __future__ import annotations
import logging
import secrets
from dataclasses import replace
from typing import Any

from aiohttp import web

from cogs.utils.server_banner import (
    ACCENTS,
    BANNER_TIMEFRAMES,
    LEVEL_TWO,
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
from web.core import RateLimit, done, limit_all, render
from web.dashboard import guild_context, manager_only, member_access, read_form, require_user, whole_number

log = logging.getLogger(__name__)
routes = web.RouteTableDef()
# Previews per person, on top of what every dashboard page counts towards: each may read the database, fetch avatars and draw a picture. Opening the page and every save asks for one.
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
    guild, _, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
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
        level_two=LEVEL_TWO if "BANNER" not in guild.features else "",
        preview=bot.get_cog("ServerBanner") is not None,
        # A page redrawn in place keeps showing a picture it already has at the same address, even a no-store one.
        version=secrets.token_hex(4),
        **guild_context(guild, can_manage, "banner"),
    )


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/banner")
async def banner_save(request: web.Request) -> web.Response:
    guild, _, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    form, csrf_ok = await read_form(request)
    if not csrf_ok:
        return done(request, guild.id, "banner", "expired_form")
    # Plain ASCII digits only (whole_number): a superscript digit passes str.isdigit() and a very long number is refused by int(), and either was a server error. Saving turns any other number into the nearest choice.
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
    """The banner as it would look now with the saved settings, for the page's preview. Browsers never keep it: it shows the server's members. A HEAD request gets the headers without a picture being drawn."""
    guild, _, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    cog = bot.get_cog("ServerBanner")
    if cog is None:
        raise web.HTTPNotFound()
    if request.method == "HEAD":
        return web.Response(content_type="image/png", headers={"Cache-Control": "private, no-store"})
    limit_all((PREVIEWS, int(require_user(request)["id"])))
    row = await bot.db.banner(guild.id)
    png = await cog.picture(guild, row.settings)
    return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "private, no-store"})
