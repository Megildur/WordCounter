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


PARTS = (kept_state, kept_channels, adding_words)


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
