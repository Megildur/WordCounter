r"""Reads every page of the real website the way a browser and a screen reader do: the public pages signed out and signed in, and a server's dashboard pages with nothing counted, with counts, with a name full of markup and with a form's problems. A value a handler forgot to pass is an error here instead of nothing on the page (`Missing`). Each rule is also run on a small page that breaks it.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_markup_check.py
"""

import asyncio
import os
import re
import sys
import types
from html import escape
from html.parser import HTMLParser
from itertools import pairwise
from unittest import mock
from urllib.parse import urlsplit

import jinja2

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wc_web_dashboard_pages_check as pages  # noqa: E402
from live_site import add_guild, guild_payload, member_payload  # noqa: E402
from web_site import commands  # noqa: E402

from web import core, dashboard  # noqa: E402
from web import pages as web_pages  # noqa: E402

FAILS = []
GUILD, MANAGER, HERE, SPOKE = pages.GUILD, pages.MANAGER, pages.HERE, pages.SPOKE
HOSTILE = '<b>"Cats\' & dogs"</b>'
HOSTILE_HTML = escape(HOSTILE)


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Missing(jinja2.Undefined):
    """A value a template wasn't given: writing it or going through it is an error instead of nothing on the page. A part of something (a form's errors have one only for a field that has a problem) may be asked about ({% if %}), and a name of its own may not, because there a misspelled one would always count as no."""

    __slots__ = ()
    __str__ = __iter__ = __len__ = jinja2.Undefined._fail_with_undefined_error

    def __bool__(self) -> bool:
        if self._undefined_obj is jinja2.utils.missing:
            self._fail_with_undefined_error()
        return False


VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
PHRASING = set(
    "a abbr b bdi bdo br button cite code data del dfn em i img input ins kbd label mark meter output picture progress q s samp select small source span strong sub sup svg time u var wbr".split()
)
HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")


class Node:
    def __init__(self, tag: str, attrs: dict[str, str | None], parent: Node | None):
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.children: list[Node] = []
        # All the text in it, and what is right in it and not in something inside it.
        self.texts: list[str] = []
        self.own: list[str] = []

    def __str__(self) -> str:
        name = self.attrs.get("id") or self.attrs.get("name") or self.attrs.get("class") or ""
        return f"<{self.tag}{' ' + name if name else ''}>"

    def walk(self):
        for child in self.children:
            yield child
            yield from child.walk()

    def all(self, *tags: str) -> list[Node]:
        return [node for node in self.walk() if node.tag in tags]

    def above(self):
        node = self.parent
        while node is not None:
            yield node
            node = node.parent

    def inside(self, *tags: str) -> bool:
        return any(node.tag in tags for node in self.above())

    def has_class(self, name: str) -> bool:
        return name in (self.attrs.get("class") or "").split()

    def text(self) -> str:
        return "".join(self.texts).strip()


class Reader(HTMLParser):
    """The page as a tree, with what was closed out of order."""

    def __init__(self):
        super().__init__()
        self.root = self.at = Node("", {}, None)
        self.broken: list[str] = []

    def handle_starttag(self, tag, attrs):
        node = Node(tag, dict(attrs), self.at)
        if len(node.attrs) != len(attrs):
            self.broken.append(f"{node} has an attribute twice")
        self.at.children.append(node)
        if tag not in VOID:
            self.at = node

    def handle_startendtag(self, tag, attrs):
        self.at.children.append(Node(tag, dict(attrs), self.at))

    def handle_endtag(self, tag):
        if self.at.tag != tag:
            self.broken.append(f"</{tag}> where {self.at} was open")
            return
        self.at = self.at.parent

    def handle_data(self, data):
        self.at.own.append(data)
        self.at.texts.append(data)
        for node in self.at.above():
            node.texts.append(data)


def read(page: str) -> Reader:
    reader = Reader()
    reader.feed(page)
    reader.close()
    if reader.at is not reader.root:
        reader.broken.append(f"{reader.at} is never closed")
    return reader


