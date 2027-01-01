r"""Checks the command documentation against Discord's limits and the website: every slash command, group, subcommand, option and choice across the cogs and /owner has a description of 1 to 100 characters (Discord refuses a sync otherwise), every command and right-click menu people can use has `extras["details"]` for /help and the /commands page, and every top-level command and menu is in web/pages.py's MODULES or APP_MODULES, so none lands under "Other". A mutation (a command missing from MODULES, a description over 100) must fail the check.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_docs_contract_check.py
"""

import asyncio
import os
import pathlib
import re
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")
# /owner registers only in the servers listed here, and refuses to register at all without one.
os.environ["ALLOWED_GUILDS"] = os.environ.get("ALLOWED_GUILDS") or "111111111111111111"

import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from discord.ext import commands, tasks  # noqa: E402

from cogs import server_banner  # noqa: E402
from cogs.utils import analytics_store, components, config, database, lookup, swear_store, voice_time  # noqa: E402
from cogs.utils import web_sessions  # noqa: E402
from web import auth, link_preview, pages  # noqa: E402

FAILS = []
OWNER_GUILD = discord.Object(int(os.environ["ALLOWED_GUILDS"].split(",")[0]))


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def load_bot() -> commands.Bot:
    """A bot with every cog loaded and none of their loops started, because a loop waits for a login that never comes here and ends with an error."""
    bot = commands.Bot(command_prefix="!wc", intents=discord.Intents.none())
    bot.db = types.SimpleNamespace(forget_listeners=[])
    names = ["OwnerCommands"] + sorted(f"cogs.{name[:-3]}" for name in os.listdir("cogs") if name.endswith(".py"))
    with mock.patch.object(tasks.Loop, "start"):
        for name in names:
            await bot.load_extension(name)
    return bot


def description_problems(bot) -> list:
    problems = []
    every = list(bot.tree.walk_commands()) + list(bot.tree.walk_commands(guild=OWNER_GUILD))
    for item in every:
        label = f"/{item.qualified_name}"
        if not 1 <= len(item.description or "") <= 100:
            problems.append(f"{label} description ({len(item.description or '')})")
        if isinstance(item, app_commands.Group):
            continue
        for parameter in item.parameters:
            if not 1 <= len(parameter.description or "") <= 100:
                problems.append(f"{label} {parameter.display_name} ({len(parameter.description or '')})")
            for choice in parameter.choices or ():
                if not 1 <= len(choice.name) <= 100:
                    problems.append(f"{label} {parameter.display_name} choice {choice.name!r}")
    return problems


def missing_details(bot) -> list:
    """Commands and menus people use (everything but /owner, which only the bot's own staff see) without extras details."""
    missing = [
        f"/{c.qualified_name}"
        for c in bot.tree.walk_commands()
        if not isinstance(c, app_commands.Group) and not (c.extras or {}).get("details")
    ]
    for kind in (discord.AppCommandType.message, discord.AppCommandType.user):
        missing += [menu.name for menu in bot.tree.get_commands(type=kind) if not (menu.extras or {}).get("details")]
    return missing


def unmapped(bot, modules=None, app_modules=None) -> list:
    modules = pages.MODULES if modules is None else modules
    app_modules = pages.APP_MODULES if app_modules is None else app_modules
    top = [c.name for c in bot.tree.get_commands(type=discord.AppCommandType.chat_input)]
    menus = [
        m.name
        for kind in (discord.AppCommandType.message, discord.AppCommandType.user)
        for m in bot.tree.get_commands(type=kind)
    ]
    return [f"/{name}" for name in top if name not in modules] + [name for name in menus if name not in app_modules]


def readme_problems(bot, text: str) -> list:
    """Where the README's command table differs from the bot's commands: one that is missing or gone, and an option with another name, place or need. An option with choices may be written as its choices (<Global/Guild>)."""
    listed = dict(re.findall(r"^\| `/([a-z_ ]+?)((?: [<\[][^`]*)?)` \|", text, flags=re.M))
    listed |= {name: "" for name in re.findall(r"^\| `/([a-z_ ]+)` \|", text, flags=re.M)}
    every = list(bot.tree.walk_commands()) + list(bot.tree.walk_commands(guild=OWNER_GUILD))
    real = {item.qualified_name: item for item in every if not isinstance(item, app_commands.Group)}
    problems = [f"/{name} is only in the README" for name in listed.keys() - real.keys()]
    for name, item in real.items():
        if name not in listed:
            problems.append(f"/{name} isn't in the README")
            continue
        told = re.findall(r"([<\[])([^>\]]+)[>\]]", listed[name])
        wanted = [
            ("<" if option.required else "[", {option.display_name, "/".join(c.name for c in option.choices)})
            for option in item.parameters
        ]
        if len(told) != len(wanted) or any(
            mark != need or word not in names for (mark, word), (need, names) in zip(told, wanted, strict=True)
        ):
            problems.append(f"/{name}{listed[name]} has {[(need, sorted(names)) for need, names in wanted]}")
    return sorted(problems)


