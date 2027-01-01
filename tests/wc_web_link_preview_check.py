r"""Checks WordCounter's Discord link previews: the component-embed JSON against Discord's documented rules, the discovery tag and the Open Graph and Twitter fallback on every public page, that the JSON is served without the database, and that the public pages load no JavaScript (only the dashboard has a script).

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_link_preview_check.py
"""

from __future__ import annotations

import asyncio
import copy
import io
import json
import os
import re
import sys
import types
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import web_site  # noqa: E402

import web as wc_web  # noqa: E402
from cogs.utils.config import SITE_URL, SOURCE_URL, SUPPORT_URL  # noqa: E402
from web import auth, core, link_preview, pages  # noqa: E402
from web.core import ALIASES, preview_versions  # noqa: E402

FAILS = []
STATIC = Path("web/static")
PUBLIC = {"/": "home", "/commands": "commands", "/terms": "terms", "/tos": "terms", "/privacy": "privacy"}
IMAGE_TYPES = (".png", ".gif", ".jpg", ".jpeg", ".webp", ".avif")
BUTTON_KEYS = {"id", "type", "url", "style", "label", "emoji", "disabled"}
# What may sit in the Container, and in one part of a Collapsible.
CONTAINER_CHILDREN = {1, 9, 10, 12, 14, 24}
COLLAPSIBLE_CHILDREN = CONTAINER_CHILDREN - {24}
MENU_ITEM_KEYS = {"id", "type", "url", "style", "label", "description", "emoji", "disabled"}


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def problems(payload, raw_size: int) -> list:
    """Every way `payload` breaks Discord's component-embed rules (Link Previews > Component Embeds, and the Components reference for each component's own limits). Empty when it follows them all."""
    found = []
    if raw_size > 3000:
        found.append(f"{raw_size} bytes, over 3,000")
    if not isinstance(payload, dict) or set(payload) != {"component"}:
        return found + ["the top level must be an object with only `component`"]
    root = payload["component"]
    if not isinstance(root, dict) or root.get("type") != 17:
        return found + ["`component` must be a Container (17)"]
    accent = root.get("accent_color")
    if accent is not None and not (isinstance(accent, int) and 0 <= accent <= 0xFFFFFF):
        found.append(f"accent_color {accent!r} isn't an RGB integer")
    count, gallery_items, text_chars = 1, 0, 0

    def url_ok(url, limit=2048) -> bool:
        return isinstance(url, str) and url.startswith("https://") and len(url) <= limit

    def button(item):
        nonlocal count
        count += 1
        if set(item) - BUTTON_KEYS:
            found.append(f"button keys {sorted(set(item) - BUTTON_KEYS)} aren't allowed")
        if item.get("style") != 5:
            found.append(f"button style {item.get('style')!r} isn't a link (5)")
        if not url_ok(item.get("url"), 512):
            found.append(f"button url {item.get('url')!r} isn't https within 512 characters")
        label = item.get("label")
        if not (label or item.get("emoji")) or (
            label is not None and not (isinstance(label, str) and 0 < len(label) <= 80)
        ):
            found.append(f"button label {label!r} isn't 1 to 80 characters")

    def text(item):
        nonlocal count, text_chars
        count += 1
        content = item.get("content")
        if not isinstance(content, str) or not content:
            found.append("a Text Display has no content")
        else:
            text_chars += len(content)

    def media(item, where):
        url = (item.get("media") or {}).get("url")
        if not url_ok(url):
            found.append(f"{where} url {url!r} isn't https")
        description = item.get("description")
        if description is not None and len(description) > 1024:
            found.append(f"{where} description over 1,024 characters")

    def words(value, limit) -> bool:
        return isinstance(value, str) and 0 < len(value) <= limit

    def menu(item):
        nonlocal count
        count += 1
        groups = item.get("groups") or []
        if not 1 <= len(groups) <= 8:
            found.append(f"an Overflow Menu holds {len(groups)} groups, not 1 to 8")
        if sum(len(group.get("components") or []) for group in groups) > 8:
            found.append("an Overflow Menu holds more than 8 items")
        for group in groups:
            if "label" in group and not words(group["label"], 80):
                found.append(f"menu group label {group['label']!r} isn't 1 to 80 characters")
            if not group.get("components"):
                found.append("a menu group holds no items")
            for entry in group.get("components") or []:
                count += 1
                if entry.get("type") != 26 or set(entry) - MENU_ITEM_KEYS:
                    found.append(f"a menu holds only Menu Action Items with their own keys, not {sorted(entry)}")
                if entry.get("style") != 3:
                    found.append(f"menu item style {entry.get('style')!r} isn't a link (3)")
                if not url_ok(entry.get("url"), 512):
                    found.append(f"menu item url {entry.get('url')!r} isn't https within 512 characters")
                if not words(entry.get("label"), 80):
                    found.append(f"menu item label {entry.get('label')!r} isn't 1 to 80 characters")
                if "description" in entry and not words(entry["description"], 100):
                    found.append("a menu item's description isn't 1 to 100 characters")

    def collapsible(item):
        nonlocal count
        count += 1
        parts = item.get("items") or []
        if not 1 <= len(parts) <= 10:
            found.append(f"a Collapsible holds {len(parts)} parts, not 1 to 10")
        for part in parts:
            if not words(part.get("label"), 100):
                found.append(f"a Collapsible's label {part.get('label')!r} isn't 1 to 100 characters")
            if "description" in part and not words(part["description"], 100):
                found.append("a Collapsible's description isn't 1 to 100 characters")
            if not isinstance(part.get("expanded", False), bool):
                found.append("a Collapsible's expanded isn't true or false")
            if not part.get("components"):
                found.append("a Collapsible's part holds nothing")
            for inside in part.get("components") or []:
                place(inside, COLLAPSIBLE_CHILDREN, "a Collapsible")

    def place(child, allowed, where):
        nonlocal count, gallery_items
        kind = child.get("type")
        if kind not in allowed:
            found.append(f"type {kind!r} can't sit in {where}")
            count += 1
        elif kind == 24:
            collapsible(child)
        elif kind == 10:
            text(child)
        elif kind == 14:
            count += 1
            if child.get("spacing", 1) not in (1, 2):
                found.append("separator spacing must be 1 or 2")
        elif kind == 1:
            count += 1
            controls = child.get("components") or []
            if not 1 <= len(controls) <= 5:
                found.append(f"an Action Row holds {len(controls)} buttons and menus, not 1 to 5")
            for control in controls:
                if control.get("type") == 2:
                    button(control)
                elif control.get("type") == 25:
                    menu(control)
                else:
                    found.append("an Action Row holds something other than a button or an Overflow Menu")
                    count += 1
        elif kind == 9:
            count += 1
            texts = child.get("components") or []
            if not 1 <= len(texts) <= 3 or any(t.get("type") != 10 for t in texts):
                found.append("a Section needs 1 to 3 Text Displays")
            for t in texts:
                text(t)
            accessory = child.get("accessory") or {}
            if accessory.get("type") == 2:
                button(accessory)
            elif accessory.get("type") == 11:
                count += 1
                media(accessory, "thumbnail")
                if accessory.get("size", 0) not in range(5):
                    found.append(f"thumbnail size {accessory['size']!r} isn't 0 to 4")
            else:
                found.append("a Section's accessory must be a Button or a Thumbnail")
        elif kind == 12:
            count += 1
            items = child.get("items") or []
            if not 1 <= len(items) <= 10:
                found.append("a Media Gallery holds 1 to 10 items")
            gallery_items += len(items)
            for item in items:
                media(item, "gallery item")

    for child in root.get("components") or []:
        place(child, CONTAINER_CHILDREN, "the Container")
    if count > 40:
        found.append(f"{count} components, over 40")
    if gallery_items > 10:
        found.append(f"{gallery_items} gallery items across the embed, over 10")
    if text_chars > 4000:
        found.append(f"{text_chars} characters of text, over 4,000")
    return found