# Every rule takes the page's tree and returns what breaks it.


def one_id_each(root: Node) -> list[str]:
    ids = [node.attrs["id"] for node in root.walk() if "id" in node.attrs]
    return sorted({f"id {value!r} twice" for value in ids if ids.count(value) > 1 or not value})


def references_lead_somewhere(root: Node) -> list[str]:
    ids = {node.attrs["id"] for node in root.walk() if "id" in node.attrs}
    lost = []
    for node in root.walk():
        for name in ("for", "aria-labelledby", "aria-describedby", "aria-controls"):
            lost += [f"{node} {name}={one!r}" for one in (node.attrs.get(name) or "").split() if one not in ids]
        link = node.attrs.get("href") or ""
        if link.startswith("#") and link[1:] not in ids:
            lost.append(f"{node} href={link!r}")
    return lost


def only_text_in_lines(root: Node) -> list[str]:
    """<p> and the headings hold phrasing only, and so does a <summary>, which may hold a heading too."""
    wrong = []
    for node in root.all("p", "summary", "span", "label", "button", *HEADINGS):
        allowed = PHRASING | set(HEADINGS) if node.tag == "summary" else PHRASING
        wrong += [f"{child} in {node}" for child in node.children if child.tag not in allowed]
    return wrong


def no_empty_tables(root: Node) -> list[str]:
    return [f"{table} has no rows" for table in root.all("table") if not any(b.all("tr") for b in table.all("tbody"))]


def messages_inside_main(root: Node) -> list[str]:
    return [f"{node} is outside <main>" for node in root.walk() if node.has_class("alert") and not node.inside("main")]


def menu_links_in_a_nav(root: Node) -> list[str]:
    """Every link to another page of the site in the phone's menu is in its landmark; the buttons under it aren't."""
    menus = [node for node in root.walk() if node.has_class("mobile-menu")]
    links = [link for menu in menus for link in menu.all("a") if not link.has_class("btn")]
    return [f"{link.text()!r} is outside <nav>" for link in links if not link.inside("nav")]


def forms_carry_the_token(root: Node) -> list[str]:
    posts = [form for form in root.all("form") if (form.attrs.get("method") or "").lower() == "post"]
    tokens = [[i for i in form.all("input") if i.attrs.get("name") == "csrf"] for form in posts]
    return [
        f"{form} to {form.attrs.get('action')}"
        for form, found in zip(posts, tokens, strict=True)
        if len(found) != 1 or not found[0].attrs.get("value")
    ]


def typed_text_is_looked_after(root: Node) -> list[str]:
    """A form with something to type in is one whose changes the dashboard's script keeps (`data-track`), so leaving the page or saving another form doesn't lose them without a question."""
    posts = [form for form in root.all("form") if (form.attrs.get("method") or "").lower() == "post"]
    boxes = ("text", "number", "search", None)
    return [
        f"{form} has no data-track"
        for form in posts
        if "data-track" not in form.attrs
        and (form.all("textarea") or any(i.attrs.get("type") in boxes for i in form.all("input")))
    ]


def only_controls_are_invalid(root: Node) -> list[str]:
    controls = ("input", "select", "textarea")
    return [f"{node}" for node in root.walk() if "aria-invalid" in node.attrs and node.tag not in controls]


def new_tabs_are_safe(root: Node) -> list[str]:
    links = [link for link in root.all("a") if link.attrs.get("target") == "_blank"]
    return [
        f"{link.text()!r}" for link in links if {"noopener", "noreferrer"} - set((link.attrs.get("rel") or "").split())
    ]


def new_tabs_are_told(root: Node) -> list[str]:
    links = [link for link in root.all("a") if link.attrs.get("target") == "_blank"]
    return [f"{link.text()!r}" for link in links if not link.text().endswith(" (opens in a new tab)")]


