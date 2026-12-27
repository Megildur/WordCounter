"""The one place that touches discord.py's private parts, and that fills in what discord.py doesn't have yet.

Each piece is a shim: a `# DPY-SHIM: <id>` comment above it names it, links what it waits for upstream and says when it can go. Everything else in WordCounter asks this module, so an upgrade of discord.py is checked by searching for `DPY-SHIM` and running `tests/wc_private_hooks_check.py`, which has a contract test per shim and fails on a private discord.py name used anywhere else. Botzilla's `Source/Utils/DiscordShims.py` has the same names.
"""

from __future__ import annotations
import logging
from collections.abc import Callable, Iterable
from typing import Any
import discord

log = logging.getLogger(__name__)


# DPY-SHIM: channel-obfuscated-flag
# Upstream: https://github.com/Rapptz/discord.py/pull/10473
# Retire when: the pinned discord.py has `GuildChannel.is_obfuscated()` and keeps `flags` on every channel class.
# Discord sends a channel WordCounter can't see with this flag, the name below and one overwrite, instead of leaving it out. discord.py 2.7 keeps a channel's flags only on forums and threads.
OBFUSCATED_CHANNEL_FLAG = 1 << 17
OBFUSCATED_CHANNEL_NAME = "___hidden___"
_VIEW_CHANNEL = discord.Permissions(view_channel=True).value


class _TrackedOverwrites(list):
    """A channel's overwrites with the flags of the payload they came in. Channel classes have only `__slots__`, so the flags ride on a list the channel already keeps, and the copy discord.py makes before an update keeps the flags from before it."""

    __slots__ = ("channel_flags",)

    def __init__(self, items: Iterable[Any] = (), channel_flags: int = 0) -> None:
        super().__init__(items)
        self.channel_flags = channel_flags


def install_channel_obfuscation_shim() -> None:
    """Has every server channel remember its payload's flags. Call it before the gateway connects, because a channel read earlier has none. Installing twice does nothing."""
    channel_class = discord.abc.GuildChannel
    original = channel_class._fill_overwrites
    if hasattr(channel_class, "is_obfuscated") or getattr(original, "keeps_channel_flags", False):
        return

    def fill_overwrites(self: Any, data: Any) -> None:
        original(self, data)
        self._overwrites = _TrackedOverwrites(self._overwrites, int(data.get("flags") or 0))

    fill_overwrites.keeps_channel_flags = True
    channel_class._fill_overwrites = fill_overwrites


def channel_flags_value(channel: Any) -> int | None:
    """The channel's flags as Discord sent them, or None when they weren't kept."""
    flags = getattr(channel, "flags", None)
    value = getattr(flags, "value", flags)
    if isinstance(value, int):
        return value
    overwrites = getattr(channel, "_overwrites", None)
    return overwrites.channel_flags if isinstance(overwrites, _TrackedOverwrites) else None


def is_obfuscated_channel(channel: Any) -> bool:
    """Whether Discord sent this channel only as a stand-in for one WordCounter can't see, so its name, topic and overwrites aren't the real ones.

    Goes by the flag, since anyone can name a channel `___hidden___`. The name decides only for a channel whose flags weren't kept, and only with the one overwrite Discord gives a stand-in.
    """
    if channel is None:
        return False
    native = getattr(channel, "is_obfuscated", None)
    if callable(native) and isinstance(answer := native(), bool):
        return answer
    flags = channel_flags_value(channel)
    if flags is not None:
        return bool(flags & OBFUSCATED_CHANNEL_FLAG)
    guild = getattr(channel, "guild", None)
    if guild is None or getattr(channel, "name", None) != OBFUSCATED_CHANNEL_NAME:
        return False
    overwrites = getattr(channel, "overwrites", None)
    if not isinstance(overwrites, dict) or len(overwrites) != 1:
        return False
    ((target, overwrite),) = overwrites.items()
    allow, deny = overwrite.pair()
    return target.id == guild.id and allow.value == 0 and deny.value == _VIEW_CHANNEL


