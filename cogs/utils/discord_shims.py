"""The one place that touches discord.py's private parts, and that fills in what discord.py doesn't have yet.

Each piece is a shim: a `# DPY-SHIM: <id>` comment above it names it, links what it waits for upstream and says when it can go. Everything else in WordCounter asks this module, so an upgrade of discord.py is checked by searching for `DPY-SHIM` and running `tests/wc_private_hooks_check.py`, which has a contract test per shim and fails on a private discord.py name used anywhere else. A shim that Botzilla needs too has the same id and names in its `Source/Utils/DiscordShims.py`.
"""

from __future__ import annotations
import asyncio
import functools
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import parse_qsl, urlencode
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
        # A view sent without waiting for its message, such as followup.send without wait=True, is registered under no message, so the None bucket is checked too. A control taken out of its view stays filed, but discord.py drops its presses.
        for filed in (store._views.get(message_id, {}), store._views.get(None, {})):
            if key in filed:
                return filed[key].view is not None
        return any(pattern.fullmatch(custom_id) for pattern in store._dynamic_items)
    except Exception:
        return None


def panel_moved_on(state: Any, data: dict) -> bool:
    """Whether the control pressed in this raw payload belongs to a panel that is still up on its message with other controls: one filed for that message that has been taken out of its view, or one whose id shares the code before the first colon with them (`SteadyIds`)."""
    try:
        custom_id = str(data["data"]["custom_id"])
        code, colon, _ = custom_id.partition(":")
        filed = state._view_store._views.get(int(data["message"]["id"]), {})
        up = [other for (_, other), item in filed.items() if item.view is not None]
        taken_out = bool(up) and custom_id not in up and any(other == custom_id for _, other in filed)
        return taken_out or bool(colon) and any(other.startswith(f"{code}:") for other in up)
    except Exception:
        return False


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
                # Without the blacklist's answer the press could be a banned person's, so it ends here. The other gates only answer early or dead presses, and one that works is worth more than their answer.
                if name == "blacklist":
                    log.exception("The blacklist gate failed on an interaction, which is dropped")
                    return
                log.exception("The %s gate failed on an interaction, which goes on without it", name)
        self.original(press.data)


def add_interaction_gate(bot: Any, name: str, gate: InteractionGate) -> None:
    """Has `gate` look at every interaction before discord.py does; a gate that returns True took it, so nothing after it runs. `name` is one of INTERACTION_GATE_ORDER, which says when it runs, and any other raises ValueError; a name that is there already keeps the gate it has."""
    if name not in INTERACTION_GATE_ORDER:
        raise ValueError(f"No place in INTERACTION_GATE_ORDER for a gate called {name!r}")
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


# DPY-SHIM: blacklist-schedule-event
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: discord.py has a public way to send an event to chosen listeners only.
# `dispatch` sends an event to every listener, and a banned member's may only reach the cogs that act on them.
def send_event(bot: Any, listener: Callable[..., Any], name: str, *args: Any, **kwargs: Any) -> None:
    """Runs one listener for an event, in a task of its own that reports its errors like any other listener's."""
    bot._schedule_event(listener, name, *args, **kwargs)


# DPY-SHIM: view-pre-edit-register
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: discord.py can register a view for a message publicly before the edit that shows it.
# discord.py listens to an edited-in view only once Discord has answered the edit. `Client.add_view` takes persistent views only.
def listen_on_message(interaction: Any, view: discord.ui.view.BaseView, message_id: int) -> None:
    """Has discord.py send presses on the message to `view` from now on. Doing it again later only restarts the view's timeout."""
    interaction._state.store_view(view, message_id)


# DPY-SHIM: error-handler-hooks
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: discord.py has a global error handler for views and forms, and a public way to ask whether a command handles its own errors.
# The hooks replace `on_error` on the BaseView and Modal classes themselves, so every view and form reports through them unless it defines its own.
def install_error_hooks(tree: Any, *, command: Any, component: Any, form: Any) -> Callable[[], None]:
    """Sends errors to `command(interaction, error)`, `component(view, interaction, error, item)` and `form(modal, interaction, error)`. Returns what takes them off again: the ones installed before serve on, unless they were taken off too, and handlers installed since are left alone."""
    places = (tree, discord.ui.view.BaseView, discord.ui.Modal)

    async def on_command_error(interaction: Any, error: Exception) -> None:
        await command(interaction, error)

    # Plain functions, because only those become methods of the view or form they are called on.
    async def on_view_error(view: Any, interaction: Any, error: Exception, item: Any) -> None:
        await component(view, interaction, error, item)

    async def on_form_error(modal: Any, interaction: Any, error: Exception) -> None:
        await form(modal, interaction, error)

    ours: tuple[Any, ...] = (on_command_error, on_view_error, on_form_error)
    for place, handler in zip(places, ours):
        handler.installed_over = place.on_error
        place.on_error = handler

    def put_back() -> None:
        for handler in ours:
            handler.taken_off = True
        for place in places:
            while getattr(place.on_error, "taken_off", False):
                place.on_error = place.on_error.installed_over

    return put_back