def rows_have_a_header(root: Node) -> list[str]:
    """A screen reader says a row's header with each of its cells."""
    rows = [row for body in root.all("tbody") for row in body.all("tr")]
    return [f"{row.text()!r}" for row in rows if not any(th.attrs.get("scope") == "row" for th in row.all("th"))]


def headings_are_an_outline(root: Node) -> list[str]:
    """One title, which comes first in the page's main part, no step down that skips a level, and no number that is read as part of the word after it."""
    levels = [
        (int(node.tag[1]), node.text()) for main in root.all("main") for node in main.walk() if node.tag in HEADINGS
    ]
    wrong = [f"{len(titles)} titles"] if len(titles := [text for level, text in levels if level == 1]) != 1 else []
    if levels and levels[0][0] != 1:
        wrong.append(f"{levels[0][1]!r} comes before the title")
    wrong += [f"{text!r} skips a level" for (above, _), (level, text) in pairwise(levels) if level > above + 1]
    return wrong + [f"{text!r} runs into its number" for _, text in levels if re.match(r"\d+[^\W\d]", text)]


def names_are_isolated(root: Node) -> list[str]:
    """A name from Discord is in a <bdi>, so one written from right to left doesn't turn round the words and numbers next to it. An <option>, a <title> and a <textarea> hold text only."""
    plain = ("title", "option", "textarea")
    return [
        f"{node} {text.strip()[:60]!r}"
        for node in root.walk()
        if node.tag not in (*plain, "bdi") and not node.inside("bdi")
        for text in node.own
        if HOSTILE in text
    ]


def no_empty_class(root: Node) -> list[str]:
    return [f"{node}" for node in root.walk() if "class" in node.attrs and not (node.attrs["class"] or "").strip()]


def pictures_have_a_size(root: Node) -> list[str]:
    return [f"{i.attrs.get('src')}" for i in root.all("img") if not {"alt", "width", "height"} <= set(i.attrs)]


def nothing_inline(root: Node) -> list[str]:
    return [
        f"{node} {name}"
        for node in root.walk()
        for name in node.attrs
        if name == "style" or (name.startswith("on") and name.isalpha())
    ]


def own_files_exist(root: Node) -> list[str]:
    """Every file of the site's own is served, and has the version that makes browsers load it again after a change. A font's address is the one in the stylesheet, which has none."""
    wrong = []
    for node in root.walk():
        several = [part.split()[0] for part in (node.attrs.get("srcset") or "").split(",") if part.strip()]
        for address in (node.attrs.get("src"), node.attrs.get("href"), *several):
            url = urlsplit(address or "")
            if not url.path.startswith("/static/"):
                continue
            path = url.path.removeprefix("/static/")
            if path not in core._STATIC_FILES:
                wrong.append(f"{url.path} doesn't exist")
            elif not re.fullmatch(r"v=\w+", url.query) and not path.startswith("fonts/"):
                wrong.append(f"{url.path} has no version")
    return wrong


RULES = {
    one_id_each: '<p id="a"></p><p id="a"></p>',
    references_lead_somewhere: '<label for="gone"></label>',
    only_text_in_lines: "<details><summary><p>Month</p></summary></details>",
    no_empty_tables: "<table><thead><tr><th>Channel</th></tr></thead><tbody></tbody></table>",
    messages_inside_main: '<div class="alert">Saved.</div><main></main>',
    menu_links_in_a_nav: '<div class="mobile-menu"><nav><a href="/">Home</a></nav><a href="/terms">Terms</a></div>',
    forms_carry_the_token: '<form method="post"><button>Save</button></form>',
    typed_text_is_looked_after: '<form method="post"><input type="text" name="keywords"></form>',
    only_controls_are_invalid: '<fieldset aria-invalid="true"></fieldset>',
    new_tabs_are_safe: '<a href="https://discord.com" target="_blank" rel="noopener">Discord</a>',
    new_tabs_are_told: '<a href="https://discord.com" target="_blank" rel="noopener noreferrer">Discord</a>',
    rows_have_a_header: "<table><tbody><tr><td>Name</td><td>4</td></tr></tbody></table>",
    headings_are_an_outline: "<main><h1>Commands</h1><h3>/count</h3></main>",
    names_are_isolated: f"<main><p>Words in {HOSTILE_HTML}: 4</p></main>",
    no_empty_class: '<body class=""></body>',
    pictures_have_a_size: '<img src="/static/img/botzilla.webp" alt="">',
    nothing_inline: '<p style="color: red">Red</p>',
    own_files_exist: '<img src="/static/img/gone.webp?v=1">',
}


