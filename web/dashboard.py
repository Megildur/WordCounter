"""The signed-in dashboard at /dashboard.

Everyone sees their own stats in the servers they share with the bot, and the servers they manage that don't have the bot yet, each with a link to add it (from the server list Discord sends at login, which only decides what the page offers). People with Manage Server also get that server's leaderboard, members, analytics, per-member resets and settings, which do the same things as /settings in Discord. Pages are Jinja templates, and every change is an HTML form POST that redirects back with a `?msg=` code. The dashboard's script (web/static/js/dashboard.js) sends the same forms with fetch and asking for JSON, which `json_answer` in web/core.py makes of that redirect, so a save doesn't reload the page; without the script the forms work as they are. The counting-rule pages, keyword rules, quick setups and count lookup are in web/rules_pages.py, and the analytics pages in web/analytics.py.
"""

from __future__ import annotations
import asyncio
import logging
import math
import time
from datetime import datetime, UTC
from typing import Any
from collections.abc import Callable, Iterable
from urllib.parse import quote, urlencode
import discord
from aiohttp import web
from cogs.utils import components, lookup, member_lookup
from cogs.utils.config import guild_invite_url
from cogs.utils.jar import SPAM_NOTE, days_to_clear, money, unit_label, utc_day, week_start
from cogs.utils.voice_time import forget_voice, with_voice_months
from cogs.utils.server_settings import LEADERBOARDS, TRACKABLE_CHANNEL_TYPES, WIPES, analysis_state, parse_keywords
from web import auth
from web.core import (
    ENV,
    Banned,
    RateLimit,
    Refused,
    TryAgain,
    _under,
    client_id,
    current_user,
    done,
    error_page,
    limit_all,
    limit_write,
    post_form,
    render,
    sent_from_other_site,
)

routes = web.RouteTableDef()
log = logging.getLogger(__name__)

# The only page under /dashboard/{guild_id} that a member without Manage Server may open: their own stats. `dashboard_guard` closes every other page under a server to non-managers, so a page added later is for managers until it is listed here.
MEMBER_PAGES = {"/dashboard/{guild_id}"}

# WordCounter's own numbers (web/analytics.py), for the bot's owner alone. `dashboard_guard` answers anyone else as if the address didn't exist.
OWNER_PAGE = "/dashboard/owner/analytics"
# How long the owner check may wait when discord.py hasn't asked Discord who owns the application yet.
OWNER_LOOKUP_SECONDS = 1.0

PAGE_SIZE = 25
KEYWORD_TOP = 10
# Every dashboard page reads the database, whose few pooled connections everything shares, so a signed-in person gets 90 requests per 30 seconds, much more than clicking around needs.
REQUESTS = RateLimit(90, 30.0)
LISTABLE_TYPES = (*TRACKABLE_CHANNEL_TYPES, discord.ChannelType.category)
# What a list of counts calls the channels its reader or WordCounter can't see, added up.
HIDDEN_CHANNELS = "Hidden channels"


def whole_number(value: Any) -> int | None:
    """Returns the ID or page number in a query or form value as an int, or None when it isn't one. IDs fit in 63 bits, the size of the database's BIGINT."""
    return auth._whole(value, 2**63)


def page_url(path: str, anchor: str = "", **query: Any) -> str:
    """Builds a URL from a path, a query string that leaves out empty values, and an optional #anchor."""
    filled = {key: value for key, value in query.items() if value not in (None, "")}
    return path + (f"?{urlencode(filled)}" if filled else "") + (f"#{anchor}" if anchor else "")


def leaderboard_url(guild_id: int, metric: str, channel_id: int | None = None, page: int | None = None) -> str:
    return page_url(f"/dashboard/{guild_id}/leaderboard", metric=metric, channel=channel_id, page=page)


# Registered as a template global, so templates build leaderboard links with this same function.
ENV.globals["leaderboard_url"] = leaderboard_url


def paginate(items: list[Any], requested: Any) -> tuple[list[Any], int, int]:
    """Returns (the items on the requested page, the page number, the page count). A page number outside the range is clamped to it. Pages hold PAGE_SIZE items."""
    pages = max(1, math.ceil(len(items) / PAGE_SIZE))
    page = min(max(1, whole_number(requested) or 1), pages)
    start = (page - 1) * PAGE_SIZE
    return items[start : start + PAGE_SIZE], page, pages


def signed_out(request: web.Request) -> bool:
    """Whether nobody is signed in. The request on which a ban ends someone's logins isn't a signed-out one yet: `require_user` tells them about the ban."""
    return current_user(request) is None and not request.get("banned")


def require_user(request: web.Request) -> auth.User:
    """Returns the signed-in user. Someone who isn't signed in is redirected to /login and back to this page afterwards (/dashboard itself shows them a login button instead, so it asks `signed_out` first). A banned user, whose logins the middleware has just ended, gets a 403 that says so; their next visit is a signed-out one. One banned while the page is being made gets it too. Every dashboard handler goes through this, directly or through `member_access`."""
    user = current_user(request)
    if request.get("banned") or (user is not None and int(user["id"]) in request.app["bot"].blacklisted):
        raise Banned(text="You've been banned from using WordCounter, so the dashboard is closed to you.")
    if user is None:
        # "&" and "?" are escaped too, or the rest of this address would be read as /login's own ?force= or ?refresh=.
        raise web.HTTPFound(f"/login?next={quote(request.path_qs, safe='/')}")
    # A handler that checks again, such as read_form after member_access, doesn't count the request twice.
    if not request.get("rate_checked"):
        request["rate_checked"] = True
        limit_all((REQUESTS, int(user["id"])))
    return user


def icon_url(guild: discord.Guild) -> str | None:
    return guild.icon.with_size(128).url if guild.icon else None


