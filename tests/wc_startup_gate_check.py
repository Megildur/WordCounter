"""Commands and presses that arrive before the bot has loaded its servers, or while a new gateway session loads them again (cogs/utils/startup.py): each is answered with a private "still starting up" notice and never reaches a command, autocomplete gets an empty list, and once the servers are loaded everything goes through untouched. Someone banned gets the ban notice instead, the start-up, blacklist and expired gates go in once in any order, and an answer that fails is logged. Runs on discord.py's own connection state and Interaction, with only the answers to Discord caught.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_startup_gate_check.py
"""

import asyncio
import itertools
import logging
import os
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())
os.environ.setdefault("API_TOKEN", "test-bot-token")

import discord  # noqa: E402

from cogs.utils import blacklist, config, discord_shims, expired, startup  # noqa: E402

# main.py sets up logging when it is imported; the daily log file is swapped for nothing so the check writes no file.
with mock.patch.object(config, "daily_log_handler", lambda name: logging.NullHandler()):
    import main as main_module  # noqa: E402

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
    """Waits for the answers the gates send from tasks of their own."""
    async with asyncio.timeout(5):
        while any(len(gate._background) for gate in (startup, blacklist, expired)):
            await asyncio.sleep(0)


async def main():
    client = discord.Client(intents=discord.Intents.none())
    ready = False
    client.is_ready = lambda: ready
    parsers = client._connection.parsers
    reached = []

    def original(data):
        reached.append(data)

    parsers["INTERACTION_CREATE"] = original
    startup.install(client)
    gate = parsers["INTERACTION_CREATE"]
    check(
        gate is not original and discord_shims.has_interaction_gate(client, "startup"),
        "install puts the gate in front of discord.py's parser",
    )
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
                send.await_count == 1
                and shown.get("ephemeral") is True
                and "Still starting up" in text
                and "loading its servers and members." in text,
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


async def new_session():
    """A new gateway session after a reconnect (discord.py's own parse_ready): it empties the servers it knew and fills them again, while is_ready() stays True."""
    client = discord.Client(intents=discord.Intents.none(), guild_ready_timeout=0.05)
    state = client._connection
    reached = []
    state.parsers["INTERACTION_CREATE"] = reached.append
    startup.install(client)
    gate = state.parsers["INTERACTION_CREATE"]
    # As after the first start-up; a client that never logged in has no event of its own yet.
    client._ready = asyncio.Event()
    client._ready.set()
    send = mock.AsyncMock()
    with mock.patch.object(discord.InteractionResponse, "send_message", send):
        state.parse_ready(
            {
                "user": {"id": "42", "username": "wc", "discriminator": "0", "avatar": None},
                "application": {"id": "42", "flags": 0},
                "guilds": [{"id": "123", "unavailable": True}],
            }
        )
        loading = state._ready_task
        gate(COMMAND)
        await settle()
        check(
            client.is_ready() and reached == [] and send.await_count == 1,
            f"a command during a reconnect that loads the servers again gets the notice ({len(reached)} let through, {send.await_count} notices)",
        )
        await asyncio.wait_for(loading, 5)
        gate(COMMAND)
        await settle()
        check(
            reached == [COMMAND] and send.await_count == 1,
            f"and once they are loaded again it goes through ({len(reached)} let through, {send.await_count} notices)",
        )
    await client.close()


async def install_orders():
    """Whatever order the three gates are installed in, installing them again wraps nothing twice."""
    gates = {"expired": expired, "blacklist": blacklist, "startup": startup}
    twice = []
    for order in itertools.permutations(gates):
        client = discord.Client(intents=discord.Intents.none())
        parsers = client._connection.parsers
        for name in order:
            gates[name].install(client)
        first = parsers["INTERACTION_CREATE"]
        for name in order:
            gates[name].install(client)
        if parsers["INTERACTION_CREATE"] is not first:
            twice.append(" > ".join(order))
        await client.close()
    check(not twice, f"no install order wraps a gate twice ({twice})")


async def banned_first():
    """With the gates as MyBot installs them, someone banned gets the ban notice while the bot starts, and everyone else the start-up one."""
    bot = main_module.MyBot()
    with mock.patch.object(bot, "_load", mock.AsyncMock(return_value=0.0)):
        await bot._load_extensions()
    check(
        getattr(discord.http.HTTPClient.request, "releases_global_limit", False),
        "a request cut off while it waits out a global rate limit lets the others go",
    )
    bot.blacklisted.add(7)
    gate = bot._connection.parsers["INTERACTION_CREATE"]
    answered = []

    async def refuse(interaction, kind):
        answered.append(f"banned {kind}")

    async def answer(interaction):
        answered.append("starting up")

    with (
        mock.patch.object(bot, "is_ready", lambda: False),
        mock.patch.object(blacklist, "_refuse", refuse),
        mock.patch.object(startup, "_answer", answer),
    ):
        gate(COMMAND)
        bot.blacklisted.clear()
        gate(COMMAND)
        await settle()
    check(
        answered == ["banned user", "starting up"],
        f"during the start a banned user is told of the ban, anyone else that the bot is starting ({answered})",
    )
    async with bot:
        pass


async def answers_that_fail():
    """An answer that fails for a reason that isn't Discord's is logged, never left as an error of a task nobody waits for."""
    client = discord.Client(intents=discord.Intents.none())
    interaction = discord.Interaction(data=PRESS, state=client._connection)
    answers = {
        "start-up": (startup, lambda: startup._answer(interaction)),
        "ban": (blacklist, lambda: blacklist._refuse(interaction, blacklist.USER)),
        "expired menu": (expired, lambda: expired._answer(interaction)),
    }
    failing = mock.AsyncMock(side_effect=discord.InteractionResponded(interaction))
    for name, (module, answer) in answers.items():
        raised = None
        with (
            mock.patch.object(discord.InteractionResponse, "send_message", failing),
            mock.patch.object(module.log, "warning") as warned,
        ):
            try:
                await answer()
            except Exception as error:
                raised = type(error).__name__
        check(
            raised is None and warned.call_count == 1,
            f"the {name} answer logs an unexpected error and raises nothing (raised {raised}, {warned.call_count} logged)",
        )
    await client.close()


async def run():
    await main()
    await new_session()
    await install_orders()
    await banned_first()
    await answers_that_fail()


asyncio.run(run())
main_module.log_listener.stop()
print()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
