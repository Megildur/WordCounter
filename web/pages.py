"""The public pages and the Discord login routes.

The home page, command reference, terms, privacy policy, invite and support redirects, the Discord link-preview JSON (/embed/<page>.json), robots.txt and sitemap.xml, plus /login, /callback and /logout. The command reference is built live from the bot's command tree, so it always matches the commands the bot has.
"""

from __future__ import annotations
import logging
from typing import Any
from aiohttp import web
from discord import AppCommandOptionType, AppCommandType, app_commands
from cogs.utils import people
from cogs.utils.config import DISCORD_CLIENT_SECRET, SITE_URL, SUPPORT_URL, invite_url
from cogs.utils.mysql import DatabaseError
from cogs.utils.stored_data import KEPT_POLICY
from web import auth, link_preview
from web.core import (
    Refused,
    TryAgain,
    client_id,
    current_user,
    end_banned_logins,
    post_form,
    preview_versions,
    redirect,
    render,
    sent_from_other_site,
)
from web.developer import developer_profile

log = logging.getLogger("web.pages")

routes = web.RouteTableDef()

# The pages listed in sitemap.xml. The dashboard and login routes are left out and disallowed in robots.txt.
PUBLIC_PATHS = ("/", "/commands", "/terms", "/privacy")
# For what is the same for everyone and changes only with a new version of the site.
AN_HOUR = "public, max-age=3600"
STARTING = "WordCounter is still starting up. Try again in a moment."

OPTION_TYPES = {
    AppCommandOptionType.user: "member",
    AppCommandOptionType.channel: "channel",
    AppCommandOptionType.role: "role",
    AppCommandOptionType.boolean: "yes or no",
    AppCommandOptionType.string: "text",
    AppCommandOptionType.integer: "number",
    AppCommandOptionType.number: "number",
    AppCommandOptionType.attachment: "file",
}

APP_PLACES = {AppCommandType.user: "Right-click a member", AppCommandType.message: "Right-click a message"}


# Which group on /commands a command is listed under, by its top-level name. A command that isn't here lands under "Other", so a new command needs an entry.
MODULES = {
    "count": "Stats",
    "leaderboard": "Stats",
    "stats": "Stats",
    "keyword": "Keywords",
    "settings": "Settings",
    "banner": "Settings",
    "analyze_chat": "Past messages",
    "swearjar": "Swear jar",
    "help": "About WordCounter",
    "ad": "About WordCounter",
    "kept_data": "About WordCounter",
}
APP_MODULES = {
    "Message Stats": "Stats",
    "User Stats": "Stats",
    "Keyword Counts": "Stats",
    "Track a Word": "Keywords",
    "Swear Jar": "Swear jar",
}


def module_key(name: str) -> str:
    return name.lower().replace(" ", "-")


def works_anywhere(*items) -> bool:
    """True when a command can be installed to a user's account, so it works anywhere, even in servers without the bot. Uses the first item that sets `allowed_installs`, so pass the command first and its root group after."""
    for item in items:
        installs = getattr(item, "allowed_installs", None)
        if installs is not None:
            return bool(installs.user)
    return False


def extras_of(item) -> dict[str, str]:
    """Returns the 'details', 'user_perms' and 'bot_perms' text the /commands page shows, taken from a command's `extras` and empty when not set."""
    extras = getattr(item, "extras", None) or {}
    return {key: str(extras.get(key) or "") for key in ("details", "user_perms", "bot_perms")}


def command_reference(bot) -> dict[str, list[dict[str, Any]]]:
    """Builds the /commands data from the live command tree: slash commands (subcommands included, groups skipped) and the right-click menus, each in alphabetical order."""
    slash = []
    for command in bot.tree.walk_commands():
        if isinstance(command, app_commands.Group):
            continue
        root = command.root_parent or command
        module = MODULES.get(root.name, "Other")
        slash.append(
            {
                "name": f"/{command.qualified_name}",
                "description": command.description,
                "reach": "anywhere" if works_anywhere(command, root) else "server",
                "module": module,
                "module_key": module_key(module),
                **extras_of(command),
                "options": [
                    {
                        "name": parameter.display_name,
                        "type": OPTION_TYPES.get(parameter.type, parameter.type.name),
                        "required": parameter.required,
                        "description": parameter.description,
                    }
                    for parameter in command.parameters
                ],
            }
        )
    apps = []
    for kind, place in APP_PLACES.items():
        for menu in bot.tree.get_commands(type=kind):
            module = APP_MODULES.get(menu.name, "Other")
            apps.append(
                {
                    "name": menu.name,
                    "place": place,
                    "description": f"{place}, then Apps > {menu.name}.",
                    "reach": "anywhere" if works_anywhere(menu) else "server",
                    "module": module,
                    "module_key": module_key(module),
                    **extras_of(menu),
                }
            )
    return {kind: sorted(items, key=lambda item: item["name"]) for kind, items in (("slash", slash), ("apps", apps))}