# How many servers the server list asks Discord about for one visit, and how long it waits for all of them together.
LIST_LOOKUPS = 12
LIST_LOOKUP_SECONDS = 3.0


async def find_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    """Someone's member in the server, or None when they aren't in it (`member_lookup.find_member`). A Discord that can't say is the 503 "try again" page."""
    try:
        return await member_lookup.find_member(guild, user_id)
    except member_lookup.Unanswered as error:
        raise web.HTTPServiceUnavailable() from error


def manages(member: discord.Member) -> bool:
    """Whether a member may use the manager pages: requires Manage Server while not timed out."""
    return not components.is_member_timed_out(member) and member.guild_permissions.manage_guild


def _wrong_method(request: web.Request) -> bool:
    """Whether the address exists but doesn't take this method, so aiohttp's own 405 is what would answer."""
    return isinstance(request.match_info.http_exception, web.HTTPMethodNotAllowed)


def _server_named(request: web.Request) -> int | None:
    """The server ID in a dashboard address, or None for one too big to be an ID. A request with the wrong method has no match to read it from, so there it comes from the address itself."""
    named = request.match_info.get("guild_id")
    if named is None and _wrong_method(request):
        parts = request.path.split("/")
        named = parts[2] if len(parts) > 2 and parts[1] == "dashboard" else None
    return whole_number(named)


async def member_access(request: web.Request) -> tuple[discord.Guild, discord.Member, bool]:
    """Checks the signed-in person may see this server's dashboard, and returns (guild, their member, whether they may use the manager pages).

    The bot not being in the server, or the person not being in it, gives the same 404 as any missing page. A banned server gives a 403, and one Discord has an outage in a 503. `dashboard_guard` runs this before every `/dashboard/{guild_id}` handler and keeps the answer on the request, so a handler that calls it again gets the same answer without another look-up, and the manager-only pages then check the flag themselves too.
    """
    if "access" in request:
        return request["access"]
    user = require_user(request)
    guild_id = _server_named(request)
    guild = request.app["bot"].get_guild(guild_id) if guild_id else None
    if guild is None:
        raise web.HTTPNotFound()
    # Verify membership before checking guild blacklist so non-members always receive 404 (prevents guild-blacklist existence oracle).
    member = await find_member(guild, int(user["id"]))
    if member is None:
        raise web.HTTPNotFound()
    if guild.id in request.app["bot"].blacklisted:
        raise Banned(text="This server has been banned from using WordCounter, so its dashboard is closed.")
    if getattr(guild, "unavailable", False):
        # Its channels, roles and members are old or missing until Discord is back, so every setting would look as if what it names were deleted.
        raise TryAgain(
            text="This server isn't available on Discord right now, so its dashboard can't be used. Try again in a moment."
        )
    manager = manages(member)
    # Only for the words on the "managers only" page: someone with a role that gives Manage Server, or everything, who is timed out is told why they are shut out.
    request["timed_out"] = (
        not manager
        and components.is_member_timed_out(member)
        and any(role.permissions.manage_guild or role.permissions.administrator for role in member.roles)
    )
    request["access"] = guild, member, manager
    return request["access"]


async def is_bot_owner(request: web.Request) -> bool:
    """Whether the signed-in person owns WordCounter's Discord application (or is on its team), by discord.py's `is_owner`. Nobody signed in, a banned account, and a lookup that fails or takes too long all count as no."""
    user = current_user(request)
    bot = request.app["bot"]
    if user is None or int(user["id"]) in bot.blacklisted:
        return False
    try:
        return bool(await asyncio.wait_for(bot.is_owner(discord.Object(int(user["id"]))), OWNER_LOOKUP_SECONDS))
    except Exception:
        log.debug("Owner lookup failed for a dashboard page", exc_info=True)
        return False


def manager_only(request: web.Request) -> web.Response:
    if request.get("timed_out"):
        return error_page(
            request,
            403,
            "Timed out",
            "Discord takes a member's permissions away while they're timed out, so the manager pages open again when your timeout ends.",
        )
    return error_page(
        request, 403, "Managers only", "You need the Manage Server permission in this server to see this."
    )


def _csrf_fallback_path(request: web.Request, guild_id: int | None) -> str:
    """Safe GET target after a failed CSRF check so POST-only dashboard routes never redirect into a 405 Method Not Allowed."""
    resource = request.match_info.route.resource
    if resource is not None and any(route.method == "GET" for route in resource):
        return f"{request.path}?msg=expired_form"
    if guild_id is not None:
        return f"/dashboard/{guild_id}?msg=expired_form"
    return "/dashboard?msg=expired_form"


