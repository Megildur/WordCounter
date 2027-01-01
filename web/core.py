"""Shared website plumbing.

The Jinja environment and its globals, `render` and `error_page`, the signed-in user lookup, the flash messages shown from a `?msg=` code, the security headers, and `site_middleware`, which every request passes through. Every module with pages of its own (`web/pages.py` and the dashboard's modules) builds on it.
"""

from __future__ import annotations
import asyncio
import calendar
import hashlib
import ipaddress
import logging
import math
import re
import threading
import time
from collections import OrderedDict, deque
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit
import jinja2
from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError
from multidict import MultiDict, MultiDictProxy
from cogs.utils import resilience
from cogs.utils.config import (
    BOTZILLA_URL,
    CLIENT_IP_HEADER,
    DEFAULT_CLIENT_ID,
    ORIGIN_SECRET,
    ORIGIN_SECRET_MODE,
    SITE_URL,
    SOURCE_URL,
    SUPPORT_EMAIL,
    SUPPORT_URL,
    TRUSTED_PROXY_CIDRS,
    invite_url,
)
from cogs.utils.jar import NO_GOAL
from cogs.utils.rules import KEYWORD_LIMIT, KEYWORDS_PER_SERVER
from cogs.utils.server_settings import ANALYSIS_BUSY_MESSAGE, ANALYSIS_SAVED_MESSAGE, MODE_CHANGED, WIPES
from cogs.utils.swear_words import LANGUAGES
from cogs.utils.voice_time import duration
from web import auth, link_preview
from web.pictures import cdn_picture

log = logging.getLogger("web")

ROOT = Path(__file__).parent
STATIC_MAX_AGE = 60 * 60 * 24 * 7
SITE_HOST = (urlsplit(SITE_URL).hostname or "").lower()
SHOWCASE_DIR = ROOT / "static" / "img" / "showcase"
SHOWCASE_TYPES = (".webp", ".png")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
WEBP_SIZE_MASK = 0x3FFF

# script-src 'none' makes the browser refuse any JavaScript, and frame-ancestors 'none' stops other sites framing it. Forms post to this site, and form-action names Discord too because Chrome also holds a form's redirects to it: a form sent after the login has ended goes on to Discord's login page. Avatars come from Discord's CDN. A server's dashboard pages get DASHBOARD_CSP instead (see site_middleware).
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' https://cdn.discordapp.com data:; style-src 'self'; script-src 'none'; font-src 'self'; connect-src 'self'; form-action 'self' https://discord.com; frame-ancestors 'none'; base-uri 'self'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    # The site has no popups, so nothing else needs a window handle to it.
    "Cross-Origin-Opener-Policy": "same-origin",
}
# Browsers are told to use https for a year, but only when the site runs on https, so a local http copy still works.
if auth.SECURE:
    SECURITY_HEADERS["Strict-Transport-Security"] = "max-age=31536000"

# The one difference on a server's dashboard page that loaded (an HTML answer below 400 at an address SERVER_PAGE matches, except the analytics page, which loads no script): the browser may run the site's own script files (web/static/js), and still no inline script, no eval and nothing from another site. Every other answer, the server list at /dashboard and error pages included, keeps script-src 'none'.
DASHBOARD_CSP = SECURITY_HEADERS["Content-Security-Policy"].replace("script-src 'none'", "script-src 'self'")
SERVER_PAGE = re.compile(r"/dashboard/[0-9]+(?:/|$)")
API_PAGE = re.compile(r"/dashboard/[0-9]+/api/")
# Python's mimetypes reads the Windows registry, which can call .js text/plain, and nosniff would then stop the browser running it.
STATIC_TYPES = {".js": "text/javascript; charset=utf-8"}

# The static files that shrink when compressed. Pictures and fonts are compressed already.
COMPRESSED_FILES = (".css", ".js", ".svg")
# Request headers that can make a file's answer a part of it (206) or one with no body (304, 412). FileResponse only finds out while it is sent, when compression is already on, and then a part's Content-Range is wrong and an empty answer is followed by stray bytes that the next answer on the connection is read after.
PARTIAL_OR_EMPTY = ("Range", "If-Match", "If-None-Match", "If-Modified-Since", "If-Unmodified-Since")

# Pages that belong to a signed-in person, or start the login. They are never stored (so Back after signing out doesn't show them) and never indexed.
PRIVATE_PATHS = ("/dashboard", "/login", "/callback", "/logout")
# The X-Robots-Tag every answer on them carries, whatever its status.
NO_ROBOTS = "noindex, nofollow"


def _under(path: str, *folders: str) -> bool:
    """Whether `path` is one of `folders` or underneath one, so `/dashboard-info` never matches `/dashboard`."""
    return any(path == folder or path.startswith(folder + "/") for folder in folders)


def is_private(path: str) -> bool:
    """Whether `path` belongs to PRIVATE_PATHS."""
    return _under(path, *PRIVATE_PATHS)


def vary_by(response: web.StreamResponse, header: str) -> None:
    """Says that the answer depends on `header` of the request, beside any it already names."""
    named = [name.strip() for name in ",".join(response.headers.getall("Vary", ())).split(",") if name.strip()]
    if header.lower() not in [name.lower() for name in named] and "*" not in named:
        response.headers["Vary"] = ", ".join([*named, header])


def vary_by_encoding(response: web.StreamResponse) -> None:
    """Says that the answer depends on what the browser accepts it packed as, so a shared cache never hands a compressed copy to someone who can't read it. It goes on every answer of an address that is compressed for some, compressed this time or not."""
    vary_by(response, "Accept-Encoding")


