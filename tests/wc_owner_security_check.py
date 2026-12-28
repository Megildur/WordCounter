"""Checks WordCounter OwnerCommands double-click guard on DataConfirmView, fail-closed setup when ALLOWED_GUILD_IDS is empty, and that every gate for the owner's servers (the /owner commands, their autocomplete and confirmation, quicksync, the error card's details) lets the same people in."""

import asyncio
import os
import sys
import time
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
import discord

import Errors
import OwnerCommands as OC
import Quicksync
from cogs.utils import allowed_guilds, blacklist, components, config, stored_data

FAILS = []
OWNER = 111111111111111111
LAB = 555555555555555555


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def member(admin=True, timed_out=False):
    return mock.MagicMock(
        spec=discord.Member,
        id=OWNER,
        guild_permissions=discord.Permissions(administrator=admin),
        is_timed_out=lambda: timed_out,
    )


def press(user, guild_id, is_owner=False):
    """A press by `user` that keeps the cards it was answered with."""
    cards = []

    async def send_message(*, view, ephemeral=False, **kw):
        cards.append((view, ephemeral))

    return types.SimpleNamespace(
        user=user,
        guild=None if guild_id is None else types.SimpleNamespace(id=guild_id, name="Lab"),
        guild_id=guild_id,
        channel=None,
        channel_id=5,
        # Discord sends the member's permissions with the press.
        permissions=getattr(user, "guild_permissions", discord.Permissions.none()),
        client=types.SimpleNamespace(is_owner=mock.AsyncMock(return_value=is_owner)),
        extras={},
        response=types.SimpleNamespace(send_message=send_message, is_done=lambda: bool(cards)),
        cards=cards,
    )


async def gates():
    """The five places that ask "is this an active administrator in one of the owner's servers" give the same answer, and only the error card also lets the bot's owner through."""
    target = OC.Target(222222222222222222, blacklist.USER, "Alice")
    view = OC.DataConfirmView(types.SimpleNamespace(), OWNER, target, stored_data.Found(target.id, []))
    cog = OC.OwnerCog(types.SimpleNamespace(extensions={}))
    cog.all_extensions = mock.AsyncMock(return_value=["cogs.help"])
    refusals = set()

    async def quicksync_ran(user, guild_id):
        sent = types.SimpleNamespace(edit=mock.AsyncMock())
        sync = mock.AsyncMock(return_value=[])
        ctx = types.SimpleNamespace(
            author=user,
            guild=None if guild_id is None else types.SimpleNamespace(id=guild_id, me=None),
            channel=types.SimpleNamespace(),
            send=mock.AsyncMock(return_value=sent),
        )
        quick = Quicksync.QuickSync(types.SimpleNamespace(tree=types.SimpleNamespace(sync=sync)))
        await Quicksync.QuickSync.quicksync.callback(quick, ctx)
        check(sync.called == ctx.send.called, "quicksync answers only the people it syncs for")
        return sync.called

    async def refusing(gate, user, guild_id):
        asked = press(user, guild_id, is_owner=True)
        allowed = await gate(asked)
        if not allowed:
            card, private = asked.cards[0]
            refusals.add((" | ".join(i.content for i in card.walk_children() if hasattr(i, "content")), private))
        check(not asked.client.is_owner.called, "an /owner gate never asks whether it is the bot's owner")
        return allowed

    cases = [
        ("an administrator of an allowed server", member(), LAB, True),
        ("an administrator of another server", member(), LAB + 1, False),
        ("somebody in a DM", types.SimpleNamespace(id=OWNER), None, False),
        ("a member without Administrator", member(admin=False), LAB, False),
        ("a timed-out administrator", member(timed_out=True), LAB, False),
        ("a user who isn't a member", mock.MagicMock(spec=discord.User, id=OWNER), LAB, False),
    ]
    with (
        mock.patch.object(config, "ALLOWED_GUILD_IDS", [LAB]),
        mock.patch.object(Quicksync, "ALLOWED_GUILD_IDS", [LAB]),
    ):
        for who, user, guild_id, expected in cases:
            got = {
                "helper": allowed_guilds.is_allowed_admin(user, guild_id),
                "confirm": await refusing(view.interaction_check, user, guild_id),
                "autocomplete": bool(await cog.ext_autocomplete(press(user, guild_id, is_owner=True), "help")),
                "quicksync": await quicksync_ran(user, guild_id),
                "traceback": await Errors.can_see_details(press(user, guild_id)),
            }
            check(set(got.values()) == {expected}, f"{who} is {'let in' if expected else 'refused'} everywhere ({got})")
            check(
                await Errors.can_see_details(press(user, guild_id, is_owner=True)), f"{who}, as the owner, sees details"
            )
    check(
        len(refusals) == 1 and all(private for _, private in refusals), f"every refusal is one private text: {refusals}"
    )

    # As discord.py runs a command: the cog's gate first, then the command's own code. A new /owner command is behind the gate without asking for it.
    every = [command for command in cog.walk_app_commands() if isinstance(command, discord.app_commands.Command)]
    check(len(every) >= 9, f"the /owner commands are found ({len(every)})")
    with mock.patch.object(config, "ALLOWED_GUILD_IDS", [LAB]):
        for command in every:
            for who, user, guild_id, expected in cases:
                ran = mock.AsyncMock()
                asked = press(user, guild_id, is_owner=True)
                with (
                    mock.patch.object(command, "_do_call", ran),
                    mock.patch.object(command, "_transform_arguments", mock.AsyncMock(return_value={})),
                ):
                    try:
                        await command._invoke_with_namespace(asked, types.SimpleNamespace())
                    except discord.app_commands.AppCommandError as error:
                        asked.command = command
                        await Errors.ErrorHandler(None).tree_on_error(asked, error)
                cards = [
                    (" | ".join(i.content for i in card.walk_children() if hasattr(i, "content")), private)
                    for card, private in asked.cards
                ]
                check(not asked.client.is_owner.called, f"{command.qualified_name} never asks whether it is the owner")
                check(
                    ran.called == expected and cards == ([] if expected else list(refusals)),
                    f"{command.qualified_name}: {who} is {'let in' if expected else 'refused once, with the same text'} ({cards})",
                )

    with mock.patch.object(config, "ALLOWED_GUILD_IDS", []):
        check(not allowed_guilds.is_allowed_admin(member(), LAB), "with no allowed server nobody is let in")
        check(not allowed_guilds.is_allowed_admin(member(), None), "and nobody outside a server either")


