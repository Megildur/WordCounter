r"""Every form of the dashboard's swear jar page, sent as the browser sends it and as the dashboard's script does: the app, its middleware and the real database methods run, on SQLite, in a server that discord.py read itself.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_swearjar_forms_check.py
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from html import unescape
from html.parser import HTMLParser
from unittest import mock

import aiohttp
import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from hidden_channels import channel_payload, overwrite  # noqa: E402
from live_site import ME, guild_payload, live_bot, member_payload, role_payload, sign_in  # noqa: E402
from wc_sqlite_db import SqliteSession  # noqa: E402

import web as wc_web  # noqa: E402
from cogs.utils import discord_shims, mysql  # noqa: E402
from cogs.utils.jar import WordEdit  # noqa: E402
from web import core, dashboard  # noqa: E402

FAILS = []
GUILD, OWNER, MANAGER = 1, 1, 42
# WordCounter can post and ping everyone in OPEN, only post in QUIET, and only read LOCKED.
OPEN, QUIET, LOCKED, AREA = 101, 102, 103, 104
BOT_ROLE, MANAGER_ROLE, POTTY, CLEAN, STAFF, HIGH = 70, 71, 401, 402, 403, 404
JSON = {"Accept": "application/json"}
MAY = discord.Permissions
FINES = {
    "currency": "money",
    "unit": "0.25",
    "tokens_per_unit": "1",
    "token_name": "Jar Dime",
    "token_plural": "Jar Dimes",
    "tier1": "1",
    "tier2": "2",
    "tier3": "4",
}


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def server() -> dict:
    bot_may = MAY(view_channel=True, send_messages=True, manage_messages=True, manage_roles=True, mention_everyone=True)
    payload = guild_payload(
        GUILD,
        [member_payload(OWNER), member_payload(MANAGER, MANAGER_ROLE)],
        [
            role_payload(BOT_ROLE, bot_may.value) | {"position": 50, "name": "WordCounter"},
            role_payload(MANAGER_ROLE, MAY(manage_guild=True).value) | {"position": 40, "name": "Managers"},
            role_payload(POTTY) | {"position": 1, "name": "Potty"},
            role_payload(CLEAN) | {"position": 1, "name": "Clean"},
            role_payload(STAFF, MAY(ban_members=True).value) | {"position": 2, "name": "Staff"},
            role_payload(HIGH) | {"position": 60, "name": "High"},
        ],
    )
    payload["roles"][0]["permissions"] = str(MAY(view_channel=True, send_messages=True).value)
    next(member for member in payload["members"] if member["user"]["id"] == str(ME))["roles"] = [str(BOT_ROLE)]

    def without(**perms):
        return {"permission_overwrites": [overwrite(ME, deny=MAY(**perms).value, member=True)]}

    payload["channels"] += [
        channel_payload("text", QUIET, name="quiet", **without(mention_everyone=True)),
        channel_payload("text", LOCKED, name="locked", **without(send_messages=True)),
        channel_payload("category", AREA, name="Area"),
    ]
    return payload


class Forms(HTMLParser):
    """The forms on a page: for each, the values of its fields by name. A box or a choice counts only when it is ticked, and a button's action counts as a field."""

    def __init__(self, text: str):
        super().__init__()
        self.found, self.area = [], None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.found.append({})
        elif "name" in attrs and tag == "textarea":
            self.area = self.found[-1].setdefault(attrs["name"], [])
            self.area.append("")
        elif "name" in attrs and tag in ("input", "button"):
            if attrs.get("type") not in ("checkbox", "radio") or "checked" in attrs:
                self.found[-1].setdefault(attrs["name"], []).append(attrs.get("value", ""))

    def handle_data(self, data):
        if self.area is not None:
            self.area[-1] += data.removeprefix("\n")

    def handle_endtag(self, tag):
        if tag == "textarea":
            self.area = None


