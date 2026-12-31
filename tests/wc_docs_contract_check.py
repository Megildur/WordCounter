r"""Checks the command documentation against Discord's limits and the website: every slash command, group, subcommand, option and choice across the cogs and /owner has a description of 1 to 100 characters (Discord refuses a sync otherwise), every command and right-click menu people can use has `extras["details"]` for /help and the /commands page, and every top-level command and menu is in web/pages.py's MODULES or APP_MODULES, so none lands under "Other". A mutation (a command missing from MODULES, a description over 100) must fail the check.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_docs_contract_check.py
"""

import asyncio
import os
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

from web import link_preview, pages  # noqa: E402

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