async def main():
    deletes = []

    async def slow_delete(target_id, kind, deleted):
        deletes.append(target_id)
        await asyncio.sleep(0.02)
        deleted.removed["server"] = 1

    async def slow_defer():
        await asyncio.sleep(0.01)

    fake_db = types.SimpleNamespace(
        delete_by_id=slow_delete,
        forget_activity=lambda tid, kind: None,
        forget_copies=lambda tid, kind: None,
        add_to_blacklist=mock.AsyncMock(),
    )
    fake_bot = types.SimpleNamespace(db=fake_db, blacklisted=set(), cogs={})
    target = OC.Target(222222222222222222, blacklist.USER, "Alice")
    found = stored_data.Found(target.id, [])

    view = OC.DataConfirmView(fake_bot, 111111111111111111, target, found)
    user = types.SimpleNamespace(id=111111111111111111)

    def _make_inter():
        state = {"done": False, "deferred": 0}

        async def _defer():
            await asyncio.sleep(0.01)
            state["done"] = True
            state["deferred"] += 1

        return types.SimpleNamespace(
            user=user,
            extras={},
            response=types.SimpleNamespace(defer=_defer, is_done=lambda: state["done"], edit_message=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            _state_box=state,
        )

    i1 = _make_inter()
    i2 = _make_inter()

    # Someone who left every server shared with the bot has their name kept for an hour once a leaderboard looked it up.
    components._fetched_names[target.id] = (time.monotonic(), "Alice")
    # Simulate two clicks arriving before defer() finishes.
    t1 = asyncio.create_task(view._confirm(i1))
    t2 = asyncio.create_task(view._confirm(i2))
    await asyncio.gather(t1, t2)
    check(
        len(deletes) == 1 and view.is_finished(),
        f"DataConfirmView._confirm executes delete once on double-click ({len(deletes)})",
    )
    check(
        target.id not in components._fetched_names, "deleting someone's data drops the name kept for the leaderboards"
    )
    check(
        i2.response.is_done(),
        "DataConfirmView._confirm acknowledges duplicate click instead of leaving interaction failed",
    )

    # Cancel after confirm does nothing destructive, and still acknowledges the interaction cleanly.
    i3 = _make_inter()
    await view._cancel(i3)
    check(i3.response.edit_message.call_count == 0, "DataConfirmView._cancel ignored after _confirm claimed")
    check(
        i3.response.is_done(),
        "DataConfirmView._cancel acknowledges duplicate click instead of leaving interaction failed",
    )

    # setup() refuses to register OwnerCog globally when ALLOWED_GUILD_IDS is empty.
    added = []
    bot_empty = types.SimpleNamespace(add_cog=mock.AsyncMock(side_effect=lambda *a, **kw: added.append((a, kw))))
    with mock.patch.object(OC, "ALLOWED_GUILD_IDS", []):
        await OC.setup(bot_empty)
    check(len(added) == 0, "setup() skips registering OwnerCog when ALLOWED_GUILD_IDS is empty")

    await gates()

    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


sys.exit(asyncio.run(main()))
