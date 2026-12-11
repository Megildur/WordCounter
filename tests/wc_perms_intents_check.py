"""Checks WordCounter's least-privilege INVITE_PERMISSIONS, explicit minimal Intents, blacklist.screen skip list, and README sync."""

import ast
import os
import pathlib
import sys
import types

sys.path.insert(0, os.getcwd())
import discord
from cogs.utils import blacklist, config

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    perms = discord.Permissions(config.INVITE_PERMISSIONS)
    check(
        config.INVITE_PERMISSIONS == 277295131712, f"INVITE_PERMISSIONS is 277295131712 ({config.INVITE_PERMISSIONS})"
    )
    check(not perms.manage_channels, "Manage Channels removed from INVITE_PERMISSIONS")
    check(not perms.use_external_apps, "Use External Apps removed from INVITE_PERMISSIONS")
    check(perms.connect, "Connect added to INVITE_PERMISSIONS for voice history analysis")
    for needed in (
        "read_messages",
        "send_messages",
        "send_messages_in_threads",
        "read_message_history",
        "embed_links",
        "attach_files",
        "add_reactions",
        "use_application_commands",
        "manage_messages",
        "manage_roles",
        "mention_everyone",
    ):
        check(getattr(perms, needed), f"required permission {needed} still present")

    # Check README has no stale 1126177200925776 and documents Presence + 277295131712.
    readme = pathlib.Path("README.md").read_text(encoding="utf-8")
    check("1126177200925776" not in readme, "README has no old permission integer")
    check("277295131712" in readme, "README references updated permission integer")
    check("Manage Channels" not in readme, "README no longer asks for Manage Channels")
    check("Use External Apps" not in readme, "README no longer asks for Use External Apps")
    check("Presence" in readme and "Connect" in readme, "README documents Presence intent and Connect permission")

    # Check main.py defines explicit intents (not Intents.all()), read from the parsed code so line breaks don't matter.
    main_tree = ast.parse(pathlib.Path("main.py").read_text(encoding="utf-8"))
    intent_calls = [
        node
        for node in ast.walk(main_tree)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) in ("discord.Intents", "Intents", "discord.Intents.all")
    ]
    check(
        len(intent_calls) == 1 and ast.unparse(intent_calls[0].func) == "discord.Intents",
        "main.py builds one explicit discord.Intents (not Intents.all())",
    )
    asked = {
        keyword.arg
        for call in intent_calls
        for keyword in call.keywords
        if isinstance(keyword.value, ast.Constant) and keyword.value.value is True
    }
    check(
        asked == {"guilds", "members", "guild_messages", "message_content", "voice_states", "presences"},
        f"main.py enables guilds, members, guild_messages, message_content, voice_states and presences, and nothing else ({sorted(asked)})",
    )
    check(
        not asked & {"messages", "dm_messages"},
        "main.py asks for no DM messages (nothing reads them)",
    )

    # Check blacklist.screen skips high-frequency internal/non-actionable events without scanning args.
    bot = types.SimpleNamespace(blacklisted={123}, extra_events={})
    sentinel_guild = discord.Object(id=123)
    for skipped in ("socket_raw_receive", "socket_response", "socket_event_type", "presence_update", "typing"):
        check(blacklist.screen(bot, skipped, (sentinel_guild,), {}) is False, f"blacklist.screen skips {skipped}")
    fake_msg = types.SimpleNamespace(guild_id=123)
    check(
        blacklist.screen(bot, "message", (fake_msg,), {}) is True,
        "blacklist.screen still blocks actionable message events",
    )

    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


sys.exit(main())
