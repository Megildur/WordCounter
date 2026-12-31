"""One message with buttons, for tests: its view is kept by discord.py's own view store and its presses are sent through discord.py's own `dispatch_view`, so a press that no view would answer in Discord isn't answered here either. Only the requests to Discord are stand-ins.

- `Message(state, view)` puts `view` up; `on_screen` is the view Discord shows, `edits` every view an edit put there.
- `message.press(label)` presses a button on the screen (or `custom_id=` one that isn't there now, `values=` a menu), and `await press.done()` waits for whatever it started.
- `message.submit(press)` sends in the form a press opened, and `message.expire(view)` ends a view's time.
- `message.gate = asyncio.Event()` holds edits back until it is set. `message.fail = error` makes the next edit raise it.
"""

import asyncio
import types
from typing import Any

import discord

_KINDS = discord.InteractionResponseType


def http_error(status: int, code: int, text: str = "refused") -> discord.HTTPException:
    kind = discord.NotFound if status == 404 else discord.HTTPException
    return kind(types.SimpleNamespace(status=status, reason=text), {"code": code, "message": text})


def words(view: Any) -> str:
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def controls(view: Any) -> list[Any]:
    return [i for i in view.walk_children() if hasattr(i, "custom_id")]


class Shown:
    """Stands for whichever panel a `SectionMenu`'s message shows: what is read from it, set on it or called on it goes to `menu.current`, for tests that press one control after another."""

    def __init__(self, menu: Any) -> None:
        object.__setattr__(self, "_menu", menu)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._menu.current, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._menu.current, name, value)


class _Response:
    def __init__(self, press: Press) -> None:
        self.press = press
        self.type: discord.InteractionResponseType | None = None
        self.modal: Any = None

    def is_done(self) -> bool:
        return self.type is not None

    def _answer(self, kind: discord.InteractionResponseType) -> None:
        if self.is_done():
            raise discord.InteractionResponded(self.press)
        if self.press.too_late:
            raise http_error(404, 10062, "Unknown interaction")
        self.type = kind

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self._answer(_KINDS.deferred_channel_message if thinking else _KINDS.deferred_message_update)

    async def edit_message(self, *, view: Any, **kwargs: Any) -> None:
        if self.is_done():
            raise discord.InteractionResponded(self.press)
        if self.press.too_late:
            raise http_error(404, 10062, "Unknown interaction")
        await self.press.shown_on.edit(view, kwargs)
        self.type = _KINDS.message_update

    async def send_message(self, *, view: Any = None, ephemeral: bool = False, **kwargs: Any) -> None:
        self._answer(_KINDS.channel_message)
        self.press.told.append(words(view))

    async def send_modal(self, modal: Any) -> None:
        self._answer(_KINDS.modal)
        self.modal = modal
        self.press._state.store_view(modal)


class Press:
    """An interaction on the message, with what it was answered."""

    type = discord.InteractionType.component

    def __init__(self, shown_on: Message, data: dict[str, Any], user: Any, *, too_late: bool = False) -> None:
        self.shown_on = shown_on
        self.data = data
        self.user = user
        self.too_late = too_late
        self.message = types.SimpleNamespace(id=shown_on.id)
        self._state = shown_on.state
        self.client = shown_on.client
        self.guild = getattr(user, "guild", None)
        self.guild_id = getattr(self.guild, "id", None)
        self.channel = shown_on.channel
        self.extras: dict[str, Any] = {}
        self.command = None
        self.id = 1001
        self.created_at = discord.utils.utcnow()
        self.told: list[str] = []
        self.response = _Response(self)
        self.followup = types.SimpleNamespace(send=self._follow_up)

    async def _follow_up(self, *, view: Any = None, **kwargs: Any) -> None:
        self.told.append(words(view))

    async def edit_original_response(self, *, view: Any, **kwargs: Any) -> None:
        if self.too_late:
            raise http_error(404, 10062, "Unknown interaction")
        await self.shown_on.edit(view, kwargs)

    async def done(self) -> None:
        """Waits for every press, form and timeout still being handled on any message (10 seconds at most, so nothing can hang)."""
        while handling := [t for t in asyncio.all_tasks() if t.get_name().startswith("discord-ui-")]:
            if not (await asyncio.wait(handling, timeout=10))[0]:
                return


class Message:
    # The channel it is in, which its presses come from.
    channel: Any = None

    def __init__(self, state: Any, view: Any, *, user: Any = None, client: Any = None, message_id: int = 555) -> None:
        self.state = state
        self.client = client
        self.id = message_id
        self.user = user or types.SimpleNamespace(id=42, guild_permissions=discord.Permissions.all())
        self.edits: list[Any] = []
        self.sent_with: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.fail: BaseException | None = None
        self._put_up(view)

    def _put_up(self, view: Any) -> None:
        view.to_components()
        self.on_screen = view
        self.drawn = [(getattr(c, "label", None), c.type.value, c.custom_id) for c in controls(view)]
        if not view.is_finished() and view.is_dispatchable():
            self.state.store_view(view, self.id)

    async def edit(self, view: Any, kwargs: dict[str, Any]) -> None:
        if self.gate is not None:
            await self.gate.wait()
        failure, self.fail = self.fail, None
        if failure is not None:
            raise failure
        self.edits.append(view)
        self.sent_with.append(kwargs)
        self._put_up(view)

    def id_of(self, label: str) -> str:
        """The id Discord has for the button the screen shows, which stays the old one while an edit is on its way."""
        return next(custom_id for name, _, custom_id in self.drawn if name == label)

    def heard(self, custom_id: str, component_type: int = 2) -> bool:
        """Whether a press on the control would reach a view."""
        item = self.state._view_store._views.get(self.id, {}).get((component_type, custom_id))
        return item is not None and item.view is not None

    def press(
        self,
        label: str = "",
        *,
        custom_id: str | None = None,
        values: tuple[str, ...] | None = None,
        user: Any = None,
        too_late: bool = False,
    ) -> Press:
        pressed = custom_id or self.id_of(label)
        # A select of channels, roles or members is a kind of its own, and the view store looks for the ID together with the kind.
        kind = next((kind for _, kind, name in self.drawn if name == pressed), 2 if values is None else 3)
        data: dict[str, Any] = {"custom_id": pressed, "component_type": kind}
        if values is not None:
            data["values"] = list(values)
        press = Press(self, data, user or self.user, too_late=too_late)
        self.state._view_store.dispatch_view(kind, data["custom_id"], press)
        return press

    def submit(self, opened_by: Press, *, too_late: bool = False) -> Press:
        """Sends in the form `opened_by` was answered with, as it was filled in when it opened."""
        form = opened_by.response.modal
        press = Press(self, {"custom_id": form.custom_id, "components": []}, opened_by.user, too_late=too_late)
        press.type = discord.InteractionType.modal_submit
        self.state._view_store.dispatch_modal(form.custom_id, press, [], {})
        return press

    def expire(self, view: Any) -> None:
        """What discord.py does when nobody has pressed anything for the view's whole timeout."""
        view._dispatch_timeout()