class Page:
    """The swear jar page of a server whose tables are empty, opened by a manager."""

    def __init__(self, client, bot):
        self.client, self.bot, self.db = client, bot, bot.db
        self.guild = bot.get_guild(GUILD)
        self.headers, self.token = sign_in(bot, MANAGER)
        self.cog = mock.MagicMock()
        bot.get_cog = lambda name: self.cog if name == "SwearJar" else None

    async def send(self, action: str, *, script: bool = True, query: str = "", page: str = "swearjar", **fields):
        """Sends a form. Returns (status, the script's JSON) or, without the script, (status, the address it leads to or the page)."""
        self.cog.reset_mock()
        data = [("csrf", self.token), ("action", action)]
        for name, value in fields.items():
            data += [(name, one) for one in (value if isinstance(value, (list, tuple)) else [value])]
        answer = await self.client.post(
            f"/dashboard/{GUILD}/{page}{query}",
            headers=self.headers | (JSON if script else {}),
            data=data,
            allow_redirects=False,
        )
        if script:
            return answer.status, await answer.json()
        return answer.status, answer.headers.get("Location") or unescape(await answer.text())

    async def read(self, query: str = "") -> str:
        answer = await self.client.get(f"/dashboard/{GUILD}/swearjar{query}", headers=self.headers)
        return unescape(await answer.text())

    async def opened(self, action: str, query: str = "") -> dict[str, list[str]]:
        """What the form with this action holds as the page is opened, by field, as a browser would send it back."""
        answer = await self.client.get(f"/dashboard/{GUILD}/swearjar{query}", headers=self.headers)
        forms = Forms(await answer.text()).found
        fields = next(form for form in forms if action in form.get("action", ()))
        return {name: values for name, values in fields.items() if name not in ("csrf", "action")}

    async def settings(self) -> dict:
        return await self.db.jar_settings(GUILD)

    async def words(self) -> dict:
        return {key: (tier, gone) for key, tier, gone in (await self.db.jar_bundle(GUILD))["overrides"]}

    @property
    def dropped(self) -> int:
        """How often the last form had the jar's state in memory dropped, which forgetting the server does too."""
        return self.cog.invalidate.call_count + self.cog.forget.call_count


@contextlib.contextmanager
def lost_answers():
    """MySQL carries every COMMIT out, and its answer never arrives."""
    commit = SqliteSession.commit

    async def cut_off(self):
        await commit(self)
        raise mysql.LostCommit(mysql.CR_SERVER_LOST, "Lost connection to MySQL server during query")

    # Each one is logged as the server error it is.
    logging.disable(logging.ERROR)
    try:
        with mock.patch.object(SqliteSession, "commit", cut_off):
            yield
    finally:
        logging.disable(logging.NOTSET)


# Each action that changes what the jar goes by in Discord, with a form that works.
CHANGES = {
    "jar_on": {},
    "mode": {"mode": "delete"},
    "fines": FINES | {"tier1": "3"},
    "language": {"lang": "pl", "state": "on"},
    "words_add": {"words": "pog, yeet*", "tier": "2"},
    "words_move": {"word": ["pog"], "tier": "1"},
    "words_drop": {"word": ["pog", "hell"]},
    "words_back": {"word": ["hell"]},
    "words_restore": {"confirm": "yes"},
    "rule_include": {"channel": [str(OPEN)]},
    "rule_exclude": {"channel": [str(QUIET), str(AREA)]},
    "rule_remove": {"channel": str(OPEN)},
    "age_toggle": {"state": "check"},
    "roles": {"potty_role_id": str(POTTY), "clean_role_id": str(CLEAN)},
    "jar_reset": {"confirm": "yes"},
    "jar_off": {},
}
# Forms that change nothing, by what is wrong with them.
REFUSED = (
    ("fines", FINES | {"unit": "0"}),
    ("fines", FINES | {"tier2": "1001"}),
    ("language", {"lang": "en", "state": "off"}),
    ("words_add", {"words": "pog", "tier": ""}),
    ("words_move", {"word": ["hell"]}),
    ("words_drop", {}),
    ("words_drop", {"word": ["not-on-the-list"]}),
    ("words_restore", {}),
    ("rule_include", {}),
    ("roles", {"potty_role_id": str(STAFF)}),
    ("roles", {"potty_role_id": str(POTTY), "clean_role_id": str(POTTY)}),
    ("goal_set", {"label": "", "amount": "5"}),
    ("goal_update", {}),
    ("goal_end", {}),
    ("jar_reset", {}),
    ("nothing_like_it", {}),
)