def handles_own_errors(command: Any) -> bool:
    """Whether the app command, or a group or cog it is in, has an error handler of its own. discord.py runs `tree.on_error` after that one."""
    has_handler = getattr(command, "_has_any_error_handlers", None)
    return has_handler is not None and has_handler()


# DPY-SHIM: loop-own-before
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: `tasks.Loop` tells publicly which `before_loop` it has.
# A loop has room for one `before_loop`, so adding a wait means running the loop's own first.
def before_loop_of(loop: Any) -> Callable[..., Any] | None:
    """The coroutine function the loop runs before its first turn, or None."""
    return loop._before_loop


# DPY-SHIM: cooldown-window
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: `app_commands.Cooldown` tells publicly when its window began.
# A turn is given back only while nobody has taken a later one, and `Cooldown` tells what is left, not whose window it is.
def window_start(cooldown: Any) -> float:
    """When the cooldown's current window began, by the clock its turns are taken with. Each new window has another start."""
    return cooldown._window


# DPY-SHIM: global-limit-release
# Upstream: nothing proposed yet (https://github.com/Rapptz/discord.py/issues)
# Retire when: `HTTPClient.request` lets the other requests go when the one that waits out a global rate limit is cancelled.
# discord.py holds every request until the one that hit the global limit has waited it out. A time limit that cuts that one off would leave them all held until the bot restarts.
class _GlobalLimit(asyncio.Event):
    """discord.py's "no global limit now" event, which remembers the task that waits the limit out."""

    waited_out_by: asyncio.Task[Any] | None = None

    def clear(self) -> None:
        super().clear()
        self.waited_out_by = asyncio.current_task()


def install_global_limit_release() -> None:
    """Has a request that is cut off while it waits out a global rate limit let the others go. Discord answers the next one with what is left of the limit, and that one waits it out. Installing twice does nothing."""
    http_class = discord.http.HTTPClient
    original = http_class.request
    if getattr(original, "releases_global_limit", False):
        return

    @functools.wraps(original)
    async def request(self: Any, route: Any, **options: Any) -> Any:
        # Every login makes a new event. One that holds requests is left alone, because they wait on it.
        if not isinstance(self._global_over, _GlobalLimit) and self._global_over.is_set():
            self._global_over = _GlobalLimit()
            self._global_over.set()
        limit = self._global_over
        try:
            return await original(self, route, **options)
        finally:
            if not limit.is_set() and getattr(limit, "waited_out_by", None) is asyncio.current_task():
                limit.set()

    request.releases_global_limit = True
    http_class.request = request


# DPY-SHIM: permission-endpoints
# Upstream: https://github.com/Rapptz/discord.py/pull/10545
# Retire when: the pinned discord.py has `fetch_permissions_for` on servers and channels.
# Discord works out what someone may do where the cache can't: in a channel WordCounter sees only as hidden, or a thread whose parent isn't cached. Each look is a request, so a check that runs often keeps working it out from the cache.
PERM_CACHE_TTL = 15.0
PERM_CACHE_MAX = 2000
_perm_cache: OrderedDict[tuple, tuple[float, int]] = OrderedDict()
_perm_inflight: dict[tuple, asyncio.Task[int]] = {}


async def _fetch_perms_cached(
    key: tuple, bot: Any, route: discord.http.Route, params: dict[str, str] | None = None, *, ttl: float | None = None
) -> discord.Permissions:
    """What the route answers, kept for `ttl` seconds (PERM_CACHE_TTL by default) under `key`, whose second part is the server's ID. Looks at the same moment share one request, and a failed one is never kept."""
    kept = _perm_cache.get(key)
    if kept is not None and time.monotonic() - kept[0] < (PERM_CACHE_TTL if ttl is None else ttl):
        _perm_cache.move_to_end(key)
        return discord.Permissions(kept[1])
    task = _perm_inflight.get(key)
    if task is None:

        async def ask() -> int:
            answer = await (bot.http.request(route, params=params) if params else bot.http.request(route))
            return int(answer["permissions"])

        def done(ended: asyncio.Task[int]) -> None:
            # Reading the error here keeps asyncio from reporting it when everyone who asked has given up.
            failed = ended.cancelled() or ended.exception() is not None
            if _perm_inflight.get(key) is not ended:
                return
            del _perm_inflight[key]
            if not failed:
                _perm_cache[key] = (time.monotonic(), ended.result())
                _perm_cache.move_to_end(key)
                while len(_perm_cache) > PERM_CACHE_MAX:
                    _perm_cache.popitem(last=False)

        task = _perm_inflight[key] = asyncio.create_task(ask())
        task.add_done_callback(done)
    # Someone who stops waiting must not take the answer from the others.
    return discord.Permissions(await asyncio.shield(task))


