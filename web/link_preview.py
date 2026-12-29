"""Discord's component-embed link previews for the public pages.

Each page's <head> links `/embed/<page>.json` with `<link rel="discord:component-embed">`, and Discord's crawler builds the preview from that JSON: one Container with the page's banner on top (the same picture as its og:image), a header, screenshots, sections that fold open and link buttons, the less wanted ones in a menu. A link tag, not an inline JSON script, keeps the site free of <script> tags under its `script-src 'none'` policy. The payloads are built from constants the first time each is asked for, with a version of each picture for its ?v= (a banner's is the one the og:image tags use), so a redrawn picture shows at once and serving one reads no database and can't fail while MySQL is down. The Open Graph and Twitter tags in base.html stay as the fallback Discord and other apps use when a component embed can't be shown.

Discord's rules (docs.discord.com, Link Previews > Component Embeds): the JSON is one object whose `component` is a single Container (type 17) holding no other Container, at most 40 components in all and 3,000 bytes; buttons are link buttons only (style 5) with no keys beyond id, type, url, style, label, emoji and disabled; a Collapsible (24) sits in the Container alone, never in another, with 1 to 10 parts, each a label (and description) of up to 100 characters of plain text and at least one component; an Overflow Menu (25) sits in a row of buttons, 5 of the two in all, with at most 8 links (Menu Action Items, 26, always style 3); a Collapsible, a menu, its links and everything folded up count toward the 40, a Collapsible's parts don't. The bot's own messages have none of these until discord.py does. The JSON's address must be on the page's own host. tests/wc_web_link_preview_check.py checks every payload against them.
"""

from __future__ import annotations

import json
from functools import cache
from typing import Any, NamedTuple

from cogs.utils.components import BRAND_COLOR
from cogs.utils.config import SITE_URL, SOURCE_URL, SUPPORT_URL

# Page key to the path its JSON is served at, under /embed/.
EMBED_PATH = "/embed/{}.json"
# The public paths with a preview of their own. Any other page that renders (the dashboard's pages, for a signed-in person) gets the generic "dashboard" one, which names no server and no person.
PAGE_FOR_PATH = {"/": "home", "/commands": "commands", "/terms": "terms", "/tos": "terms", "/privacy": "privacy"}
PAGES = ("home", "commands", "terms", "privacy", "dashboard")
# Each preview's banner in web/static/img/social, and what it shows, as its page's og:image and og:image:alt say.
BANNERS = {
    "home": (
        "home.png",
        "WordCounter, an orange pixel-art flip counter showing 02, floating above Earth beside its name and the words Who talks the most",
    ),
    "commands": (
        "commands.png",
        "WordCounter, an orange pixel-art flip counter, floating above Earth beside its name and the words Your guide to every command",
    ),
    "terms": (
        "legal.png",
        "WordCounter, an orange pixel-art flip counter, floating above Earth beside its name and the words Terms and privacy",
    ),
    "privacy": (
        "legal.png",
        "WordCounter, an orange pixel-art flip counter, floating above Earth beside its name and the words Terms and privacy",
    ),
    "dashboard": (
        "dashboard.png",
        "WordCounter, an orange pixel-art flip counter, floating above Earth beside its name and the words Your stats in every server",
    ),
}


def page_for(path: str) -> str:
    """The preview key for a page's path: its own for a public page, "dashboard" for anything under /dashboard, and "home" for the rest."""
    if path in PAGE_FOR_PATH:
        return PAGE_FOR_PATH[path]
    if path == "/dashboard" or path.startswith("/dashboard/"):
        return "dashboard"
    return "home"


def embed_url(page: str) -> str:
    return SITE_URL + EMBED_PATH.format(page)


def _text(content: str) -> dict[str, Any]:
    return {"type": 10, "content": content}


def _link(label: str, url: str) -> dict[str, Any]:
    return {"type": 2, "style": 5, "label": label, "url": url}