async def kept_state(page: Page) -> None:
    """The jar's state in memory is dropped by every change, also by one whose answer was lost, and by nothing else."""
    for lost in (False, True):
        for action, fields in CHANGES.items():
            with lost_answers() if lost else contextlib.nullcontext():
                status, said = await page.send(action, **fields)
            how = "a COMMIT whose answer is lost" if lost else "a save"
            check((status >= 500) if lost else (status == 200 and said["ok"]), f"{action}: {how} ({status}, {said})")
            check(page.dropped >= 1, f"{action}: {how} drops the jar's kept state ({page.dropped})")
        # A lost answer leaves the change in the tables, so what comes next starts from there either way.
        await page.db.jar_reset_words(GUILD)
        await page.db.jar_clear_channel_rules(GUILD)
        await page.db.jar_set_language(GUILD, "polish", False)
    await page.send("mode", mode="react")
    before = await page.db.jar_bundle(GUILD, include_goal=True)
    for action, fields in REFUSED:
        status, said = await page.send(action, **fields)
        check(status == 422 and not said["ok"], f"{action} with {fields} is refused ({status}, {said})")
        check(page.dropped == 0, f"{action} with {fields}: a refusal keeps the jar's state ({page.dropped})")
    check(await page.db.jar_bundle(GUILD, include_goal=True) == before, "and nothing of it was saved")


async def kept_channels(page: Page) -> None:
    """The jar also goes by the channels WordCounter tracks, so the settings page's forms for those drop its state in the same way."""
    changes = (
        ("mode", {"mode": "specific"}),
        ("add_channels", {"list": "tracked", "channel": [str(OPEN)]}),
        ("remove_channel", {"list": "tracked", "channel": str(OPEN)}),
        ("mode", {"mode": "whole"}),
        ("add_channels", {"list": "ignored", "channel": [str(OPEN)]}),
        ("remove_channel", {"list": "ignored", "channel": str(OPEN)}),
        ("tracking_off", {"confirm": "yes"}),
        ("reset_server", {"what": "jar", "confirm": "yes"}),
    )
    for lost in (False, True):
        await page.send("mode", page="settings", mode="whole")
        for action, fields in changes:
            with lost_answers() if lost else contextlib.nullcontext():
                status, said = await page.send(action, page="settings", **fields)
            how = "a COMMIT whose answer is lost" if lost else "a save"
            check((status >= 500) if lost else (status == 200 and said["ok"]), f"{action}: {how} ({status}, {said})")
            check(page.dropped >= 1, f"{action} {fields}: {how} drops the jar's kept state ({page.dropped})")
    await page.send("mode", page="settings", mode="whole")
    for action, fields in (
        ("add_channels", {"list": "tracked", "channel": [str(OPEN)]}),
        ("remove_channel", {"list": "tracked", "channel": str(OPEN)}),
        ("add_channels", {"list": "ignored"}),
        ("tracking_off", {}),
        ("reset_server", {"what": "jar"}),
        ("reset_channel", {}),
        ("keywords", {"keywords": "pog"}),
    ):
        status, said = await page.send(action, page="settings", **fields)
        check(status == (200 if action == "keywords" else 422), f"{action} with {fields} answers {status} ({said})")
        check(page.dropped == 0, f"{action} with {fields} keeps the jar's state ({page.dropped})")