# DPY-SHIM: interaction-create-gate
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: discord.py has a public hook that runs before an interaction is routed, and a public way to ask whether a view or form is listening.
# Commands, autocomplete, buttons, menus and forms all pass through the INTERACTION_CREATE parser, and CommandTree.interaction_check covers only the commands, so what has to look at every one of them first wraps that parser, once, here.
INTERACTION_GATE_ORDER = ("blacklist", "startup", "expired")
# Interaction types: a press on a button or a menu, and a submitted form.
COMPONENT, MODAL_SUBMIT = 3, 5


def listening_for(state: Any, data: dict) -> bool | None:
    """Whether a view, a form or a button class is registered for the press in this raw INTERACTION_CREATE payload. None when that can't be told, as for a press that doesn't name its control. A press nobody listens for is dropped by discord.py without an answer: the menu was being replaced, had timed out, or was sent before a restart."""
    try:
        store = state._view_store
        payload = data.get("data") or {}
        custom_id = payload.get("custom_id")
        if custom_id is None:
            return None
        if data.get("type") == MODAL_SUBMIT:
            return custom_id in store._modals
        key = (int(payload.get("component_type", 0)), custom_id)
        message_id = int(data["message"]["id"]) if data.get("message") else None
        # A view sent without waiting for its message, such as followup.send without wait=True, is registered under no message, so the None bucket is checked too.
        if key in store._views.get(message_id, {}) or key in store._views.get(None, {}):
            return True
        return any(pattern.fullmatch(custom_id) for pattern in store._dynamic_items)
    except Exception:
        return None


_CHECK_ID = "wordcounter-expired-check"


class _CheckButton(discord.ui.DynamicItem[discord.ui.Button], template=f"{_CHECK_ID}:class"):
    """The button class `knows_who_listens` registers for a moment."""


def knows_who_listens(bot: Any) -> bool:
    """Registers a throwaway view, layout view, form and button class, one at a time, and makes sure `listening_for` sees each while it is there, only where it is, and not once it is gone. A discord.py whose internals differ would otherwise have presses that work answered as expired."""

    def press(custom_id: str, message_id: int = 1) -> dict:
        data = {"custom_id": custom_id, "component_type": discord.ComponentType.button.value}
        return {"type": COMPONENT, "data": data, "message": {"id": str(message_id)}}

    def sent(custom_id: str) -> dict:
        return {"type": MODAL_SUBMIT, "data": {"custom_id": custom_id}}

    def heard(register: Callable[[], None], take_out: Callable[[], None], here: dict, elsewhere: dict) -> bool:
        try:
            register()
            found = listening_for(state, here) is True and listening_for(state, elsewhere) is False
        finally:
            take_out()
        return found and listening_for(state, here) is False

    try:
        state = bot._connection
        view = discord.ui.View(timeout=None).add_item(discord.ui.Button(custom_id=_CHECK_ID))
        layout = discord.ui.LayoutView(timeout=None)
        layout.add_item(discord.ui.Container(discord.ui.ActionRow(discord.ui.Button(custom_id=_CHECK_ID))))
        form = discord.ui.Modal(title="Check", custom_id=_CHECK_ID)
        here, elsewhere = press(_CHECK_ID), press(_CHECK_ID, message_id=2)
        return (
            heard(lambda: state.store_view(view, 1), view.stop, here, elsewhere)
            and heard(lambda: state.store_view(layout, 1), layout.stop, here, elsewhere)
            and heard(lambda: state.store_view(form), form.stop, sent(_CHECK_ID), sent(f"{_CHECK_ID}:other"))
            and heard(
                lambda: state.store_dynamic_items(_CheckButton),
                lambda: state.remove_dynamic_items(_CheckButton),
                press(f"{_CHECK_ID}:class"),
                here,
            )
        )
    except Exception:
        return False