@web.middleware
async def dashboard_guard(request: web.Request, handler) -> web.StreamResponse:
    """Runs before every handler under /dashboard, so none of them can forget the checks: the person is signed in and not banned, a mutating request sent from another site is refused, the person is in the server and (for every page but their own stats) may manage it, and a mutating request carries their CSRF token. One with a bad token is sent back to a safe GET page with the "form expired" message and changes nothing.

    It goes by the route's pattern, not by each handler, so a new page is covered the moment it is added. /dashboard itself is let through signed out, for its login button. The one page under it with no server in its address is the owner's (OWNER_PAGE): everyone but the bot's owner, and every method but GET and HEAD, gets the 404 of a page that doesn't exist. A method the address doesn't take passes the same checks on the person before it gets its 405.
    """
    resource = request.match_info.route.resource
    pattern = resource.canonical if resource is not None else ""
    # aiohttp answers a method the address doesn't take with a route of its own, which has no pattern. It goes through the checks too, or its 405 and Allow header would tell anyone which addresses exist.
    wrong_method = _wrong_method(request) and _under(request.path, "/dashboard")
    if not wrong_method and pattern != "/dashboard" and not pattern.startswith("/dashboard/"):
        return await handler(request)
    if pattern == OWNER_PAGE:
        # Checked before anything that answers differently from an address that doesn't exist (the login redirect, the ban page, the request limit, a 405), so none of them tells anyone the page is there.
        if request.method not in ("GET", "HEAD") or not await is_bot_owner(request):
            raise web.HTTPNotFound()
        require_user(request)
        return await handler(request)
    if pattern == "/dashboard" and signed_out(request):
        # The one page here that says something to anyone: what the dashboard is for, with a login button.
        return await handler(request)
    user = require_user(request)
    on_a_server = _server_named(request) is not None
    if not on_a_server and pattern != "/dashboard" and not (wrong_method and request.path == "/dashboard"):
        # A page under /dashboard with no server in its address is one the guard doesn't know how to protect, so it is closed to everyone until the guard is taught about it.
        raise web.HTTPNotFound()
    mutating = request.method not in ("GET", "HEAD", "OPTIONS")
    if mutating and sent_from_other_site(request):
        raise Refused(text="That form was sent from another site, so it was refused.")
    guild_id = None
    if on_a_server:
        guild, _, manager = await member_access(request)
        if not manager and pattern not in MEMBER_PAGES:
            return manager_only(request)
        guild_id = guild.id
    if mutating and not wrong_method:
        if not auth.check_csrf(user, sent_token(request, await post_form(request))):
            raise web.HTTPFound(_csrf_fallback_path(request, guild_id))
        limit_write(int(user["id"]), guild_id)
    return await handler(request)


def person(guild: discord.Guild, user_id: int, bot: Any = None, member: discord.Member | None = None) -> dict[str, Any]:
    """Name and avatar for a row in a list, checking guild cache, bot user cache, and fetched-name cache before falling back to "Former member". `member` is the one Discord was asked for, when the guild cache doesn't have them. A banned person who isn't in the server is always "Former member". Only call it for someone in the server or with something recorded there: the last two caches know people from every server."""
    member = guild.get_member(user_id) or member
    if member is not None:
        return {
            "id": user_id,
            "name": member.display_name,
            "avatar_url": member.display_avatar.with_size(64).url,
        }
    if user_id in getattr(bot, "blacklisted", ()):
        return {"id": user_id, "name": "Former member", "avatar_url": None}
    user = bot.get_user(user_id) if bot is not None and hasattr(bot, "get_user") else None
    if user is not None:
        return {
            "id": user_id,
            "name": user.display_name,
            "avatar_url": user.display_avatar.with_size(64).url,
        }
    cached = components.cached_name(user_id)
    return {
        "id": user_id,
        "name": cached if cached and cached != components.FORMER_MEMBER else "Former member",
        "avatar_url": None,
    }


def channel_label(guild: discord.Guild, channel_id: int, member: discord.Member) -> str:
    """A channel's or category's name for a page `member` reads, or its ID when they or WordCounter can't see it."""
    # Channel id 1 is stored in the channels table to mean the whole server.
    return "Entire server" if channel_id == 1 else components.channel_name(guild, channel_id, member)


def category_heading(category: discord.CategoryChannel | None, member: discord.Member) -> str:
    """What a channel picker writes above a category's channels, which can be seen when their category can't."""
    if category is None:
        return "No category"
    if components.member_can_see(member, category):
        return category.name
    return f"A category {'WordCounter' if components.is_hidden(category) else 'you'} can't see"


def channel_groups(
    guild: discord.Guild, member: discord.Member, include_categories: bool, exclude: tuple[int, ...] = ()
) -> list[dict[str, Any]]:
    """Groups the server's trackable channels that `member` can see by category for a channel picker, as a list of {label, options}.

    With `include_categories` each category they can see also gets a "whole category" option at the top of its group. Ids in `exclude`, such as ones already listed, are left out.
    """
    groups = []
    for category, channels in guild.by_category():
        options = [
            {"id": channel.id, "label": f"#{channel.name}"}
            for channel in channels
            if channel.type in TRACKABLE_CHANNEL_TYPES
            and channel.id not in exclude
            and components.member_can_see(member, channel)
        ]
        if include_categories and category is not None and category.id not in exclude:
            if components.member_can_see(member, category):
                options.insert(0, {"id": category.id, "label": f"{category.name} (whole category)"})
        if options:
            groups.append({"label": category_heading(category, member), "options": options})
    return groups


def channel_menu(
    groups: list[dict[str, Any]], selected: int | None, link: Callable[[int | None], str], empty_label: str
) -> dict[str, Any]:
    """Builds a channel picker out of links, so it works without the dashboard's script. Each option's `url` (from `link(channel id)`) reloads the page with that channel chosen, and the first option, `empty_label`, clears the choice."""
    return {
        "current": next(
            (option["label"] for group in groups for option in group["options"] if option["id"] == selected),
            empty_label,
        ),
        "selected": selected,
        "groups": [
            {"label": None, "options": [{"label": empty_label, "url": link(None), "selected": selected is None}]}
        ]
        + [
            {
                "label": group["label"],
                "options": [
                    {"label": option["label"], "url": link(option["id"]), "selected": option["id"] == selected}
                    for option in group["options"]
                ],
            }
            for group in groups
        ],
    }


def valid_channel(guild: discord.Guild, member: discord.Member, value: Any, include_categories: bool) -> int | None:
    """Returns the channel id when it exists in this server, is a type the dashboard allows and is one `member` can see, otherwise None. Query and form values come from the browser, so they are checked before use."""
    channel = guild.get_channel(whole_number(value) or 0)
    allowed = LISTABLE_TYPES if include_categories else TRACKABLE_CHANNEL_TYPES
    if channel is None or channel.type not in allowed or not components.member_can_see(member, channel):
        return None
    return channel.id