def folding_preview() -> dict:
    """A small preview Discord takes, with a Collapsible (24), an Overflow Menu (25) of Menu Action Items (26) and a Thumbnail with a size."""
    entry = {"type": 26, "style": 3, "label": "Roadmap", "description": "What's next", "url": "https://example.test/r"}
    picture = {"type": 11, "size": 2, "media": {"url": "https://example.test/x.png"}, "description": "A picture"}
    folded = {"label": "More", "description": "Folded", "expanded": False, "components": [{"type": 10, "content": "a"}]}
    button = {"type": 2, "style": 5, "label": "Open", "url": "https://example.test/"}
    return {
        "component": {
            "type": 17,
            "components": [
                {"type": 9, "components": [{"type": 10, "content": "## Title"}], "accessory": picture},
                {"type": 24, "items": [folded]},
                {
                    "type": 1,
                    "components": [button, {"type": 25, "groups": [{"label": "Links", "components": [entry]}]}],
                },
            ],
        }
    }


def folding_mutations() -> dict:
    """What Discord refuses about those components, each a change to `folding_preview`'s Section, Collapsible part or menu group."""
    alike = {"type": 24, "items": [{"label": "x", "components": [{"type": 10, "content": "x"}]}]}
    return {
        "a Collapsible in a Collapsible": lambda section, part, group: part["components"].append(alike),
        "a Container in a Collapsible": lambda section, part, group: part["components"].append(
            {"type": 17, "components": [{"type": 10, "content": "x"}]}
        ),
        "a Collapsible's part with nothing in it": lambda section, part, group: part.update(components=[]),
        "a Collapsible label over 100 characters": lambda section, part, group: part.update(label="x" * 101),
        "a menu item with a button's link style": lambda section, part, group: group["components"][0].update(style=5),
        "a menu item with style 1": lambda section, part, group: group["components"][0].update(style=1),
        "a menu item with a custom_id": lambda section, part, group: group["components"][0].update(custom_id="x"),
        "nine menu items": lambda section, part, group: group["components"].extend([dict(group["components"][0])] * 8),
        "a menu group with no items": lambda section, part, group: group.update(components=[]),
        "a thumbnail size past 4": lambda section, part, group: section["accessory"].update(size=5),
    }