async def adding_words(page: Page) -> None:
    """Typed words are all saved or none is, with what is wrong said next to the box and the text left in it, and the answer says what became of them."""
    for typed, named in (
        ("", "at least one"),
        (" ,\n, ", "at least one"),
        ("pog, 1337, yeet*", "1337"),
        ("pog\r\n" + "x" * 41, "x" * 40 + "…"),
        (", ".join(["ok", *(f"{number}x" for number in range(12))]), "9x and 2 more"),
        ("pog, " + "yeet, " * 400, "2,000"),
    ):
        what = f"words_add with {typed[:40]!r}"
        status, said = await page.send("words_add", words=typed, tier="2", tab="en")
        problem = said["errors"].get("words", "")
        check(status == 422 and named in problem, f"{what}: refused by its field ({status}, {problem!r})")
        check(await page.words() == {}, f"{what}: nothing is saved ({await page.words()})")
        status, shown = await page.send("words_add", script=False, words=typed, tier="2", tab="en")
        kept = typed.replace("\r\n", "\n")
        check(
            status == 400 and f">\n{kept}</textarea>" in shown.replace("\r\n", "\n"),
            f"{what}: the text stays ({status})",
        )
        check(problem in shown and 'name="tier" value="2" checked' in shown, f"{what}: with the problem and the tier")
    status, said = await page.send("words_add", words="pog")
    check(status == 422 and set(said["errors"]) == {"tier"}, f"no tier picked ({status}, {said['errors']})")

    for typed, tier, tab, says, opens in (
        ("pog", "1", "en", "Words added.", "yours"),
        ("pog", "1", "en", "Nothing changed", "en"),
        ("pog", "2", "pl", "were on the list already", "yours"),
        ("hell", "3", "en", "were on the list already", "en"),
        ("hell", "2", "yours", "were on the list already", "en"),
        ("yeet, hell", "1", "en", "Words added. The ones", "yours"),
    ):
        status, said = await page.send("words_add", words=typed, tier=tier, tab=tab)
        check(status == 200 and says in said["message"], f"{typed} to tier {tier} ({status}, {said['message']!r})")
        check(said["location"].endswith(f"lang={opens}"), f"and opens the list it is on ({said['location']})")
    full = [
        (f"own{'abcdefghij'[n // 100]}{'abcdefghij'[n // 10 % 10]}{'abcdefghij'[n % 10]}", 1, False) for n in range(500)
    ]
    await page.db.jar_edit_words(GUILD, lambda *_: WordEdit(full, [], []))
    status, said = await page.send("words_add", words="onemore", tier="1")
    check(status == 422 and "500" in said["errors"].get("words", ""), f"a full list is said so ({status}, {said})")

    for action, fields, wrong in (
        ("words_move", {"tier": "1"}, {"word"}),
        ("words_move", {}, {"word", "tier"}),
        ("words_move", {"word": ["hell"]}, {"tier"}),
        ("words_drop", {}, {"word"}),
        ("words_back", {}, {"word"}),
    ):
        status, said = await page.send(action, **fields)
        check(status == 422 and set(said["errors"]) == wrong, f"{action} with {fields} ({status}, {said['errors']})")
    status, shown = await page.send("words_move", script=False, word=["hell"], tab="en")
    check(status == 400 and 'name="word" value="hell" checked' in shown, f"a ticked word stays ticked ({status})")
    status, said = await page.send("words_drop", word=["gone"])
    check(status == 422 and "on the list any more" in said["message"], f"a word that is gone ({status}, {said})")


async def fill(page: Page, progress: int = 3) -> None:
    """Puts something into the running goal, as fines do."""
    async with page.db.db_session:
        await page.db.db.execute("UPDATE jar_goals SET progress = ?", (progress,))
        await page.db.db.commit()


async def a_yes_to_one_goal(page: Page) -> None:
    """The yes to ending or replacing a goal counts for the goal the page showed. When another one runs by then, it is asked about by its name, and the next yes is to that one."""
    for action, more in (("goal_end", {}), ("goal_set", {"label": "Mine", "amount": "20"})):
        await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
        await fill(page)
        form = await page.opened(action) | more | {"confirm": "yes"}
        await asyncio.sleep(0.01)
        await page.db.jar_set_goal(GUILD, "Bowling", 80, OPEN, False)
        await fill(page, 8)
        status, said = await page.send(action, **form)
        goal = await page.db.jar_goal(GUILD)
        check(
            status == 422 and goal and goal["label"] == "Bowling",
            f"{action}: the newer goal runs on ({status}, {goal})",
        )
        asked = said["errors"].get("confirm", "")
        check("Bowling, $2.00 of $20.00" in asked, f"{action}: and is asked about by its name ({asked!r})")
        fields = said.get("fields", {})
        check(fields.get("confirm") == "", f"{action}: with the box unticked ({fields})")
        status, shown = await page.send(action, script=False, **form)
        check(status == 400 and "Bowling, $2.00 of $20.00" in shown, f"{action}: also without the script ({status})")
        status, said = await page.send(action, **form | {"started_at": fields.get("started_at", "")})
        goal = await page.db.jar_goal(GUILD)
        check(
            status == 200 and (goal is None or goal["label"] == "Mine"),
            f"{action}: a yes to that one is carried out ({status}, {goal})",
        )
    # A fine that lands after the page was opened makes the question necessary, and the page has a box for it.
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    form = await page.opened("goal_set") | {"label": "Mine"}
    await fill(page)
    status, said = await page.send("goal_set", **form)
    check(status == 422 and "Pizza" in said["errors"].get("confirm", ""), f"goal_set asks by then ({status}, {said})")
    check('id="jar-goal-replace-confirm"' in await page.read(), "and the box is on the page")
    status, _ = await page.send("goal_set", **form, confirm="yes")
    goal = await page.db.jar_goal(GUILD)
    check(status == 200 and goal["label"] == "Mine", f"ticking it sets the goal ({status}, {goal['label']})")
    for started in ("", "nan", "inf", "9" * 400, "x"):
        await fill(page)
        status, _ = await page.send("goal_end", started_at=started, confirm="yes")
        goal = await page.db.jar_goal(GUILD)
        check(status == 422 and goal is not None, f"goal_end for started_at {started[:9]!r} ends nothing ({status})")
    status, said = await page.send("goal_end", started_at=repr(goal["started_at"]), confirm="yes")
    check(status == 200 and await page.db.jar_goal(GUILD) is None, f"and the goal it was opened with ends ({status})")
    for action, form in (("goal_end", {"confirm": "yes"}), ("goal_update", {})):
        status, said = await page.send(action, started_at="1.5", **form)
        check(status == 422 and "no goal is running" in said["message"], f"{action} with no goal ({status}, {said})")