class InteractionPress:
    """One interaction on its way through the gates: its raw payload, and what the gates share about it."""

    __slots__ = ("_chain", "_listening", "data", "passed", "state")
    _UNREAD = object()

    def __init__(self, chain: _InteractionGates, data: dict) -> None:
        self._chain = chain
        self.state = chain.state
        self.data = data
        # The names of the gates that have looked at it.
        self.passed: set[str] = set()
        self._listening: Any = self._UNREAD

    @property
    def listening(self) -> bool | None:
        """`listening_for` this press, read once, so every gate goes by the same answer."""
        if self._listening is self._UNREAD:
            self._listening = listening_for(self.state, self.data)
        return self._listening

    def look_again(self) -> bool | None:
        """`listening` as it is now, for a gate that kept the press a moment."""
        self._listening = self._UNREAD
        return self.listening

    def go_on(self) -> None:
        """Sends a press that a gate took on its way after all: through the gates it hasn't been to, then to discord.py."""
        self._chain.pass_on(self)

    def interaction(self, log: logging.Logger, problem: str) -> discord.Interaction | None:
        """The interaction, for a gate that answers it. None, with `problem` in the gate's own `log`, when discord.py can't make one from this payload."""
        try:
            return discord.Interaction(data=self.data, state=self.state)
        except Exception:
            log.warning(problem, exc_info=True)
            return None


InteractionGate = Callable[[InteractionPress], bool | None]


class _InteractionGates:
    """The parser that stands in for discord.py's: runs each gate in INTERACTION_GATE_ORDER, whatever order they were added in, and hands the press on to discord.py unless a gate took it."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.original = state.parsers["INTERACTION_CREATE"]
        self.gates: dict[str, InteractionGate] = {}

    def __call__(self, data: dict) -> None:
        self.pass_on(InteractionPress(self, data))

    def pass_on(self, press: InteractionPress) -> None:
        for name, gate in list(self.gates.items()):
            if name in press.passed:
                continue
            press.passed.add(name)
            # discord.py doesn't catch errors in a parser; one would drop the gateway connection.
            try:
                if gate(press):
                    return
            except Exception:
                log.exception("The %s gate failed on an interaction, which goes on without it", name)
        self.original(press.data)


def add_interaction_gate(bot: Any, name: str, gate: InteractionGate) -> None:
    """Has `gate` look at every interaction before discord.py does; a gate that returns True took it, so nothing after it runs. `name` is one of INTERACTION_GATE_ORDER, which says when it runs; a name that is there already keeps the gate it has."""
    state = bot._connection
    chain = getattr(state, "interaction_gates", None)
    if chain is None:
        # Kept on the connection as well, so it's found when something else wraps the parser after it.
        chain = state.interaction_gates = _InteractionGates(state)
        state.parsers["INTERACTION_CREATE"] = chain
    gates = {name: gate} | chain.gates
    chain.gates = {known: gates[known] for known in sorted(gates, key=INTERACTION_GATE_ORDER.index)}


def remove_interaction_gate(bot: Any, name: str) -> None:
    """Takes a gate out. After the last one, discord.py gets its own parser back, unless something else wrapped it meanwhile: then the empty chain stays and lets everything through."""
    state = bot._connection
    chain = getattr(state, "interaction_gates", None)
    if chain is None:
        return
    chain.gates.pop(name, None)
    if not chain.gates and state.parsers.get("INTERACTION_CREATE") is chain:
        state.parsers["INTERACTION_CREATE"] = chain.original
        del state.interaction_gates


def has_interaction_gate(source: Any, name: str) -> bool:
    """Whether the gate is installed, asked of the bot or of one of its interactions."""
    state = getattr(source, "_connection", None) or getattr(source, "_state", None)
    return name in getattr(getattr(state, "interaction_gates", None), "gates", ())


# DPY-SHIM: session-loading
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: discord.py has a public way to ask whether a new gateway session is still filling its servers.
# `is_ready()` stays True while a reconnect that opens a new session empties the servers and fills them again. discord.py keeps the task that does it until it ends.
def session_loading(bot: Any) -> bool:
    """Whether the servers of a gateway session that began are still being loaded."""
    return getattr(bot._connection, "_ready_task", None) is not None
