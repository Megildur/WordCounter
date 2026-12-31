r"""The website's counting-rule pages and the saving without reloads: the dashboard-only script policy, the script file, JSON answers for the dashboard's script (from new pages and from the existing actions alike), validation with each problem by its field, the same forms without the script, Manage Server checked on every page and save, the CSRF token, quick setups with their previews, the keyword rule builder, the count lookup, the settings JSON and what a page says when the channel in its address is gone. The app, its middleware and the real database methods run, on SQLite.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_rules_pages_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import types
from dataclasses import replace
from html import unescape
from unittest import mock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from cogs.utils import lookup  # noqa: E402
from cogs.utils.rules import SETTINGS  # noqa: E402
from web import auth, core, dashboard  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402

FAILS = []
GID = 1
JSON = {"Accept": "application/json"}


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def member(uid: int, manage: bool, name: str):
    avatar = types.SimpleNamespace(
        with_size=lambda size: types.SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png")
    )
    return types.SimpleNamespace(
        id=uid,
        name=name,
        display_name=name.title(),
        bot=False,
        roles=[],
        display_avatar=avatar,
        guild_permissions=types.SimpleNamespace(manage_guild=manage),
        is_timed_out=lambda: False,
    )


class Channel:
    def __init__(self, cid, name, kind, position, category=None, children=None):
        self.id, self.name, self.type, self.position, self.category = cid, name, kind, position, category
        if children is not None:
            self.channels = children

    def permissions_for(self, who):
        return discord.Permissions(view_channel=True)


class Role:
    def __init__(self, rid, name, position, default=False):
        self.id, self.name, self.position, self._default = rid, name, position, default

    def is_default(self):
        return self._default


class Guild:
    def __init__(self):
        self.id, self.name, self.icon, self.chunked = GID, "Rules Server", None, True
        self.general = Channel(101, "general", discord.ChannelType.text, 0)
        self.bot_cmds = Channel(102, "bot-commands", discord.ChannelType.text, 1)
        self.memes = Channel(103, "memes", discord.ChannelType.text, 0)
        self.fun = Channel(200, "Fun", discord.ChannelType.category, 2, children=[self.memes])
        self.memes.category = self.fun
        self.channels = [self.general, self.bot_cmds, self.fun, self.memes]
        self.roles = [Role(GID, "@everyone", 0, default=True), Role(301, "Bots", 1), Role(302, "Mods", 2)]
        self._members = {42: member(42, True, "boss"), 43: member(43, False, "pleb"), 44: member(44, False, "spammer")}
        self.members = list(self._members.values())
        for item in (*self.channels, *self.members):
            item.guild = self

    def get_member(self, uid):
        return self._members.get(uid)

    async def fetch_member(self, uid):
        raise discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")

    def get_member_named(self, name):
        return next((m for m in self.members if m.name == name), None)

    def get_channel(self, cid):
        return next((c for c in self.channels if c.id == cid), None)

    get_channel_or_thread = get_channel

    def get_role(self, rid):
        return next((r for r in self.roles if r.id == rid), None)

    def by_category(self):
        return [(None, [self.general, self.bot_cmds]), (self.fun, [self.memes])]


def calm():
    core.USER_WRITE_LIMIT.hits.clear()
    core.GUILD_WRITE_LIMIT.hits.clear()
    dashboard.REQUESTS.hits.clear()


async def main() -> None:
    db, conn = make_db()
    sessions = {}
    db.web_session_user = mock.AsyncMock(side_effect=lambda th: sessions.get(th))
    db.web_servers = lambda uid: []
    guild = Guild()
    bot = types.SimpleNamespace(
        db=db,
        guilds=[guild],
        blacklisted=set(),
        application_id=123456,
        user=types.SimpleNamespace(id=123456),
        get_guild=lambda gid: guild if gid == GID else None,
        get_user=lambda _: None,
        get_cog=lambda _: None,
        tree=types.SimpleNamespace(walk_commands=lambda: [], get_commands=lambda **_: []),
    )
    app = wc_web.create_app(bot)

    def login_as(uid: int):
        user = {
            "id": str(uid),
            "username": f"u{uid}",
            "name": f"U{uid}",
            "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
        }
        sid = auth.new_session_id()
        sessions[auth.session_hash(sid)] = uid
        return {**user, "sid": sid}, {"Cookie": f"{auth.SESSION_COOKIE}={auth.sign_session(user, sid)}"}

    boss, boss_h = login_as(42)
    pleb, pleb_h = login_as(43)
    token = auth.csrf_token(boss)
    bools = lambda page: [
        s.name
        for s in __import__("cogs.utils.rules", fromlist=["SETTINGS"]).SETTINGS
        if s.kind == "bool" and s.group in __import__("web.rules_pages", fromlist=["PAGES"]).PAGES[page][1]
    ]

    async def rules():
        return await db.get_rules(GID)

    async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:

        async def post(path, data, headers=boss_h, as_json=True, csrf=True):
            calm()
            body = [("csrf", token)] if csrf else []
            body += list(data.items()) if isinstance(data, dict) else list(data)
            return await client.post(
                path, data=body, headers={**headers, **(JSON if as_json else {})}, allow_redirects=False
            )

        # The script policy, the script file and the sidebar.
        page = await client.get("/dashboard/1/rules/counted", headers=boss_h)
        html = await page.text()
        csp = page.headers.get("Content-Security-Policy", "")
        scripts = re.findall(r"<script\b[^>]*>", html)
        check(
            page.status == 200 and "script-src 'self'" in csp and "script-src 'none'" not in csp,
            "a dashboard page may run the site's own script",
        )
        check(
            len(scripts) == 1
            and re.fullmatch(r'<script src="/static/js/dashboard\.js\?v=[0-9a-f]{10}" defer>', scripts[0]) is not None,
            f"exactly one script tag, the site's own file ({scripts})",
        )
        check(not re.search(r"\son[a-z]+\s*=", html, re.I), "no inline event handlers")
        check(
            'href="/dashboard/1/rules/counted" aria-current="page"' in html and 'id="side-toggle"' in html,
            "the sidebar marks the page and has the phone drawer",
        )
        home = await client.get("/")
        check(
            "script-src 'none'" in home.headers.get("Content-Security-Policy", ""),
            "public pages keep script-src 'none'",
        )
        missing = await client.get("/dashboard/1/nowhere", headers=boss_h)
        check(
            missing.status == 404 and "script-src 'none'" in missing.headers.get("Content-Security-Policy", ""),
            "dashboard error pages keep script-src 'none'",
        )
        script = await client.get("/static/js/dashboard.js")
        check(
            script.status == 200
            and script.headers.get("Content-Type", "").startswith("text/javascript")
            and script.headers.get("X-Content-Type-Options") == "nosniff",
            f"the script is served as JavaScript ({script.headers.get('Content-Type')})",
        )
        # Most dashboard forms hold an input named "action" (or could hold "method"), which hides the form's own property of that name, so the script must read attributes.
        source = await script.text()
        check(
            not re.search(r"\bform\.(action|method)\b", source),
            "the script never reads form.action or form.method, which a field of that name hides",
        )
        check(
            source.index("await swap(reply.location)") < source.index("setBusy(form, false)"),
            "the script keeps the form busy until the in-place swap finishes",
        )
        expired = source.find("if (reply.csrf) {")
        check(
            0
            <= expired
            < source.find(
                """for (const input of document.querySelectorAll('input[name="csrf"]')) input.value = reply.csrf;"""
            )
            < source.find("else if (reply.navigate && reply.location)"),
            "a form refused for its old token gets the new one in place, before the script would leave the page",
        )
        switch_back = source[
            source.index("function syncPeopleSwitch") : source.index('document.addEventListener("change"')
        ]
        check(
            "box.checked = box.defaultChecked" in switch_back
            and source.count("delete part.dataset.peopleSwitched") == 2,
            "a keyword's People choice switched back to the saved one gets its saved ticks back, and Discard forgets the switch",
        )
        check(
            'name="people_fresh"' in switch_back and "marker.remove()" in source,
            "a switch tells the server its ticks were made after it, and going back or Discard takes that away",
        )
        submit = source[
            source.index('document.addEventListener("submit"') : source.index('document.addEventListener("input"')
        ]
        check(
            "dirtyForms().some((other) => other !== form)" in submit
            and "askFirst(" in submit
            and "if (form === except) continue;" in source,
            "sending one form while another has unsaved changes asks first, since the save redraws the page",
        )

        # Manage Server and the CSRF token.
        check(
            (await client.get("/dashboard/1/rules/counted", headers=pleb_h)).status == 403,
            "a member without Manage Server can't open a rules page",
        )
        refused = await post("/dashboard/1/rules/counted", {"track_words": "1"}, headers=pleb_h)
        body = await refused.json()
        check(
            refused.status == 403 and body["ok"] is False and "Manage Server" in body["message"],
            "a member without Manage Server gets a JSON refusal",
        )
        check(
            (await client.get("/dashboard/1/api/settings", headers=pleb_h)).status == 403,
            "the settings JSON is for managers only",
        )
        expired = await post("/dashboard/1/rules/counted", {}, csrf=False)
        body = await expired.json()
        check(
            body["ok"] is False and "expired" in body["message"] and (await rules()).settings.track_words,
            "no CSRF token, no change, and the script is told why",
        )
        # A channel form sent from a page drawn in the other mode changes no list, and says so.
        for page_list, change, add in (
            ("ignored", db.switch_to_specific_mode, db.add_watched_channels),
            ("tracked", db.enable_whole_server, db.add_ignored_channels),
        ):
            await db.disable_server_tracking(GID)
            await change(GID)
            await add(GID, [101])
            lists = await db.get_guild_tracking_config(GID)
            # The channel to remove is on the other list by now, so a form that is taken for that one would change it.
            for action, channel in (("add_channels", "102"), ("remove_channel", "101")):
                answer = await post(
                    "/dashboard/1/settings", {"action": action, "list": page_list, "channel": channel}, as_json=False
                )
                there, now = answer.headers.get("Location", ""), await db.get_guild_tracking_config(GID)
                check(
                    "msg=mode_changed" in there and now == lists,
                    f"{action} on the {page_list} list, after the mode was changed, saves nothing and says so ({there}: {now})",
                )
        shown_list = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        check(
            shown_list.count('name="list" value="ignored"') >= 2 and 'name="list" value="tracked"' not in shown_list,
            "the page's channel forms say which list they show",
        )
        await db.disable_server_tracking(GID)
        header_token = await client.post(
            "/dashboard/1/rules/counted",
            data=[(n, "1") for n in bools("counted")] + [("min_word_length", "1")],
            headers={**boss_h, **JSON, "X-CSRF-Token": token},
        )
        check((await header_token.json())["ok"] is True, "the token in X-CSRF-Token is accepted")

        # What's counted: a switch off, the rest on.
        on = [(name, "1") for name in bools("counted") if name != "track_words"]
        saved = await post("/dashboard/1/rules/counted", on + [("min_word_length", "3")])
        body = await saved.json()
        settings = (await rules()).settings
        check(
            body
            == {
                "ok": True,
                "message": "Settings saved.",
                "errors": {},
                "location": "/dashboard/1/rules/counted",
                "navigate": False,
            },
            f"a save answers JSON with where to redraw ({body})",
        )
        check(
            not settings.track_words and settings.track_messages and settings.min_word_length == 3,
            "the unticked switch is off and the rest saved",
        )
        bad = await post("/dashboard/1/rules/counted", on + [("min_word_length", "99")])
        body = await bad.json()
        check(
            bad.status == 422
            and set(body["errors"]) == {"min_word_length"}
            and "between 1 and 20" in body["errors"]["min_word_length"],
            "a bad number comes back by its field",
        )
        check((await rules()).settings.min_word_length == 3, "and nothing was saved")
        plain = await post("/dashboard/1/rules/counted", on + [("min_word_length", "99")], as_json=False)
        text = await plain.text()
        check(
            plain.status == 400 and "between 1 and 20" in text and 'value="99"' in text and "aria-invalid" in text,
            "without the script the page comes back with the problem and what was typed",
        )
        plain = await post("/dashboard/1/rules/counted", on + [("min_word_length", "2")], as_json=False)
        check(
            plain.status == 302 and plain.headers["Location"] == "/dashboard/1/rules/counted?msg=counting_saved",
            "without the script a save redirects with its message",
        )

        # Who & where: roles and members.
        who = [(name, "1") for name in bools("who")] + [("ignore_prefixes", "! ?")]
        wrong = await post("/dashboard/1/rules/who", who + [("ignored_role", "999"), ("add_users", "nobody")])
        body = await wrong.json()
        check(
            set(body["errors"]) == {"ignored_role", "add_users"},
            f"an unknown role and an unknown member are both named ({body['errors']})",
        )
        bad_id_html = await post(
            "/dashboard/1/rules/who",
            who + [("ignored_user", "not-an-id"), ("ignored_user", "43"), ("add_users", "nobody")],
            as_json=False,
        )
        check(
            bad_id_html.status == 400 and "Couldn&#39;t find nobody" in await bad_id_html.text(),
            "non-numeric ignored_user values on a no-script error re-render return 400 cleanly without crashing",
        )
        for typed_id in ("1234567890123456²", "99999999999999999999", "<@1234567890123456²>"):
            odd = await post("/dashboard/1/rules/who", who + [("add_users", typed_id)])
            check(
                odd.status == 422 and "add_users" in (await odd.json())["errors"],
                f"a typed member {typed_id!r} that isn't an ID that fits the database is named as not found, not a server error",
            )
        odd_lookup = await client.get("/dashboard/1/count?member=1234567890123456%C2%B2", headers=boss_h)
        check(
            odd_lookup.status == 200 and "find that member" in await odd_lookup.text(),
            "the count lookup explains a member typed with a superscript digit instead of failing",
        )
        fine = await post(
            "/dashboard/1/rules/who", who + [("ignored_role", "301"), ("add_users", "spammer, 123456789012345678")]
        )
        settings = (await rules()).settings
        check(
            (await fine.json())["ok"]
            and settings.ignored_roles == {301}
            and settings.ignored_users == {44, 123456789012345678}
            and settings.ignore_prefixes == "! ?",
            "roles, members by name and by ID, and prefixes save",
        )
        page = await (await client.get("/dashboard/1/rules/who", headers=boss_h)).text()
        check(
            'name="ignored_user" value="44" checked' in page and "Spammer" in page,
            "ignored members are listed by name, ticked",
        )
        check("like <code>! ? .</code>)" in page, "help written for Discord shows its `code` as code on the web")
        kept = await post(
            "/dashboard/1/rules/who", who + [("ignored_role", "301"), ("ignored_user", "123456789012345678")]
        )
        check(
            (await kept.json())["ok"] and (await rules()).settings.ignored_users == {123456789012345678},
            "unticking a member stops ignoring them",
        )
        too_many = await post(
            "/dashboard/1/rules/who", who + [("add_users", ", ".join(str(10**17 + n) for n in range(26)))]
        )
        check(
            "at most 25" in (await too_many.json())["errors"].get("add_users", ""), "at most 25 members, as in Discord"
        )

        # Replies & display: a time zone and command channels.
        display = [
            ("default_timeframe", "7d"),
            ("utc_offset", "330"),
            ("private_replies", "1"),
            ("contribute_global", "1"),
        ]
        bad_channel = await post("/dashboard/1/rules/display", display + [("command_channel", "555")])
        check("command_channel" in (await bad_channel.json())["errors"], "a channel from elsewhere is refused")
        good = await post("/dashboard/1/rules/display", display + [("command_channel", "102")])
        settings = (await rules()).settings
        check(
            (await good.json())["ok"]
            and settings.utc_offset == 330
            and settings.command_channels == {102}
            and settings.default_timeframe == "7d"
            and settings.private_replies
            and not settings.include_left,
            "time zone, command channel and switches save",
        )
        page = await (await client.get("/dashboard/1/rules/display", headers=boss_h)).text()
        check('<option value="330" selected>UTC+5:30</option>' in page, "the time zone shows as UTC+5:30")

        # The keyword rule builder.
        added = await post("/dashboard/1/keywords", {"action": "add", "keywords": "bruh, gg"})
        body = await added.json()
        check(
            body["ok"] and body["location"] == "/dashboard/1/keywords?keyword=bruh#rule",
            f"adding keywords opens the first one's rule ({body['location']})",
        )
        plain = await post("/dashboard/1/keywords", {"action": "add", "keywords": "gg & co"}, as_json=False)
        check(
            plain.status == 302
            and plain.headers["Location"] == "/dashboard/1/keywords?keyword=gg%20%26%20co&msg=keywords_added",
            f"without the script the page opens at its top, where the message is, not at the rule below it ({plain.headers.get('Location')})",
        )
        await post("/dashboard/1/keywords", {"action": "remove", "keyword": "gg & co"})
        again = await post("/dashboard/1/keywords", {"action": "add", "keywords": "BRUH"})
        body = await again.json()
        check(
            body["ok"] is False and "already" in body["message"],
            f"a keyword already tracked in any case isn't added twice ({body['message']})",
        )
        too_long = await (
            await post("/dashboard/1/keywords", {"action": "add", "keywords": "bruh, " + "x" * 256})
        ).json()
        check(
            too_long["ok"] is False and "255 characters" in too_long["message"],
            f"one that is too long isn't called already tracked ({too_long['message']})",
        )
        with mock.patch("cogs.utils.database.KEYWORDS_PER_SERVER", len(await db.get_keywords(1)) + 1):
            some = await (await post("/dashboard/1/keywords", {"action": "add", "keywords": "fits, doesn't"})).json()
            full = await (await post("/dashboard/1/keywords", {"action": "add", "keywords": "doesn't"})).json()
        check(
            some["ok"] and "without" in some["message"] and not full["ok"] and "500 keywords" in full["message"],
            f"a list with no room says so ({some['message']}, {full['message']})",
        )
        await post("/dashboard/1/keywords", {"action": "remove", "keyword": "fits"})
        page = await (await client.get("/dashboard/1/keywords", headers=boss_h)).text()
        check("A server can have up to 500." in page, "the form says how many keywords there is room for")
        page = await (await client.get("/dashboard/1/keywords?keyword=bruh", headers=boss_h)).text()
        check(
            'id="rule"' in page and 'value="word" checked' in page and "data-show-when" in page,
            "the rule builder shows the keyword's rule",
        )
        base = {
            "action": "rule",
            "keyword": "bruh",
            "match_mode": "word",
            "channel_mode": "only",
            "people_mode": "everyone",
            "alert_mode": "milestone",
            "alert_step": "50",
            "alert_cooldown": "60",
            "alert_reaction": "",
            "alert_channel": "",
        }
        nothing = await post("/dashboard/1/keywords", base)
        body = await nothing.json()
        check(
            nothing.status == 422
            and "at least one channel" in body["message"]
            and (await rules()).keyword("bruh").channel_mode == "server",
            "Only with no channels is refused and nothing changes",
        )
        bad_step = await post("/dashboard/1/keywords", {**base, "alert_step": "0"})
        check("alert_step" in (await bad_step.json())["errors"], "a milestone of 0 is refused by its field")
        rule_ok = await post(
            "/dashboard/1/keywords",
            list({**base, "case_sensitive": "1", "alert_channel": "101"}.items())
            + [("channel", "200"), ("channel", "101")],
        )
        bruh = (await rules()).keyword("bruh")
        check(
            (await rule_ok.json())["location"] == "/dashboard/1/keywords?keyword=bruh#rule"
            and bruh.channel_mode == "only"
            and bruh.channels == {200, 101}
            and bruh.case_sensitive
            and bruh.alert_mode == "milestone"
            and bruh.alert_step == 50
            and bruh.alert_channel_id == 101,
            "a rule with a category and a channel saves",
        )
        page = await (await client.get("/dashboard/1/keywords", headers=boss_h)).text()
        check("only 2 channel(s)" in page and "milestone every 50" in page, "the list shows each rule's badges")
        people = await post(
            "/dashboard/1/keywords",
            list({**base, "channel_mode": "server", "people_mode": "only", "add_users": "pleb"}.items())
            + [("role", "302")],
        )
        bruh = (await rules()).keyword("bruh")
        check(
            (await people.json())["ok"] and bruh.people_mode == "only" and bruh.roles == {302} and bruh.users == {43},
            "people picked by role and by name save",
        )
        # Switching from ignore to only on the dashboard drops carried-over excluded members (both JSON and no-script HTML), and switching to everyone clears them.
        ignored = await post(
            "/dashboard/1/keywords", {**base, "channel_mode": "server", "people_mode": "ignore", "add_users": "pleb"}
        )
        bruh = (await rules()).keyword("bruh")
        check(
            (await ignored.json())["ok"] and bruh.people_mode == "ignore" and bruh.users == {43} and not bruh.roles,
            "switching only to ignore with a new member clears carried-over roles and members",
        )
        page = await (await client.get("/dashboard/1/keywords?keyword=bruh", headers=boss_h)).text()
        check(
            'data-saved-people-mode="ignore"' in page and "data-people-cleared" in page,
            "the keyword editor marks the saved people mode and its clear notice",
        )
        carry = await post(
            "/dashboard/1/keywords", {**base, "channel_mode": "server", "people_mode": "only", "user": "43"}
        )
        carry_body = await carry.json()
        bruh = (await rules()).keyword("bruh")
        check(
            carry.status == 422
            and "add_users" in carry_body["errors"]
            and bruh.people_mode == "ignore"
            and bruh.users == {43},
            "switching ignore to only with only the carried-over excluded member is refused",
        )
        noscript_carry = await post(
            "/dashboard/1/keywords",
            {**base, "channel_mode": "server", "people_mode": "only", "user": "43"},
            as_json=False,
        )
        noscript_html = await noscript_carry.text()
        check(
            noscript_carry.status == 400 and 'name="user" value="43"' not in noscript_html,
            "and the no-script error page drops the carried-over excluded member checkbox",
        )
        switched = await post(
            "/dashboard/1/keywords",
            {**base, "channel_mode": "server", "people_mode": "only", "user": "43", "add_users": "boss"},
        )
        bruh = (await rules()).keyword("bruh")
        check(
            (await switched.json())["ok"] and bruh.people_mode == "only" and bruh.users == {42},
            "switching ignore to only with a new member drops the old excluded member and saves only the new one",
        )
        to_ignore = await post(
            "/dashboard/1/keywords", {**base, "channel_mode": "server", "people_mode": "ignore", "add_users": "pleb"}
        )
        check((await to_ignore.json())["ok"], "back to ignore for the everyone test")
        # After the script's switch every tick was made after it (it cleared them all and sends people_fresh), so a role the keyword left out can become the one it counts.
        await post(
            "/dashboard/1/keywords",
            list({**base, "channel_mode": "server", "people_mode": "ignore", "user": "43"}.items()) + [("role", "301")],
        )
        flipped = await post(
            "/dashboard/1/keywords",
            list({**base, "channel_mode": "server", "people_mode": "only", "people_fresh": "1"}.items())
            + [("role", "301")],
        )
        bruh = (await rules()).keyword("bruh")
        check(
            (await flipped.json())["ok"] and bruh.people_mode == "only" and bruh.roles == {301} and not bruh.users,
            f"after the script's switch a role ticked again is saved ({bruh.people_mode}, {set(bruh.roles)})",
        )
        noscript_switch = await post(
            "/dashboard/1/keywords", {**base, "channel_mode": "server", "people_mode": "ignore"}, as_json=False
        )
        check(
            noscript_switch.status == 400 and 'name="people_fresh"' in await noscript_switch.text(),
            "a no-script switch that comes back with a problem marks its ticks as made after the switch, so the next save keeps them",
        )
        to_ignore = await post(
            "/dashboard/1/keywords", {**base, "channel_mode": "server", "people_mode": "ignore", "add_users": "pleb"}
        )
        check((await to_ignore.json())["ok"], "back to ignore again for the everyone test")
        cleared = await post(
            "/dashboard/1/keywords", {**base, "channel_mode": "server", "people_mode": "everyone", "user": "43"}
        )
        bruh = (await rules()).keyword("bruh")
        check(
            (await cleared.json())["ok"] and bruh.people_mode == "everyone" and not bruh.users and not bruh.roles,
            "switching ignore to everyone clears the member list even if the hidden checkbox stayed ticked",
        )

        # A page left open while someone else changes the same rule or settings: only what was changed on it is saved.
        def opened_with(html: str) -> dict:
            found = re.search(r'name="seen" value="([^"]*)"', html)
            return {"seen": unescape(found.group(1))} if found else {}

        async def keyword_page_now() -> dict:
            return opened_with(await (await client.get("/dashboard/1/keywords?keyword=bruh", headers=boss_h)).text())

        plain_rule = {**base, "channel_mode": "server", "alert_mode": "off", "alert_step": "100"}
        await post("/dashboard/1/keywords", plain_rule)
        seen = await keyword_page_now()
        opened = (await rules()).keyword("bruh")
        await db.save_keyword_rule(GID, replace(opened, alert_step=7, match_mode="contains"), base=opened)
        late = await post("/dashboard/1/keywords", {**plain_rule, **seen, "alert_reaction": "🎉"})
        bruh = (await rules()).keyword("bruh")
        check(
            (await late.json())["ok"]
            and (bruh.alert_reaction, bruh.alert_step, bruh.match_mode) == ("🎉", 7, "contains"),
            f"a rule saved from a page opened earlier keeps what was changed meanwhile ({bruh.alert_reaction}, {bruh.alert_step}, {bruh.match_mode})",
        )
        for typed, status, kept in (("❤", 200, "❤️"), ("not an emoji", 422, "❤️"), ("🎉" * 40, 422, "❤️")):
            sent = await post("/dashboard/1/keywords", {**plain_rule, "alert_reaction": typed})
            found = (await rules()).keyword("bruh").alert_reaction
            check(
                (sent.status, found) == (status, kept),
                f"the reaction {typed[:12]!r} sent from the page: {sent.status}, {found!r} is kept",
            )
        await post("/dashboard/1/keywords", {**plain_rule, "people_mode": "ignore", "add_users": "pleb"})
        seen = await keyword_page_now()
        await db.save_keyword_rule(GID, replace(opened, people_mode="everyone"))
        await db.save_keyword_rule(GID, replace(opened, people_mode="only", users=frozenset({42})))
        adds = {**plain_rule, **seen, "people_mode": "ignore", "user": "43", "add_users": "spammer"}
        clash = await post("/dashboard/1/keywords", adds)
        bruh = (await rules()).keyword("bruh")
        check(
            clash.status == 422
            and "somewhere else" in (await clash.json())["message"]
            and (bruh.people_mode, bruh.users) == ("only", {42}),
            f"a list picked under a mode someone else has changed is refused ({clash.status}, {bruh.people_mode}, {set(bruh.users)})",
        )
        again = await post("/dashboard/1/keywords", adds, as_json=False)
        check(
            again.status == 400 and opened_with(await again.text()) == seen,
            "and the page that comes back without the script still knows what it was opened with",
        )
        broken = {**plain_rule, "alert_step": "9"}
        for text in ("", "nonsense", "[]", '{"users": ["x"]}', '{"alert_step": true}', '{"nope": 1}', "[" * 9000):
            answer = await post("/dashboard/1/keywords", {**broken, "seen": text})
            check(
                answer.status == 200 and (await rules()).keyword("bruh").alert_step == 9,
                f"a page that sends no usable record of how it was opened saves what it shows ({text[:20]!r}, {answer.status})",
            )
            await db.save_keyword_rule(GID, replace((await rules()).keyword("bruh"), alert_step=100))

        async def form_of(path: str) -> list:
            """The settings page as a browser would send it back unchanged."""
            html = await (await client.get(path, headers=boss_h)).text()
            settings = (await rules()).settings
            names = [s for s in SETTINGS if f'name="{s.name}"' in html]
            sent = [(s.name, "1") for s in names if s.kind == "bool" and getattr(settings, s.name)]
            sent += [(s.name, str(getattr(settings, s.name))) for s in names if s.kind != "bool"]
            return sent + list(opened_with(html).items())

        await db.save_settings(GID, {"count_bots": False}, ignored_users=[43], ignored_roles=[])
        sent = await form_of("/dashboard/1/rules/who")
        await db.save_settings(GID, {"count_bots": True}, ignored_users=[43, 44])
        late = await post(
            "/dashboard/1/rules/who", [*sent, ("ignored_user", "43"), ("ignored_role", "301"), ("add_users", "boss")]
        )
        settings = (await rules()).settings
        check(
            (await late.json())["ok"]
            and settings.count_bots
            and settings.ignored_users == {42, 43, 44}
            and settings.ignored_roles == {301},
            f"a settings page saves only what was changed on it, over what is saved now ({settings.count_bots}, {sorted(settings.ignored_users)}, {sorted(settings.ignored_roles)})",
        )
        await db.save_settings(GID, {"count_bots": False}, ignored_users=[], ignored_roles=[])

        # @everyone has the server's own ID and is on every member.
        page = await (await client.get("/dashboard/1/rules/who", headers=boss_h)).text()
        everyone = await post("/dashboard/1/rules/who", [*sent, ("ignored_role", str(GID))])
        check(
            "@everyone" not in page
            and "@everyone" in (await everyone.json())["message"]
            and not (await rules()).settings.ignored_roles,
            f"@everyone isn't offered as an ignored role, and a form that names it is refused ({await everyone.json()})",
        )
        await db._write(
            [("INSERT INTO count_ignored_roles (guild_id, role_id) VALUES (?, ?)", [(GID, GID)])], kept_guild=GID
        )
        page = await (await client.get("/dashboard/1/rules/who", headers=boss_h)).text()
        check(
            f'name="ignored_role" value="{GID}" checked' in page and "@everyone" in page and "@@" not in page,
            "one that an older version saved is shown, ticked",
        )
        await post("/dashboard/1/rules/who", await form_of("/dashboard/1/rules/who"))
        check(not (await rules()).settings.ignored_roles, "and unticking it takes it off")

        gone = await post("/dashboard/1/keywords", {**base, "keyword": "nope"})
        check("isn't tracked" in (await gone.json())["message"], "a keyword removed meanwhile is reported")
        removed = await post("/dashboard/1/keywords", {"action": "remove", "keyword": "gg"})
        check((await removed.json())["ok"] and (await rules()).keyword("gg") is None, "a keyword can be removed")

        # Quick setups.
        page = await (await client.get("/dashboard/1/presets", headers=boss_h)).text()
        check(
            "What changes" in page and "Messages" in page and "1 keyword(s) will be counted in every channel" in page,
            "a quick setup previews what it changes",
        )
        applied = await post("/dashboard/1/presets", {"preset": "keywords_only"})
        current = await rules()
        check(
            (await applied.json())["ok"]
            and not current.settings.track_messages
            and current.keyword("bruh").channel_mode == "everywhere",
            "the keyword tracker applies",
        )
        page = await (await client.get("/dashboard/1/presets", headers=boss_h)).text()
        check("already set up this way" in page, "the applied setup says so")

        # The existing actions answer the script in JSON too.
        listed = await post("/dashboard/1/settings", {"action": "keywords", "keywords": "bruh, wow"})
        body = await listed.json()
        check(
            body["ok"] and body["message"] == "Keyword list saved." and body["location"] == "/dashboard/1/settings",
            "the old keyword list form answers JSON",
        )
        check((await rules()).keyword("bruh").channel_mode == "everywhere", "and keeps the rule of a keyword it keeps")
        listed = await post("/dashboard/1/settings", {"action": "keywords", "keywords": f"bruh, wow, {'x' * 256}"})
        message = (await listed.json())["message"]
        check("over 255 characters" in message, f"and says when it left out a keyword that is too long ({message})")
        # Two people with the form open: what the second one changed is worked out from the list they were shown.
        page = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        opened = re.search(r'name="seen" value="([^"]*)"', page)
        opened = unescape(opened[1]) if opened else ""
        check(opened == "bruh, wow", f"the form carries the list it was opened with ({opened!r})")
        await bot.db.add_keywords(1, ["theirs"])
        await bot.db.remove_keywords(1, ["wow"])
        merged = await post(
            "/dashboard/1/settings", {"action": "keywords", "keywords": "bruh, wow, mine", "seen": opened}
        )
        now, message = await bot.db.get_keywords(1), (await merged.json())["message"]
        check(now == ["bruh", "mine", "theirs"], f"somebody else's changes to the keyword list stay ({now})")
        check("somebody else" in message, f"and the person is told ({message})")
        await bot.db.replace_keywords(1, ["bruh", "wow"])
        unconfirmed = await post("/dashboard/1/settings", {"action": "reanalyze_all"})
        check((await unconfirmed.json())["ok"] is False, "a reset without its box ticked is refused in JSON")
        page = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        check('id="resets"' in page and "Tracking mode" in page, "the tracking page and its resets are still there")

        # The one-time update note: shown on the settings page while the server has it, hidden by a manager for /settings too.
        check("WordCounter has changed a lot" not in page, "no update note for a server that doesn't have one")
        await db._write(
            [("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, ?)", [(GID, "update_notice", "1")])],
            kept_guild=GID,
        )
        page = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        check(
            "WordCounter has changed a lot" in page
            and 'href="#resets"' in page
            and "/analyze_chat whole_server" in page,
            "the update note shows, pointing to the re-analysis",
        )
        refused = await post("/dashboard/1/settings", {"action": "dismiss_update_notice"}, headers=pleb_h)
        check(
            refused.status == 403 and (await rules()).settings.update_notice,
            "a member without Manage Server can't hide it",
        )
        hidden = await post("/dashboard/1/settings", {"action": "dismiss_update_notice"})
        body = await hidden.json()
        check(
            body["ok"] and "won't show again" in body["message"] and not (await rules()).settings.update_notice,
            "a manager hides it, in JSON",
        )
        check((await rules()).settings.utc_offset == 330, "hiding it keeps the other settings")
        page = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        check("WordCounter has changed a lot" not in page, "and it stays hidden")
        # Re-analyze everyone from the website, then a whole-server /analyze_chat that starts after it and finishes: the note hides itself.
        await db._write(
            [("INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, ?)", [(GID, "update_notice", "1")])],
            kept_guild=GID,
        )
        await asyncio.sleep(0.01)
        ready = await post("/dashboard/1/settings", {"action": "reanalyze_all", "confirm": "yes"})
        noted = (await rules()).settings
        check(
            (await ready.json())["ok"] and noted.update_notice and noted.update_notice_reset > 0,
            "Re-analyze everyone on the website notes the reset and keeps the note",
        )
        page = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        check(
            "WordCounter has changed a lot" in page and "this note hides itself" in page,
            "which still shows, saying the re-analysis will hide it",
        )
        await db.start_analysis_run(GID, "server", 0, None, None, [])
        await db.finish_analysis_run(GID, {}, [], reanalysis_since=(await db.get_analysis_run(GID))["started_at"])
        page = await (await client.get("/dashboard/1/settings", headers=boss_h)).text()
        check(
            "WordCounter has changed a lot" not in page and not (await rules()).settings.update_notice,
            "and once the whole-server run finishes the website no longer shows it",
        )

        # The settings JSON and the count lookup.
        data = await (await client.get("/dashboard/1/api/settings", headers=boss_h)).json()
        check(
            data["settings"]["utc_offset"] == 330
            and data["lists"]["command_channels"] == ["102"]
            and any(k["keyword"] == "bruh" and k["channel_mode"] == "everywhere" for k in data["keywords"]),
            "the settings JSON holds what was saved",
        )
        page = await client.get("/dashboard/1/count?what=kw:bruh&view=members&timeframe=all", headers=boss_h)
        text = await page.text()
        check(
            page.status == 200 and "Count lookup" in text and "“bruh”" in text and "the whole server" in text,
            "the count lookup answers",
        )
        page = await (await client.get("/dashboard/1/count?what=kw:bruh&scope=global", headers=boss_h)).text()
        check(
            "Fewer than 5 servers that share their numbers have counted this keyword" in page,
            "a global keyword lookup keeps its five-server privacy floor",
        )
        for other in range(301, 308):
            conn.execute(
                "INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 1, 'bruh', 180)", (other,)
            )
        lookup.forget_global()
        page = await (await client.get("/dashboard/1/count?what=kw:bruh&scope=global", headers=boss_h)).text()
        check(
            '<span class="display">about 1,000</span> times' in page and "Rounded, because" in page,
            "and with a few more it is shown rounded",
        )
        page = await (await client.get("/dashboard/1/count?member=ghost", headers=boss_h)).text()
        check("find that member" in page, "an unknown member is explained")
        conn.execute("INSERT INTO keyword_user (guild_id, user_id, keyword, count) VALUES (?, 987, 'bruh', 5)", (GID,))
        for include_left in (True, False):
            await db.save_settings(GID, {"include_left": include_left})
            page = await client.get("/dashboard/1/count?what=kw:bruh&view=members&timeframe=all", headers=boss_h)
            text = unescape(await page.text())
            check(
                (lookup.LEFT_UNRANKED in text) != include_left,
                f"a ranking without the members who left says so, and only then ({include_left})",
            )

        # A channel in the address that can't be used is named as gone, and never passes for "every channel" without a word.
        gone_line = "isn't in this server any more"
        reset_form = re.compile(r'<section id="reset-(?:member|channel)".*?</section>', re.DOTALL)
        for picked, what in (("987654321", "deleted"), ("general", "malformed"), ("200", "category")):
            for path, name in (("members/43?channel=", "Every channel"), ("settings?reset_channel=", "Pick a channel")):
                page = await client.get(f"/dashboard/1/{path}{picked}", headers=boss_h)
                form = unescape(reset_form.search(await page.text()).group(0))
                check(
                    page.status == 200 and gone_line in form and name in form and 'name="channel"' not in form,
                    f"{path}: a {what} channel is said to be gone beside the form it was picked for, which is back at “{name}” ({page.status})",
                )
            page = await client.get(f"/dashboard/1/leaderboard?channel={picked}", headers=boss_h)
            text = await page.text()
            check(
                page.status == 200 and gone_line in text and " in the whole server</h2>" in text,
                f"the leaderboard of a {what} channel says it shows the whole server instead ({page.status})",
            )
        page = await (await client.get("/dashboard/1/members/43?channel=987654321", headers=boss_h)).text()
        check("Pleb" in page and "Manage this member" in page, "the member's whole page is still there")
        for picked in ("987654321", "general"):
            page = await (await client.get(f"/dashboard/1/count?channel={picked}", headers=boss_h)).text()
            check(
                "nothing was looked up" in page and "count-result" not in page,
                f"the count lookup in a channel that is gone ({picked}) says so and shows no whole-server number",
            )
        calm()
        for path in (
            "members/43",
            "members/43?channel=",
            "members/43?channel=101",
            "settings",
            "settings?reset_channel=101",
            "leaderboard",
            "leaderboard?channel=101",
            "count?channel=",
            "count?channel=101",
            "count?channel=200",
        ):
            page = await client.get(f"/dashboard/1/{path}", headers=boss_h)
            text = unescape(await page.text())
            check(page.status == 200 and gone_line not in text, f"{path} calls no channel gone ({page.status})")
        check(
            (await client.get("/dashboard/1/count", headers=pleb_h)).status == 403,
            "the count lookup is for managers only",
        )

    print(f"wc_web_rules_pages_check: {'FAILED ' + str(len(FAILS)) if FAILS else 'all checks passed'}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    asyncio.run(main())