# Flash messages. After a form POST the site redirects to a page with `?msg=<code>`, and `render` shows the matching (kind, text). An unknown code shows nothing.
MESSAGES = {
    "logged_out": ("success", "You're signed out."),
    "oauth_missing_secret": ("error", "Discord login isn't set up on this site yet."),
    "oauth_failed": ("error", "Discord login didn't go through. Please try again."),
    "oauth_cancelled": ("error", "Login cancelled. Nothing was shared with WordCounter."),
    "oauth_expired": ("error", "That login link expired. Press Log in to try again."),
    "login_banned": ("error", "You've been banned from using WordCounter, so the dashboard is closed to you."),
    "logged_out_everywhere": ("success", "You're signed out on every browser and device."),
    "logged_out_here": (
        "error",
        "You're signed out on this browser, but your other logins couldn't be ended, so they may still work. Log in again and press Log out everywhere to try once more.",
    ),
    "mode_saved": ("success", "Tracking mode saved."),
    "mode_specific": (
        "success",
        "Only the channels you pick are counted now. None are picked yet, so nothing is counted until you track some below.",
    ),
    "confirm_whole": (
        "error",
        "Tracking the whole server replaces your list of tracked channels, so nothing was changed. Tick the box under Tracking mode to do it.",
    ),
    "tracking_off": ("success", "Tracking is off. Existing stats stay."),
    "channels_saved": ("success", "Channel list saved."),
    "channels_saved_some": (
        "success",
        "Channel list saved, without the ones that aren't in this server any more or that you or WordCounter can't see.",
    ),
    "channels_unusable": (
        "error",
        "Nothing was changed: what you picked isn't in this server any more, or you or WordCounter can't see it.",
    ),
    "channel_unlisted": ("error", "That channel wasn't on the list any more, so nothing was changed."),
    "confirm_last_channel": (
        "error",
        "Nothing else is tracked, so removing that turns tracking off. Nothing was changed: tick the box next to it to do it.",
    ),
    "mode_changed": ("error", MODE_CHANGED),
    "keywords_saved": ("success", "Keyword list saved."),
    "keywords_merged": (
        "success",
        "Keyword list saved. What somebody else changed while you had it open stays, so check the list below.",
    ),
    "keywords_saved_some": (
        "success",
        f"Keyword list saved, without the keywords that are over {KEYWORD_LIMIT} characters or past the {KEYWORDS_PER_SERVER} a server can have.",
    ),
    "confirm_no_keywords": (
        "error",
        "That removes every keyword with its rules and alerts, so nothing was saved. Tick the box under the list to do it.",
    ),
    "counting_saved": ("success", "Settings saved."),
    "banner_saved": ("success", "Banner settings saved. A change shows on the banner within a minute or two."),
    # For a banner that is off or that Discord won't take yet. The page says which.
    "banner_kept": ("success", "Banner settings saved."),
    "keywords_added": ("success", "Keywords added."),
    "no_keywords": ("error", "Type at least one keyword first."),
    "keywords_added_some": (
        "success",
        f"Keywords added, without the ones that are over {KEYWORD_LIMIT} characters or past the {KEYWORDS_PER_SERVER} a server can have.",
    ),
    "keywords_added_new": ("success", "Keywords added. The ones that were tracked already stay as they were."),
    "keywords_too_much": ("error", "That's over 2,000 characters. Add them in a few goes."),
    "keywords_known": ("error", "Those keywords are already tracked."),
    "keywords_over_limit": ("error", f"Nothing was added: a keyword can have up to {KEYWORD_LIMIT} characters."),
    "keywords_full": (
        "error",
        f"Nothing was added: a server can have {KEYWORDS_PER_SERVER} keywords at most. Remove some you no longer need first.",
    ),
    "keyword_removed": ("success", "Keyword removed."),
    "keyword_rule_saved": ("success", "Saved how that keyword is counted."),
    "keyword_gone": ("error", "That keyword isn't tracked any more."),
    "confirm_rule": (
        "error",
        "That keyword has a rule of its own, which would be lost. Tick the box to stop tracking it.",
    ),
    "preset_applied": ("success", "Quick setup applied. Its card links to the pages with the settings it sets."),
    "counts_reset": ("success", "Counts reset."),
    "reanalysis_ready": ("success", "Counts cleared. Run /analyze_chat in Discord to rebuild them."),
    "nothing_recorded": (
        "error",
        "Nothing is recorded about that person in this server, so there was nothing to reset.",
    ),
    "update_notice_hidden": ("success", "Hidden. The update note won't show again, here or in /settings."),
    **{f"reset_{what}": ("success", result) for what, (_, _, result) in WIPES.items()},
    "bad_reset": ("error", "Pick what to reset."),
    "busy": ("error", ANALYSIS_BUSY_MESSAGE),
    "analysis_saved": ("error", ANALYSIS_SAVED_MESSAGE),
    "confirm_needed": ("error", "Tick the confirmation box to do that."),
    "expired_form": ("error", "That form expired. Please try again."),
    "nothing_selected": ("error", "Pick at least one channel first."),
    "jar_on": ("success", "The swear jar is on. Swears are fined from now on."),
    "jar_off": ("success", "The swear jar is off. Wallets, streaks and counts stay."),
    "jar_reacts": ("success", "While the jar is on, messages with swears stay up and get a reaction."),
    "jar_deletes": ("success", "While the jar is on, messages with swears are deleted."),
    "fines_saved": ("success", "Fines saved."),
    "fines_saved_partly": (
        "success",
        "Fines saved. The settings of the currency you didn't pick weren't all saved, because something in them can't be used.",
    ),
    **{
        f"{code}_on": ("success", f"{name} swears are fined while the jar is on.")
        for code, (name, _) in LANGUAGES.items()
    },
    **{f"{code}_off": ("success", f"{name} swears aren't fined any more.") for code, (name, _) in LANGUAGES.items()},
    "need_language": ("error", "Keep at least one language on. Turn the other one on first."),
    "words_saved": ("success", "Words added."),
    "words_saved_moved": (
        "success",
        "Words added. The ones that were on the list already are in the tier you picked now.",
    ),
    "words_retiered": ("success", "Those words were on the list already. They are in the tier you picked now."),
    "words_known": ("success", "Nothing changed: those words are on the list in that tier already."),
    "words_moved": ("success", "Moved the ticked words."),
    "words_dropped": ("success", "Took the ticked words off the list."),
    "words_back": ("success", "Put the ticked words back on the list."),
    "words_restored": ("success", "The default word list is back."),
    "rule_included": ("success", "The jar also listens in what you ticked now."),
    "rule_excluded": ("success", "The jar never listens in what you ticked now."),
    "rule_removed": (
        "success",
        "That exception is gone. The jar listens there only if WordCounter tracks messages there.",
    ),
    "age_skipped": ("success", "Age-restricted channels are skipped now."),
    "age_checked": ("success", "Swears in age-restricted channels are fined while the jar is on."),
    "roles_saved": ("success", "Roles saved."),
    "goal_saved": ("success", "Goal saved."),
    "goal_saved_quiet": (
        "success",
        "Goal saved. Nothing is posted when it's reached, because it has no channel WordCounter can post in.",
    ),
    "goal_updated": ("success", "Goal announcement settings saved. Progress kept."),
    "goal_updated_quiet": (
        "success",
        "Saved, and progress kept. Nothing is posted when the goal is reached, because it has no channel WordCounter can post in.",
    ),
    "no_goal": ("error", NO_GOAL),
    "goal_ended": ("success", "Goal ended."),
    "jar_reset": ("success", "Swear jar reset."),
    "bad_action": ("error", "That action isn't supported. Refresh the page and try again."),
}
# Refusals that mean the page shows something that isn't so any more: a channel, a keyword or a person that is gone, a list somebody else changed, a box to tick that wasn't there yet, or an analysis that began.
STALE_PAGE = frozenset(
    {
        "analysis_saved",
        "busy",
        "channel_unlisted",
        "channels_unusable",
        "confirm_last_channel",
        "confirm_rule",
        "confirm_whole",
        "keyword_gone",
        "mode_changed",
        "nothing_recorded",
    }
)


class Banned(web.HTTPForbidden):
    """Raised for a banned person or server. It is the only 403 whose page says "Banned from WordCounter"."""


class Refused(web.HTTPForbidden):
    """Raised for a 403 that has nothing to do with a ban, such as a form sent from another site. Its text is shown to the person, under `title`."""

    title = "Not allowed"


class TryAgain(web.HTTPServiceUnavailable):
    """Raised for a 503 that a refresh in a moment can fix. Its text says what didn't answer and is shown to the person."""


class Unavailable(Exception):
    """Raised by `site_middleware` for a page that acts for someone whose valid session couldn't be checked because the database didn't answer. It becomes a 503 that keeps the cookie, instead of a redirect to log in again (which would loop through Discord, whose login also needs the database)."""


# The private pages that answer 503 while a signed-in person's session can't be checked. Logging out still works then: it reads the cookie and deletes it whatever the database says.
SESSION_NEEDED_PATHS = ("/dashboard", "/login", "/callback")


