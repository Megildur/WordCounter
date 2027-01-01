"""Contract tests for cogs/utils/discord_shims.py, one per shim: the private parts of discord.py (and of asyncmy) that WordCounter leans on still look and work the way it expects, so an upgrade that changes one fails here instead of on the live bot.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_private_hooks_check.py
"""

import ast
import asyncio
import contextlib
import functools
import gc
import importlib
import inspect
import itertools
import json
import os
import pathlib
import sys
import textwrap
import tokenize
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

import discord  # noqa: E402
from asyncmy.connection import Connection, MySQLResult  # noqa: E402
from asyncmy.pool import Pool  # noqa: E402
from discord import app_commands  # noqa: E402
from discord.ext import commands, tasks  # noqa: E402
from hidden_channels import ADMIN_ROLE, CHANNEL_TYPES, GUILD, channel_payload, server, thread_in  # noqa: E402

from cogs import help as help_cog  # noqa: E402
from cogs import stats_panel  # noqa: E402
from cogs.utils import blacklist, discord_shims, expired, startup  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def obfuscated_channels():
    """channel-obfuscated-flag"""
    two, other_role, more_denied = (channel_payload("text", number, hidden=True) for number in (902, 903, 904))
    two["permission_overwrites"].append({"id": str(ADMIN_ROLE), "type": 0, "allow": "0", "deny": "0"})
    other_role["permission_overwrites"][0]["id"] = str(ADMIN_ROLE)
    more_denied["permission_overwrites"][0]["deny"] = str(1 << 10 | 1 << 11)
    look_alikes = [channel_payload("text", 901, name="___hidden___"), two, other_role, more_denied]
    before_install = server([channel_payload("text", 900, hidden=True), *look_alikes])
    discord_shims.install_channel_obfuscation_shim()
    installed = discord.abc.GuildChannel._fill_overwrites
    discord_shims.install_channel_obfuscation_shim()
    check(
        discord.abc.GuildChannel._fill_overwrites is installed,
        "the channel flags are kept by one wrapper, however often it's installed",
    )

    for number, kind in enumerate(CHANNEL_TYPES):
        hidden_id, seen_id = 10 + number, 20 + number
        client, state, guild = server([channel_payload(kind, hidden_id, hidden=True), channel_payload(kind, seen_id)])
        hidden, seen = guild.get_channel(hidden_id), guild.get_channel(seen_id)
        check(
            discord_shims.is_obfuscated_channel(hidden) and not discord_shims.is_obfuscated_channel(seen),
            f"a {kind} channel Discord hides is told apart from one it doesn't",
        )
        updates = []
        state.dispatch = lambda name, *args, into=updates: into.append((name, args))
        state.parse_channel_update(channel_payload(kind, hidden_id))
        state.parse_channel_update(channel_payload(kind, hidden_id, hidden=True))
        changes = [
            tuple(discord_shims.is_obfuscated_channel(channel) for channel in args)
            for name, args in updates
            if name == "guild_channel_update"
        ]
        # The second update's channels are the ones held by the first event too, so only the copies from before each update are frozen.
        check(
            [change[0] for change in changes] == [True, False] and changes[-1][1] is True,
            f"a {kind} channel's update keeps whether it was hidden before and after ({changes})",
        )
        check(
            stats_panel.missing_in(hidden) == ("View Channel", "Send Messages", "Attach Files")
            and stats_panel.missing_in(seen) == (),
            f"a hidden {kind} channel can't hold the stats panel, even while the cache still says the bot is an administrator",
        )

    look_alike = channel_payload("text", 30, hidden=True, flags=0)
    guild = server([look_alike])[2]
    check(
        not discord_shims.is_obfuscated_channel(guild.get_channel(30)),
        "a real channel someone named ___hidden___ isn't taken for a hidden one",
    )
    guild = before_install[2]
    told = [channel.id for channel in guild.channels if discord_shims.is_obfuscated_channel(channel)]
    check(
        told == [900] and len(guild.channels) == 5,
        f"a channel whose flags weren't kept is told by its name and exactly the one overwrite of a stand-in ({told})",
    )
    check(
        not discord_shims.is_obfuscated_channel(None)
        and not discord_shims.is_obfuscated_channel(mock.MagicMock())
        and discord_shims.is_obfuscated_channel(types.SimpleNamespace(is_obfuscated=lambda: True)),
        "no channel is not hidden, and a discord.py that can tell by itself is believed",
    )


def unseen_channels():
    """What the bot can do in a channel it can't see, read from discord.py's own channels: nothing, whatever else it's allowed there."""
    everything = ("View Channel", "Send Messages", "Attach Files")
    allowed = discord.Permissions(view_channel=True, send_messages=True, attach_files=True, embed_links=True).value
    for number, kind in enumerate(CHANNEL_TYPES):
        private = channel_payload(kind, 40 + number)
        private["permission_overwrites"] = [{"id": str(GUILD), "type": 0, "allow": "0", "deny": str(1 << 10)}]
        guild = server([private, channel_payload(kind, 50 + number)], allowed)[2]
        missing = [stats_panel.missing_in(guild.get_channel(number + first)) for first in (40, 50)]
        check(missing == [everything, ()], f"a private {kind} channel lacks everything the panel needs ({missing})")

    thread = thread_in(server([], allowed)[2], 61)
    try:
        missing = stats_panel.missing_in(thread)
    except discord.ClientException as error:
        missing = repr(error)
    check(missing == everything, f"a thread whose channel isn't in memory lacks everything too ({missing})")


def join_welcome():
    """Where the join welcome goes when Discord hides channels from the bot, which the cache may still call an administrator."""
    system, first, second = (channel_payload("text", number) for number in (70, 71, 72))
    hidden = [channel_payload("text", number, hidden=True) for number in (70, 71)]
    places = []
    for channels in ([system, first, second], [*hidden, second], hidden):
        guild = server(channels)[2]
        guild._system_channel_id = 70
        places.append(getattr(help_cog.welcome_channel(guild), "id", None))
    check(places == [70, 72, None], f"the welcome passes over a channel Discord hides from the bot ({places})")