def command_filters(request: web.Request, reference: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Applies the search, group and "works anywhere" filters from the query string and returns what the template needs, counts included. The filtering happens here on the server, since the page has no JavaScript."""
    everything = reference["slash"] + reference["apps"]
    query = request.query.get("q", "").strip()[:80]
    wanted = request.query.get("module", "")
    anywhere = request.query.get("anywhere") == "1"
    modules: dict[str, dict[str, Any]] = {}
    for item in everything:
        entry = modules.setdefault(item["module_key"], {"key": item["module_key"], "name": item["module"], "count": 0})
        entry["count"] += 1
    if wanted not in modules:
        wanted = ""
    needle = query.casefold()

    def shown(item: dict[str, Any]) -> bool:
        if wanted and item["module_key"] != wanted:
            return False
        if anywhere and item["reach"] != "anywhere":
            return False
        texts = [item["name"], item["description"], item["details"]]
        for option in item.get("options", ()):
            texts += [option["name"], option["description"]]
        return not needle or needle in " ".join(texts).casefold()

    slash = [item for item in reference["slash"] if shown(item)]
    apps = [item for item in reference["apps"] if shown(item)]
    return {
        "slash": slash,
        "apps": apps,
        "slash_total": len(reference["slash"]),
        "apps_total": len(reference["apps"]),
        "total": len(everything),
        "shown": len(slash) + len(apps),
        "modules": sorted(modules.values(), key=lambda entry: entry["name"]),
        "module": wanted,
        "module_name": modules[wanted]["name"] if wanted else "",
        "query": query,
        "anywhere": anywhere,
        "anywhere_count": sum(1 for item in everything if item["reach"] == "anywhere"),
        "filtered": bool(query or wanted or anywhere),
    }


@routes.get("/")
async def home(request: web.Request) -> web.Response:
    bot = request.app["bot"]
    messages, words = 0, 0
    # While the bot is still starting there is no database to ask yet.
    if not getattr(bot.db, "waiting_at_start", False):
        try:
            messages, words = await bot.db.get_global_totals()
        # A RuntimeError is the connection pool while it closes.
        except (DatabaseError, OSError, RuntimeError) as error:
            # One failed read raises the same error for every visitor of the next seconds, so it is logged for the first of them.
            if not getattr(error, "on_home_page", False):
                error.on_home_page = True
                log.warning("Could not load global totals for the home page", exc_info=True)
    users, _ = people.unique_users(bot)
    # A count of 0 becomes None, which the `num` filter shows as a dash.
    stats = {
        "servers": len(bot.guilds) or None,
        "users": users or None,
        "messages": messages or None,
        "words": words or None,
    }
    commands = command_reference(bot)
    return render(
        request,
        "index.html",
        "home",
        stats=stats,
        # No count while the commands are still loading, as for a list of none.
        command_count=len(commands["slash"]) if getattr(bot, "all_loaded", True) else 0,
        developer=await developer_profile(bot),
    )


@routes.get("/commands")
async def commands_page(request: web.Request) -> web.Response:
    bot = request.app["bot"]
    reference = command_reference(bot)
    # The website is up before the bot's commands are loaded, and none or half of them would be taken for the real list.
    if not reference["slash"] or not getattr(bot, "all_loaded", True):
        raise TryAgain(text=STARTING)
    return render(request, "commands.html", "commands", **command_filters(request, reference))


@routes.get("/terms")
@routes.get("/tos")
async def terms(request: web.Request) -> web.Response:
    return render(request, "terms.html", "terms")


@routes.get("/privacy")
async def privacy(request: web.Request) -> web.Response:
    # The "what we keep after a deletion request" section is rendered from KEPT_POLICY, the same text /owner kept_data quotes.
    return render(request, "privacy.html", "privacy", kept_policy=KEPT_POLICY)


@routes.get("/invite")
async def invite(request: web.Request) -> web.Response:
    return redirect(invite_url(client_id(request.app["bot"])))


@routes.get("/support")
async def support(request: web.Request) -> web.Response:
    return redirect(SUPPORT_URL)


@routes.get("/embed/{page:[a-z]+}.json")
async def link_preview_json(request: web.Request) -> web.Response:
    # Built from constants and the pictures' versions (web/link_preview.py), so it answers the same for everyone and reads no database. Discord keeps a preview about 30 minutes, so an hour here costs nothing.
    data = link_preview.body(request.match_info["page"], preview_versions())
    if data is None:
        raise web.HTTPNotFound()
    return web.Response(
        body=data,
        content_type="application/json",
        charset="utf-8",
        headers={"Cache-Control": AN_HOUR, "X-Robots-Tag": "noindex"},
    )


@routes.get("/robots.txt")
async def robots(request: web.Request) -> web.Response:
    body = (
        "User-agent: *\n"
        # The one private page that says something to anyone, so an app that follows robots.txt can preview a shared link to it. It asks search engines itself not to list it. The $ ends the address: nothing under it is allowed.
        "Allow: /dashboard$\n"
        "Disallow: /dashboard\n"
        "Disallow: /login\n"
        "Disallow: /callback\n"
        "Disallow: /logout\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n"
    )
    return web.Response(text=body, content_type="text/plain", headers={"Cache-Control": AN_HOUR})


@routes.get("/sitemap.xml")
async def sitemap(request: web.Request) -> web.Response:
    urls = "".join(f"  <url><loc>{SITE_URL}{path}</loc></url>\n" for path in PUBLIC_PATHS)
    body = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'
    return web.Response(text=body, content_type="application/xml", headers={"Cache-Control": AN_HOUR})


def refuse_while_starting(bot: Any) -> None:
    """Raises a 503 while the database isn't connected and the blacklist isn't loaded, when nobody can be signed in yet."""
    if getattr(bot.db, "waiting_at_start", False):
        raise TryAgain(text=STARTING)


def _to_discord(bot: Any, next_url: str, *, prompt: str, retry: bool = False) -> web.Response:
    """Sends the browser to Discord's login with a new state and PKCE verifier, and the cookie that has to come back with them."""
    cookie_val, state = auth.new_state(next_url, retry=retry)
    challenge = auth.pkce_challenge(auth.state_verifier(cookie_val) or "")
    response = redirect(auth.login_url(client_id(bot), state, prompt=prompt, code_challenge=challenge))
    # SameSite=Lax rather than Strict, so the browser still sends this cookie when Discord redirects back to /callback.
    auth.set_cookie(response, auth.STATE_COOKIE, cookie_val, auth.STATE_MAX_AGE)
    return response


@routes.get("/login")
async def login(request: web.Request) -> web.Response:
    if not DISCORD_CLIENT_SECRET or not auth.secret_keys():
        return redirect("/?msg=oauth_missing_secret")
    next_url = auth.safe_next(request.query.get("next"))
    # Someone already signed in goes straight on, unless ?refresh=1 asks to read their server list again or ?force=1 to sign in again on Discord's own screen, which can switch accounts.
    force = request.query.get("force") == "1"
    if current_user(request) and not force and request.query.get("refresh") != "1":
        return redirect(next_url)
    refuse_while_starting(request.app["bot"])
    # Otherwise Discord skips its screen when it can. When it can't, /callback asks once more with the screen shown.
    return _to_discord(request.app["bot"], next_url, prompt="consent" if force else "none")


# Never for HEAD, which would use up the login's one code for an answer nobody sees.
@routes.get("/callback", allow_head=False)
async def callback(request: web.Request) -> web.Response:
    state = request.query.get("state")
    error = request.query.get("error")
    code = request.query.get("code")
    cookie_val = request.cookies.get(auth.STATE_COOKIE)

    def _done(resp: web.Response) -> web.Response:
        auth.drop_cookie(resp, auth.STATE_COOKIE)
        return resp

    async def _refuse_banned(user_id: int) -> web.Response:
        # No login of a banned person outlives the attempt, on this browser or another. A cookie of theirs that this browser came with goes too; anyone else's stays.
        await end_banned_logins(bot.db, user_id)
        came_with = current_user(request)
        if came_with is not None and int(came_with["id"]) == user_id:
            request["session_ended"] = True
        return _done(redirect("/?msg=login_banned"))

    # The parameters and the state are checked before anything else, so a stray, expired or forged callback is turned away without contacting Discord.
    problem = auth.validate_callback_query(request.query)
    if problem:
        log.warning("OAuth callback refused: %s", problem)
        return _done(redirect("/?msg=oauth_failed"))
    checked = auth.check_state(state, cookie_val)
    if checked is None:
        expired = redirect("/?msg=oauth_expired")
        # A STATE_COOKIE that can still finish a login is most likely that of a newer one in another tab, so it stays until it runs out by itself.
        return expired if auth.state_verifier(cookie_val) else _done(expired)
    next_url, verifier, retried = checked
    # Login first tries prompt=none, so someone who has never authorized the app is sent on to the consent screen, once. A second such answer ends the login below, or a browser Discord keeps refusing would go round for good.
    if error in auth.CONSENT_ERRORS and not retried:
        return _to_discord(request.app["bot"], next_url, prompt="consent", retry=True)
    if error == "access_denied":
        return _done(redirect("/?msg=oauth_cancelled"))
    if error or not code:
        return _done(redirect("/?msg=oauth_failed"))

    bot = request.app["bot"]
    # Before the code is exchanged, which works only once, and with STATE_COOKIE kept, so a refresh in a moment finishes this login.
    refuse_while_starting(bot)
    user, servers = await auth.fetch_login(code, client_id(bot), bot.blacklisted, code_verifier=verifier)
    if user is None:
        return _done(redirect("/?msg=oauth_failed"))
    user_id = int(user["id"])
    if user_id in bot.blacklisted:
        # Nothing is saved for a banned person, not even a login session. The login's own cookie is dropped too.
        return await _refuse_banned(user_id)

    # A new session id for every login, so an old cookie can't carry over. Its hash is saved first: a cookie is only given out once the session exists.
    session_id = auth.new_session_id()
    token_hash = auth.session_hash(session_id)
    # Signing in again (or switching Discord accounts) from a browser that already holds a session cookie ends that browser's old session.
    previous = auth.read_session(request.cookies.get(auth.SESSION_COOKIE))
    try:
        await bot.db.create_web_session(
            token_hash,
            user_id,
            auth.SESSION_MAX_AGE,
            replace_hash=auth.session_hash(previous["sid"]) if previous is not None else None,
        )
    except Exception:
        log.warning("Couldn't save a login session", exc_info=True)
        return _done(redirect("/?msg=oauth_failed"))
    if previous is not None and int(previous["id"]) != user_id:
        # Someone else was signed in here, and this signed them out, which drops their server list like logging out does.
        bot.db.forget_web_servers(int(previous["id"]))
    # Re-check the blacklist after awaiting session creation so a ban added mid-login revokes the new row and issues no cookie.
    if user_id in bot.blacklisted:
        return await _refuse_banned(user_id)
    if servers is not None:
        bot.db.remember_web_servers(user_id, servers)
    else:
        # A list from an earlier login may be out of date, and without one the dashboard offers to load it again.
        bot.db.forget_web_servers(user_id)

    response = redirect(auth.after_login(next_url))
    auth.set_cookie(response, auth.SESSION_COOKIE, auth.sign_session(user, session_id), auth.SESSION_MAX_AGE)
    return _done(response)


@routes.get("/logout")
async def logout_opened(request: web.Request) -> web.Response:
    """Someone who types the address, or refreshes it, goes home still signed in: only the Log out button, which posts a form, signs out."""
    return redirect("/")


@routes.post("/logout")
async def logout(request: web.Request) -> web.Response:
    # A POST with the CSRF token, so another site can't sign someone out with a link or an image. The cookie is read, not checked against the table: logging out has to work when the session has already ended or the database can't be read.
    if sent_from_other_site(request):
        raise Refused(text="That form was sent from another site, so it was refused.")
    live = current_user(request)
    user = live or auth.read_session(request.cookies.get(auth.SESSION_COOKIE))
    form = await post_form(request)
    if user is None:
        return redirect("/")
    if not auth.check_csrf(user, form.get("csrf")):
        # The page was opened under another login. They are still signed in, so they are told to press the button again.
        return redirect("/?msg=expired_form")
    # Ending every session of a person takes a session that still exists. A cookie from one that has ended can still sign this browser out, but its form token must not reach the person's newer logins.
    asked_everywhere = form.get("everywhere") == "yes"
    everywhere = asked_everywhere and live is not None
    db = request.app["bot"].db
    ended = True
    # The server list is kept for the person, not for the session, and is dropped first, so it goes even if the database can't be reached below or the session has already ended. A valid cookie with its form token is enough: the worst a stray logout does is ask the person to load the list again.
    db.forget_web_servers(int(user["id"]))
    try:
        if everywhere:
            await db.revoke_web_sessions(int(user["id"]))
        else:
            await db.revoke_web_session(auth.session_hash(user["sid"]))
    except Exception:
        # The cookie is deleted below either way, so this browser is signed out. A session that couldn't be ended here ends by itself when it expires, and someone who asked to log out everywhere is told that their other logins may still work.
        ended = False
        log.warning("Couldn't end a login session", exc_info=True)
    told = "logged_out"
    # A banned person's other logins let nobody in while the ban lasts, even when their rows couldn't be deleted (`session_step`), so they aren't told that some may still work.
    if asked_everywhere and not request.get("banned"):
        told = "logged_out_everywhere" if everywhere and ended else "logged_out_here"
    response = redirect(f"/?msg={told}")
    auth.drop_cookie(response, auth.SESSION_COOKIE)
    return response