class RateLimit:
    """Allows `limit` requests per `window` seconds for each key, using bounded LRU eviction so memory stays capped without failing open under key floods."""

    def __init__(self, limit: int, window: float, max_keys: int = 20_000) -> None:
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self.hits: OrderedDict[Any, deque[float]] = OrderedDict()
        self._swept = float("-inf")

    def left(self, key: Any, now: float | None = None) -> float:
        """Seconds until `key` may ask again, 0 when it may now. Counts nothing."""
        now = time.monotonic() if now is None else now
        recent = self.hits.get(key)
        if recent is None:
            return 0.0
        self.hits.move_to_end(key)
        while recent and now - recent[0] >= self.window:
            recent.popleft()
        return self.window - (now - recent[0]) if len(recent) >= self.limit else 0.0

    def wait(self, key: Any, now: float | None = None) -> float:
        """The same, and counts this request when it may go on."""
        now = time.monotonic() if now is None else now
        if left := self.left(key, now):
            return left
        if key not in self.hits:
            if len(self.hits) >= self.max_keys:
                self._sweep(now)
                while len(self.hits) >= self.max_keys:
                    self.hits.popitem(last=False)
            self.hits[key] = deque()
        self.hits[key].append(now)
        if len(self.hits) > 5000:
            self._sweep(now)
        return 0.0

    def _sweep(self, now: float) -> None:
        """Forgets the keys that have been quiet for a whole window. It looks through the table once a window at most, not on every request, so a flood from many addresses can't make each request walk the whole table."""
        if now - self._swept < self.window:
            return
        self._swept = now
        for stale in [other for other, hits in self.hits.items() if not hits or now - hits[-1] >= self.window]:
            del self.hits[stale]


def slow_down(wait: float) -> web.HTTPTooManyRequests:
    """The 429 to raise for a wait of `wait` seconds, which Retry-After gives rounded up."""
    return web.HTTPTooManyRequests(headers={"Retry-After": str(math.ceil(wait))})


def wait_words(seconds: int) -> str:
    """A wait as the "Slow down" page says it, never shorter than it is: "a few seconds", "about 30 seconds", "about a minute", "about 5 minutes"."""
    if seconds <= 10:
        return "a few seconds"
    if seconds <= 50:
        return f"about {math.ceil(seconds / 10) * 10} seconds"
    minutes = math.ceil(seconds / 60)
    return "about a minute" if minutes == 1 else f"about {minutes} minutes"


def limit_all(*budgets: tuple[RateLimit, Any]) -> None:
    """Counts the request in every budget (a limit and its key), or in none of them: over any one it raises HTTPTooManyRequests, so a try refused for a busy server doesn't use up the person's own budget, or the other way round."""
    if wait := max(limit.left(key) for limit, key in budgets):
        raise slow_down(wait)
    for limit, key in budgets:
        limit.wait(key)


def _asset_version() -> str:
    """Hash of the stylesheet for the `?v=` in its URL, so browsers fetch it again when it changes and otherwise keep it for STATIC_MAX_AGE."""
    return hashlib.sha1((ROOT / "static" / "css" / "style.css").read_bytes()).hexdigest()[:10]


def _script_version() -> str:
    """Hash of the dashboard's script, for the `?v=` in its URL, like the stylesheet's."""
    return hashlib.sha1((ROOT / "static" / "js" / "dashboard.js").read_bytes()).hexdigest()[:10]


ICON_FILES = (
    "wordcounter-96.webp",
    "wordcounter-256.png",
    "wordcounter-256.webp",
    "wordcounter-512.webp",
    "favicon-32.png",
    "apple-touch-icon.png",
    "botzilla.webp",
    "developer.webp",
)


IMG = ROOT / "static" / "img"


def _files_version(paths) -> str:
    digest = hashlib.sha1()
    for path in sorted(paths):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def _icon_version() -> str:
    return _files_version(IMG / name for name in ICON_FILES)


def _image_size(data: bytes) -> tuple[int, int] | None:
    """Returns (width, height) read from a PNG or WebP header, or None for any other data."""
    if data.startswith(PNG_SIGNATURE) and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8X":
        return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
    if chunk == b"VP8 ":
        return int.from_bytes(data[26:28], "little") & WEBP_SIZE_MASK, int.from_bytes(
            data[28:30], "little"
        ) & WEBP_SIZE_MASK
    if chunk == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        return 1 + (bits & WEBP_SIZE_MASK), 1 + ((bits >> 14) & WEBP_SIZE_MASK)
    return None


def _showcase() -> dict[str, dict[str, Any]]:
    """Returns {name: {src, width, height}} for the PNG and WebP screenshots in static/img/showcase, with a content hash on each URL. The folder can be empty, and the templates then show text only for a name with no file."""
    found: dict[str, dict[str, Any]] = {}
    if not SHOWCASE_DIR.is_dir():
        return found
    for path in sorted(SHOWCASE_DIR.iterdir()):
        if path.suffix.lower() not in SHOWCASE_TYPES or path.stem in found:
            continue
        data = path.read_bytes()
        size = _image_size(data)
        if size is None:
            continue
        found[path.stem] = {
            "src": f"/static/img/showcase/{path.name}?v={hashlib.sha1(data).hexdigest()[:10]}",
            "width": size[0],
            "height": size[1],
        }
    return found


def _number(value: Any) -> str:
    return f"{value:,}" if isinstance(value, int) and not isinstance(value, bool) else "–"


# Autoescape is on, so a value is HTML-escaped unless a template marks it safe. auto_reload is off, so templates are read once at startup and an edit needs a restart.
ENV = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(ROOT / "templates")),
    autoescape=True,
    trim_blocks=True,
    lstrip_blocks=True,
    auto_reload=False,
)
ENV.filters["num"] = _number
ENV.filters["duration"] = duration
# Static globals are fixed; asset hashes and the showcase scan load lazily in load_templates() (a worker thread) or on first render(), so changed static files and new showcase images appear after a restart without stalling import time.
ENV.globals.update(
    cdn_picture=cdn_picture,
    site_url=SITE_URL,
    support_url=SUPPORT_URL,
    support_email=SUPPORT_EMAIL,
    source_url=SOURCE_URL,
    botzilla_url=BOTZILLA_URL,
    month_name=lambda month: calendar.month_name[month],
)
_assets_lock = threading.Lock()
_assets_loaded = False
_showcase_version = ""


def preview_versions() -> link_preview.Versions:
    """The ?v= of each kind of picture in the Discord link previews. The banners' and the icon's are the ones the pages use."""
    _ensure_assets()
    return link_preview.Versions(
        social=ENV.globals["social_version"], icon=ENV.globals["icon_version"], showcase=_showcase_version
    )


def _ensure_assets() -> None:
    """Computes static asset hashes and showcase dimensions once, deferred out of module import time."""
    global _assets_loaded, _showcase_version
    if _assets_loaded:
        return
    with _assets_lock:
        if _assets_loaded:
            return
        ENV.globals.update(
            asset_version=_asset_version(),
            script_version=_script_version(),
            icon_version=_icon_version(),
            pixel_version=_files_version([*(IMG / "pixel").glob("*.png"), IMG / "game-title.webp"]),
            social_version=_files_version((IMG / "social").glob("*.png")),
            showcase=_showcase(),
        )
        _showcase_version = _files_version(SHOWCASE_DIR.glob("*.webp"))
        _assets_loaded = True