class Versions(NamedTuple):
    """The ?v= of the pictures in the previews: a hash of the banners (img/social), of the icon and of the screenshots (img/showcase)."""

    social: str
    icon: str
    showcase: str


def _header(title: str, lede: str, versions: Versions) -> dict[str, Any]:
    """The top of every preview: the title and a short line, with WordCounter's icon beside them."""
    return {
        "type": 9,
        "components": [_text(f"## {title}"), _text(lede)],
        "accessory": {
            "type": 11,
            "media": {"url": f"{SITE_URL}/static/img/wordcounter-256.png?v={versions.icon}"},
            "description": "WordCounter, an orange pixel-art flip counter",
        },
    }


def _container(*components: dict[str, Any] | None) -> dict[str, Any]:
    return {"component": {"type": 17, "accent_color": BRAND_COLOR.value, "components": [c for c in components if c]}}


def _buttons(*pairs: tuple) -> dict[str, Any]:
    return {"type": 1, "components": [_link(label, url) for label, url in pairs]}


def _folded(*parts: tuple[str, str, str]) -> dict[str, Any]:
    """Sections that stay shut until someone opens one (a Collapsible), each a label, a short description ("" for none) and the text inside."""
    items = [
        {"label": label, **({"description": about} if about else {}), "components": [_text(inside)]}
        for label, about, inside in parts
    ]
    return {"type": 24, "items": items}


def _with_menu(row: dict[str, Any], *pairs: tuple[str, str]) -> dict[str, Any]:
    """A row of link buttons with these links in a menu at its end (an Overflow Menu), so the less wanted ones take no room."""
    entries = [{"type": 26, "style": 3, "label": label, "url": url} for label, url in pairs]
    return {**row, "components": [*row["components"], {"type": 25, "groups": [{"components": entries}]}]}


# Every command and right-click app, by the group the /commands page shows it in (pages.MODULES and APP_MODULES). The previews are made before there is a command tree to ask, so tests/wc_docs_contract_check.py compares this with the real one.
COMMAND_GROUPS = {
    "Stats": ("/count", "/leaderboard", "/stats user"),
    "Keywords": ("/keyword list",),
    "Settings": ("/settings", "/banner"),
    "Past messages": ("/analyze_chat single_user", "/analyze_chat whole_server", "/analyze_chat swears"),
    "Swear jar": ("/swearjar wallet", "/swearjar top", "/swearjar goal", "/swearjar settings"),
    "About WordCounter": ("/help", "/ad", "/kept_data"),
    "Right-click apps": ("User Stats", "Keyword Counts", "Message Stats", "Track a Word", "Swear Jar"),
}
ADD = ("Add to server", f"{SITE_URL}/invite")
COMMANDS = ("Commands", f"{SITE_URL}/commands")
DASHBOARD = ("Dashboard", f"{SITE_URL}/dashboard")
SUPPORT = ("Support server", SUPPORT_URL)
DIVIDER = {"type": 14, "divider": True, "spacing": 1}


def _gallery(*shots: tuple, versions: Versions) -> dict[str, Any]:
    return {
        "type": 12,
        "items": [
            {
                "media": {"url": f"{SITE_URL}/static/img/showcase/{name}?v={versions.showcase}"},
                "description": alt,
            }
            for name, alt in shots
        ],
    }


def _banner(page: str, version: str) -> dict[str, Any]:
    name, alt = BANNERS[page]
    return {
        "type": 12,
        "items": [{"media": {"url": f"{SITE_URL}/static/img/social/{name}?v={version}"}, "description": alt}],
    }


def _with_banners(payloads: dict[str, dict[str, Any]], version: str) -> dict[str, dict[str, Any]]:
    """Puts each page's banner at the top of its preview, above the header, like the banner over /help and the welcome."""
    for page, payload in payloads.items():
        payload["component"]["components"].insert(0, _banner(page, version))
    return payloads


def payloads(versions: Versions) -> dict[str, dict[str, Any]]:
    """Every preview by page, its pictures' addresses carrying `versions` (web.core's preview_versions). Made anew each time, so a caller may change what it gets."""
    return _with_banners(_payloads(versions), versions.social)