# What the Privacy Policy says, with the number the code goes by. A number that changes has to change there too, with the page's "Last revised" date.
CLAIMS = (
    ("for the last {} days, day by day", database.DAILY_KEEP_DAYS),
    ("The counts per day are kept for {} days", database.DAILY_KEEP_DAYS),
    ("in total, per month and, for the last {} days, per day", database.DAILY_KEEP_DAYS),
    (
        "for the days when at least {} people wrote in that channel. They are deleted after",
        analytics_store.HOURS_PEOPLE,
    ),
    ("wrote in that channel. They are deleted after {} days", analytics_store.ANALYTICS_KEEP_DAYS),
    ("no message text and no IP address. They are deleted after {} days", analytics_store.ANALYTICS_KEEP_DAYS),
    ("deleted automatically after {} days", config.LOG_RETENTION_DAYS),
    ("show a message's fine, and are deleted after {} days", swear_store.FINE_HISTORY_DAYS),
    ("which days were clean. These are deleted after {} days", swear_store.DAY_HISTORY_DAYS),
    ("We keep at most {} for one person", web_sessions.SESSIONS_PER_USER),
    ("when it ends ({} days later)", auth.SESSION_MAX_AGE // 86_400),
    ("holds a random value for up to {} minutes", auth.STATE_MAX_AGE // 60),
    ("saves only the seconds in section 03, at least every {} minutes", voice_time.CHECKPOINT_SECONDS // 60),
    ("for at most {} people at a time", server_banner.MAX_FACES),
    ("at most {:,} of them, each shown for up to an hour", components.NAME_CACHE_LIMIT),
    ("only rounded while fewer than {} have", lookup.GLOBAL_EXACT_SERVERS),
)


def policy_problems(text: str) -> list:
    return [claim.format(number) for claim, number in CLAIMS if claim.format(number) not in text]


async def main():
    bot = await load_bot()
    commands_seen = len(list(bot.tree.walk_commands())) + len(list(bot.tree.walk_commands(guild=OWNER_GUILD)))
    check(
        commands_seen > 20 and bot.tree.get_commands(guild=OWNER_GUILD),
        f"every cog and /owner load offline ({commands_seen} commands and groups)",
    )
    problems = description_problems(bot)
    check(not problems, f"every description fits Discord's 1 to 100 characters ({problems})")
    missing = missing_details(bot)
    check(not missing, f"every command and menu people use has details for /help and /commands ({missing})")
    left_out = unmapped(bot)
    check(not left_out, f"every top-level command and menu is in MODULES or APP_MODULES ({left_out})")
    check(
        "ad" in pages.MODULES and "advertisement" not in pages.MODULES,
        "the renamed /ad is mapped, and the old name is gone",
    )
    reference = pages.command_reference(bot)
    check(
        not any(item["module"] == "Other" for item in reference["slash"] + reference["apps"]),
        "so the /commands page puts nothing under Other",
    )

    # The link preview of /commands names every command and app, under the group the page shows it in.
    groups: dict[str, set[str]] = {"Right-click apps": {item["name"] for item in reference["apps"]}}
    for item in reference["slash"]:
        groups.setdefault(item["module"], set()).add(item["name"])
    shown = {name: set(listed) for name, listed in link_preview.COMMAND_GROUPS.items()}
    check(shown == groups, f"the /commands link preview lists the commands there are ({shown} and {groups})")

    readme = pathlib.Path("README.md").read_text("utf-8")
    wrong = readme_problems(bot, readme)
    check(not wrong, f"the README lists every command with its options ({wrong})")
    for change in (("[user] [private]", "[member] [private]"), ("single_user <target>", "single_user [target]")):
        check(len(readme_problems(bot, readme.replace(*change))) == 1, f"mutation: {change[1]} in the README is caught")
    check(
        readme_problems(bot, readme.replace("`/owner cogs`", "`/owner dogs`"))
        == ["/owner cogs isn't in the README", "/owner dogs is only in the README"],
        "mutation: so is a command under another name",
    )

    policy = pathlib.Path("web/templates/privacy.html").read_text("utf-8")
    wrong = policy_problems(policy)
    check(not wrong, f"the Privacy Policy's numbers are the code's ({wrong})")
    check(components.NAME_TTL == 3600 and lookup.GLOBAL_MIN_SERVERS == 5, "and so are the two it writes out in words")
    with mock.patch.object(sys.modules[__name__], "CLAIMS", ((CLAIMS[0][0], 121),)):
        check(len(policy_problems(policy)) == 1, "mutation: a limit that moves without the policy is caught")
    kept = {
        "guild_settings",
        "server_banners",
        "hourly_counts",
        "voice_users",
        "keyword_scope",
        "analytics_daily_guild",
    }
    check(kept <= set(database.TRACKING_TABLES), "a reset of stats and settings deletes all that its texts name")
    for name in ("cogs/counter_cmds.py", "web/templates/server_resets.html"):
        text = pathlib.Path(name).read_text("utf-8")
        told = all(
            part in text for part in ("every other counting and display setting, the server banner's", "voice time")
        )
        check(told, f"and {name} names them")

    # Mutations: the checks above must notice a command left out of MODULES and an over-long description.
    check(
        unmapped(bot, modules={k: v for k, v in pages.MODULES.items() if k != "ad"}) == ["/ad"],
        "mutation: /ad missing from MODULES is caught",
    )
    help_command = next(c for c in bot.tree.walk_commands() if c.qualified_name == "help")
    saved = help_command.description
    help_command.description = "x" * 101
    try:
        check(
            description_problems(bot) == ["/help description (101)"], "mutation: a 101-character description is caught"
        )
    finally:
        help_command.description = saved
    left = [task.get_coro().__qualname__ for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    check(not left, f"loading the cogs leaves no task running ({left})")
    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