def the_rules() -> None:
    core.load_templates()
    for rule, breaks in RULES.items():
        check(bool(rule(read(breaks).root)), f"{rule.__name__} notices {breaks[:60]!r}")
    check(bool(read("<p><b></p></b>").broken and read("<div>").broken), "and the reader a tag closed out of order")


SEEN: list[str] = []
# Each problem found, and the pages it is on, so one in the header or the menu is told once and not for every page.
PROBLEMS: dict[str, list[str]] = {}


def look(name: str, page: str) -> Node:
    """Runs every rule on a page and returns its tree."""
    reader = read(page)
    SEEN.append(name)
    found = [f"broken: {item}" for item in reader.broken]
    for rule in RULES:
        found += [f"{rule.__name__}: {item}" for item in rule(reader.root)]
    for item in found:
        PROBLEMS.setdefault(item, []).append(name)
    return reader.root


SERVER_PAGES = (
    *("", "/leaderboard", "/members", "/count", "/analytics", "/settings", "/keywords", "/presets", "/swearjar"),
    *("/rules/counted", "/rules/who", "/rules/voice", "/rules/display", "/banner", "/resets", f"/members/{MANAGER}"),
)


async def public_pages() -> None:
    tree = commands("stats", "count", menus=("User Stats",))
    reference = web_pages.command_reference(types.SimpleNamespace(tree=tree))
    async with pages.site() as s:
        listing = mock.patch.object(web_pages, "command_reference", return_value=reference)
        listing.start()
        for who, headers in (("signed out", {}), ("signed in", s.headers)):
            for path in (
                *("/", "/commands", "/commands?q=stats", "/commands?q=nothing-like-it", "/terms", "/privacy"),
                *("/?msg=logged_out", "/privacy?msg=oauth_failed", "/nothing-here", "/dashboard"),
            ):
                got = await s.client.get(path, headers=headers, allow_redirects=False)
                check(got.status == (404 if path == "/nothing-here" else 200), f"{path} {who} answers ({got.status})")
                root = look(f"{path} {who}", await got.text())
                if "msg=" in path:
                    said = [node for node in root.walk() if node.has_class("alert")]
                    check(len(said) == 1, f"{path} {who} says it once ({len(said)})")
        listing.stop()
        add_guild(s.bot, guild_payload(3, [member_payload(MANAGER)]))
        listed = [{"id": gid, "name": HOSTILE, "icon_url": None} for gid in (GUILD, 8)]
        s.bot.owner_id = MANAGER
        with mock.patch.object(s.db, "web_servers", lambda _uid: listed):
            look(
                "/dashboard of the owner, with servers",
                await (await s.client.get("/dashboard", headers=s.headers)).text(),
            )
        got = await s.client.get(dashboard.OWNER_PAGE, headers=s.headers)
        check(got.status == 200, f"the owner's page answers ({got.status})")
        look("the owner's page", await got.text())