def _payloads(versions: Versions) -> dict[str, dict[str, Any]]:
    return {
        "home": _container(
            _header(
                "WordCounter",
                "See who talks the most in your Discord server. Words, messages, attachments, emojis and your own keywords, counted for every member and channel. Free.",
                versions,
            ),
            _gallery(
                (
                    "leaderboard.webp",
                    "The words leaderboard in Discord, with buttons for messages, attachments, emojis and keywords",
                ),
                (
                    "member-stats.webp",
                    "A member's stats from /stats user, channel by channel, with buttons to page through the months",
                ),
                (
                    "analyze.webp",
                    "The result of /analyze_chat whole_server, counting messages sent before WordCounter joined",
                ),
                versions=versions,
            ),
            _folded(
                (
                    "Leaderboards",
                    "",
                    "Words, messages, attachments, emojis, voice time, your own keywords and swears, over any time frame.",
                ),
                (
                    "Member and channel stats",
                    "",
                    "Totals and a month-by-month history, channel by channel.",
                ),
                ("Past messages", "", "Counted from before WordCounter joined, never twice."),
                (
                    "Swear jar",
                    "",
                    "Every swear costs, and clean streaks pay the debt off. Off until a manager turns it on.",
                ),
                (
                    "Server banner",
                    "",
                    "Your top members and totals as the server's banner. Needs Server Boost Level 2.",
                ),
                (
                    "Web dashboard",
                    "",
                    "Your stats in every server, with settings and analytics for the ones you manage.",
                ),
            ),
            DIVIDER,
            _with_menu(
                _buttons(ADD, COMMANDS, DASHBOARD, SUPPORT),
                ("Source code", SOURCE_URL),
                ("Terms of Service", f"{SITE_URL}/terms"),
                ("Privacy Policy", f"{SITE_URL}/privacy"),
            ),
        ),
        "commands": _container(
            _header(
                "Every WordCounter command",
                "What each command and right-click app does, its options, who can use it and what WordCounter needs.",
                versions,
            ),
            _text(
                "Stats and leaderboards, keywords, settings, counting past messages and the swear jar, all in one list."
            ),
            _folded(*((group, "", "\n".join(names)) for group, names in COMMAND_GROUPS.items())),
            DIVIDER,
            _buttons(("Browse commands", f"{SITE_URL}/commands"), ADD, SUPPORT),
        ),
        "terms": _container(
            _header(
                "WordCounter Terms of Service",
                "The terms for using the WordCounter Discord bot and its website.",
                versions,
            ),
            DIVIDER,
            _buttons(("Read the terms", f"{SITE_URL}/terms"), ("Privacy Policy", f"{SITE_URL}/privacy"), SUPPORT),
        ),
        "privacy": _container(
            _header(
                "WordCounter Privacy Policy",
                "What the WordCounter Discord bot and website store, why, who can see it, and how to have it deleted.",
                versions,
            ),
            DIVIDER,
            _buttons(("Read the policy", f"{SITE_URL}/privacy"), ("Terms of Service", f"{SITE_URL}/terms"), SUPPORT),
        ),
        "dashboard": _container(
            _header(
                "WordCounter dashboard",
                "Log in with Discord to see your stats in every server you share with WordCounter. Anyone with Manage Server also gets that server's leaderboards, member stats, analytics, settings and swear jar.",
                versions,
            ),
            DIVIDER,
            _buttons(("Open the dashboard", f"{SITE_URL}/dashboard"), ADD, SUPPORT),
        ),
    }


@cache
def _body(page: str, versions: Versions) -> bytes:
    return json.dumps(payloads(versions)[page], separators=(",", ":")).encode()


def body(page: str, versions: Versions) -> bytes | None:
    """The bytes /embed/<page>.json answers with, compact so they stay well under Discord's 3,000, or None for a page with no preview. Only known pages are kept, so made-up addresses can't fill the cache."""
    return _body(page, versions) if page in PAGES else None