class Forever(discord.ui.DynamicItem[discord.ui.Button], template=r"forever:(?P<n>[0-9]+)"):
    def __init__(self, n):
        super().__init__(discord.ui.Button(label="x", custom_id=f"forever:{n}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["n"]))


def press_payload(custom_id, *, kind=3, message_id=555, component_type=2):
    """A press as the gateway sends it, whole enough for discord.py to build an interaction from it."""
    data = {"custom_id": custom_id} | ({"component_type": component_type} if kind == 3 else {"components": []})
    return {
        "id": "4242",
        "application_id": "1",
        "type": kind,
        "token": "t",
        "version": 1,
        "entitlements": [],
        "authorizing_integration_owners": {},
        "attachment_size_limit": 1,
        "channel": {"id": "5", "type": 1, "recipients": []},
        "user": {"id": "10", "username": "Someone", "discriminator": "0", "avatar": None},
        "data": data,
    } | ({"message": {"id": str(message_id)}} if kind == 3 else {})


def order_of_gates():
    """interaction-create-gate: the chain"""
    names = discord_shims.INTERACTION_GATE_ORDER
    orders = set()
    for order in itertools.permutations(names):
        ran = []
        client = discord.Client(intents=discord.Intents.none())
        parsers = client._connection.parsers
        parsers["INTERACTION_CREATE"] = lambda data, into=ran: into.append("discord.py")
        for name in order:
            discord_shims.add_interaction_gate(client, name, lambda press, name=name, into=ran: into.append(name))
        parsers["INTERACTION_CREATE"](press_payload("x"))
        orders.add(tuple(ran))
    check(
        orders == {(*names, "discord.py")}
        and names.index("blacklist") < names.index("startup") < names.index("expired"),
        f"the gates run in one order, whatever order they were installed in ({orders})",
    )

    client = discord.Client(intents=discord.Intents.none())
    state = client._connection
    parsers = state.parsers
    untouched = parsers["INTERACTION_CREATE"]
    check(
        untouched == state.parse_interaction_create,
        "discord.py keeps its INTERACTION_CREATE parser in the connection's parsers",
    )
    seen = []
    parsers["INTERACTION_CREATE"] = seen.append
    first, second = [], []
    discord_shims.add_interaction_gate(
        client, "blacklist", lambda press: first.append(press) or press.data["id"] == "1"
    )
    chain = parsers["INTERACTION_CREATE"]
    discord_shims.add_interaction_gate(client, "blacklist", second.append)
    discord_shims.add_interaction_gate(client, "startup", second.append)
    chain({"id": "1", "type": 2})
    check(
        parsers["INTERACTION_CREATE"] is chain and len(first) == 1 and not second and not seen,
        "a press a gate takes reaches neither the next gate nor discord.py, and a gate added twice runs once",
    )
    chain({"id": "2", "type": 2})
    check(len(first) == 2 and len(second) == 1 and len(seen) == 1, "a press no gate takes goes on to discord.py")

    def on_top(data):
        chain(data)

    parsers["INTERACTION_CREATE"] = on_top
    discord_shims.add_interaction_gate(client, "expired", lambda press: None)
    check(
        parsers["INTERACTION_CREATE"] is on_top and discord_shims.has_interaction_gate(client, "expired"),
        "a gate added after something else wrapped the parser joins the same chain",
    )
    for name in names:
        discord_shims.remove_interaction_gate(client, name)
    on_top({"id": "3", "type": 2})
    check(
        parsers["INTERACTION_CREATE"] is on_top and len(seen) == 2 and len(first) == 2,
        "gates taken out under another wrapper leave that one in place and let every press through",
    )

    client = discord.Client(intents=discord.Intents.none())
    parsers = client._connection.parsers
    untouched = parsers["INTERACTION_CREATE"]
    for gate in (blacklist, startup, expired):
        gate.install(client)
    there = [name for name in names if discord_shims.has_interaction_gate(client, name)]
    for gate in (blacklist, startup, expired):
        gate.uninstall(client)
        gate.uninstall(client)
    check(
        there == list(names)
        and parsers["INTERACTION_CREATE"] == untouched
        and not any(discord_shims.has_interaction_gate(client, name) for name in names),
        f"WordCounter's own gates go in and come out, and the last one out gives discord.py its parser back ({there})",
    )


async def a_held_press():
    """interaction-create-gate: a gate may keep a press for a moment"""
    client = discord.Client(intents=discord.Intents.none())
    state, parsers = client._connection, client._connection.parsers
    path, held = [], []
    parsers["INTERACTION_CREATE"] = lambda data: path.append(data["id"])
    discord_shims.add_interaction_gate(client, "blacklist", lambda press: path.append("blacklist"))
    discord_shims.add_interaction_gate(
        client, "startup", lambda press: path.append("startup") or not held.append(press)
    )
    discord_shims.add_interaction_gate(client, "expired", lambda press: path.append("expired"))
    parsers["INTERACTION_CREATE"](press_payload("late"))
    before = list(path)
    late = discord.ui.View(timeout=None).add_item(discord.ui.Button(custom_id="late"))
    was = held[0].listening
    state.store_view(late, 555)
    again = (held[0].listening, held[0].look_again(), held[0].listening)
    late.stop()
    held[0].go_on()
    check(
        before == ["blacklist", "startup"] and path == ["blacklist", "startup", "expired", "4242"],
        f"a gate that held a press can send it on through the gates after it, once ({path})",
    )
    check(was is False and again == (False, True, True), f"and can look again who is listening ({was}, {again})")


def presses_that_go_wrong():
    """interaction-create-gate: a gate that fails never ends the gateway connection, and only the blacklist's stops the press"""
    client = discord.Client(intents=discord.Intents.none())
    parsers = client._connection.parsers
    seen, built = [], []
    parsers["INTERACTION_CREATE"] = seen.append

    def broken(press):
        raise RuntimeError("a bug")

    untouched = parsers["INTERACTION_CREATE"]
    try:
        discord_shims.add_interaction_gate(client, "a new one", broken)
        refused = False
    except ValueError:
        refused = True
    check(
        refused and parsers["INTERACTION_CREATE"] is untouched and not hasattr(client._connection, "interaction_gates"),
        "a gate without a place in the order is refused, and discord.py keeps its own parser",
    )

    def press_past(name):
        """What a press meets when the gate called `name` breaks: what escaped, how many got to discord.py and to the gate after, and how many lines were logged."""
        seen.clear()
        later = []
        discord_shims.add_interaction_gate(client, name, broken)
        discord_shims.add_interaction_gate(client, "expired", lambda press: later.append(press))
        with mock.patch.object(discord_shims, "log") as log:
            try:
                parsers["INTERACTION_CREATE"](press_payload("x"))
                escaped = None
            except Exception as error:
                escaped = error
        discord_shims.remove_interaction_gate(client, name)
        discord_shims.remove_interaction_gate(client, "expired")
        return escaped, len(seen), len(later), log.exception.call_count

    went_on, stopped = press_past("startup"), press_past("blacklist")
    check(went_on == (None, 1, 1, 1), f"a gate that raises is logged and the press goes on without it ({went_on})")
    check(
        stopped == (None, 0, 0, 1),
        f"a blacklist gate that raises is logged and lets nobody through, since who pressed isn't known ({stopped})",
    )

    seen.clear()
    log = mock.Mock()
    discord_shims.add_interaction_gate(
        client, "expired", lambda press: built.append(press.interaction(log, "Couldn't answer"))
    )
    parsers["INTERACTION_CREATE"](press_payload("x"))
    parsers["INTERACTION_CREATE"]({"type": 3})
    check(
        isinstance(built[0], discord.Interaction)
        and built[1] is None
        and log.warning.call_args.args == ("Couldn't answer",),
        f"a gate gets a real interaction to answer, or None and a line in its log when discord.py can't build one ({built})",
    )


async def who_is_listening():
    """interaction-create-gate: the view store"""
    client = discord.Client(intents=discord.Intents.none())
    state = client._connection

    def view(custom_id):
        made = discord.ui.View(timeout=None)
        made.add_item(discord.ui.Button(custom_id=custom_id))
        return made

    sent, added, form = view("sent"), view("added"), discord.ui.Modal(title="Form", custom_id="form")
    state.store_view(sent, 555)
    client.add_view(added)
    state.store_view(form)
    client.add_dynamic_items(Forever)
    heard = {
        "a view on its message": (press_payload("sent"), True),
        "the same id on another message": (press_payload("sent", message_id=556), False),
        "another kind of control with that id": (press_payload("sent", component_type=3), False),
        "a view added for every message": (press_payload("added", message_id=9), True),
        "a button class": (press_payload("forever:7", message_id=9), True),
        "an id that only begins like a button class": (press_payload("forever:7x", message_id=9), False),
        "an open form": (press_payload("form", kind=5), True),
        "a form nobody waits for": (press_payload("old", kind=5), False),
        "a button with an open form's id": (press_payload("form"), False),
    }
    wrong = {
        name: got
        for name, (data, want) in heard.items()
        if (got := discord_shims.listening_for(state, data)) is not want
    }
    check(not wrong, f"a press is matched with the views, forms and button classes discord.py holds ({wrong})")
    sent.stop()
    form.stop()
    check(
        discord_shims.listening_for(state, press_payload("sent")) is False
        and discord_shims.listening_for(state, press_payload("form", kind=5)) is False,
        "a view or form that was stopped isn't listening any more",
    )

    menu = view("a1b2:Menu:turn_on")
    menu.add_item(discord.ui.Button(custom_id="a1b2:Menu:close"))
    state.store_view(menu, 700)
    menu.remove_item(menu.children[0])
    gone = press_payload("a1b2:Menu:turn_on", message_id=700)
    check(
        discord_shims.listening_for(state, gone) is False,
        "a control taken out of its view isn't listening, although discord.py still has it filed",
    )
    moved_on = {
        "a control taken out of a menu that is up": (gone, True),
        "one the menu had on an earlier page": (press_payload("a1b2:Menu:turn_off", message_id=700), True),
        "one of the menu that was there before": (press_payload("ffff:Menu:turn_off", message_id=700), False),
        "an id without a code": (press_payload("turn_off", message_id=700), False),
        "a message with no menu up": (press_payload("a1b2:Menu:turn_on", message_id=701), False),
        "a press that names nothing": ({"data": {}}, False),
    }
    wrong = {
        name: got
        for name, (data, want) in moved_on.items()
        if (got := discord_shims.panel_moved_on(state, data)) is not want
    }
    check(not wrong, f"a button that has gone from a menu still up is told from a menu that has gone ({wrong})")
    menu.stop()


async def self_check():
    """interaction-create-gate: the check that keeps a changed discord.py from having working presses answered as expired"""

    class Refiled(dict):
        """What discord.py would hold if it filed things under other keys."""

        def __setitem__(self, key, value):
            super().__setitem__(("filed", str(key)), value)

    def refile(name):
        return lambda store: setattr(store, name, Refiled())

    def leave_out_layouts(store):
        real = store.add_view
        store.add_view = lambda view, *rest: None if isinstance(view, discord.ui.LayoutView) else real(view, *rest)

    changes = {
        "as it is": (lambda store: None, True),
        "messages filed another way": (refile("_views"), False),
        "forms filed another way": (refile("_modals"), False),
        "button classes filed another way": (refile("_dynamic_items"), False),
        "no forms": (lambda store: delattr(store, "_modals"), False),
        "no button classes": (lambda store: delattr(store, "_dynamic_items"), False),
        "nothing taken out again": (lambda store: setattr(store, "remove_view", lambda view: None), False),
        "layout views kept somewhere else": (leave_out_layouts, False),
    }
    wrong = {}
    for name, (change, want) in changes.items():
        client = discord.Client(intents=discord.Intents.none())
        change(client._connection._view_store)
        if (got := discord_shims.knows_who_listens(client)) is not want:
            wrong[name] = got
    check(not wrong, f"the self-check covers views, forms and button classes ({wrong})")

    left = {}
    for name, broken in (("works", None), ("breaks", RuntimeError("changed"))):
        client = discord.Client(intents=discord.Intents.none())
        store = client._connection._view_store
        with mock.patch.object(discord_shims, "listening_for", side_effect=broken, wraps=discord_shims.listening_for):
            discord_shims.knows_who_listens(client)
        held = [store._views, store._modals, store._dynamic_items, store._synced_message_views]
        if any(held):
            left[name] = held
    check(not left, f"the self-check leaves nothing registered, not even when it breaks halfway ({left})")


async def a_session_loading():
    """session-loading"""
    client = discord.Client(intents=discord.Intents.none())
    state = client._connection
    state.guild_ready_timeout = 0
    loading = [discord_shims.session_loading(client)]
    user = {"id": "1", "username": "bot", "discriminator": "0", "avatar": None}
    async with client:
        for _ in range(2):
            state.parse_ready({"user": user, "guilds": []})
            loading.append(discord_shims.session_loading(client))
            async with asyncio.timeout(5):
                while state._ready_task is not None:
                    await asyncio.sleep(0)
            loading.append(discord_shims.session_loading(client))
    check(
        loading == [False, True, False, True, False],
        f"a session is loading from its READY until its servers are in, a second session too ({loading})",
    )


async def one_listener():
    """blacklist-schedule-event"""
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    heard, failed = [], []
    done = asyncio.Event()

    async def on_message(*args, **kwargs):
        heard.append((args, kwargs))
        raise LookupError("the listener's own")

    async def other(*args):
        heard.append("another listener")

    async def on_error(name, *args, **kwargs):
        failed.append((name, type(sys.exception()).__name__))
        done.set()

    bot.add_listener(on_message, "on_message")
    bot.add_listener(other, "on_message")
    bot.on_error = on_error
    async with bot:
        discord_shims.send_event(bot, on_message, "on_message", "hello", extra=1)
        check(heard == [], "a listener runs in a task of its own")
        async with asyncio.timeout(5):
            await done.wait()
    check(heard == [(("hello",), {"extra": 1})], f"only the listener asked for hears the event ({heard})")
    check(failed == [("on_message", "LookupError")], f"its error is reported like any other listener's ({failed})")


async def ahead_of_the_edit():
    """view-pre-edit-register"""
    state = discord.Client(intents=discord.Intents.none())._connection
    press = types.SimpleNamespace(_state=state)

    def panel(custom_id):
        made = discord.ui.LayoutView(timeout=60)
        made.add_item(discord.ui.ActionRow(discord.ui.Button(custom_id=custom_id)))
        return made

    def heard_by(custom_id):
        item = state._view_store._views.get(800, {}).get((2, custom_id))
        return item and item.view

    old, new = panel("same"), panel("same")
    state.store_view(old, 800)
    discord_shims.listen_on_message(press, new, 800)
    check(heard_by("same") is new, "a panel can be listened to before the edit that shows it")
    old.stop()
    check(heard_by("same") is None, "stopping the old panel takes the new one's controls with the same ids away too")
    discord_shims.listen_on_message(press, new, 800)
    check(heard_by("same") is new, "so listening to the new one again brings them back")
    new.stop()
    check(800 not in state._view_store._views, "and a stopped panel leaves nothing behind")


async def error_hooks():
    """error-handler-hooks"""
    tree = commands.Bot(command_prefix="!", intents=discord.Intents.none()).tree
    view_class, form_class = discord.ui.view.BaseView, discord.ui.Modal
    before = (tree.on_error, view_class.on_error, form_class.on_error)
    told = []

    async def command(interaction, error):
        told.append(("command", interaction, error))

    async def component(view, interaction, error, item):
        told.append((view, interaction, error, item))

    async def form(modal, interaction, error):
        told.append((modal, interaction, error))

    class OwnHandler(discord.ui.View):
        async def on_error(self, interaction, error, item):
            told.append("its own")

    old, new, modal = discord.ui.View(), discord.ui.LayoutView(), discord.ui.Modal(title="Form")
    put_back = discord_shims.install_error_hooks(tree, command=command, component=component, form=form)
    try:
        await tree.on_error("press", "error")
        for view in (old, new, OwnHandler()):
            await view.on_error("press", "error", "item")
        await modal.on_error("press", "error")
    finally:
        put_back()
    check(
        told
        == [
            ("command", "press", "error"),
            (old, "press", "error", "item"),
            (new, "press", "error", "item"),
            "its own",
            (modal, "press", "error"),
        ],
        "errors of commands, views and forms reach the handlers, and a view's own handler keeps its own",
    )
    check(
        (tree.on_error, view_class.on_error, form_class.on_error) == before,
        "and the handlers from before are put back",
    )

    def now():
        return tree.on_error, view_class.on_error, form_class.on_error

    def install():
        return discord_shims.install_error_hooks(tree, command=command, component=component, form=form)

    # A reload can load the new handler before the old one is taken down, and take them down in either order.
    first_off = install()
    first = now()
    second_off = install()
    second = now()
    first_off()
    check(now() == second, "taking down the older handlers leaves the newer ones in place")
    second_off()
    check(now() == before, "and the older ones never come back once they are gone")
    first_off, second_off = install(), install()
    second_off()
    told.clear()
    await tree.on_error("press", "error")
    check(now() != before and told == [("command", "press", "error")], "the older ones serve on when the newer go")
    first_off()
    first_off()
    check(now() == before and first != before, "and taking them down twice changes nothing")
    off = install()

    async def another(interaction, error):
        pass

    tree.on_error = another
    off()
    check(tree.on_error is another, "a handler somebody else set meanwhile is left alone")
    tree.on_error = before[0]

    async def breaks(interaction):
        raise RuntimeError("broken")

    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    bot.loop = asyncio.get_running_loop()
    bot.tree.add_command(app_commands.Command(name="broken", description="x", callback=breaks))
    state = bot._connection
    button = discord.ui.Button(custom_id="broken-button")
    row_button = discord.ui.Button(custom_id="broken-row-button")
    button.callback = row_button.callback = breaks
    old = discord.ui.View(timeout=None).add_item(button)
    new = discord.ui.LayoutView(timeout=None).add_item(discord.ui.ActionRow(row_button))
    modal = discord.ui.Modal(title="Form", custom_id="broken-form")
    modal.on_submit = breaks
    bot.add_view(old)
    bot.add_view(new)
    state.store_view(modal)
    told.clear()
    put_back = discord_shims.install_error_hooks(bot.tree, command=command, component=component, form=form)
    try:
        command_payload = press_payload("x", kind=2) | {"data": {"id": "9", "name": "broken", "type": 1}}
        for payload in (
            command_payload,
            press_payload("broken-button"),
            press_payload("broken-row-button"),
            press_payload("broken-form", kind=5),
        ):
            state.parsers["INTERACTION_CREATE"](payload)
            await turns()
    finally:
        put_back()
    reached = [(who, str(getattr(error, "original", error)), *item) for who, _, error, *item in told]
    check(
        reached
        == [
            ("command", "broken"),
            (old, "broken", button),
            (new, "broken", row_button),
            (modal, "broken"),
        ],
        f"and what goes wrong in a press discord.py routes itself gets there ({reached})",
    )

    async def nothing(interaction):
        pass

    async def handler(interaction, error):
        pass

    async def menu(interaction, message: discord.Message):
        pass

    class Handled(app_commands.Group):
        async def on_error(self, interaction, error):
            pass

    def built(group=None, own=False):
        made = app_commands.Command(name="thing", description="x", callback=nothing)
        if own:
            made.error(handler)
        if group:
            group.add_command(made)
        return made

    plain_menu, handled_menu = (app_commands.ContextMenu(name=name, callback=menu) for name in ("A", "B"))
    handled_menu.error(handler)
    asked = {
        "a command without one": (built(), False),
        "a command with one": (built(own=True), True),
        "a command in a group without one": (built(app_commands.Group(name="g", description="x")), False),
        "a command in a group with one": (built(Handled(name="g", description="x")), True),
        "a right-click app without one": (plain_menu, False),
        "a right-click app with one": (handled_menu, True),
        "no command": (None, False),
    }
    wrong = [name for name, (made, want) in asked.items() if discord_shims.handles_own_errors(made) is not want]
    check(not wrong, f"a command says whether it handles its own errors ({wrong})")


def loops():
    """loop-own-before"""

    async def turn():
        pass

    plain, waits = tasks.loop(seconds=5)(turn), tasks.loop(seconds=5)(turn)
    waits.before_loop(turn)
    check(
        discord_shims.before_loop_of(plain) is None and discord_shims.before_loop_of(waits) is turn,
        "a loop tells what it runs before its first turn",
    )


def cooldown_windows():
    """cooldown-window"""
    turn = app_commands.Cooldown(1, 60)
    turn.update_rate_limit(100.0)
    first = discord_shims.window_start(turn)
    refused = turn.update_rate_limit(130.0)
    check(
        first == 100.0 and refused == 30.0 and discord_shims.window_start(turn) == first,
        "a cooldown's window begins with the turn that opened it, and a refused one leaves it",
    )
    turn.update_rate_limit(161.0)
    check(discord_shims.window_start(turn) == 161.0, "the next turn opens a window of its own")


async def turns(count=20):
    """Lets every task that can run do so, `count` times over."""
    for _ in range(count):
        await asyncio.sleep(0)


class DiscordAnswers:
    """An aiohttp session that gives these answers in turn, and a 200 after the last, to discord.py's own HTTPClient. A number is a global rate limit of that many seconds."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    @contextlib.asynccontextmanager
    async def request(self, method, url, **options):
        self.asked.append(url.removeprefix(discord.http.Route.BASE))
        seconds = self.answers.pop(0) if self.answers else None
        body = {"id": "1", "username": "WordCounter", "discriminator": "0", "avatar": None}
        if seconds is not None:
            body = {"message": "You are being rate limited.", "retry_after": seconds, "global": True}
        answer = types.SimpleNamespace(status=200 if seconds is None else 429, reason="")
        answer.headers = {"content-type": "application/json", "Via": "1.1 google"}
        answer.text = mock.AsyncMock(return_value=json.dumps(body))
        yield answer

    async def close(self):
        pass


async def cut_off_in_a_global_limit():
    """global-limit-release"""

    async def log_in(client, *answers):
        session = DiscordAnswers(None, *answers)
        with mock.patch.object(discord.http.aiohttp, "ClientSession", lambda **options: session):
            await client.http.static_login("token")
        session.asked.clear()
        return session

    async def answered(request):
        """Whether the request gets its answer within a second."""
        try:
            async with asyncio.timeout(1):
                await request
        except TimeoutError:
            return False
        return True

    async def after_one_cut_off(client):
        """A request is given up while it waits out a global limit, as a lookup with a time limit is. Whether the next one is answered."""
        session = await log_in(client, 60.0)
        cut_off = asyncio.create_task(client.http.get_user(1))
        await turns()
        cut_off.cancel()
        await asyncio.gather(cut_off, return_exceptions=True)
        return await answered(client.http.get_user(2)), session.asked

    client = discord.Client(intents=discord.Intents.none())
    went_on, _ = await after_one_cut_off(client)
    check(not went_on, "discord.py still holds every request when the one waiting out a global limit is cut off")

    discord_shims.install_global_limit_release()
    installed = discord.http.HTTPClient.request
    discord_shims.install_global_limit_release()
    check(discord.http.HTTPClient.request is installed, "requests are wrapped once, however often it's installed")
    for login in ("the first login", "the one after it"):
        went_on, asked = await after_one_cut_off(client)
        check(went_on and asked == ["/users/1", "/users/2"], f"the next request goes through after {login} ({asked})")

    # Others still wait for a limit nobody cut off, and one of those giving up doesn't end it for the rest.
    session = await log_in(client, 0.2)
    waits_it_out = asyncio.create_task(client.http.get_user(1))
    await turns()
    held = [asyncio.create_task(client.http.get_user(number)) for number in (2, 3)]
    await turns()
    held[0].cancel()
    await turns()
    asked = list(session.asked)
    check(asked == ["/users/1"], f"a request held by a global limit that gives up doesn't let the others go ({asked})")
    check(
        await answered(asyncio.gather(waits_it_out, held[1])) and sorted(session.asked[1:]) == ["/users/1", "/users/3"],
        f"a global limit that was waited out lets the others go ({session.asked})",
    )


async def permission_lookups():
    """permission-endpoints"""
    asked, clock = [], types.SimpleNamespace(now=1000.0)
    answer = {"permissions": str(discord.Permissions(view_channel=True, connect=True).value)}
    gate = asyncio.Event()
    gate.set()

    async def request(route, **options):
        asked.append((route.method, route.url.removeprefix(route.BASE), options))
        await gate.wait()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def refused(status):
        reply = types.SimpleNamespace(status=status, reason="")
        return (discord.Forbidden if status == 403 else discord.NotFound)(reply, {"code": 50001, "message": "no"})

    bot = types.SimpleNamespace(http=types.SimpleNamespace(request=request))
    member, role = discord_shims.fetch_guild_member_permissions, discord_shims.fetch_guild_role_permissions
    channel_member = discord_shims.fetch_channel_member_permissions
    channel_role = discord_shims.fetch_channel_role_permissions
    with mock.patch.object(discord_shims, "time", types.SimpleNamespace(monotonic=lambda: clock.now)):
        discord_shims.invalidate_perm_cache()
        got = [await member(bot, 1, 7), await role(bot, 1, 8), await channel_member(bot, 1, 5, 7)]
        got += [await channel_role(bot, 1, 5, 8), await channel_member(bot, 1, 5, 7, implicit=False)]
        got.append(await channel_role(bot, 1, 5, 8, implicit=False))
        check(
            asked
            == [
                ("GET", "/guilds/1/permissions/member/7", {}),
                ("GET", "/guilds/1/permissions/role/8", {}),
                ("GET", "/channels/5/permissions/member/7", {}),
                ("GET", "/channels/5/permissions/role/8", {}),
                ("GET", "/channels/5/permissions/member/7", {"params": {"implicit": "false"}}),
                ("GET", "/channels/5/permissions/role/8", {"params": {"implicit": "false"}}),
            ],
            f"the four lookups ask at Discord's own addresses ({asked})",
        )
        check(
            all(p == discord.Permissions(view_channel=True, connect=True) for p in got), "and read the permissions back"
        )

        asked.clear()
        got[0].update(administrator=True)
        again = await member(bot, 1, 7)
        check(not asked and not again.administrator, "a second look is remembered, and nobody can change what is kept")
        clock.now += discord_shims.PERM_CACHE_TTL + 1
        await member(bot, 1, 7)
        check(len(asked) == 1, "but not for long")

        looks = {"member": (member, 7), "role": (role, 8), "channel member": (channel_member, 5, 7)}
        looks["channel role"] = (channel_role, 5, 8)
        requests = {}
        for name, (look, *ids) in looks.items():
            discord_shims.invalidate_perm_cache()
            await look(bot, 1, *ids)
            asked.clear()
            clock.now += discord_shims.PERM_CACHE_TTL + 5
            await look(bot, 1, *ids, ttl=discord_shims.PERM_CACHE_TTL + 10)
            kept = len(asked)
            await look(bot, 1, *ids, ttl=1)
            clock.now += 2
            await look(bot, 1, *ids, ttl=1)
            requests[name] = (kept, len(asked))
        check(
            set(requests.values()) == {(0, 2)},
            f"a caller says how old an answer may be, longer or shorter, in all four ({requests})",
        )

        await member(bot, 2, 7)
        asked.clear()
        discord_shims.invalidate_perm_cache(1)
        await asyncio.gather(member(bot, 1, 7), member(bot, 2, 7))
        check([path for _, path, _ in asked] == ["/guilds/1/permissions/member/7"], "one server's can be forgotten")

        asked.clear()
        discord_shims.invalidate_perm_cache()
        gate.clear()
        looks = [asyncio.create_task(member(bot, 1, 7)) for _ in range(3)]
        await turns()
        looks[0].cancel()
        await turns()
        gate.set()
        ended = await asyncio.gather(*looks, return_exceptions=True)
        check(
            len(asked) == 1 and isinstance(ended[0], asyncio.CancelledError) and ended[1] == ended[2] == got[1],
            f"looks at the same moment share one request, and one that gives up leaves the others theirs ({ended})",
        )

        asked.clear()
        discord_shims.invalidate_perm_cache()
        gate.clear()
        early = asyncio.create_task(member(bot, 1, 7))
        await turns()
        discord_shims.invalidate_perm_cache(1)
        late = asyncio.create_task(member(bot, 1, 7))
        await turns()
        gate.set()
        await asyncio.gather(early, late)
        await member(bot, 1, 7)
        check(len(asked) == 2, f"an answer asked for before the change isn't kept or shared after it ({len(asked)})")

        asked.clear()
        discord_shims.invalidate_perm_cache()
        gate.clear()
        early = asyncio.create_task(member(bot, 1, 7))
        await turns()
        discord_shims.invalidate_perm_cache(1)
        gate.set()
        await early
        await turns()
        await member(bot, 1, 7)
        check(len(asked) == 2, f"nor when nobody asked again before it came ({len(asked)})")

        for answer, kind in ((refused(403), discord.Forbidden), (refused(404), discord.NotFound), ({}, KeyError)):
            asked.clear()
            discord_shims.invalidate_perm_cache()
            tries = await asyncio.gather(member(bot, 1, 7), return_exceptions=True)
            tries += await asyncio.gather(member(bot, 1, 7), return_exceptions=True)
            check(
                len(asked) == 2 and all(isinstance(error, kind) for error in tries),
                f"a lookup that fails says so and is asked again ({kind.__name__}: {tries})",
            )

        unheard = []
        asyncio.get_running_loop().set_exception_handler(lambda _, context: unheard.append(context["message"]))
        gate.clear()
        answer = refused(403)
        left = asyncio.create_task(member(bot, 1, 7))
        await turns()
        left.cancel()
        await asyncio.gather(left, return_exceptions=True)
        gate.set()
        await turns()
        gc.collect()
        check(not unheard, f"a failure nobody waits for any more isn't reported as an unhandled one ({unheard})")

        answer, asked[:] = {"permissions": "0"}, []
        with mock.patch.object(discord_shims, "PERM_CACHE_MAX", 2):
            for user in (1, 2, 1, 3, 1, 2):
                await member(bot, 1, user)
        check([path[-1] for _, path, _ in asked] == list("1232"), f"the one unused longest makes room ({asked})")
    discord_shims.invalidate_perm_cache()
    check(
        not hasattr(discord.http.HTTPClient, "get_guild_member_permissions")
        and not hasattr(discord.Guild, "fetch_permissions_for"),
        "discord.py still can't fetch permissions, so the shim is needed",
    )


def cdn_addresses():
    """cdn-avif-animated"""
    address = discord_shims.cdn_asset_url
    cdn = "https://cdn.discordapp.com"
    still = discord.Asset._from_avatar(None, 7, "abc")
    moving = discord.Asset._from_avatar(None, 7, "a_abc")
    emoji = f"{cdn}/emojis/9"
    expected = [
        (address(still), f"{cdn}/avatars/7/abc.avif?size=1024", "a picture is asked for as AVIF, in the size it had"),
        (address(still, size=256), f"{cdn}/avatars/7/abc.avif?size=256", "or in the size asked for"),
        (address(still, fmt="webp", animated=True), f"{cdn}/avatars/7/abc.webp?size=1024", "a still one never moves"),
        (address(moving), f"{cdn}/avatars/7/a_abc.avif?size=1024", "a moving one stands still unless asked"),
        (address(moving, animated=True), f"{cdn}/avatars/7/a_abc.avif?size=1024&animated=true", "and moves when asked"),
        (address(moving, fmt="gif"), f"{cdn}/avatars/7/a_abc.gif?size=1024", "a moving one can be a GIF"),
        (address(still, fmt="gif"), f"{cdn}/avatars/7/abc.png?size=1024", "a still one has no GIF, so it is a PNG"),
        (address(moving, fmt="png", animated=True), f"{cdn}/avatars/7/a_abc.png?size=1024", "a PNG never moves"),
        (address(f"{emoji}.png"), f"{emoji}.avif", "an address works like an asset"),
        (address(f"{emoji}.gif", animated=True), f"{emoji}.avif?animated=true", "a moving emoji is told by its GIF"),
        (
            address(f"{emoji}.webp?animated=true&size=64", animated=True),
            f"{emoji}.avif?size=64&animated=true",
            "or by its address saying so",
        ),
        (address(f"{emoji}.webp?animated=true"), f"{emoji}.avif", "and stands still unless asked"),
        (address(f"{emoji}.gif?animated=true"), f"{emoji}.avif", "a GIF that says so too"),
    ]
    for got, wanted, message in expected:
        check(got == wanted, f"{message} ({got})")
    left_alone = [
        str(discord.Asset._from_default_avatar(None, 3)),
        f"{cdn}/stickers/5.png",
        f"{cdn}/attachments/1/2/cat.png?ex=1&is=2&hm=3",
        f"{cdn}/ephemeral-attachments/1/2/cat.png?ex=1&is=2&hm=3",
        f"{cdn}/soundboard-sounds/8",
        "https://media.discordapp.net/avatars/7/abc.png",
        "https://cdn.discordapp.com.example.com/avatars/7/abc.png",
        "https://example.com/abc.png",
        "",
    ]
    changed = [url for url in left_alone if address(url, size=64, animated=True) != url]
    check(not changed, f"what Discord has in one format only, has signed or doesn't host is left as it is ({changed})")
    check(address(discord.Asset._from_default_avatar(None, 3)) == left_alone[0], "a default avatar stays a PNG")
    check(address(None) is None, "no picture is no address")
    refused = []
    for options in ({"size": 100}, {"size": 8}, {"size": 8192}, {"size": 0}, {"fmt": "bmp"}):
        try:
            address(still, **options)
        except ValueError:
            refused.append(options)
    check(len(refused) == 5, f"a size or format Discord doesn't have is refused ({refused})")
    try:
        still.with_format("avif")
        check(False, "discord.py still knows no AVIF, so the shim is needed")
    except ValueError:
        check(True, "discord.py still knows no AVIF, so the shim is needed")


async def database_driver():
    """asyncmy: what the pool, the connections and the cursors keep to themselves, which keep_warm, mysql and sql_batch read"""
    pool = Pool(minsize=0, maxsize=1)
    waiting, used, closing = list(pool._free), set(pool._used), pool._closing
    pool.close()
    check((waiting, used, closing, pool._closing) == ([], set(), False, True), "asyncmy's pool tells what it holds")
    conn = Connection()
    conn._last_usage = 5.0
    check(
        conn._loop is asyncio.get_running_loop() and conn.last_usage == 5.0 and conn._stream_broken is True,
        "asyncmy's connection tells its loop, its last use (which can be moved) and a socket that is gone",
    )
    check(
        conn.cursor()._result is None and not MySQLResult(conn).has_next,
        "asyncmy's cursor tells its answer, and the answer whether another follows",
    )


# discord.py's names that WordCounter also uses for things of its own, so `self._state` is a module's own only where the module sets one itself.
SHARED_NAMES = {"_connection", "_state"}
# asyncmy's connection has a `_loop` too, and `database_driver` checks it.
OTHER_OWNERS = {("cogs/utils/keep_warm.py", "_loop"), ("cogs/utils/mysql.py", "_loop")}


# What reaches an attribute by its name in a string, whichever module it's called through.
LOOKUPS = {"attrgetter", "methodcaller", "__getattribute__"} | {
    form.format(verb) for verb in ("get", "set", "has", "del") for form in ("{}attr", "__{}attr__")
}


def names_in(tree):
    """(name, line, whether it's asked of `self`) for each attribute read, set, matched or looked up by name, also through `vars()` or `__dict__`, and each name imported from discord. A name that is put together while the code runs isn't seen."""

    def is_attribute_map(node):
        if isinstance(node, ast.Call):
            return isinstance(node.func, ast.Name) and node.func.id == "vars"
        return isinstance(node, ast.Attribute) and node.attr == "__dict__"

    for node in ast.walk(tree):
        asked = []
        if isinstance(node, ast.Attribute):
            yield node.attr, node.lineno, isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")
        elif isinstance(node, ast.Call):
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if called in LOOKUPS or is_attribute_map(getattr(node.func, "value", None)):
                asked = [part.value for part in node.args if isinstance(part, ast.Constant)]
        elif isinstance(node, ast.Subscript) and is_attribute_map(node.value) and isinstance(node.slice, ast.Constant):
            asked = [node.slice.value]
        elif isinstance(node, ast.MatchClass):
            asked = node.kwd_attrs
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "discord":
            asked = [node.module, *(name.name for name in node.names)]
        elif isinstance(node, ast.Import):
            asked = [name.name for name in node.names if name.name.split(".")[0] == "discord"]
        for name in itertools.chain.from_iterable(str(name).split(".") for name in asked):
            yield name, node.lineno, False


def is_private(name):
    return name.startswith("_") and not name.startswith("__") and name != "_"


def defined_in(tree):
    """The private names a file makes itself: functions, classes, class and module values, and attributes it sets on `self`."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            yield node.id
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
                yield node.attr


def private_uses(files, discord_names):
    """Where `files` ({name: tree}) use a private name of discord.py's that isn't theirs: one the file makes itself, or one it asks of `self` that a base class in another file makes."""
    own = {file: set(defined_in(tree)) for file, tree in files.items()}
    anywhere = set().union(*own.values())

    def is_theirs(file, name, on_self):
        if name in SHARED_NAMES:
            return on_self and name in own[file]
        return name in own[file] or (on_self and name in anywhere) or (file, name) in OTHER_OWNERS

    return [
        f"{file}:{line} {name}"
        for file, tree in files.items()
        for name, line, on_self in names_in(tree)
        if name == "parsers" or (is_private(name) and name in discord_names and not is_theirs(file, name, on_self))
    ]


def private_names_stay_here():
    """Every shim: nothing but discord_shims touches discord.py's private parts"""

    def parsed(path):
        return ast.parse(path.read_text("utf-8-sig"))

    discord_names = {"_connection"}
    for path in pathlib.Path(discord.__file__).parent.rglob("*.py"):
        tree = parsed(path)
        used = (name for name, _, _ in names_in(tree))
        discord_names.update(filter(is_private, itertools.chain([path.stem], defined_in(tree), used)))
    # discord.py uses some of Python's own too.
    discord_names -= set(dir(sys))
    planted = ast.parse(
        "from discord.app_commands.tree import _retrieve_guild_ids\n"
        "bot._connection.parsers['X'] = getattr(entry, '_target_id', None)\n"
        "setattr(loop, '_before_loop', None)\n"
        "self._state = self._mine = self._mine()\n"
        "interaction._state.store_view(view)\n"
        "self._children = bucket._window\n"
    )
    # Another file with a `_window` of its own doesn't make a cooldown's one ours, and `_children` is a base class's.
    elsewhere = ast.parse("self._window = self._children = 1")
    found = sorted(use.split(" ")[1] for use in private_uses({"x": planted, "y": elsewhere}, discord_names))
    check(
        found == ["_before_loop", "_connection", "_retrieve_guild_ids", "_state", "_target_id", "_window", "parsers"],
        f"the scan sees names that are read, set, looked up and imported ({found})",
    )
    roundabout = ast.parse(
        "from discord._types import ClientT\n"
        "vars(guild)['_channels'].clear()\n"
        "guild.__dict__.get('_members')\n"
        "operator.attrgetter('guild._roles')(member)\n"
        "object.__setattr__(message, '_edited_timestamp', None)\n"
        "match message:\n    case discord.Message(_thread=None):\n        self._connection.close()\n"
    )
    found = sorted(use.split(" ")[1] for use in private_uses({"x": roundabout, "y": planted}, discord_names))
    for name in ("_types", "_channels", "_members", "_roles", "_edited_timestamp", "_thread"):
        check(name in found, f"the scan sees `{name}` reached a roundabout way")
    check(
        found.count("_connection") == 2,
        "a file that never sets a `self._connection` of its own is asking discord.py's, as a client's subclass would",
    )
    shims = pathlib.Path(discord_shims.__file__)
    root = shims.parents[2]
    files = {
        path.relative_to(root).as_posix(): parsed(path)
        for path in (*root.glob("*.py"), *(root / "cogs").rglob("*.py"), *(root / "web").rglob("*.py"))
        if path != shims
    }
    uses = private_uses(files, discord_names)
    check(
        "main.py" in files and not uses,
        f"discord.py's private parts are touched only in discord_shims ({'; '.join(uses)})",
    )


def nothing_is_overridden():
    """Every shim: no class has a private name that a discord.py class under it has too, which would run in discord.py's place"""

    @functools.cache
    def private_names_of(kind):
        return set(filter(is_private, defined_in(ast.parse(textwrap.dedent(inspect.getsource(kind))))))

    def clashes(kinds):
        return {
            f"{kind.__name__}.{name} ({base.__qualname__})"
            for kind in kinds
            for base in kind.__mro__[1:]
            if base.__module__.split(".")[0] == "discord"
            for name in private_names_of(kind) & private_names_of(base)
        }

    class Panel(discord.ui.LayoutView):
        def _refresh(self):
            self._parent = self._mine = None

    found = clashes([Panel])
    check(found == {"Panel._refresh (BaseView)"}, f"a view's `_refresh` is discord.py's too ({found})")
    root = pathlib.Path(discord_shims.__file__).parents[2]
    kinds = []
    for path in (*root.glob("*.py"), *(root / "cogs").rglob("*.py"), *(root / "web").rglob("*.py")):
        # Importing main.py sets up the bot's log files.
        if path.name != "main.py":
            name = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
            members = vars(importlib.import_module(name)).values()
            kinds += [kind for kind in members if isinstance(kind, type) and kind.__module__ == name]
    found = clashes(kinds)
    check(stats_panel.StatsPanel in kinds and not found, f"nothing replaces a private part of discord.py ({found})")


def every_shim_is_labelled():
    """Every shim: a label that says what it waits for, and a contract test named after it here"""
    with open(discord_shims.__file__, "rb") as source:
        comments = [
            token.string[1:].strip() for token in tokenize.tokenize(source.readline) if token.type == tokenize.COMMENT
        ]
    shims, bad = [], []
    for number, comment in enumerate(comments):
        if comment.startswith("DPY-SHIM: "):
            shims.append(comment.removeprefix("DPY-SHIM: "))
            after = comments[number + 1 : number + 3]
            if [text.split(":")[0] for text in after] != ["Upstream", "Retire when"] or "https://" not in after[0]:
                bad.append(shims[-1])
    check(shims and not bad and len(set(shims)) == len(shims), f"each shim says what it waits for ({bad or shims})")
    tested = {(func.__doc__ or "").split(":")[0] for func in globals().values() if isinstance(func, types.FunctionType)}
    check(not (missing := set(shims) - tested), f"each shim has a contract test here ({missing})")


def main():
    obfuscated_channels()
    unseen_channels()
    join_welcome()
    order_of_gates()
    presses_that_go_wrong()
    asyncio.run(a_held_press())
    asyncio.run(who_is_listening())
    asyncio.run(self_check())
    asyncio.run(a_session_loading())
    asyncio.run(one_listener())
    asyncio.run(ahead_of_the_edit())
    asyncio.run(error_hooks())
    loops()
    cooldown_windows()
    asyncio.run(cut_off_in_a_global_limit())
    asyncio.run(permission_lookups())
    cdn_addresses()
    asyncio.run(database_driver())
    private_names_stay_here()
    nothing_is_overridden()
    every_shim_is_labelled()
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
