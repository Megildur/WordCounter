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
        ("remove_channel", {"list": "tracked", "channel": str(OPEN), "confirm": "yes"}),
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
        check(f"lang={opens}#" in said["location"], f"and opens the list it is on ({said['location']})")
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
        await page.db.jar_end_goal(GUILD)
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
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    status, said = await page.send("goal_end", **await page.opened("goal_end"))
    check(
        status == 422 and "Tick the" in said["message"] and await page.db.jar_goal(GUILD),
        f"without the yes its own goal isn't ended either ({status}, {said['message']})",
    )
    # Another goal set in the moment between the form's look at the goal and its write is left alone too.
    for action, lookup in (("goal_end", "jar_lookup"), ("goal_update", "jar_goal")):
        await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
        form = await page.opened(action) | {"confirm": "yes", "channel": str(QUIET)}
        real = getattr(page.db, lookup)

        async def then_replaced(*args, **kwargs):
            found = await real(*args, **kwargs)
            await page.db.jar_set_goal(GUILD, "Bowling", 80, OPEN, False)
            return found

        await asyncio.sleep(0.01)
        with mock.patch.object(page.db, lookup, then_replaced):
            status, said = await page.send(action, **form)
        goal = await page.db.jar_goal(GUILD)
        check(
            status == 422 and goal and (goal["label"], goal["channel_id"]) == ("Bowling", OPEN),
            f"{action} as another goal is set ({status}, {said['message']}, {goal})",
        )
    # So is one that has collected something by the write, though it hadn't, or wasn't there, at the look.
    for name, agreed in (("Bowling", {"confirm": "yes"}), ("Pizza", {})):
        await page.db.jar_end_goal(GUILD)
        await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
        await fill(page, 3 if agreed else 0)
        form = await page.opened("goal_set") | {"label": "Mine", "amount": "20"} | agreed
        real = page.db.jar_lookup

        async def then_filled(*args, **kwargs):
            found = await real(*args, **kwargs)
            if name != "Pizza":
                await page.db.jar_end_goal(GUILD)
                await page.db.jar_set_goal(GUILD, name, 80, OPEN, False)
            await fill(page, 8)
            return found

        await asyncio.sleep(0.01)
        with mock.patch.object(page.db, "jar_lookup", then_filled):
            status, said = await page.send("goal_set", **form)
        goal = await page.db.jar_goal(GUILD)
        asked = said.get("errors", {}).get("confirm", "")
        check(
            status == 422 and (goal["label"], goal["progress"]) == (name, 8) and name in asked,
            f"goal_set as {name} collects something is asked about it ({status}, {asked!r}, {goal})",
        )
    # Without the script a form about a goal that is gone keeps saying so: its ticks were for that one.
    await page.db.jar_end_goal(GUILD)
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    form = await page.opened("goal_update") | {"ping": "yes"}
    await page.db.jar_end_goal(GUILD)
    await asyncio.sleep(0.01)
    await page.db.jar_set_goal(GUILD, "Bowling", 80, QUIET, False)
    status, shown = await page.send("goal_update", script=False, **form)
    again = next(sent for sent in Forms(shown).found if "goal_update" in sent.get("action", ()))
    again = {field: values for field, values in again.items() if field not in ("csrf", "action")}
    check(status == 400 and "another goal runs by now" in shown, f"goal_update about another goal ({status})")
    status, shown = await page.send("goal_update", script=False, **again)
    goal = await page.db.jar_goal(GUILD)
    check(
        status == 400 and (goal["channel_id"], goal["ping"]) == (QUIET, 0),
        f"and pressing Save on that page again changes nothing either ({status}, {goal})",
    )
    await page.db.jar_end_goal(GUILD)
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

    # WordCounter can't post anywhere any more by the time the form is sent, so the page has no channels to pick from.
    await page.db.jar_end_goal(GUILD)
    with mock.patch.object(page.guild.get_role(GUILD), "_permissions", MAY(view_channel=True).value):
        with mock.patch.object(page.guild.get_role(BOT_ROLE), "_permissions", MAY(view_channel=True).value):
            status, shown = await page.send("goal_set", script=False, **whole, channel=str(OPEN))
    check(
        status == 400 and "nowhere to announce it" in shown and "That channel can't be used" in shown,
        f"what is wrong with the channel is said without them too ({status})",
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


async def reactions_and_channels(page: Page) -> None:
    """A form that doesn't say what it wants changes nothing, and one that is sent twice means the same twice."""
    await page.send("mode", mode="delete")
    for mode in ({}, {"mode": ""}, {"mode": "bogus"}):
        status, said = await page.send("mode", **mode)
        check(status == 422 and set(said["errors"]) == {"mode"}, f"mode {mode} is refused ({status}, {said})")
        check((await page.settings())["delete_mode"] == 1, "and messages are still deleted")
    await page.send("mode", mode="react")
    with mock.patch.object(page.guild.get_role(BOT_ROLE), "_permissions", MAY(manage_roles=True).value):
        status, said = await page.send("mode", mode="delete")
        check(status == 422 and "Manage Messages" in said["errors"]["mode"], f"no Manage Messages ({status}, {said})")
        status, shown = await page.send("mode", script=False, mode="delete")
        check(status == 400 and 'value="delete" checked' in shown, f"the choice stays on the page ({status})")
    check((await page.settings())["delete_mode"] == 0, "nothing is deleted without it")

    check((await page.settings())["enabled"] == 0, "the jar is off here")
    for action, form in (
        ("mode", {"mode": "delete"}),
        ("mode", {"mode": "react"}),
        ("age_toggle", {"state": "check"}),
        ("language", {"lang": "pl", "state": "on"}),
    ):
        _, said = await page.send(action, **form)
        check("while the jar is on" in said["message"].lower(), f"{action} {form} says when it counts ({said})")

    fined = "are fined while the jar is on"
    for state, skipped, says in (("check", 0, fined), ("check", 0, fined), ("skip", 1, "skipped")):
        status, said = await page.send("age_toggle", state=state)
        saved = (await page.settings())["skip_age_restricted"]
        check(status == 200 and saved == skipped and says in said["message"], f"{state}: {said['message']!r}, {saved}")
    for more in ({}, {"state": "toggle"}):
        status, _ = await page.send("age_toggle", **more)
        check(status == 422 and (await page.settings())["skip_age_restricted"] == 1, f"no state to go to ({status})")
    form = await page.opened("age_toggle")
    check(form["state"] == ["check"], f"the button asks for what it says ({form})")

    for name, action, fields in (
        ("jar_set_channel_rule", "rule_include", {"page": "swearjar"}),
        ("add_watched_channels", "add_channels", {"page": "settings"}),
    ):
        with mock.patch.object(page.db, name, mock.AsyncMock(return_value=True)) as change:
            await page.send(action, channel=[str(OPEN)] * 300 + [str(QUIET)], **fields)
            sent = change.await_args.args[1]
            check(sent == [OPEN, QUIET], f"{action}: a channel sent many times is saved once ({sent[:4]})")
    for picked in ([], [str(OPEN), "98765"], [str(OPEN), "²"]):
        status, said = await page.send("rule_exclude", channel=picked)
        rules = (await page.db.jar_bundle(GUILD))["rules"]
        check(
            status == 422 and set(said["errors"]) == {"channel"} and not rules, f"channels {picked} ({status}, {said})"
        )
    status, shown = await page.send("rule_exclude", script=False, channel=[str(OPEN), "98765"])
    check(status == 400 and f'name="channel" value="{OPEN}" checked' in shown, f"the ticks stay on the page ({status})")


async def fines_forms(page: Page) -> None:
    """The fines form saves what was changed of both currencies, and says what is wrong with each field."""
    form = await page.opened("fines")
    check(form["unit"] == ["0.25"] and "seen" in form, f"the form knows what it was opened with ({form})")
    for more, wrong in (
        ({"tier2": "1001"}, {"tier2"}),
        ({"tier1": "", "tier3": "1.5"}, {"tier1", "tier3"}),
        ({"unit": "0"}, {"unit"}),
        ({"unit": "1000.01", "tier1": "x"}, {"unit", "tier1"}),
        ({"currency": "tokens", "tokens_per_unit": "20000"}, {"tokens_per_unit"}),
        ({"currency": "tokens", "token_name": "\u200b", "token_plural": ""}, {"token_name", "token_plural"}),
        ({"currency": ""}, {"currency"}),
        ({"currency": "euros"}, {"currency"}),
    ):
        before = await page.settings()
        status, said = await page.send("fines", **form | more)
        check(status == 422 and set(said["errors"]) == wrong, f"fines with {more}: {wrong} ({status}, {said})")
        status, shown = await page.send("fines", script=False, **form | more)
        kept = all(f'name="{name}" value="{value}"' in shown for name, value in more.items() if name != "currency")
        check(
            status == 400 and kept and all(text in shown for text in said["errors"].values()),
            f"and the page shows it with what was typed ({status}, {kept})",
        )
        check(await page.settings() == before, "and nothing is saved")
    status, said = await page.send("fines", **form | {"currency": "tokens", "tokens_per_unit": "20000"})
    check("1 to 10,000" in said["errors"]["tokens_per_unit"], f"the limit is named ({said['errors']})")

    status, _ = await page.send("fines", **form | {"unit": "0.50", "token_name": "Gem", "tokens_per_unit": "10,000"})
    saved = await page.settings()
    check(
        (status, saved["currency"], saved["unit_cents"], saved["token_name"], saved["tokens_per_unit"])
        == (200, "money", 50, "Gem", 10_000),
        f"what is typed for tokens is saved while the fines show as money ({status}, {saved})",
    )
    status, said = await page.send("fines", **await page.opened("fines") | {"tier1": "3", "tokens_per_unit": "0"})
    saved = await page.settings()
    check(
        (status, saved["tier1"], saved["tokens_per_unit"]) == (200, 3, 10_000),
        f"and what can't be is no reason to refuse the rest ({status}, {saved['tier1']}, {saved['tokens_per_unit']})",
    )
    check("weren't all saved" in said["message"], f"but the answer says it wasn't saved ({said['message']!r})")
    status, said = await page.send("fines", currency="money", unit="0.50", tier1="3", tier2="2", tier3="4")
    check(said["message"] == "Fines saved.", f"which it doesn't for fields that weren't sent ({said['message']!r})")
    form = await page.opened("fines")
    await page.db.jar_update(GUILD, currency="tokens", tier3=9)
    await page.send("fines", **form | {"tier1": "2"})
    saved = await page.settings()
    check(
        (saved["tier1"], saved["tier3"], saved["currency"]) == (2, 9, "tokens"),
        f"what somebody else saved meanwhile stays ({saved})",
    )
    _, shown = await page.send("fines", script=False, **form | {"tier1": "0"})
    check(form["seen"][0] in shown, "also through a try that was refused")
    status, _ = await page.send("fines", **FINES | {"tier1": "7", "tier2": "8", "tier3": "9"})
    saved = await page.settings()
    check(
        (status, saved["currency"], saved["tier2"]) == (200, "money", 8),
        f"a form that doesn't say what it was opened with is saved whole ({status}, {saved})",
    )


async def role_forms(page: Page) -> None:
    """The roles form saves the role that was changed on the page, and says what is wrong with which."""
    form = await page.opened("roles")
    await page.db.jar_set_roles(GUILD, clean_role_id=CLEAN)
    status, _ = await page.send("roles", **form | {"potty_role_id": str(POTTY)})
    saved = await page.settings()
    check(
        (status, saved["potty_role_id"], saved["clean_role_id"]) == (200, POTTY, CLEAN),
        f"a role somebody else set meanwhile stays ({status}, {saved['potty_role_id']}, {saved['clean_role_id']})",
    )
    for more, wrong, says in (
        ({"potty_role_id": str(STAFF)}, "potty_role_id", "\u2068@Staff\u2069 has moderator permissions"),
        ({"clean_role_id": str(HIGH)}, "clean_role_id", "above \u2068@High\u2069"),
        ({"clean_role_id": "98765"}, "clean_role_id", "no longer exists"),
        ({"potty_role_id": "²"}, "potty_role_id", "no longer exists"),
        ({"potty_role_id": str(CLEAN)}, "potty_role_id", "two different roles"),
        ({"clean_role_id": str(POTTY)}, "clean_role_id", "two different roles"),
    ):
        form = await page.opened("roles")
        status, said = await page.send("roles", **form | more)
        check(
            status == 422 and set(said["errors"]) == {wrong} and says in said["errors"][wrong],
            f"roles with {more}: {says!r} ({status}, {said})",
        )
        status, shown = await page.send("roles", script=False, **form | more)
        check(status == 400 and says in shown and "<@&" not in shown, f"and on the page ({status})")
        saved = await page.settings()
        check((saved["potty_role_id"], saved["clean_role_id"]) == (POTTY, CLEAN), "and nothing is saved")
    # A role that was given moderator permissions since can stay while the other one is changed.
    with mock.patch.object(page.guild.get_role(POTTY), "_permissions", MAY(ban_members=True).value):
        form = await page.opened("roles")
        check(form["potty_role_id"] == ["keep"], f"it is offered to stay ({form})")
        status, _ = await page.send("roles", **form | {"clean_role_id": ""})
    saved = await page.settings()
    check((status, saved["potty_role_id"], saved["clean_role_id"]) == (200, POTTY, None), f"{status}, {saved}")
    # Discord shows the older of two roles at the same height first, and so does each page with roles on it.
    for path in ("swearjar", "rules/who"):
        answer = await page.client.get(f"/dashboard/{GUILD}/{path}", headers=page.headers)
        text = await answer.text()
        order = [text.find(f"<span><bdi>@{name}</bdi></span>") for name in ("Potty", "Clean")]
        check(-1 < order[0] < order[1], f"the roles on {path} are in Discord's order ({order})")


@contextlib.contextmanager
def round_trips():
    """Lists what is sent to the database while the block runs, a batch as one entry. A COMMIT isn't listed."""
    sent, real_batch, real_execute = [], SqliteSession.run_many, SqliteSession.execute

    async def batch(self, statements):
        statements, before = list(statements), len(sent)
        answers = await real_batch(self, statements)
        # The fake sends a batch one statement at a time, and each was listed on its way.
        sent[before:] = [" / ".join(" ".join(sql.split()[:4]) for sql, _ in statements)]
        return answers

    async def alone(self, sql, args=()):
        sent.append(" ".join(sql.split()[:4]))
        return await real_execute(self, sql, args)

    with mock.patch.object(SqliteSession, "run_many", batch), mock.patch.object(SqliteSession, "execute", alone):
        yield sent


# How often a form that is saved asks the database. The ones with two have to know what is saved before they change it, and a new goal looks once more as it is written.
TRIPS = {
    "jar_on": ({}, 1),
    "mode": ({"mode": "delete"}, 1),
    "fines": (FINES, 1),
    "language": ({"lang": "pl", "state": "on"}, 2),
    "words_add": ({"words": "bajaderka", "tier": "2"}, 2),
    "words_restore": ({"confirm": "yes"}, 1),
    "rule_exclude": ({"channel": [str(OPEN), str(QUIET)]}, 1),
    "rule_remove": ({"channel": str(OPEN)}, 1),
    "age_toggle": ({"state": "check"}, 1),
    "goal_set": ({"label": "Pizza", "amount": "50", "channel": "", "currency": "money"}, 3),
    "goal_update": ({"channel": str(QUIET)}, 2),
    "roles": ({"potty_role_id": str(POTTY), "clean_role_id": ""}, 2),
    "jar_reset": ({"confirm": "yes"}, 2),
    "nonsense": ({}, 0),
}


async def few_round_trips(page: Page) -> None:
    """Opening the page and saving its forms ask the database no more often than they have to: each time is some 90 ms on the host."""
    with round_trips() as sent:
        await page.read()
    check(len(sent) == 1, f"the page is read in one round trip ({sent})")
    for action, (fields, most) in TRIPS.items():
        with round_trips() as sent:
            await page.send(action, **fields)
        check(len(sent) <= most, f"{action} takes {most} at most ({sent})")
    page.bot.conn.execute(
        "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, 'swears', 1, 1, '{}')",
        (GUILD,),
    )
    with round_trips() as sent:
        shown = await page.read()
    check(len(sent) == 1 and "An interrupted analysis is saved" in shown, f"nor with an analysis saved ({sent})")
    page.bot.conn.execute("UPDATE analysis_runs SET kind = 'server' WHERE guild_id = ?", (GUILD,))
    check("An interrupted analysis is saved" not in await page.read(), "a saved count of messages leaves the jar alone")
    # The cog is asked about a running one, and the page's other parts leave it alone.
    page.bot.get_cog = lambda name: mock.MagicMock(running_guilds={GUILD: set()}) if name == "AnalyzeChat" else None
    check("An analysis is running in this server" in await page.read(), "a running one is told apart")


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


class Outline(HTMLParser):
    """The page's own part: its title, its headings, every id and what points at one, and the links in it by their text."""

    def __init__(self, text: str):
        super().__init__()
        self.title, self.headings, self.ids, self.points, self.links, self.legends = "", [], [], set(), {}, []
        self.open, self.main, self.attention = None, False, []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.append(attrs["id"])
        for name in ("for", "aria-describedby", "aria-labelledby", "aria-controls"):
            self.points |= set((attrs.get(name) or "").split())
        self.main = self.main or attrs.get("class") == "console__main"
        if tag in ("title", "h1", "h2", "h3", "h4", "h5", "legend") or (tag == "a" and self.main):
            self.open = [tag, "", attrs.get("href")]

    def handle_data(self, data):
        if self.open:
            self.open[1] += data

    def handle_endtag(self, tag):
        if tag == "main":
            self.main = False
        if not self.open or tag != self.open[0]:
            return
        text = " ".join(self.open[1].split())
        if tag == "title":
            self.title = text
        elif tag == "a":
            self.links.setdefault(text, self.open[2])
        elif tag == "legend":
            self.legends.append(text)
        elif self.main:
            self.headings.append((int(tag[1]), text))
        self.open = None


async def page_outline(page: Page) -> None:
    """The page has a title of its own, headings that nest, a link to each of its sections, and no id twice, with everything on it that can be there."""
    await page.db.jar_set_goal(GUILD, "Pizza", 40, OPEN, False)
    await page.send("words_drop", word=["hell"], tab="en")
    await page.send("words_add", words="bajaderka", tier="1")
    for channel in (OPEN, 555):
        await page.db.jar_set_channel_rule(GUILD, [channel], "exclude")
    text = await page.read("?lang=en")
    shown = Outline(text)
    check(shown.title.startswith("Swear jar, Server 1"), f"the tab is named after the page ({shown.title})")
    levels = [level for level, _ in shown.headings]
    check(
        shown.headings[:1] == [(2, "Swear jar")] and levels.count(2) == 1, f"one title over the rest ({shown.headings})"
    )
    check(all(after <= before + 1 for before, after in zip(levels, levels[1:])), f"no level is left out ({levels})")
    check((3, "Reset the whole jar") in shown.headings, "resetting the jar isn't a part of the goal")
    twice = {one for one in shown.ids if shown.ids.count(one) > 1}
    check(not twice, f"no id is on the page twice ({twice})")
    check(shown.points <= set(shown.ids), f"every label leads to something ({shown.points - set(shown.ids)})")
    for name in ("Reactions", "Fines", "Words", "Channels", "Roles", "Goal", "Reset"):
        href = shown.links.get(name, "")
        check(href[:1] == "#" and href[1:] in shown.ids, f"the page links to {name} ({href!r})")
    check(
        shown.links.get("Tracking & channels") == f"/dashboard/{GUILD}/settings" and "Settings tab" not in text,
        "the tracking settings are a link, by the name the menu has",
    )
    check(shown.links.get("Members") == f"/dashboard/{GUILD}/members", "and so is the list of members")
    asked = [legend for legend in shown.legends if "nnounce" in legend]
    check(len(asked) == 2 and len(set(asked)) == 2, f"the two goal forms ask by different names ({asked})")
    check("Deleted channel 555" in text, "a deleted channel is told by its ID")


async def own_changes(page: Page) -> None:
    """What the server changed in the word list is counted for the whole server, whichever list is open."""
    await page.send("words_drop", word=["hell"], tab="en")
    await page.send("words_add", words="bajaderka", tier="1")
    for tab in ("en", "pl", "yours"):
        text = " ".join((await page.read(f"?lang={tab}")).split())
        check("Your changes: 1 added, 0 moved, 1 taken off" in text, f"with {tab} open")


def attention(text: str) -> str:
    """What the page says needs attention, or nothing."""
    start = text.find('aria-labelledby="jar-attention-title"')
    return "" if start < 0 else " ".join(text[start : text.index("</section>", start)].split())


async def needs_attention(page: Page) -> None:
    """What keeps the jar from doing what it is set to do is listed at the top, and gone once it is put right."""
    said = attention(await page.read())
    check("Tracking is off" in said and f"/dashboard/{GUILD}/settings" in said, f"nothing is tracked ({said!r})")
    text = " ".join((await page.read()).split())
    check("listens wherever WordCounter tracks messages" not in text, "and the Channels part says the same")
    check("the jar listens nowhere" in text, "that the jar listens nowhere")
    await page.db.jar_set_channel_rule(GUILD, [OPEN], "include")
    text = await page.read()
    check(
        "only in the channels picked for it" in text and not attention(text), "a channel picked for the jar is enough"
    )
    await page.db.jar_set_channel_rule(GUILD, [OPEN], None)
    page.bot.conn.execute("INSERT INTO channels (guild_id, channel_id) VALUES (?, 1)", (GUILD,))
    page.bot.conn.execute("INSERT INTO `ignore` (guild_id, channel_id) VALUES (?, ?)", (GUILD, QUIET))
    text = await page.read()
    check(not attention(text), f"nothing is wrong ({attention(text)!r})")
    check("the whole server except 1 channel or category" in text, "where it listens is told as in Discord")

    await page.db.jar_update(GUILD, delete_mode=1)
    await page.db.jar_set_roles(GUILD, potty_role_id=STAFF, clean_role_id=HIGH)
    await page.db.jar_set_goal(GUILD, "Pizza", 40, LOCKED, False)
    with mock.patch.object(page.guild.get_role(BOT_ROLE), "_permissions", MAY(manage_roles=True).value):
        said = attention(await page.read())
    for part, anchor in (
        ("Manage Messages", "jar-mode-title"),
        # A role's name is set apart, so one written from right to left doesn't turn its sentence around.
        ("\u2068@Staff\u2069 has moderator permissions", "jar-roles-title"),
        ("\u2068@High\u2069", "jar-roles-title"),
        ("Goal: WordCounter can't send messages", "jar-goal-title"),
    ):
        check(part in said and f"#{anchor}" in said, f"{part}, with the way to {anchor} ({said})")
    check("<@&" not in said, "with names instead of mentions")


# The part of the page each action is in.
PLACES = {
    "jar_on": ({}, "status"),
    "mode": ({"mode": "react"}, "mode"),
    "fines": (FINES, "fines"),
    "language": ({"lang": "pl", "state": "on"}, "words"),
    "words_add": ({"words": "bajaderka", "tier": "2"}, "list"),
    "words_drop": ({"word": ["hell"]}, "list"),
    "words_back": ({"word": ["hell"]}, "list"),
    "words_restore": ({"confirm": "yes"}, "words"),
    "rule_exclude": ({"channel": [str(OPEN)]}, "channels"),
    "rule_remove": ({"channel": str(OPEN)}, "channels"),
    "age_toggle": ({"state": "check"}, "channels"),
    "roles": ({"potty_role_id": str(POTTY), "clean_role_id": ""}, "roles"),
    "goal_set": ({"label": "Pizza", "amount": "50", "channel": "", "currency": "money"}, "goal"),
    "goal_update": ({"channel": str(QUIET)}, "goal"),
    "goal_end": ({}, "goal"),
    "jar_reset": ({"confirm": "yes"}, "reset"),
}


async def where_saves_lead(page: Page) -> None:
    """A saved form leads the script back to its own part of the page. A browser without it gets the top, where the message is."""
    for action, (fields, part) in PLACES.items():
        _, said = await page.send(action, **fields)
        to, _, anchor = (said["location"] or "").partition("#")
        check(anchor == f"jar-{part}-title" and to.startswith(f"/dashboard/{GUILD}/swearjar?"), f"{action}: {said}")
        check(f'id="{anchor}"' in await page.read(), f"which is on the page ({anchor})")
    status, to = await page.send("mode", script=False, mode="react")
    check(status == 302 and "#" not in to, f"without the script: {to}")


async def said_plainly(page: Page) -> None:
    """The answer says what is so now, not only that something was saved."""
    for action, fields, says in (
        ("mode", {"mode": "delete"}, "deleted"),
        ("mode", {"mode": "react"}, "stay"),
        ("language", {"lang": "pl", "state": "on"}, "Polish"),
        ("language", {"lang": "en", "state": "off"}, "English"),
        ("rule_include", {"channel": [str(OPEN)]}, "also listens"),
        ("rule_exclude", {"channel": [str(OPEN)]}, "never listens"),
        ("rule_remove", {"channel": str(OPEN)}, "exception"),
    ):
        status, said = await page.send(action, **fields)
        check(status == 200 and says in said["message"], f"{action} {fields}: {said['message']}")


async def member_reset(page: Page) -> None:
    """A member's own jar can be reset from their page also while the jar is off, when there is something in it."""
    text = await page.read()
    check("Members" in text, "the page says where")
    form = "Reset their swear jar"
    empty = await page.client.get(f"/dashboard/{GUILD}/members/{OWNER}", headers=page.headers)
    check(empty.status == 200 and form not in await empty.text(), "nothing to reset, with the jar off")
    page.bot.conn.execute("INSERT INTO jar_members (guild_id, user_id, balance) VALUES (?, ?, -3)", (GUILD, OWNER))
    kept = await page.client.get(f"/dashboard/{GUILD}/members/{OWNER}", headers=page.headers)
    text = await kept.text()
    check(
        form in text and "The swear jar is off" in text, "a debt from before is there to reset, and why it isn't shown"
    )
    page.cog.take_clean_role = mock.AsyncMock()
    _, said = await page.send("reset_jar", page=f"members/{OWNER}", confirm="yes")
    rows = page.bot.conn.execute("SELECT COUNT(*) FROM jar_members").fetchone()[0]
    check(said["ok"] and rows == 0, f"and is reset ({said}, {rows})")
    await page.db.jar_update(GUILD, enabled=1)
    on = await page.client.get(f"/dashboard/{GUILD}/members/{OWNER}", headers=page.headers)
    text = await on.text()
    check(form in text and "The swear jar is off" not in text, "with the jar on it is always there")


PARTS = (
    page_outline,
    own_changes,
    needs_attention,
    where_saves_lead,
    said_plainly,
    member_reset,
    kept_state,
    kept_channels,
    adding_words,
    a_yes_to_one_goal,
    goal_forms,
    reactions_and_channels,
    fines_forms,
    role_forms,
    few_round_trips,
    unsaved_changes,
)


async def main(parts=PARTS, payload=server) -> None:
    """Runs each part on a server of its own (`payload` makes it), with empty tables."""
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
        # Parts can be named after the file, to run only those.
        for part in [part for part in parts if not sys.argv[1:] or part.__name__ in sys.argv[1:]]:
            bot = live_bot(payload())
            app = wc_web.create_app(bot)
            async with TestClient(TestServer(app), cookie_jar=aiohttp.DummyCookieJar()) as client:
                await part(Page(client, bot))
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


if __name__ == "__main__":
    asyncio.run(main())
    sys.exit(1 if FAILS else 0)