def folded(raw: bytes) -> dict[str, tuple[str, str]]:
    """The parts of a preview's Collapsibles by label, each with its description and the text inside it."""
    return {
        part["label"]: (part.get("description", ""), "\n".join(c.get("content", "") for c in part["components"]))
        for child in json.loads(raw)["component"]["components"]
        if child["type"] == 24
        for part in child["items"]
    }


def in_menu(raw: bytes) -> list[dict]:
    """The items of a preview's Overflow Menus, in order."""
    return [
        entry
        for child in json.loads(raw)["component"]["components"]
        if child["type"] == 1
        for control in child["components"]
        if control["type"] == 25
        for group in control["groups"]
        for entry in group["components"]
    ]


def urls_in(payload) -> list:
    out = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "url" and isinstance(value, str):
                    out.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    return out


class Head(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta, self.links, self.scripts = {}, [], 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            key = attrs.get("name") or attrs.get("property")
            if key:
                self.meta.setdefault(key, attrs.get("content"))
        elif tag == "link":
            self.links.append(attrs)
        elif tag == "script":
            self.scripts += 1


class NoDatabase:
    """A database that refuses every use, standing in for a pool that is down."""

    waiting_at_start = False

    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        self.touched.append(name)
        raise ConnectionError("the database is down")


def make_bot(db):
    tree = web_site.commands("stats")
    return types.SimpleNamespace(
        db=db,
        guilds=[],
        blacklisted=set(),
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        tree=tree,
        get_guild=lambda _: None,
        get_user=lambda _: None,
        get_cog=lambda _: None,
    )


async def main() -> None:
    versions = preview_versions()
    PAYLOADS = link_preview.payloads(versions)
    BODIES = {page: link_preview.body(page, versions) for page in link_preview.PAGES}
    addresses = re.findall(r'"(https?://[^"]*/static/[^"]*)"', "".join(raw.decode() for raw in BODIES.values()))
    bare = [address for address in addresses if not re.search(r"\?v=[0-9a-f]{10}$", address)]
    check(addresses and not bare, f"every picture's address has the version of its file ({len(addresses)}, {bare})")
    PAYLOADS["home"]["component"]["components"].clear()
    PAYLOADS = link_preview.payloads(versions)
    check(PAYLOADS["home"]["component"]["components"], "changing what payloads() gave out doesn't change the preview")
    # 1. Every payload against Discord's rules, and its addresses against this repo.
    check(
        set(PAYLOADS) == set(link_preview.BANNERS) == {"home", "commands", "terms", "privacy", "dashboard"},
        f"one payload and one banner per preview ({sorted(PAYLOADS)})",
    )
    check(link_preview.body("nope", versions) is None, "an unknown page has no preview")
    for page, raw in BODIES.items():
        payload = json.loads(raw)
        found = problems(payload, len(raw))
        check(
            not found,
            f"{page}.json follows Discord's component-embed rules ({len(raw)} bytes){': ' + '; '.join(found) if found else ''}",
        )
        check(payload == PAYLOADS[page], f"{page}.json is the compact form of its payload")
        top = payload["component"]["components"][0]
        name, alt = link_preview.BANNERS[page]
        check(
            top.get("type") == 12
            and len(top["items"]) == 1
            and top["items"][0]["media"]["url"] == f"{SITE_URL}/static/img/social/{name}?v={versions.social}"
            and top["items"][0]["description"] == alt,
            f"{page}.json opens with its banner, versioned like og:image",
        )
        for url in urls_in(payload):
            if url in (SUPPORT_URL, SOURCE_URL):
                continue
            check(
                url.startswith(SITE_URL + "/"),
                f"{page}.json links only this site, the support server or the source ({url})",
            )
            path = urlsplit(url).path
            if path.startswith("/static/"):
                check(
                    (STATIC / path[len("/static/") :]).is_file() and path.lower().endswith(IMAGE_TYPES),
                    f"{page}.json image {path} is a tracked file in a type Discord shows",
                )
        check(payload["component"]["accent_color"] == 0xF08A3A, f"{page}.json uses the brand orange")
        # The bytes escape non-ASCII (—), so the decoded payload is what's searched.
        check("—" not in json.dumps(payload, ensure_ascii=False), f"{page}.json has no em dash")

    # The folding sections: what WordCounter does on the home page's, and the commands under the /commands page's own groups on that one's (wc_docs_contract_check compares them with the command tree).
    at_home = folded(BODIES["home"])
    check(
        set(at_home)
        == {"Leaderboards", "Member and channel stats", "Past messages", "Swear jar", "Server banner", "Web dashboard"},
        f"the home preview folds what WordCounter does ({list(at_home)})",
    )
    menu = [(entry["label"], entry["url"]) for entry in in_menu(BODIES["home"])]
    check(
        menu
        == [
            ("Source code", SOURCE_URL),
            ("Terms of Service", f"{SITE_URL}/terms"),
            ("Privacy Policy", f"{SITE_URL}/privacy"),
        ],
        f"the home preview's menu holds the pages its buttons don't ({[label for label, _ in menu]})",
    )
    groups = set(pages.MODULES.values()) | set(pages.APP_MODULES.values())
    grouped = set(folded(BODIES["commands"])) - {"Right-click apps"}
    check(grouped == groups, f"the commands preview folds the commands by the page's own groups ({sorted(grouped)})")

    # 2. The validator catches what Discord refuses (each mutation must fail it).
    home = PAYLOADS["home"]
    mutations = {
        "a non-link button": lambda p: p["component"]["components"][-1]["components"][0].update(style=1),
        "an extra button key": lambda p: p["component"]["components"][-1]["components"][0].update(custom_id="x"),
        "a Container in the Container": lambda p: p["component"]["components"].append({"type": 17, "components": []}),
        "six buttons in a row": lambda p: p["component"]["components"][-1]["components"].extend(
            [dict(p["component"]["components"][-1]["components"][0])] * 2
        ),
        "an http image": lambda p: p["component"]["components"][1]["accessory"]["media"].update(
            url="http://wordcounter.dev/x.png"
        ),
        "eleven gallery items": lambda p: p["component"]["components"][2]["items"].extend(
            [p["component"]["components"][2]["items"][0]] * 7
        ),
        "a second top-level key": lambda p: p.update(extra=1),
        "41 components": lambda p: p["component"]["components"].extend([{"type": 14}] * 30),
        "a colour past 0xFFFFFF": lambda p: p["component"].update(accent_color=0x1000000),
    }
    for name, mutate in mutations.items():
        broken = copy.deepcopy(home)
        mutate(broken)
        check(bool(problems(broken, len(json.dumps(broken, separators=(",", ":"))))), f"mutation caught: {name}")
    check(bool(problems(home, 3001)), "mutation caught: over 3,000 bytes")
    check(not problems(folding_preview(), 700), f"a folding preview is fine ({problems(folding_preview(), 700)})")
    for name, mutate in folding_mutations().items():
        broken = folding_preview()
        section, collapsible, row_of = broken["component"]["components"]
        mutate(section, collapsible["items"][0], row_of["components"][1]["groups"][0])
        caught = problems(broken, 700)
        check(len(caught) == 1, f"mutation caught, and only it: {name} ({caught})")

    # 3. Paths map to the right preview; a server's dashboard page gets the generic one.
    for path, page in {
        **PUBLIC,
        "/dashboard": "dashboard",
        "/dashboard/123/settings": "dashboard",
        "/dashboard/123/members/456": "dashboard",
        "/dashboards": "home",
        "/nope": "home",
    }.items():
        check(link_preview.page_for(path) == page, f"{path} previews as {page}")

    db = NoDatabase()
    app = wc_web.create_app(make_bot(db))
    user = {"id": "42", "username": "u", "name": "U", "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png"}
    cookie = f"{auth.SESSION_COOKIE}={auth.sign_session(user, auth.new_session_id())}"
    async with TestClient(TestServer(app)) as client:
        # 4. The JSON route: 200, JSON, cacheable, security headers, the same bytes for everyone, and no database.
        for page, raw in BODIES.items():
            db.touched.clear()
            resp = await client.get(f"/embed/{page}.json", headers={"User-Agent": "Discordbot/2.0"})
            body = await resp.read()
            check(
                resp.status == 200 and resp.content_type == "application/json" and body == raw,
                f"/embed/{page}.json answers 200 application/json with its payload",
            )
            check(
                resp.headers.get("Cache-Control") == "public, max-age=3600"
                and resp.headers.get("X-Robots-Tag") == "noindex",
                f"/embed/{page}.json is public for an hour and not indexed",
            )
            check(
                "script-src 'none'" in resp.headers.get("Content-Security-Policy", "")
                and resp.headers.get("X-Content-Type-Options") == "nosniff",
                f"/embed/{page}.json keeps the security headers",
            )
            check(not db.touched, f"/embed/{page}.json reads no database while it is down ({db.touched})")
            signed_in = await client.get(f"/embed/{page}.json?guild=1", headers={"Cookie": cookie})
            check(
                await signed_in.read() == raw, f"/embed/{page}.json is the same for a signed-in visitor and any query"
            )
        for bad in ("/embed/nope.json", "/embed/HOME.json", "/embed/home.json/x", "/embed/.json"):
            resp = await client.get(bad)
            check(resp.status == 404, f"{bad} is a 404 ({resp.status})")

        # 5. Every link in the payloads that points here leads somewhere real.
        for url in sorted(
            {u for p in PAYLOADS.values() for u in urls_in(p) if u.startswith(SITE_URL + "/") and "/static/" not in u}
        ):
            resp = await client.get(urlsplit(url).path, allow_redirects=False)
            check(resp.status in (200, 301, 302, 303), f"{urlsplit(url).path} is a live route ({resp.status})")
        for path in {u for p in PAYLOADS.values() for u in urls_in(p) if "/static/" in u}:
            resp = await client.get(urlsplit(path).path)
            check(resp.status == 200, f"{urlsplit(path).path} is served ({resp.status})")

        # 6. Each public page: one discovery link on its own host, the fallback tags aligned, no JavaScript.
        for path, page in PUBLIC.items():
            resp = await client.get(
                path, headers={"User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"}
            )
            html = await resp.text()
            head = Head()
            head.feed(html)
            embeds = [link for link in head.links if link.get("rel") == "discord:component-embed"]
            check(resp.status == 200 and resp.content_type == "text/html", f"{path} answers 200 text/html")
            check(
                len(embeds) == 1
                and embeds[0].get("type") == "application/json"
                and embeds[0].get("href") == f"{SITE_URL}/embed/{page}.json",
                f"{path} links /embed/{page}.json once ({embeds})",
            )
            check(
                urlsplit(embeds[0].get("href", "")).hostname == urlsplit(SITE_URL).hostname if embeds else False,
                f"{path}'s preview JSON is on the page's own host",
            )
            meta = head.meta
            check(
                meta.get("og:title") == meta.get("twitter:title")
                and meta.get("og:description") == meta.get("twitter:description") == meta.get("description"),
                f"{path}: og and twitter title and description agree",
            )
            check(
                meta.get("og:image") == meta.get("twitter:image")
                and (meta.get("og:image") or "").startswith(SITE_URL + "/static/img/social/"),
                f"{path}: og:image and twitter:image are the same absolute image",
            )
            check(
                meta.get("og:image:secure_url") == meta.get("og:image"),
                f"{path}: og:image:secure_url is that picture too ({meta.get('og:image:secure_url')})",
            )
            check(
                meta.get("og:image:alt") and meta.get("og:image:alt") == meta.get("twitter:image:alt"),
                f"{path}: og and twitter image alt agree",
            )
            check(
                len((meta.get("og:title") or "").encode()) <= 70
                and len((meta.get("og:description") or "").encode()) <= 350,
                f"{path}: title within 70 bytes and description within 350, Discord's limits",
            )
            check(
                meta.get("og:url") == f"{SITE_URL}{ALIASES.get(path, path)}"
                and re.fullmatch(r"#[0-9A-Fa-f]{6}", meta.get("theme-color") or "") is not None,
                f"{path}: og:url is the page and theme-color is #RRGGBB",
            )
            banner = PAYLOADS[page]["component"]["components"][0]["items"][0]
            check(
                banner["media"]["url"] == meta.get("og:image") and banner["description"] == meta.get("og:image:alt"),
                f"{path}: the preview's banner is the page's og:image, with its alt text",
            )
            image = urlsplit(meta.get("og:image") or "").path
            check((STATIC / image[len("/static/") :]).is_file(), f"{path}: og:image {image} is a tracked file")
            check(head.scripts == 0 and "<script" not in html.lower(), f"{path}: no script tag")
            check(
                "script-src 'none'" in resp.headers.get("Content-Security-Policy", ""),
                f"{path}: CSP keeps script-src 'none'",
            )

        # 6b. The dashboard, asked for without a login the way every link preview crawler asks: a page with its preview and a login button, never a redirect to Discord's login.
        for path in ("/dashboard", "/dashboard?server=123456789012345678"):
            db.touched.clear()
            resp = await client.get(
                path,
                headers={"User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"},
                allow_redirects=False,
            )
            html = await resp.text()
            head = Head()
            head.feed(html)
            check(
                resp.status == 200 and resp.content_type == "text/html",
                f"{path} signed out answers 200 text/html ({resp.status} {resp.headers.get('Location')})",
            )
            embeds = [link.get("href") for link in head.links if link.get("rel") == "discord:component-embed"]
            check(
                embeds == [f"{SITE_URL}/embed/dashboard.json"], f"{path} signed out links its preview once ({embeds})"
            )
            banner = PAYLOADS["dashboard"]["component"]["components"][0]["items"][0]
            check(
                head.meta.get("og:image") == head.meta.get("twitter:image") == banner["media"]["url"]
                and head.meta.get("og:image:alt") == banner["description"],
                f"{path} signed out has the preview's banner as its og:image",
            )
            check(
                head.meta.get("og:url") == f"{SITE_URL}/dashboard"
                and head.meta.get("robots") == "noindex, nofollow"
                and head.scripts == 0,
                f"{path} signed out names its one address, stays out of search engines and has no script",
            )
            check(
                resp.headers.get("Cache-Control") == "no-store"
                and resp.headers.get("X-Robots-Tag") == "noindex, nofollow"
                and "script-src 'none'" in resp.headers.get("Content-Security-Policy", "")
                and "Set-Cookie" not in resp.headers
                and not db.touched,
                f"{path} signed out is never stored, starts no login and reads no database ({db.touched})",
            )
            check(
                'href="/login?next=/dashboard"' in html and 'action="/logout"' not in html and "123456789" not in html,
                f"{path} signed out has a login button and repeats nothing from its address",
            )
        # A page about one server still asks for a login first, so it can't tell anyone the server exists.
        for path in ("/dashboard/123456789012345678", "/dashboard/123456789012345678/settings"):
            resp = await client.get(path, allow_redirects=False)
            check(
                resp.status == 302 and resp.headers["Location"] == f"/login?next={path}",
                f"{path} signed out still goes to the login ({resp.status})",
            )
        robots = (await (await client.get("/robots.txt")).text()).splitlines()
        check(
            {"Allow: /dashboard$", "Disallow: /dashboard"} <= set(robots),
            "robots.txt lets a preview crawler read that page and nothing under it",
        )

        # 7. Private and error pages: a signed-in dashboard (with a database that answers, since a session can't be checked without one) links only the generic preview, and an error page links none.
        working = types.SimpleNamespace(
            web_session_user=mock.AsyncMock(return_value=42),
            web_servers=lambda uid: [],
            get_global_totals=mock.AsyncMock(return_value=(10, 50)),
        )
        async with TestClient(TestServer(wc_web.create_app(make_bot(working)))) as signed:
            dash = await signed.get("/dashboard", headers={"Cookie": cookie})
            html = await dash.text()
        check(
            dash.status == 200 and f'href="{SITE_URL}/embed/dashboard.json"' in html and "/embed/home.json" not in html,
            f"a signed-in /dashboard links the generic dashboard preview ({dash.status})",
        )
        plain = Head()
        plain.feed(core.ENV.get_template("base.html").render(site_url="http://localhost:8080"))
        check(
            "og:image" in plain.meta and "og:image:secure_url" not in plain.meta,
            "a site run without https claims no secure address for its picture",
        )
        # What an app reads for a preview names no server on any of a server's pages; only the browser's own tab title does.
        named = []
        under = sorted(name for name in core.ENV.list_templates() if name.startswith("server_"))
        for name in under:
            template = core.ENV.get_template(name)
            for block, draw in template.blocks.items():
                if block in ("meta_description", "og_title", "og_image", "og_image_alt"):
                    words = "".join(draw(template.new_context({"guild": {"name": "Secret club"}})))
                    if "Secret club" in words:
                        named.append(f"{name} {block}")
        check(len(under) >= 13 and not named, f"no server's name in the preview tags of its pages ({named})")
        raw = BODIES["dashboard"].decode()
        check(
            not re.search(r"\d{15,}", raw) and "guild" not in raw.lower() and "42" not in raw,
            "the dashboard preview carries no ids or session data",
        )
        missing = await client.get("/no-such-page")
        check(
            missing.status == 404 and "discord:component-embed" not in await missing.text(),
            "an error page links no preview",
        )

    # 7b. Every picture in a preview has the version of its own file, and static/img holds only pictures that are used, saved as small as they go.
    unversioned = [
        u for p in PAYLOADS.values() for u in urls_in(p) if "/static/" in u and not re.search(r"\?v=[0-9a-f]{10}$", u)
    ]
    check(not unversioned, f"every picture in a preview has a ?v= from its file ({unversioned})")
    users = [*Path("web/templates").glob("*.html"), *STATIC.glob("*s/*.*s"), *Path("web").glob("*.py")]
    # core.py lists the icons to make their version, which isn't a use.
    users.remove(Path("web/core.py"))
    written = "".join(path.read_text(encoding="utf-8") for path in users)
    pictures = [path for path in sorted((STATIC / "img").iterdir()) if path.is_file()]
    unused = [path.name for path in pictures if path.name not in written]
    check(len(pictures) > 8 and not unused, f"every picture in static/img is on a page or in a preview ({unused})")
    gone = [name for name in core.ICON_FILES if not (STATIC / "img" / name).is_file() or name not in written]
    check(not gone, f"the icons' version is made only from icons in use ({gone})")
    for path in pictures:
        if path.suffix == ".png":
            smallest = io.BytesIO()
            with Image.open(path) as picture:
                picture.save(smallest, "PNG", optimize=True)
            size, least = path.stat().st_size, len(smallest.getvalue())
            check(size <= least * 1.05, f"{path.name} is saved as small as its PNG gets ({size:,} of {least:,} bytes)")

    # 8. The templates hold no script tag, except server_base.html's one file for the server dashboard pages, which have no link preview of their own.
    for path in sorted(Path("web/templates").glob("*.html")):
        text = path.read_text(encoding="utf-8").lower()
        check(
            text.count("<script") == (1 if path.name == "server_base.html" else 0),
            f"{path.name}: no script tag but the dashboard's own",
        )

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