def invalidate_perm_cache(guild_id: int | None = None) -> None:
    """Forgets what was fetched for the server, or for all of them. An answer still on its way was worked out before the change, so it is neither kept nor given to anyone who asks from now on."""
    for kept in (_perm_cache, _perm_inflight):
        for key in [key for key in kept if guild_id is None or key[1] == guild_id]:
            del kept[key]


async def fetch_guild_member_permissions(
    bot: Any, guild_id: int, user_id: int, *, ttl: float | None = None
) -> discord.Permissions:
    """The member's server-wide permissions, asked from Discord. Raises discord.py's own errors, and the caller sets a time limit."""
    route = discord.http.Route(
        "GET", "/guilds/{guild_id}/permissions/member/{user_id}", guild_id=guild_id, user_id=user_id
    )
    return await _fetch_perms_cached(("gm", guild_id, user_id), bot, route, ttl=ttl)


async def fetch_guild_role_permissions(
    bot: Any, guild_id: int, role_id: int, *, ttl: float | None = None
) -> discord.Permissions:
    """The role's server-wide permissions, asked from Discord. Raises discord.py's own errors, and the caller sets a time limit."""
    route = discord.http.Route(
        "GET", "/guilds/{guild_id}/permissions/role/{role_id}", guild_id=guild_id, role_id=role_id
    )
    return await _fetch_perms_cached(("gr", guild_id, role_id), bot, route, ttl=ttl)


async def fetch_channel_member_permissions(
    bot: Any, guild_id: int, channel_id: int, user_id: int, *, implicit: bool = True, ttl: float | None = None
) -> discord.Permissions:
    """The member's permissions in the channel, asked from Discord; a thread answers with its parent's. WordCounter needs View Channel there, and Connect in a voice channel, or this raises Forbidden. `implicit` also takes away what a missing permission makes useless, which Discord never does for a bot. The caller sets a time limit."""
    route = discord.http.Route(
        "GET", "/channels/{channel_id}/permissions/member/{user_id}", channel_id=channel_id, user_id=user_id
    )
    key = ("cm", guild_id, channel_id, user_id, implicit)
    return await _fetch_perms_cached(key, bot, route, None if implicit else {"implicit": "false"}, ttl=ttl)


async def fetch_channel_role_permissions(
    bot: Any, guild_id: int, channel_id: int, role_id: int, *, implicit: bool = True, ttl: float | None = None
) -> discord.Permissions:
    """The role's permissions in the channel, asked from Discord, with the same needs and the same `implicit` as `fetch_channel_member_permissions`."""
    route = discord.http.Route(
        "GET", "/channels/{channel_id}/permissions/role/{role_id}", channel_id=channel_id, role_id=role_id
    )
    key = ("cr", guild_id, channel_id, role_id, implicit)
    return await _fetch_perms_cached(key, bot, route, None if implicit else {"implicit": "false"}, ttl=ttl)


# DPY-SHIM: cdn-avif-animated
# Upstream: https://github.com/Rapptz/discord.py/pull/10650 (our open PR, for AVIF; `master` has animated WebP already)
# Retire when: `discord.Asset` can give an AVIF address and one with `animated=true`.
# discord.py refuses AVIF, both in `Asset.replace` and in a picture it uploads, so these addresses are for browsers and never for a file handed back to it.
_CDN = "https://cdn.discordapp.com/"
_CDN_FORMATS = frozenset({"avif", "webp", "png", "jpg", "jpeg", "gif"})
# Default avatars and stickers have one format each, and a sent file's address is signed as it is.
_CDN_FIXED = ("embed/avatars/", "stickers/", "attachments/", "ephemeral-attachments/")


def cdn_asset_url(
    asset_or_url: discord.Asset | str | None, *, fmt: str = "avif", size: int | None = None, animated: bool = False
) -> str | None:
    """The picture's address on Discord's CDN in another format, or the address as it is when Discord has no other. `size` is a power of two from 16 to 4096, and the address keeps its own without one. `animated` keeps a moving picture moving as AVIF or WebP; a GIF always moves, and a still picture has none, so it becomes a PNG."""
    if fmt not in _CDN_FORMATS:
        raise ValueError(f"Discord's CDN has no {fmt} pictures")
    if size is not None and not (16 <= size <= 4096 and size.bit_count() == 1):
        raise ValueError(f"a size is a power of two from 16 to 4096, not {size}")
    if asset_or_url is None:
        return None
    url = str(asset_or_url)
    address, _, query = url.partition("?")
    path = address.removeprefix(_CDN)
    stem, _, ending = address.rpartition(".")
    if path == address or path.startswith(_CDN_FIXED) or ending.lower() not in _CDN_FORMATS:
        return url
    options = dict(parse_qsl(query))
    moves = options.pop("animated", "") == "true" or ending.lower() == "gif" or stem.rpartition("/")[2].startswith("a_")
    if fmt == "gif" and not moves:
        fmt = "png"
    if size is not None:
        options["size"] = str(size)
    if animated and moves and fmt in ("avif", "webp"):
        options["animated"] = "true"
    return f"{stem}.{fmt}" + (f"?{urlencode(options)}" if options else "")