def channel_gone(guild: discord.Guild, member: discord.Member, value: Any, include_categories: bool) -> bool:
    """Whether a page's address picks a channel that can't be used (deleted since the link was made, say, or hidden from `member`). `valid_channel` answers None for it, the same as for no channel, so the page has to say why it shows every channel."""
    return bool(value) and valid_channel(guild, member, value, include_categories) is None


def casefolded(keywords: Iterable[str]) -> set[str]:
    """The keywords on a server's list, compared without regard to case as `add_keywords` does. A keyword taken off the list keeps its counts, so a page asks this before it names one."""
    return {keyword.casefold() for keyword in keywords}


def is_unseen(guild: discord.Guild, channel_id: int, member: discord.Member) -> bool:
    """Whether a channel something was counted in is one `member` or WordCounter can't see. A list of counts adds all of those up in one row (`HIDDEN_CHANNELS`), so it tells nobody how busy one of them is or what somebody wrote in it."""
    channel = guild.get_channel(channel_id)
    return channel is not None and not components.member_can_see(member, channel)


def _month_channels(
    guild: discord.Guild, viewer: discord.Member, listed: set[str], channels: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    """A month's rows by channel for a page `viewer` reads, most words first, with the keywords in `listed`."""
    rows = []
    hidden: dict[str, Any] = {"label": HIDDEN_CHANNELS, "keywords": {}}
    for channel_id, data in channels.items():
        keywords = {keyword: count for keyword, count in data["keywords"].items() if keyword.casefold() in listed}
        if not is_unseen(guild, channel_id, viewer):
            rows.append({"label": channel_label(guild, channel_id, viewer), **data, "keywords": keywords})
            continue
        for name in ("words", "messages", "attachments", "emojis"):
            hidden[name] = hidden.get(name, 0) + data[name]
        for keyword, count in keywords.items():
            hidden["keywords"][keyword] = hidden["keywords"].get(keyword, 0) + count
    if "words" in hidden:
        rows.append(hidden)
    for row in rows:
        row["keywords"] = sorted(row["keywords"].items())
    return sorted(rows, key=lambda row: -row["words"])


def _shape_member_stats(
    guild: discord.Guild,
    viewer: discord.Member,
    listed: set[str],
    full_stats: tuple[int, int, int, int, list[tuple[str, int]]],
    monthly: list[dict[str, Any]],
    voice: tuple[int, dict[tuple[int, int], int]] = (0, {}),
) -> dict[str, Any]:
    words, messages, attachments, emojis, keywords = full_stats
    voice_total, voice_months = voice
    months = []
    for month in with_voice_months(monthly, voice_months):
        months.append(
            {
                **month,
                "keywords": sorted(
                    ((k, v) for k, v in month["keywords"].items() if v > 0 and k.casefold() in listed),
                    key=lambda item: -item[1],
                ),
                "channels": _month_channels(guild, viewer, listed, month["channels"]),
            }
        )
    return {
        "totals": {
            "words": words,
            "messages": messages,
            "attachments": attachments,
            "emojis": emojis,
            "voice": voice_total,
        },
        "keywords": sorted((item for item in keywords if item[0].casefold() in listed), key=lambda item: -item[1]),
        "months": months,
        "empty": not (words or messages or attachments or emojis or keywords or voice_total),
    }


def _shape_jar_summary(settings: dict[str, Any], data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not settings["enabled"] or data is None:
        return None
    balance = data["balance"]
    spam_until = data["spam_until"] if data["spam_until"] > time.time() else None
    return {
        "label": "Debt" if balance < 0 else "Wallet",
        "balance": money(settings, balance),
        "in_debt": balance < 0,
        "streak": data["streak"],
        "best": data["best_streak"],
        "swears": data["swears"],
        "week": money(settings, data["week_fines"]),
        "days_to_clear": days_to_clear(-balance, data["streak"]) if balance < 0 else 0,
        "spam_until": datetime.fromtimestamp(spam_until, UTC).strftime("%H:%M UTC") if spam_until else None,
        "spam_note": SPAM_NOTE,
        "unit": unit_label(settings),
    }


async def member_stats(bot, guild: discord.Guild, viewer: discord.Member, user_id: int) -> dict[str, Any]:
    """One member's totals, keywords, voice time and monthly history shaped for the templates, months newest first with each month's channels sorted by words and named for `viewer`, who reads the page (the ones they can't see are one row). Only the server's current keywords are shown, and `empty` is True when nothing is recorded, a removed keyword's counts included."""
    listed = casefolded(await bot.db.get_keywords(guild.id))
    full_stats, monthly, voice = await bot.db.get_user_stats_with_monthly(guild.id, user_id)
    return _shape_member_stats(guild, viewer, listed, full_stats, monthly, voice)


async def jar_summary(bot, guild_id: int, user_id: int) -> dict[str, Any] | None:
    """The swear jar numbers for one member, or None when the jar is off in this server."""
    settings = await bot.db.jar_settings(guild_id)
    if not settings["enabled"]:
        return None
    data = await bot.db.jar_member(guild_id, user_id, week_start(utc_day()))
    return _shape_jar_summary(settings, data)


def refresh_jar(request: web.Request, guild_id: int) -> None:
    """Drops the swear jar cog's cached state for a server, so a change made on the website takes effect in Discord at once instead of when the cache expires."""
    cog = request.app["bot"].get_cog("SwearJar")
    if cog is not None:
        cog.invalidate(guild_id)


def guild_context(guild: discord.Guild, can_manage: bool, tab: str) -> dict[str, Any]:
    return {
        "guild": {"id": guild.id, "name": guild.name, "icon_url": icon_url(guild)},
        "can_manage": can_manage,
        "tab": tab,
    }


async def confirmed_and_free(
    request: web.Request, form, guild: discord.Guild, running_only: bool = False
) -> str | None:
    """Returns the `?msg=` code for why a destructive action must not run, or None when it may.

    "confirm_needed" means the confirmation box wasn't ticked. "busy" means an analysis is running or, unless `running_only` is set, a saved run exists.
    """
    if form.get("confirm") != "yes":
        return "confirm_needed"
    running, busy = await analysis_state(request.app["bot"], guild.id)
    return "busy" if (running if running_only else busy) else None


def sent_token(request: web.Request, form) -> str | None:
    """The CSRF token a POST carries: the form's `csrf` field, or the `X-CSRF-Token` header the dashboard's script also sends."""
    return form.get("csrf") or request.headers.get("X-CSRF-Token")


async def read_form(request: web.Request) -> tuple[Any, bool]:
    """Returns the POSTed form and whether its CSRF token (sent_token) is valid for the signed-in user. Handlers must check the flag before changing anything."""
    user = require_user(request)
    form = await post_form(request)
    return form, auth.check_csrf(user, sent_token(request, form))


@routes.get("/dashboard")
async def dashboard(request: web.Request) -> web.Response:
    """The person's servers: the ones they share with the bot, and the ones they manage that the bot isn't in yet, with a link to add it. Signed out, a page that says what the dashboard is for, with a login button.

    The second list comes from the server list Discord sent at login (kept in memory for an hour, `loaded` is False when there isn't one). It only decides what the page offers. Opening a server and every setting is still checked against the bot's own view of the member in `member_access`.

    Discord is asked about the servers whose member list doesn't have the person when that login list names them, then about the others whose member list isn't complete, LIST_LOOKUPS at most within LIST_LOOKUP_SECONDS. One the login named that Discord isn't asked or doesn't answer about is listed on the login's word.
    """
    if signed_out(request):
        # A page and not a redirect, because Discord and other apps ask for a shared link without a login, and following one into Discord's login would leave them nothing to preview.
        return render(request, "dashboard_login.html", "dashboard")
    user = require_user(request)
    user_id = int(user["id"])
    bot = request.app["bot"]
    managed = bot.db.web_servers(user_id)
    managed_ids = {server["id"] for server in managed or ()}
    # Each server they are in, and whether they may use its manager pages.
    shared: list[tuple[discord.Guild, bool]] = []
    named, partial = [], []
    for guild in bot.guilds:
        if guild.id in bot.blacklisted:
            continue
        member = guild.get_member(user_id)
        if member is not None:
            shared.append((guild, manages(member)))
        elif guild.id in managed_ids:
            named.append(guild)
        elif not guild.chunked:
            partial.append(guild)
    if named or partial:
        answers = await member_lookup.look_in((named + partial)[:LIST_LOOKUPS], user_id, LIST_LOOKUP_SECONDS)
        shared += [(guild, manages(answers[guild.id])) for guild in named + partial if answers.get(guild.id)]
        shared += [(guild, True) for guild in named if guild.id not in answers]
    servers = [
        {"id": guild.id, "name": guild.name, "icon_url": icon_url(guild), "manager": manager}
        for guild, manager in sorted(shared, key=lambda found: found[0].name.lower())
    ]
    invitable = [
        {**server, "invite_url": guild_invite_url(server["id"], client_id(bot))}
        for server in managed or ()
        if bot.get_guild(server["id"]) is None and server["id"] not in bot.blacklisted
    ]
    return render(
        request,
        "dashboard.html",
        "dashboard",
        servers=servers,
        invitable=invitable,
        loaded=managed is not None,
        owner_page=OWNER_PAGE if await is_bot_owner(request) else None,
    )


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}")
async def own_stats(request: web.Request) -> web.Response:
    guild, member, can_manage = await member_access(request)
    bot = request.app["bot"]
    if hasattr(bot.db, "dashboard_member_bundle"):
        bundle = await bot.db.dashboard_member_bundle(guild.id, member.id, week_start(utc_day()), include_tracking=True)
        listed = casefolded(bundle["keywords"])
        stats = _shape_member_stats(guild, member, listed, bundle["full_stats"], bundle["months"], bundle["voice"])
        tracking = bundle["tracking"]
        jar = _shape_jar_summary(bundle["jar_settings"], bundle["jar_member"])
    else:
        stats = await member_stats(bot, guild, member, member.id)
        tracking = await bot.db.has_tracking_enabled(guild.id)
        jar = await jar_summary(bot, guild.id, member.id)
    return render(
        request,
        "server_stats.html",
        "dashboard",
        stats=stats,
        tracking=tracking,
        jar=jar,
        **guild_context(guild, can_manage, "stats"),
    )


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/leaderboard")
async def leaderboard(request: web.Request) -> web.Response:
    guild, viewer, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    metric = request.query.get("metric") if request.query.get("metric") in LEADERBOARDS else "words"
    channel_id = valid_channel(guild, viewer, request.query.get("channel"), include_categories=False)
    context: dict[str, Any] = {
        "metric": metric,
        "labels": LEADERBOARDS,
        "channel_id": channel_id,
        "channel_gone": channel_gone(guild, viewer, request.query.get("channel"), include_categories=False),
        "channel_label": channel_label(guild, channel_id, viewer) if channel_id else None,
    }

    if metric == "keywords":
        listed = casefolded(await bot.db.get_keywords(guild.id))
        context["keyword_leaders"] = [
            {
                "keyword": keyword,
                "rows": [
                    {"rank": rank, "count": count, **person(guild, uid, bot)}
                    for rank, (uid, count) in enumerate(users[:KEYWORD_TOP], start=1)
                ],
                "total": len(users),
            }
            for keyword, users in await bot.db.get_keyword_leaders(guild.id, channel_id)
            if keyword.casefold() in listed
        ]
    else:
        if metric == lookup.OVERALL:
            # Overall is worked out from the messages and voice rankings (lookup.overall), so it pages through the whole list.
            result = await lookup.overall(
                bot.db, lookup.Query(guild.id, "messages", (channel_id,) if channel_id else (), view="members")
            )
            shown, page, pages = paginate(result.rows, request.query.get("page"))
            total = len(result.rows)
        elif hasattr(bot.db, "get_leaderboard_page"):
            page = max(1, whole_number(request.query.get("page")) or 1)
            shown, total = await bot.db.get_leaderboard_page(
                metric, guild.id, channel_id, PAGE_SIZE, (page - 1) * PAGE_SIZE
            )
            pages = max(1, math.ceil(total / PAGE_SIZE))
            if page > pages:
                page = pages
                shown, total = await bot.db.get_leaderboard_page(
                    metric, guild.id, channel_id, PAGE_SIZE, (page - 1) * PAGE_SIZE
                )
        else:
            rows = await bot.db.get_leaderboard(metric, guild.id, channel_id)
            shown, page, pages = paginate(rows, request.query.get("page"))
            total = len(rows)
        start = (page - 1) * PAGE_SIZE
        context.update(
            rows=[
                {
                    "rank": start + index,
                    "count": count,
                    "amount": lookup.number(metric, count),
                    **person(guild, uid, bot),
                }
                for index, (uid, count) in enumerate(shown, start=1)
            ],
            page=page,
            pages=pages,
            total=total,
        )

    context["history"] = await bot.db.get_channel_monthly_breakdown(guild.id, channel_id) if channel_id else []
    context["channel_menu"] = channel_menu(
        channel_groups(guild, viewer, include_categories=False),
        channel_id,
        lambda cid: leaderboard_url(guild.id, metric, cid),
        "Whole server",
    )
    return render(
        request, "server_leaderboard.html", "dashboard", **context, **guild_context(guild, can_manage, "leaderboard")
    )


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/members")
async def members(request: web.Request) -> web.Response:
    guild, _, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    db = bot.db
    query = request.query.get("q", "").strip()[:100]
    showing_former = request.query.get("former") == "1"
    needle = query.casefold()
    active_ids = {m.id for m in guild.members}

    if showing_former:
        if hasattr(db, "get_member_totals"):
            words, messages = await db.get_member_totals(guild.id)
        else:
            words = dict(await db.get_leaderboard("words", guild.id, None))
            messages = dict(await db.get_leaderboard("messages", guild.id, None))
        former_ids = [
            uid for uid in words.keys() | messages.keys() if uid not in active_ids and uid not in bot.blacklisted
        ]
        entries = []
        for uid in former_ids:
            info = person(guild, uid, bot)
            if not needle or needle in info["name"].casefold() or needle == str(uid):
                entries.append({**info, "words": words.get(uid, 0), "messages": messages.get(uid, 0)})
        entries.sort(key=lambda row: (-row["words"], row["name"].casefold(), row["id"]))
        rows, page, pages = paginate(entries, request.query.get("page"))
        total = len(entries)
    else:
        # Bots are listed only where the server counts them, and never WordCounter, whose messages are never counted. Banned people have no member page, so they aren't listed either.
        count_bots = (await db.get_rules(guild.id)).settings.count_bots
        # The bot has no user of its own until Discord's first answer.
        own_id = bot.user.id if bot.user else None
        found = sorted(
            (
                m
                for m in guild.members
                if (not m.bot or (count_bots and m.id != own_id))
                and m.id not in bot.blacklisted
                and (needle in m.display_name.casefold() or needle in m.name.casefold() or needle == str(m.id))
            ),
            key=lambda m: m.display_name.casefold(),
        )
        shown, page, pages = paginate(found, request.query.get("page"))
        shown_ids = [m.id for m in shown]
        # Numeric ID searches also surface former members who have recorded server stats.
        extra_former_id: int | None = None
        query_id = whole_number(query)
        if not shown and query_id and query_id not in active_ids and query_id not in bot.blacklisted:
            shown_ids = [query_id]
            extra_former_id = query_id
        if hasattr(db, "get_member_totals_for_ids"):
            words, messages = await db.get_member_totals_for_ids(guild.id, shown_ids)
        else:
            words = dict(await db.get_leaderboard("words", guild.id, None))
            messages = dict(await db.get_leaderboard("messages", guild.id, None))
        if extra_former_id is not None and (extra_former_id in words or extra_former_id in messages):
            rows = [
                {
                    **person(guild, extra_former_id, bot),
                    "words": words.get(extra_former_id, 0),
                    "messages": messages.get(extra_former_id, 0),
                }
            ]
            total = 1
        else:
            rows = [
                {**person(guild, m.id, bot), "words": words.get(m.id, 0), "messages": messages.get(m.id, 0)}
                for m in shown
            ]
            total = len(found)

    def link(number: int) -> str:
        return page_url(f"/dashboard/{guild.id}/members", q=query, former="1" if showing_former else None, page=number)

    return render(
        request,
        "server_members.html",
        "dashboard",
        rows=rows,
        query=query,
        showing_former=showing_former,
        chunked=guild.chunked,
        toggle_former_url=page_url(f"/dashboard/{guild.id}/members", q=query, former=None if showing_former else "1"),
        total=total,
        page=page,
        pages=pages,
        prev_url=link(page - 1) if page > 1 else None,
        next_url=link(page + 1) if page < pages else None,
        **guild_context(guild, can_manage, "members"),
    )


def _member_id(request: web.Request) -> int:
    """The person a member page's address names. An ID nobody can have (0, or one too big) and a banned person get the 404 of a page that doesn't exist."""
    member_id = whole_number(request.match_info["member_id"])
    if not member_id or member_id in request.app["bot"].blacklisted:
        raise web.HTTPNotFound()
    return member_id


async def _member_record(
    bot: Any, guild: discord.Guild, viewer: discord.Member, member_id: int
) -> tuple[dict[str, Any], bool, dict[str, Any] | None, discord.Member | None]:
    """What this server holds on one person: (their stats with channels named for `viewer`, whether they were analyzed, their jar, their member). Someone who isn't in the server and has nothing recorded in it gets a 404, or a manager could look up the name and picture of anyone WordCounter meets in other servers, and note resets for them. Discord is asked about someone the member list doesn't have only when nothing is recorded about them, so the member can be None for someone who is in the server."""
    if hasattr(bot.db, "dashboard_member_bundle"):
        bundle = await bot.db.dashboard_member_bundle(guild.id, member_id, week_start(utc_day()), include_analyzed=True)
        listed = casefolded(bundle["keywords"])
        stats = _shape_member_stats(guild, viewer, listed, bundle["full_stats"], bundle["months"], bundle["voice"])
        analyzed = bundle["analyzed"]
        jar = _shape_jar_summary(bundle["jar_settings"], bundle["jar_member"])
        recorded = bundle["recorded"]
    else:
        stats = await member_stats(bot, guild, viewer, member_id)
        analyzed = await bot.db.is_user_analyzed(guild.id, member_id)
        jar = await jar_summary(bot, guild.id, member_id)
        recorded = analyzed or jar is not None or not stats["empty"]
    member = guild.get_member(member_id) if recorded else await find_member(guild, member_id)
    if not recorded and member is None:
        raise web.HTTPNotFound()
    return stats, analyzed, jar, member


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/members/{member_id:[0-9]{1,19}}")
async def member_page(request: web.Request) -> web.Response:
    guild, viewer, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    member_id = _member_id(request)
    running, busy = await analysis_state(bot, guild.id)
    stats, analyzed, jar, member = await _member_record(bot, guild, viewer, member_id)
    return render(
        request,
        "server_member.html",
        "dashboard",
        person=person(guild, member_id, bot, member),
        stats=stats,
        analyzed=analyzed,
        jar=jar,
        running=running,
        busy=busy,
        reset_menu=channel_menu(
            channel_groups(guild, viewer, include_categories=False),
            valid_channel(guild, viewer, request.query.get("channel"), include_categories=False),
            lambda cid: page_url(f"/dashboard/{guild.id}/members/{member_id}", "reset-member", channel=cid),
            "Every channel",
        ),
        channel_gone=channel_gone(guild, viewer, request.query.get("channel"), include_categories=False),
        **guild_context(guild, can_manage, "members"),
    )


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/members/{member_id:[0-9]{1,19}}")
async def member_action(request: web.Request) -> web.Response:
    guild, viewer, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    member_id = _member_id(request)
    former = guild.get_member(member_id) is None
    if former:
        try:
            _, _, _, member = await _member_record(request.app["bot"], guild, viewer, member_id)
        except web.HTTPNotFound:
            # A second press of a reset that took the last thing recorded lands here too. The answer is the same for any ID, so it tells nobody who that is.
            return done(request, guild.id, "members", "nothing_recorded", former="1")
        former = member is None
    db = request.app["bot"].db
    form, csrf_ok = await read_form(request)
    action = form.get("action")
    # Nothing changes unless the CSRF token matches. Every action that ran ends in a redirect with a `?msg=` code, so refreshing the page never repeats it.
    if not csrf_ok:
        result = "expired_form"
    elif action not in ("reset_member", "reanalyze_member", "reset_jar"):
        result = "bad_action"
    else:
        # Per-member swear jar reset waits only for a running analysis (matching /swearjar and Discord), while count resets also wait for an interrupted analysis.
        result = await confirmed_and_free(request, form, guild, running_only=(action == "reset_jar"))
        if result is None and action == "reset_member":
            # The form leaves the channel out for "Every channel". One that was picked and can't be used (deleted since the page loaded, or hidden from this manager, say) must not become None, which resets the member in the whole server.
            picked = form.get("channel")
            reset_channel = valid_channel(guild, viewer, picked, include_categories=False)
            if picked and reset_channel is None:
                return error_page(
                    request,
                    422,
                    "That channel can't be used",
                    "The channel you picked isn't in this server any more, or you or WordCounter can't see it, so nothing was reset. Open the member's page again and pick another one.",
                )
            forget_voice(request.app["bot"], guild.id, member_id, reset_channel)
            await db.reset_counts(guild.id, member_id, reset_channel)
            forget_voice(request.app["bot"], guild.id, member_id, reset_channel)
            result = "counts_reset"
        elif result is None and action == "reanalyze_member":
            await db.allow_reanalysis(guild.id, member_id)
            result = "reanalysis_ready"
        elif result is None and action == "reset_jar":
            # Forgotten before the delete, so a flush that starts while it waits leaves these counts out (one already waiting for the database flush lock is ahead of the delete, which removes what it wrote), and again after it for counts that came in meanwhile.
            cog = request.app["bot"].get_cog("SwearJar")
            if cog is not None:
                cog.forget_member(guild.id, member_id)
            await db.jar_reset_members(guild.id, member_id)
            if cog is not None:
                cog.forget_member(guild.id, member_id)
            refresh_jar(request, guild.id)
            result = "jar_reset"
    if former and result in ("counts_reset", "reanalysis_ready", "jar_reset"):
        # The reset may have taken the last thing recorded about them, and their page with it.
        return done(request, guild.id, "members", result, former="1")
    return done(request, guild.id, f"members/{member_id}", result or "bad_action")


@routes.get(r"/dashboard/{guild_id:[0-9]{1,19}}/settings")
async def settings(request: web.Request) -> web.Response:
    guild, viewer, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    bot = request.app["bot"]
    watched, ignored = await bot.db.get_guild_tracking_config(guild.id)
    # The same rule as /settings: no channel rows means tracking is off, and channel id 1 means the whole server.
    mode = "off" if not watched else ("whole" if 1 in watched else "specific")
    # The list shown is the ignore list in whole server mode, and the watch list otherwise.
    listed = tuple(sorted(ignored) if mode == "whole" else sorted(cid for cid in watched if cid != 1))
    running, busy = await analysis_state(bot, guild.id)
    return render(
        request,
        "server_settings.html",
        "dashboard",
        mode=mode,
        listed=[{"id": cid, "label": channel_label(guild, cid, viewer)} for cid in listed],
        add_groups=channel_groups(guild, viewer, include_categories=True, exclude=listed),
        reset_menu=channel_menu(
            channel_groups(guild, viewer, include_categories=False),
            valid_channel(guild, viewer, request.query.get("reset_channel"), include_categories=False),
            lambda cid: page_url(f"/dashboard/{guild.id}/settings", "reset-channel", reset_channel=cid),
            "Pick a channel",
        ),
        channel_gone=channel_gone(guild, viewer, request.query.get("reset_channel"), include_categories=False),
        keywords=await bot.db.get_keywords(guild.id),
        running=running,
        busy=busy,
        update_notice=(await bot.db.get_rules(guild.id)).settings.update_notice,
        **guild_context(guild, can_manage, "settings"),
    )


@routes.post(r"/dashboard/{guild_id:[0-9]{1,19}}/settings")
async def settings_action(request: web.Request) -> web.Response:
    guild, viewer, can_manage = await member_access(request)
    if not can_manage:
        return manager_only(request)
    db = request.app["bot"].db
    form, csrf_ok = await read_form(request)
    action = form.get("action")
    result = "expired_form"
    # No change without a valid CSRF token, and every outcome redirects with a `?msg=` code, so refreshing the page never repeats the action.
    if csrf_ok:
        result = "bad_action"
        watched, _ = await db.get_guild_tracking_config(guild.id)
        whole = 1 in watched
        if action == "mode" and form.get("mode") in ("whole", "specific"):
            await (
                db.enable_whole_server(guild.id)
                if form.get("mode") == "whole"
                else db.switch_to_specific_mode(guild.id)
            )
            result = "mode_saved"
        elif action == "add_channels":
            # In whole server mode the picked channels go on the ignore list, otherwise on the watch list.
            picked = (valid_channel(guild, viewer, value, True) for value in form.getall("channel", []))
            ids = [cid for cid in picked if cid]
            if ids:
                await (db.add_ignored_channels(guild.id, ids) if whole else db.add_watched_channels(guild.id, ids))
            result = "channels_saved" if ids else "nothing_selected"
        elif action == "remove_channel" and whole_number(form.get("channel")):
            ids = [whole_number(form.get("channel"))]
            await (db.remove_ignored_channels(guild.id, ids) if whole else db.remove_watched_channels(guild.id, ids))
            result = "channels_saved"
        elif action == "keywords":
            raw_keywords = str(form.get("keywords", ""))
            if len(raw_keywords) > 16000:
                result = "keywords_too_long"
            else:
                too_long = await db.replace_keywords(guild.id, parse_keywords(raw_keywords))
                result = "keywords_saved_some" if too_long else "keywords_saved"
        elif action == "dismiss_update_notice":
            await db.dismiss_update_notice(guild.id)
            result = "update_notice_hidden"
        elif action == "tracking_off":
            # running_only: turning tracking off and resetting the server are blocked only by an analysis that is running now, while the count resets below also wait for an interrupted one.
            result = await confirmed_and_free(request, form, guild, running_only=True) or "tracking_off"
            if result == "tracking_off":
                await db.disable_server_tracking(guild.id)
        elif action == "reset_channel":
            channel_id = valid_channel(guild, viewer, form.get("channel"), include_categories=False)
            result = await confirmed_and_free(request, form, guild) or (
                "counts_reset" if channel_id else "nothing_selected"
            )
            if result == "counts_reset":
                forget_voice(request.app["bot"], guild.id, None, channel_id)
                await db.reset_counts(guild.id, None, channel_id)
                forget_voice(request.app["bot"], guild.id, None, channel_id)
        elif action == "reanalyze_all":
            result = await confirmed_and_free(request, form, guild) or "reanalysis_ready"
            if result == "reanalysis_ready":
                await db.allow_reanalysis(guild.id)
        elif action == "reset_server":
            what = form.get("what")
            result = (
                "bad_reset"
                if what not in WIPES
                else await confirmed_and_free(request, form, guild, running_only=True) or f"reset_{what}"
            )
            if what in WIPES and result == f"reset_{what}":
                counts, jar, _ = WIPES[what]
                cog = request.app["bot"].get_cog("SwearJar") if jar else None
                if cog is not None:
                    # Forgotten before the delete, so a flush that starts while it waits leaves these counts out (one already waiting for the database flush lock is ahead of the delete, which removes what it wrote), and again after it for counts that came in meanwhile.
                    cog.forget(guild.id)
                if counts:
                    forget_voice(request.app["bot"], guild.id)
                await db.reset_entire_server(guild.id, counts=counts, jar=jar)
                if counts:
                    forget_voice(request.app["bot"], guild.id)
                if cog is not None:
                    cog.forget(guild.id)
        # Drops the swear jar cog's cached tracking config only when a recognized action ran.
        if result != "bad_action":
            refresh_jar(request, guild.id)
    return done(request, guild.id, "settings", result)