async def goal_forms(page: Page) -> None:
    """A goal's form says what is wrong with each field, keeps what was typed, and never promises an announcement or a ping that won't come."""
    whole = {"label": "Pizza", "amount": "50", "currency": "money"}
    for more, wrong in (
        ({"label": ""}, {"label"}),
        ({"label": "\u200b"}, {"label"}),
        ({"amount": "0"}, {"amount"}),
        ({"amount": "1.234"}, {"amount"}),
        ({"label": "", "amount": "99999999999999"}, {"label", "amount"}),
        ({"currency": "tokens"}, {"amount"}),
        ({"channel": str(LOCKED)}, {"channel"}),
        ({"channel": "12345"}, {"channel"}),
        ({"channel": "²"}, {"channel"}),
        ({"channel": str(QUIET), "ping": "yes"}, {"ping"}),
        ({"channel": "", "ping": "yes"}, {"ping"}),
        ({"ping": "yes"}, {"ping"}),
        ({"channel": str(LOCKED), "label": ""}, {"channel", "label"}),
    ):
        status, said = await page.send("goal_set", **whole | more)
        check(status == 422 and set(said["errors"]) == wrong, f"goal_set with {more}: {wrong} ({status}, {said})")
        check(await page.db.jar_goal(GUILD) is None, "and no goal is set")
        status, shown = await page.send("goal_set", script=False, **whole | more)
        typed = (whole | more)["amount"]
        texts = [text in shown for text in said["errors"].values()]
        check(
            status == 400 and all(texts) and f'name="amount" value="{typed}"' in shown,
            f"and without the script it is said on the page, with what was typed ({status}, {texts})",
        )
    status, said = await page.send("goal_set", **whole | {"currency": "tokens"})
    check(said.get("fields") == {"currency": "money"}, f"the form learns the currency ({said.get('fields')})")

    quiet = "Nothing is posted"
    for channel, ping, says in (("", {}, True), (str(OPEN), {"ping": "yes"}, False), (str(QUIET), {}, False)):
        status, said = await page.send("goal_set", **whole, channel=channel, **ping)
        goal = await page.db.jar_goal(GUILD)
        check(
            status == 200
            and (quiet in said["message"]) == says
            and goal["channel_id"] == (int(channel) if channel else None),
            f"a goal announced in {channel or 'no channel'} ({status}, {said['message']!r}, {goal})",
        )
        check(
            (f"{'has no channel' if says else 'nothing like it'}" in await page.read()) == says, "and the page says so"
        )

    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    form = await page.opened("goal_update")
    check(form["channel"] == [str(OPEN)], f"the saved channel is picked ({form})")
    for more, status_now, saved in (
        ({"ping": "yes"}, 200, (OPEN, 1)),
        ({"channel": str(QUIET), "ping": "yes"}, 422, (OPEN, 1)),
        ({"channel": str(QUIET)}, 200, (QUIET, 1)),
        ({"channel": ""}, 200, (None, 1)),
    ):
        status, said = await page.send("goal_update", **await page.opened("goal_update") | {"ping": []} | more)
        goal = await page.db.jar_goal(GUILD)
        saved = (saved[0], int("ping" in more or status_now == 422))
        check(
            status == status_now and (goal["channel_id"], goal["ping"]) == saved,
            f"goal_update with {more} ({status}, {said['message']!r}, {goal['channel_id']}, {goal['ping']})",
        )

    # The saved channel was deleted: the page says so, the ping can still be turned off, and another channel can be picked.
    await page.db.jar_set_goal(GUILD, "Pizza", 40, 98765, True)
    check("was deleted, so nothing will be posted" in await page.read(), "a deleted channel is named as the problem")
    form = await page.opened("goal_update")
    check("channel" not in form, f"and none is picked for them ({form})")
    status, said = await page.send("goal_update", **form)
    check(status == 200 and quiet in said["message"], f"a form that changes nothing is taken ({status}, {said})")
    status, said = await page.send("goal_update", **form | {"ping": []})
    goal = await page.db.jar_goal(GUILD)
    check(status == 200 and not goal["ping"], f"the ping can be turned off ({status}, {said['message']!r})")
    status, said = await page.send("goal_update", **form | {"channel": str(OPEN)})
    check(status == 200 and quiet not in said["message"], f"and another channel picked ({status}, {said['message']!r})")
    # A goal whose channel WordCounter can't post in any more.
    await page.db.jar_set_goal(GUILD, "Pizza", 40, LOCKED, False)
    check("can't send messages in the channel" in await page.read(), "a locked channel is named as the problem")
    status, said = await page.send("goal_set", **whole, channel=str(LOCKED))
    check(
        status == 200 and quiet in said["message"], f"it can stay, with what that means ({status}, {said['message']!r})"
    )

    # What somebody else changed meanwhile stays.
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    form = await page.opened("goal_update")
    await page.db.jar_update_goal(GUILD, channel_id=QUIET)
    status, _ = await page.send("goal_update", **form)
    goal = await page.db.jar_goal(GUILD)
    check(
        status == 200 and goal["channel_id"] == QUIET, f"a form that changed nothing leaves it ({goal['channel_id']})"
    )