async def server_pages() -> None:
    async with pages.site() as s:
        for path in SERVER_PAGES:
            status, page = await s.get(path)
            check(status == 200, f"{path or '/'} with nothing counted answers ({status})")
            root = look(f"{path or '/'} with nothing counted", page)
            check(any(node.inside("main") for node in root.all("h2")), f"{path or '/'} says what it is under the name")

    payload = pages.server()
    payload["name"] = HOSTILE
    payload["members"] += [member_payload(HERE, name=HOSTILE), member_payload(7)]
    payload["channels"][0]["name"] = HOSTILE
    async with pages.site(payload) as s:
        await pages.seeded(s)
        s.bot.conn.execute("INSERT INTO swears_users (guild_id, user_id, count) VALUES (?, ?, 4)", (GUILD, HERE))
        s.bot.conn.execute("INSERT INTO server (guild_id, user_id, count) VALUES (?, ?, 5)", (GUILD, MANAGER))
        s.bot.conn.commit()
        await s.db.add_keywords(GUILD, [HOSTILE, "bruh"])
        await s.db.jar_update(GUILD, enabled=1)
        await s.db.jar_set_goal(GUILD, HOSTILE, 40, pages.ONE, False)
        await s.db.jar_set_channel_rule(GUILD, [pages.TWO], "exclude")
        keyword = "/keywords?keyword=bruh"
        with pages.discord_finds({}):
            for path in (
                *SERVER_PAGES,
                *(f"/members/{HERE}", f"/members/{SPOKE}", "/members?q=nobody", "/leaderboard?metric=keywords"),
                *("/leaderboard?metric=voice", "/leaderboard?metric=swears", f"/leaderboard?channel={pages.GONE}"),
                *("/count?what=words&timeframe=all", "/count?what=words&view=members&timeframe=all", keyword),
                *("/swearjar?lang=yours", "/settings?msg=mode_saved", "/analytics?days=7"),
            ):
                status, page = await s.get(path)
                check(status == 200, f"{path or '/'} with counts answers ({status})")
                look(f"{path or '/'} with counts", page)
            for path, fields in (
                ("/rules/who", {"action": "save", "add_users": "nobody"}),
                ("/rules/display", {"action": "save", "command_channel": str(pages.GONE)}),
                (keyword, {"action": "rule", "keyword": "bruh", "alert_mode": "every", "alert_cooldown": "x"}),
                ("/keywords", {"action": "add", "keywords": ""}),
                ("/swearjar", {"action": "goal_set", "label": "", "amount": "1.234"}),
                ("/banner", {"action": "save", "refresh": "0"}),
            ):
                status, code, page = await s.send(path, **fields)
                check(status == 400 or code != "", f"{path} with a problem answers ({status}, {code!r})")
                if page and not code:
                    look(f"{path} with a problem", page)

    async with pages.site() as s:
        add_guild(s.bot, {**guild_payload(3, [member_payload(MANAGER)]), "name": HOSTILE})
        got = await s.client.get("/dashboard/3", headers=s.headers)
        look("a member's own page in a server they don't manage", await got.text())


async def months() -> None:
    """A month with voice time and no messages has no table, and says why."""
    async with pages.site() as s:
        await pages.seeded(s)
        with pages.discord_finds({}):
            _, page = await s.get(f"/members/{SPOKE}")
            check("<table" not in page and "Voice time only" in page, "a month of only voice time says so")
            _, page = await s.get(f"/members/{HERE}")
        root = read(page).root
        opened = [node for node in root.all("details") if node.has_class("month")]
        check(len(opened) == 2 and all(node.all("table") for node in opened), f"other months list channels ({opened})")
        names = [node.all("summary")[0].text().split("\n")[0] for node in opened]
        check(names == ["November 2026", "October 2026"], f"each month is named in its button ({names})")


async def main() -> None:
    the_rules()
    with mock.patch.object(core.ENV, "undefined", Missing):
        for part in (public_pages, server_pages, months):
            print(f"-- {part.__name__}")
            await part()
    check(len(SEEN) > 60, f"every page was read ({len(SEEN)})")
    for problem, where in PROBLEMS.items():
        check(False, f"{problem} (on {len(where)} of them, first on {where[0]})")
    check(not PROBLEMS, f"and none of them breaks a rule ({len(PROBLEMS)} problems)")


if __name__ == "__main__":
    asyncio.run(main())
    print(f"{len(FAILS)} failed" if FAILS else "All checks passed")
    sys.exit(1 if FAILS else 0)