def _build_static_manifest() -> dict[str, Path]:
    manifest: dict[str, Path] = {}
    if not STATIC_DIR.is_dir():
        return manifest
    for path in STATIC_DIR.rglob("*"):
        try:
            if not path.is_file():
                continue
            rel = path.relative_to(STATIC_DIR)
            if any(part.startswith(".") for part in rel.parts):
                continue
            resolved = path.resolve()
            if resolved.is_relative_to(STATIC_DIR):
                manifest[rel.as_posix()] = resolved
        except OSError:
            continue
    return manifest


def _ensure_static_manifest() -> None:
    global _static_manifest_ready
    if _static_manifest_ready:
        return
    manifest = _build_static_manifest()
    with _assets_lock:
        if not _static_manifest_ready:
            _STATIC_FILES.clear()
            _STATIC_FILES.update(manifest)
            _static_manifest_ready = True


def load_templates() -> None:
    _ensure_assets()
    _ensure_static_manifest()
    for name in ENV.list_templates():
        ENV.get_template(name)


def client_id(bot) -> int:
    """The bot's application id, for the OAuth login and invite links. Falls back to the bot user's id, then to DEFAULT_CLIENT_ID when the bot isn't ready yet."""
    return getattr(bot, "application_id", None) or (bot.user.id if getattr(bot, "user", None) else DEFAULT_CLIENT_ID)


def _cookie_user(request: web.Request) -> auth.User | None:
    user = auth.read_session(request.cookies.get(auth.SESSION_COOKIE))
    return None if user is not None and int(user["id"]) in request.app["bot"].blacklisted else user


def current_user(request: web.Request) -> auth.User | None:
    """The signed-in person, never a banned one. On the pages that act for someone (PRIVATE_PATHS) `site_middleware` has already checked that their session still exists. On a public page, and on an error page made before that check, only the cookie is read, which is enough to show their name in the header, since nothing there changes anything."""
    if "user" in request:
        return request["user"]
    return _cookie_user(request)


async def end_banned_logins(db: Any, user_id: int) -> None:
    """Ends every login of a banned person and drops their kept server list. The ban itself is checked in memory on every request, so a database that can't be reached only leaves rows that let nobody in."""
    db.forget_web_servers(user_id)
    try:
        await db.revoke_web_sessions(user_id)
    except Exception:
        log.warning("Couldn't end a banned person's login sessions", exc_info=True)


async def session_step(request: web.Request) -> bool:
    """Works out who is signed in before the page is made, and returns whether a valid cookie's session couldn't be checked. It sets `request["user"]` and `request["session_ended"]` (the cookie is dropped from the answer).

    The pages that act for the signed-in person (PRIVATE_PATHS) need a session that still exists: logging out, "Log out everywhere", a data deletion and a ban end it. It is kept in memory for a little while, so this isn't a database read on every click. A banned person's logins all end there, and `request["banned"]` lets the page tell them why. Any other page reads only the cookie, so one that counts for nothing or belongs to a banned person would otherwise stay in the browser, and keep every page uncached, until it expires. A static file, which shared caches may keep, never sets a cookie."""
    token = request.cookies.get(auth.SESSION_COOKIE)
    bot = request.app["bot"]
    if is_private(request.path):
        user, ended, unchecked = await auth.check_session(bot.db, token)
        if user is not None and int(user["id"]) in bot.blacklisted:
            await end_banned_logins(bot.db, int(user["id"]))
            user, ended, request["banned"] = None, True, True
        request["user"], request["session_ended"] = user, ended
        return unchecked
    if token and not request.path.startswith("/static/"):
        user = auth.read_session(token)
        if user is None:
            _, request["session_ended"], _ = await auth.check_session(bot.db, token)
        elif int(user["id"]) in bot.blacklisted:
            request["user"], request["session_ended"] = None, True
    return False


def redirect(location: str) -> web.Response:
    return web.Response(status=302, headers={"Location": location})


def _alert(code: str | None, user: auth.User | None) -> dict[str, str] | None:
    if code == "login_success":
        name = user.get("name") if user else None
        return {"type": "success", "message": f"Signed in as {name}." if name else "Signed in."}
    if code in MESSAGES:
        kind, message = MESSAGES[code]
        return {"type": kind, "message": message}
    return None


# A page with a second address, and the one it names as its own, so search engines and link previews treat the two as one page.
ALIASES = {"/tos": "/terms"}


def render(
    request: web.Request,
    template: str,
    active_page: str = "",
    status: int = 200,
    notice: dict[str, str] | None = None,
    **context: Any,
) -> web.Response:
    """Renders a template into an HTML response. Every template also gets the signed-in user (or None), their CSRF token, the flash message (`notice` when given, such as a form's error shown again with what was typed, otherwise the one for `?msg=`), the invite link and, unless it is an error, the page's URL and the address of its Discord link preview (web/link_preview.py)."""
    _ensure_assets()
    user = current_user(request)
    page = ENV.get_template(template).render(
        user=user,
        csrf=auth.csrf_token(user) if user else "",
        active_page=active_page,
        invite_url=invite_url(client_id(request.app["bot"])),
        current_url=f"{SITE_URL}{ALIASES.get(request.path, request.path)}" if status < 400 else None,
        embed_url=link_preview.embed_url(link_preview.page_for(request.path)) if status < 400 else None,
        alert=notice or _alert(request.query.get("msg"), user),
        **context,
    )
    return web.Response(text=page, content_type="text/html", status=status)


def error_page(request: web.Request, status: int, title: str, message: str) -> web.Response:
    # Kept for a dashboard script's request, which gets this sentence back as JSON instead of the page (json_answer).
    request["problem"] = message
    if request.path.startswith(("/static/", "/embed/")):
        # A page or Discord asked for this address, not a person, and what is under these folders may be kept by caches everyone shares, so their errors are a line of text that names nobody.
        return web.Response(
            status=status,
            text=HTTPStatus(status).phrase,
            headers={"Cache-Control": "no-store", "X-Robots-Tag": NO_ROBOTS},
        )
    try:
        # A form's address opened again wouldn't send the form, so only a page that was asked for offers another try.
        again = status in (429, 500, 503) and request.method in ("GET", "HEAD")
        return render(request, "error.html", status=status, code=status, title=title, message=message, again=again)
    except Exception:
        log.exception("Couldn't make the page for a %d", status)
        return web.Response(status=status, text=message)


STATIC_DIR = (ROOT / "static").resolve()
_STATIC_FILES: dict[str, Path] = {}
_static_manifest_ready = False


async def static_file(request: web.Request) -> web.StreamResponse:
    """Serves a file from web/static using the startup static manifest, with the ETag, Range and conditional-request handling of aiohttp's FileResponse. aiohttp's own static route decides a missing file's 404 only after the middleware has run, when that answer would already be set to be cached for a week. The manifest holds each file under its one exact path, so a missing file, a dotfile, a folder, an extra slash and a path that leaves the folder (even through a link) are all a 404 raised before any response exists."""
    if not _static_manifest_ready:
        await asyncio.to_thread(_ensure_static_manifest)
    target = _STATIC_FILES.get(request.match_info["filename"])
    if target is None:
        raise web.HTTPNotFound()
    content_type = STATIC_TYPES.get(target.suffix.lower())
    return web.FileResponse(target, headers={"Content-Type": content_type} if content_type else None)