class Tracked(HTMLParser):
    """The forms the dashboard's script keeps track of: each one's name, its number of buttons, and whether it is a list to tick, which only asks before its ticks are lost."""

    def __init__(self, text: str):
        super().__init__()
        self.forms = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.forms.append([attrs.get("data-track"), 0, "data-picks" in attrs, set()])
        elif tag == "button" and self.forms:
            self.forms[-1][1] += 1
        elif tag in ("input", "textarea") and self.forms and attrs.get("type") != "hidden":
            self.forms[-1][3].add(attrs.get("name"))


async def unsaved_changes(page: Page) -> None:
    """Every form something can be typed or picked in is one the script keeps track of, by a name of its own, so a save elsewhere on the page doesn't lose what is in it."""
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    await page.send("words_drop", word=["hell"], tab="en")
    forms = [form for form in Tracked(await page.read("?lang=en")).forms if form[3] - {"confirm", None}]
    names = [form[0] for form in forms]
    check(len(names) == 9 and None not in names and len(set(names)) == 9, f"each has a name of its own ({names})")
    for name, buttons, ticks, fields in forms:
        check((buttons > 1) <= ticks, f"{name}: what one button saves can be saved by the bar ({buttons}, {fields})")
    other = {form[0] for form in Tracked(await page.read("?lang=yours")).forms}
    check(not {"words en", "removed en"} & other, "ticks in one word list are never put in another")


PARTS = (kept_state, kept_channels, adding_words, a_yes_to_one_goal, goal_forms, unsaved_changes)


async def main() -> None:
    discord_shims.install_channel_obfuscation_shim()
    # More forms are sent here at once than the site takes from one person.
    limits = (
        mock.patch.object(dashboard, "REQUESTS", core.RateLimit(10_000, 30.0)),
        mock.patch.object(core, "USER_WRITE_LIMIT", core.RateLimit(10_000, 60.0)),
        mock.patch.object(core, "GUILD_WRITE_LIMIT", core.RateLimit(10_000, 60.0)),
    )
    with contextlib.ExitStack() as patches:
        for limit in limits:
            patches.enter_context(limit)
        for part in PARTS:
            bot = live_bot(server())
            app = wc_web.create_app(bot)
            async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:
                await part(Page(client, bot))
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


if __name__ == "__main__":
    asyncio.run(main())
    sys.exit(1 if FAILS else 0)
