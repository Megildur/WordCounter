"""Commands and presses that arrive before the bot has loaded its servers (cogs/utils/startup.py): each is answered with a private "still starting up" notice and never reaches a command, autocomplete gets an empty list, and once the bot is ready everything goes through untouched. Runs on discord.py's own connection state and Interaction, with only the answers to Discord caught.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_startup_gate_check.py
"""

import asyncio
import logging
import os
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())

import discord  # noqa: E402

from cogs.utils import startup  # noqa: E402

FAILS = []
NOTES = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Catch(logging.Handler):
    def emit(self, record):
        NOTES.append(record.getMessage())


logging.getLogger(startup.__name__).addHandler(Catch())


def payload(kind, data):
    return {
        "id": "1551875701748277299",
        "application_id": "42",
        "type": kind.value,
        "token": "a-token",
        "version": 1,
        "channel_id": "5",
        "user": {"id": "7", "username": "ann", "discriminator": "0", "avatar": None, "global_name": None},
        "data": data,
        "attachment_size_limit": 10485760,
        "entitlements": [],
        "authorizing_integration_owners": {},
    }


COMMAND = payload(discord.InteractionType.application_command, {"id": "1", "name": "count", "type": 1})
PRESS = payload(discord.InteractionType.component, {"custom_id": "settings", "component_type": 2})
AUTOCOMPLETE = payload(discord.InteractionType.autocomplete, {"id": "1", "name": "count", "type": 1, "options": []})


async def settle():
    """Waits for the answers the gate sends from tasks of its own."""
    async with asyncio.timeout(5):
        while startup._TASKS:
            await asyncio.sleep(0)


async def main():
    client = discord.Client(intents=discord.Intents.none())
    ready = False
    client.is_ready = lambda: ready
    parsers = client._connection.parsers
    reached = []

    def original(data):
        reached.append(data)

    original.blacklist_gate = True
    parsers["INTERACTION_CREATE"] = original
    startup.install(client)
    gate = parsers["INTERACTION_CREATE"]
    check(gate is not original and gate.startup_gate, "install puts the gate in front of discord.py's parser")
    check(gate.blacklist_gate, "and keeps the blacklist's mark, so its gate isn't put in twice")
    startup.install(client)
    check(parsers["INTERACTION_CREATE"] is gate, "installing it again changes nothing")

    send = mock.AsyncMock()
    choices = mock.AsyncMock()
    with (
        mock.patch.object(discord.InteractionResponse, "send_message", send),
        mock.patch.object(discord.InteractionResponse, "autocomplete", choices),
    ):
        for name, data in (("a command", COMMAND), ("a press", PRESS)):
            send.reset_mock()
            gate(data)
            await settle()
            shown = send.call_args.kwargs if send.call_args else {}
            text = " ".join(
                item.content
                for item in (shown["view"].walk_children() if "view" in shown else ())
                if isinstance(item, discord.ui.TextDisplay)
            )
            check(
                send.await_count == 1 and shown.get("ephemeral") is True and "Still starting up" in text,
                f"{name} gets one private notice that the bot is still starting ({text!r})",
            )
        send.reset_mock()
        gate(AUTOCOMPLETE)
        await settle()
        check(
            choices.await_args_list == [mock.call([])] and not send.called,
            f"autocomplete gets an empty list and no message ({choices.await_args_list})",
        )

        NOTES.clear()
        choices.reset_mock()
        gate({"type": 2})
        await settle()
        check(
            len(NOTES) == 1 and "during startup" in NOTES[0] and not send.called and not choices.called,
            f"an interaction that can't be read is logged, not raised ({NOTES})",
        )
        check(reached == [], f"nothing reaches the commands before the bot is ready ({len(reached)})")

        ready = True
        for data in (COMMAND, PRESS, AUTOCOMPLETE):
            gate(data)
        await settle()
        check(
            reached == [COMMAND, PRESS, AUTOCOMPLETE] and not send.called and not choices.called,
            f"once it is, everything goes through and gets no notice ({len(reached)} of 3)",
        )
    await client.close()


asyncio.run(main())
print()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