def _other_domain(host: str) -> bool:
    """Whether a host name is not SITE_URL's, localhost, or a loopback/private IP literal."""
    host = host.lower().rstrip(".")
    if not host or host in (SITE_HOST, "localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return True
    return not (ip.is_loopback or ip.is_private)


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _origin_tuple(raw: str, bare: bool = False) -> tuple[str, str, int] | None:
    """Normalizes an http/https URL to (scheme, lowercase host, port), or None if it can't be read. With `bare`, as for an Origin header, it may hold nothing but those three: no name or password, path, query or fragment."""
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return None
    if bare and ("@" in parts.netloc or raw.lower() != f"{scheme}://{parts.netloc}".lower()):
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _parse_networks(raw: str) -> tuple[Any, ...]:
    networks = []
    for part in raw.split(","):
        text = part.strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            log.warning("Ignoring invalid CIDR in TRUSTED_PROXY_CIDRS: %r", text)
    return tuple(networks)


TRUSTED_PROXY_RANGES = _parse_networks(TRUSTED_PROXY_CIDRS)


# Requests are limited by the visitor's address. The login pages are limited harder than the rest because each one costs a round trip to Discord or a database write, and 30 in 5 minutes is far more than a person needs. Static files that exist aren't counted, and the dashboard adds per-user read/write and per-guild write budgets on top of this.
AUTH_PATHS = ("/login", "/callback", "/logout")
AUTH_LIMIT = RateLimit(30, 300.0)
PAGE_LIMIT = RateLimit(240, 60.0)
USER_WRITE_LIMIT = RateLimit(30, 60.0)
GUILD_WRITE_LIMIT = RateLimit(60, 60.0)
# Request headers that a proxy may use to pass on the visitor's address. Only their names are ever logged, never what they hold.
PROXY_HEADERS = (
    "CF-Connecting-IP",
    "True-Client-IP",
    "X-Real-IP",
    "X-Forwarded-For",
    "Forwarded",
    "X-Forwarded-Proto",
    "Via",
)
# Cloudflare's published address ranges (cloudflare.com/ips-v4 and ips-v6). They change rarely, and a range missing from here only means visitors that come through it aren't limited by address, which the log says, never that they are turned away.
CLOUDFLARE_RANGES = tuple(
    ipaddress.ip_network(text)
    for text in (
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)
_told = 0
_confirmed = False
TELL_LIMIT = 3
ORIGIN_HEADER = "X-Origin-Secret"
_origin_told = 0
_origin_confirmed = False
# In enforce mode the log can't carry a line for every refusal, or a flood from the server's address would flood the log. After the first few, a count of what was refused goes in at most this often (and the first after this long, counted from the start).
ORIGIN_NOTE_SECONDS = 600
_origin_refused = 0
_origin_noted = time.monotonic()


def _ip(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address((text or "").strip().strip("[]"))
    except ValueError:
        return None
    # A dual-stack socket or a proxy may write an IPv4 visitor as ::ffff:a.b.c.d. As an IPv6 address they would all share one /64.
    if address.version == 6 and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _entries(request: web.Request, header: str) -> list[str]:
    """What every line of `header` together lists, the last one first. A proxy adds its own entry (or a line of its own) after what the visitor sent, so the first here is what our proxy saw. An empty entry, such as after a comma at the end, isn't one."""
    return [entry for entry in reversed(",".join(request.headers.getall(header, [])).split(",")) if entry.strip()]


def _grouped(address) -> str:
    """The key a visitor is counted under. An IPv6 visitor usually controls a whole /64, so counting by the single address would let one person rotate through billions of them, and so the /64 is the key."""
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def _from_cloudflare(peer) -> bool:
    return peer is not None and any(
        peer.version == network.version and peer in network for network in CLOUDFLARE_RANGES
    )


def _from_trusted_proxy(peer) -> bool:
    return peer is not None and any(
        peer.version == network.version and peer in network for network in TRUSTED_PROXY_RANGES
    )


def origin_verified(request: web.Request) -> bool:
    """Whether `request` carried the configured `X-Origin-Secret` while `ORIGIN_SECRET_MODE` is `enforce`, proving Cloudflare origin routing even behind container NAT."""
    if not ORIGIN_SECRET or ORIGIN_SECRET_MODE != "enforce":
        return False
    given = request.headers.get(ORIGIN_HEADER)
    return given is not None and auth._same(given, ORIGIN_SECRET)


def client_address(request: web.Request) -> str | None:
    """The visitor's address, or None when it can't be trusted, and nothing is limited by address then. In `cloudflare` mode CF-Connecting-IP counts on a connection from Cloudflare's ranges or one carrying the verified X-Origin-Secret in `enforce` mode (a host such as Wispbyte connects through its own front, so the connecting address is the same for every visitor); a custom header name counts only from peers in TRUSTED_PROXY_RANGES, and the trusted proxies it lists are passed over. Anything else is None rather than the connecting address, because that address can be one shared by every visitor, and counting by it would lock them all out together."""
    if not CLIENT_IP_HEADER:
        return None
    mode = CLIENT_IP_HEADER.lower()
    peer = _ip(request.remote)
    if mode == "peer":
        return _grouped(peer) if peer is not None and peer.is_global else None
    if mode == "cloudflare":
        if _from_cloudflare(peer) or origin_verified(request):
            entries = _entries(request, "CF-Connecting-IP")
            forwarded = _ip(entries[0]) if entries else None
            return _grouped(forwarded) if forwarded is not None else None
        return None
    if _from_trusted_proxy(peer):
        # Each trusted proxy names whoever connected to it, so the visitor is the last one that isn't a trusted proxy itself. What stands before it, or before an entry that can't be read, is what the visitor wrote.
        forwarded = None
        for entry in _entries(request, CLIENT_IP_HEADER):
            forwarded = _ip(entry)
            if not _from_trusted_proxy(forwarded):
                break
        return _grouped(forwarded) if forwarded is not None else None
    return None


def _tell_about_proxy(request: web.Request) -> None:
    """Says in the log, a few times, why a request isn't limited by address, with what is needed to decide how to fix it: whether the address that connected is private (or, with `cloudflare`, whether the request came through Cloudflare), whether CLIENT_IP_HEADER is set and present, and the names of the headers that could carry the visitor's address. No address is ever logged."""
    global _told
    if _told >= TELL_LIMIT:
        return
    _told += 1
    peer = _ip(request.remote)
    kind = "unknown" if peer is None else ("public" if peer.is_global else "private")
    if CLIENT_IP_HEADER.lower() == "cloudflare":
        if _from_cloudflare(peer) or origin_verified(request):
            log.info(
                "A request from Cloudflare isn't limited by visitor address, because it has no usable CF-Connecting-IP (the header is %s).",
                "present but isn't an address" if "CF-Connecting-IP" in request.headers else "missing",
            )
        else:
            log.info(
                "A request isn't limited by visitor address, because CLIENT_IP_HEADER is cloudflare and the connection didn't come from one of Cloudflare's address ranges (the connecting address is %s, CF-Connecting-IP is %s). Visitors that reach the website through Cloudflare are limited as usual.",
                kind,
                "present" if "CF-Connecting-IP" in request.headers else "missing",
            )
        return
    present = [name for name in PROXY_HEADERS if name in request.headers]
    log.info(
        "Requests aren't limited by visitor address, because limiting by address is off until CLIENT_IP_HEADER says where to find it: the connecting address is %s, CLIENT_IP_HEADER is %s, and the request has these headers that may carry the visitor's address: %s",
        kind,
        (
            "peer"
            if CLIENT_IP_HEADER.lower() == "peer"
            else f"{CLIENT_IP_HEADER} ({'present' if CLIENT_IP_HEADER in request.headers else 'missing from this request'})"
        )
        if CLIENT_IP_HEADER
        else "not set",
        ", ".join(present) or "none",
    )


def limit_by_address(request: web.Request) -> None:
    """Raises HTTPTooManyRequests when this visitor has asked for too many pages lately. Does nothing for a static file that exists (one page asks for several), `/health`, and a visitor whose address can't be trusted."""
    if request.path == "/health":
        return
    if request.method in ("GET", "HEAD") and request.path.removeprefix("/static/") in _STATIC_FILES:
        return
    address = client_address(request)
    if address is None:
        _tell_about_proxy(request)
        return
    global _confirmed
    if not _confirmed:
        _confirmed = True
        log.info("Requests are limited by visitor address (CLIENT_IP_HEADER is %s).", CLIENT_IP_HEADER)
    norm_path = request.path.rstrip("/") or "/"
    limit_all((AUTH_LIMIT if _under(norm_path, *AUTH_PATHS) else PAGE_LIMIT, address))


def limit_write(user_id: int, guild_id: int | None = None) -> None:
    """Counts a mutating dashboard POST in the person's budget (30/60s) and the server's (60/60s), or raises HTTPTooManyRequests and counts it in neither."""
    budgets: list[tuple[RateLimit, Any]] = [(USER_WRITE_LIMIT, user_id)]
    if guild_id is not None:
        budgets.append((GUILD_WRITE_LIMIT, guild_id))
    limit_all(*budgets)


def asked_host(request: web.Request) -> str | None:
    """The host name in the request's Host header, without its port, or None when the header can't be an address (a port that isn't a number up to 65535, an unclosed bracket). `request.url` raises for those, and the visitor writes the header, so it is read here instead."""
    try:
        parts = urlsplit(f"//{request.host}")
        _ = parts.port
        return parts.hostname or ""
    except ValueError:
        return None


def sent_from_other_site(request: web.Request) -> bool:
    """Whether the browser says another site started this request. `Sec-Fetch-Site` is set by the browser and a page can't change it, and `Origin`, or the page named in `Referer` when there is no `Origin` or it is "null", is checked by exact normalized (scheme, hostname, port) against SITE_URL, or against the address asked for when SITE_URL can't be read. A request with none of these is let through, since the form's own token still guards it. Loopback origins are permitted only when SITE_URL itself is local HTTP."""
    sites = request.headers.getall("Sec-Fetch-Site", [])
    if any(site.strip().lower() in ("cross-site", "same-site") for site in sites):
        return True
    origins = request.headers.getall("Origin", [])
    if len(origins) > 1:
        return True
    origin = origins[0].strip() if origins else ""
    # "null" is what a browser sends after some redirects and from some privacy settings, so it says nothing about the site.
    if origin and origin.lower() != "null":
        origin_parts = _origin_tuple(origin, bare=True)
    else:
        referer = request.headers.get("Referer")
        if not referer:
            return False
        origin_parts = _origin_tuple(referer)
    if origin_parts is None:
        return True
    # The address asked for is put together by hand because `request.url` raises for a Host whose port can't exist.
    expected = _origin_tuple(SITE_URL) or _origin_tuple(f"{request.scheme}://{request.host}")
    if expected is None:
        return True
    if origin_parts == expected:
        return False
    if expected[0] == "http" and _is_loopback_host(expected[1]):
        return not (origin_parts[0] == "http" and _is_loopback_host(origin_parts[1]) and origin_parts[2] == expected[2])
    return True


async def post_form(request: web.Request) -> MultiDictProxy:
    """Returns the POSTed form, keeping only its text fields and caching the result on the request so middleware and handlers parse the body once. A body that can't be read, such as a raw byte that isn't UTF-8, an unknown charset, a broken multipart upload or a body sent as gzip that isn't, gives an empty form, so the CSRF check fails and the request is refused like a forged one instead of ending in a server error."""
    if "post_form" in request:
        return request["post_form"]
    try:
        form = await request.post()
    except ValueError, LookupError, RuntimeError, HttpProcessingError, web.RequestPayloadError:
        parsed: MultiDictProxy = MultiDictProxy(MultiDict())
        request["post_form"] = parsed
        return parsed
    fields = []
    for key, value in form.items():
        if isinstance(value, str):
            fields.append((key, value))
        else:
            upload = getattr(value, "file", None)
            if upload is not None:
                try:
                    upload.close()
                except Exception:
                    pass
    parsed = MultiDictProxy(MultiDict(fields))
    request["post_form"] = parsed
    return parsed


def origin_status() -> str:
    """One sentence for the start-up log: whether the origin check is off, only logging, or refusing requests without the secret, so a restart shows which of the three is in force."""
    if not ORIGIN_SECRET:
        return (
            "The origin check is off (ORIGIN_SECRET isn't set), so the website answers requests that skip Cloudflare."
        )
    if ORIGIN_SECRET_MODE == "enforce":
        return f"The origin check is enforcing: a request without the right {ORIGIN_HEADER} gets a 403."
    return f"The origin check only logs (ORIGIN_SECRET_MODE is log): a request without the right {ORIGIN_HEADER} is let through."


def origin_allowed(request: web.Request) -> bool:
    """Whether the request may go on, by the secret Cloudflare adds in `X-Origin-Secret`. With ORIGIN_SECRET empty everything may. With it set, a request that carries the right value always may; one that doesn't may only in `log` mode, which says so in the log (a few times, without any address) so the Cloudflare rule can be checked before `enforce` is switched on. In `enforce` mode the first few refusals are logged the same way, and after that a count of the refusals goes in the log at most every ORIGIN_NOTE_SECONDS. The value is compared in constant time."""
    if not ORIGIN_SECRET:
        return True
    global _origin_told, _origin_confirmed, _origin_refused, _origin_noted
    given = request.headers.get(ORIGIN_HEADER)
    if given is not None and auth._same(given, ORIGIN_SECRET):
        if not _origin_confirmed:
            _origin_confirmed = True
            log.info("A request with the right %s arrived, so the Cloudflare rule that adds it works.", ORIGIN_HEADER)
        return True
    if _origin_told < TELL_LIMIT:
        _origin_told += 1
        log.info(
            "A request without the right %s %s (the header is %s). %s",
            ORIGIN_HEADER,
            "was refused" if ORIGIN_SECRET_MODE == "enforce" else "was let through",
            "missing" if given is None else "wrong",
            "It didn't come through the owner's Cloudflare rule."
            if ORIGIN_SECRET_MODE == "enforce"
            else "ORIGIN_SECRET_MODE is log, so nothing is refused yet.",
        )
    elif ORIGIN_SECRET_MODE == "enforce":
        _origin_refused += 1
        now = time.monotonic()
        if now - _origin_noted >= ORIGIN_NOTE_SECONDS:
            log.info(
                "Requests refused for lacking the right %s since the last note: %d.", ORIGIN_HEADER, _origin_refused
            )
            _origin_refused, _origin_noted = 0, now
    return ORIGIN_SECRET_MODE != "enforce"


def _accepts_json(request: web.Request) -> bool:
    for part in ",".join(request.headers.getall("Accept", [])).lower().split(","):
        kind, *details = (piece.strip() for piece in part.split(";"))
        if kind == "application/json":
            # A weight of 0 (";q=0") means the opposite: anything but this.
            weight = next((detail[2:] for detail in details if detail.startswith("q=")), "1")
            return weight.strip("0.") != ""
    return False


def wants_json(request: web.Request) -> bool:
    """Whether a dashboard form was sent by the dashboard's script (web/static/js/dashboard.js), which asks for JSON so the page can change in place. A form sent by the browser itself never asks."""
    return request.method == "POST" and _under(request.path, "/dashboard") and _accepts_json(request)


def asks_api(request: web.Request) -> bool:
    """Whether a script asked one of the dashboard's `/api/` addresses, whose errors are JSON like their answers. A browser that opens one says it takes pages, and gets a page or the login."""
    takes_pages = "text/html" in ",".join(request.headers.getall("Accept", [])).lower()
    return API_PAGE.match(request.path) is not None and not takes_pages


def done(request: web.Request, guild_id: int, path: str, code: str, *, anchor: str = "", **query: Any) -> web.Response:
    """The answer to a form on one of a server's dashboard pages: a redirect to `path` under that server ("" is its first page) with the `?msg=` code and any `query` that isn't empty, which `json_answer` turns into JSON for the script. `anchor` is the part of the page to show. Only the script gets it: it shows the message in a corner, while a page opened by the browser has it at the top, which jumping to the anchor would scroll away."""
    if code not in MESSAGES:
        log.error("The dashboard has no message for %r", code)
    page = f"/dashboard/{guild_id}/{path}".rstrip("/")
    filled = {key: value for key, value in query.items() if value not in (None, "")}
    mark = f"#{quote(anchor)}" if anchor and wants_json(request) else ""
    return redirect(f"{page}?{urlencode({**filled, 'msg': code}, quote_via=quote)}{mark}")


def problem(
    request: web.Request, errors: dict[str, str], show_again, fields: dict[str, str] | None = None
) -> web.Response:
    """Answers a form that had problems: JSON with each problem by its field for the dashboard's script, otherwise the page again (`show_again(notice)`) with what was typed. `fields` are values the script puts into the form, by name, in place of ones that are out of date by now."""
    general = errors.get("_")
    message = general or ("Check the highlighted setting." if len(errors) == 1 else "Check the highlighted settings.")
    if wants_json(request):
        return web.json_response(
            {
                "ok": False,
                "message": message,
                "errors": {k: v for k, v in errors.items() if k != "_"},
                "location": None,
                "navigate": False,
                **({"fields": fields} if fields else {}),
            },
            status=422,
        )
    return show_again({"type": "error", "message": message})


def json_answer(request: web.Request, response: web.StreamResponse) -> web.StreamResponse:
    """Turns a dashboard POST's answer, or an error of one of its `/api/` addresses, into JSON for the script that asked: {"ok", "message", "errors", "location", "navigate"}. A redirect to a page with a `?msg=` code becomes that message, a 200 for one that worked and a 422 for one that didn't, and `location` (the page without the code) is what the script loads in place. A refusal in STALE_PAGE also has `reload`, and the script loads the page after that one too. An expired form is a 403 that also has `csrf`, the token that works now, so what was typed can be sent again. A redirect with no known code has `navigate` set, so the script goes there as a click would, with a 401 when it leads to the login. An error page becomes its sentence. A handler that answered JSON itself (a form with errors to show next to its fields) is left as it is."""
    if response.content_type == "application/json":
        return response
    if 300 <= response.status < 400 and "Location" in response.headers:
        location = response.headers["Location"]
        parts = urlsplit(location)
        pairs = [pair for pair in parts.query.split("&") if pair]
        codes = [pair.split("=", 1)[1] for pair in pairs if pair.startswith("msg=")]
        kept = "&".join(pair for pair in pairs if not pair.startswith("msg="))
        clean = parts.path + (f"?{kept}" if kept else "") + (f"#{parts.fragment}" if parts.fragment else "")
        if codes and codes[0] in MESSAGES:
            kind, message = MESSAGES[codes[0]]
            body = {"ok": kind != "error", "message": message, "errors": {}, "location": clean, "navigate": False}
            if codes[0] in STALE_PAGE:
                body["reload"] = True
            status = 200 if kind != "error" else 422
            user = current_user(request) if codes[0] == "expired_form" else None
            if user is not None:
                # The page was opened under another login, so its token never works again. `navigate` is for a page opened before the script knew `csrf`, which gets a new token by loading again.
                body.update(csrf=auth.csrf_token(user), location=location, navigate=True)
                status = 403
        else:
            body = {
                "ok": False,
                "message": "Log in first." if parts.path == "/login" else "Open the page again to carry on.",
                "errors": {},
                "location": location,
                "navigate": True,
            }
            status = 401 if parts.path == "/login" else 200
        answer = web.json_response(body, status=status)
    else:
        ok = response.status < 400
        answer = web.json_response(
            {
                "ok": ok,
                "message": "Saved." if ok else request.get("problem") or "That didn't work. Try again.",
                "errors": {},
                "location": None,
                "navigate": False,
            },
            status=response.status if response.status >= 400 else 200,
        )
    for name in ("Allow", "Retry-After", "Set-Cookie"):
        for value in response.headers.getall(name, []):
            answer.headers.add(name, value)
    # A cookie set with set_cookie is kept apart from the headers until the answer is sent.
    answer.cookies.update(response.cookies)
    return answer


async def add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    """Runs as each answer's headers are sent (`on_response_prepare`), so an answer nothing here made, such as aiohttp's own 500 for an error in a middleware, has the security headers too, and no server error is stored or indexed. Neither is a file's 412 or 416, which aiohttp decides on only now: a shared cache would hand it to everyone who asks for that file."""
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if response.status >= 500 or response.status in (412, 416):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Robots-Tag"] = NO_ROBOTS


def _plain_refusal(request: web.Request, status: int, text: str) -> web.Response:
    """A refusal made before anything about the request is trusted, so it is one line of text and no themed page."""
    refusal = web.Response(status=status, text=text, headers={"Cache-Control": "no-store"})
    if is_private(request.path):
        refusal.headers["X-Robots-Tag"] = NO_ROBOTS
    return refusal


@web.middleware
async def site_middleware(request: web.Request, handler) -> web.StreamResponse:
    if not origin_allowed(request):
        return _plain_refusal(request, 403, "Forbidden")
    # An uptime monitor may ask for /health by the server's own address.
    if request.path != "/health":
        host = asked_host(request)
        if host is None:
            return _plain_refusal(request, 400, "Bad request")
        if _other_domain(host):
            moved = web.Response(status=301, headers={"Location": f"{SITE_URL}{request.path_qs}"})
            if is_private(request.path):
                moved.headers["Cache-Control"] = "no-store"
                moved.headers["X-Robots-Tag"] = NO_ROBOTS
            return moved
    # Handlers raise these exceptions, for example the dashboard's ban check, and they become themed pages here. A raised redirect becomes a plain redirect response, so it gets the cache headers below. Anything else aiohttp raises on its own, such as a 405, gets a themed page, and a 405 keeps its Allow header.
    try:
        limit_by_address(request)
        if await session_step(request) and _under(request.path, *SESSION_NEEDED_PATHS):
            raise Unavailable()
        response = await handler(request)
    except web.HTTPNotFound:
        response = error_page(
            request, 404, "Page not found", "That page doesn't exist, or you don't have access to it."
        )
    except Banned as banned:
        response = error_page(request, 403, "Banned from WordCounter", banned.text or "You can't use WordCounter.")
    except Refused as refused:
        response = error_page(request, 403, refused.title, refused.text or "You can't do that.")
    except web.HTTPForbidden:
        # Raised by aiohttp itself, for example for a folder under /static/. Its text is the framework's, so it isn't shown.
        response = error_page(request, 403, "Not allowed", "You can't open that page.")
    except web.HTTPTooManyRequests as slow:
        seconds = slow.headers.get("Retry-After", "10")
        response = error_page(
            request,
            429,
            "Slow down",
            f"That's a lot of requests in a short time. Wait {wait_words(int(seconds))} and try again.",
        )
        response.headers["Retry-After"] = seconds
        response.headers["Cache-Control"] = "no-store"
    except Unavailable:
        # The cookie is still good, so the header shows the person signed in; nothing on this page acts for them.
        request["user"] = _cookie_user(request)
        response = error_page(
            request,
            503,
            "Try again in a moment",
            "WordCounter's database didn't answer, so we couldn't check your sign-in. You're still signed in: refresh the page in a moment.",
        )
        response.headers["Retry-After"] = "30"
    except TryAgain as later:
        response = error_page(
            request, 503, "Try again in a moment", later.text or "That didn't load. Try refreshing the page."
        )
        response.headers["Retry-After"] = "30"
    except web.HTTPServiceUnavailable:
        response = error_page(
            request,
            503,
            "Try again in a moment",
            "Discord didn't answer in time, so we couldn't check your server access. Try refreshing the page.",
        )
        response.headers["Retry-After"] = "30"
    except web.HTTPRedirection as moved:
        # Built again instead of returning the exception, which aiohttp has deprecated. MultiDict keeps duplicate headers such as multiple Set-Cookie lines while dropping body headers.
        headers = MultiDict(
            (name, value)
            for name, value in moved.headers.items()
            if name.lower() not in ("content-type", "content-length")
        )
        response = web.Response(status=moved.status, headers=headers)
    except web.HTTPException as problem:
        response = error_page(
            request, problem.status, problem.reason or "Something went wrong", "That request couldn't be handled."
        )
        if "Allow" in problem.headers:
            response.headers["Allow"] = problem.headers["Allow"]
    except asyncio.CancelledError:
        raise
    except Exception as error:
        # Logged without the visitor's IP, and with the address as it was sent, so a line break in it can't start a line of its own.
        log.exception("Unhandled error handling %s %s", request.method, request.rel_url.raw_path)
        saving = request.method not in ("GET", "HEAD")
        if resilience.is_transient_error(error) and resilience.dependency_of(error) == "database":
            # A form may have been saved all the same: the answer to its COMMIT can be what was lost (LostCommit), or a read after it.
            response = error_page(
                request,
                503,
                "Your change may not be saved" if saving else "Try again in a moment",
                "WordCounter's database didn't answer, so we can't tell whether your change was saved. Open the page again to see what is saved before you try again."
                if saving
                else "WordCounter's database didn't answer, so this page couldn't load. Try refreshing it in a moment.",
            )
            response.headers["Retry-After"] = "30"
        else:
            response = error_page(
                request,
                500,
                "Something went wrong",
                "Something went wrong while saving. Open the page again to see what is saved before you try again."
                if saving
                else "WordCounter couldn't load this page right now. Try refreshing in a moment.",
            )
    if wants_json(request) or asks_api(request):
        response = json_answer(request, response)
        vary_by(response, "Accept")
    elif (
        SERVER_PAGE.match(request.path)
        and isinstance(response, web.Response)
        and response.content_type == "text/html"
        and response.status < 400
    ):
        # A page that loads no script (a server's analytics) has set the stricter policy itself, and keeps it.
        response.headers.setdefault("Content-Security-Policy", DASHBOARD_CSP)
    # A cookie for a session that has ended, or that never counted, is dropped, so the header doesn't keep showing someone as logged in. A login that just set a new cookie keeps it.
    if request.get("session_ended") and auth.SESSION_COOKIE not in response.cookies:
        auth.drop_cookie(response, auth.SESSION_COOKIE)
        # What takes one person's cookie away isn't for a cache that everyone shares.
        if "public" in response.headers.get("Cache-Control", ""):
            response.headers["Cache-Control"] = "private, no-cache"
    # Static files are cached for a week, and the stylesheet's URL carries a `?v=` hash so a changed one is fetched again. Pages and redirects are "private, no-cache" unless they say otherwise (robots.txt, the sitemap and the link previews may be kept for an hour), so a shared cache never keeps one and the browser checks it again each time, and private, authenticated or 5xx responses are never stored.
    private = is_private(request.path)
    # A cookie that counts for nothing was dropped above, and its page is the one everybody gets.
    authenticated = bool(request.cookies.get(auth.SESSION_COOKIE)) and not request.get("session_ended")
    is_error = isinstance(response, web.Response) and response.status >= 400
    if private or (isinstance(response, web.Response) and response.status >= 500):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Robots-Tag"] = NO_ROBOTS
    elif authenticated and not request.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store")
    if request.path.startswith("/static/"):
        # Only a file that was found is kept for a week. error_page has marked anything else as not to be stored, so a release that adds a missing file shows up at once.
        # A FileResponse only works out its status (200, 206, 304, 412, 416) when it is sent, after this, but the file is known to exist because static_file raised a 404 otherwise. `add_security_headers` takes the week away again from a 412 or 416.
        if isinstance(response, web.FileResponse) or response.status in (200, 206, 304):
            response.headers.setdefault("Cache-Control", f"public, max-age={STATIC_MAX_AGE}")
        if request.path.endswith(COMPRESSED_FILES):
            vary_by_encoding(response)
            # An answer to HEAD has no body, and aiohttp asserts (dropping the connection) when one is compressed.
            if (
                request.method != "HEAD"
                and not any(name in request.headers for name in PARTIAL_OR_EMPTY)
                and (isinstance(response, web.FileResponse) or response.status == 200)
            ):
                response.enable_compression()
    elif isinstance(response, web.Response) and response.content_type in ("text/html", "text/plain", "application/xml"):
        response.headers.setdefault("Cache-Control", "private, no-cache")
        if not private:
            vary_by_encoding(response)
        # Never compress private, authenticated, or error dynamic responses (BREACH protection against CSRF token length oracles), nor one with no body (an answer to HEAD), which aiohttp can't compress.
        if not (private or authenticated or is_error) and request.method != "HEAD" and response.body is not None:
            response.enable_compression()
    elif 300 <= response.status < 400:
        response.headers.setdefault("Cache-Control", "private, no-cache")
    return response
