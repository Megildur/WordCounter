"""Error handling for slash commands, context menus, buttons, selects and modals.

`ErrorHandler.cog_load` replaces the command tree's `on_error` and discord.py's view and modal `on_error` hooks, so every failure is logged with who ran what and where, under a short reference (one that belongs to an outage is counted by `OutageLogFilter` instead), and the person gets an `ErrorDisplayView` (not for an expired interaction). What the person did or may not do, such as a cooldown, is one plain log line and a plain card without a reference. The reply is private, also after a public defer, where the "thinking" message is taken away first; when Discord or the network doesn't let that be made sure, the message holds nothing private. Only an administrator of one of the owner's servers, or WordCounter's owner, sees the exception text and a button for the full traceback, because those can name file paths, the database host and library versions. Everyone else gets a plain message and the reference.
"""

from __future__ import annotations
import asyncio
import io
import logging
import secrets
import traceback
from typing import Any
import discord
from discord import app_commands
from discord.ext import commands
from discord.ui import ActionRow, Container, LayoutView, Separator, TextDisplay
from cogs.utils import discord_shims
from cogs.utils.allowed_guilds import REFUSED_TEXT, REFUSED_TITLE, AdministratorsOnly, interaction_is_allowed_admin
from cogs.utils.components import (
    ERROR_COLOR,
    NEUTRAL_COLOR,
    AuthorOnlyView,
    clip_text,
    code_span,
    error_view,
    fit_container_text,
    is_hidden,
    make_button,
    make_room,
)
from cogs.utils.config import SUPPORT_EMAIL, SUPPORT_URL
from cogs.utils.redact import redact_secrets
from cogs.utils.resilience import DISCORD_REST_ERRORS, is_transient_error

log = logging.getLogger("Errors")

# Past this many characters, as a code block shows it, the traceback is sent as a file, with only its end shown in the message, since a message holds 4000 characters of text.
INLINE_TRACEBACK_LIMIT = 3500
# How much of the exception text the error card shows. A database error can quote a whole statement; the traceback has all of it.
DETAILS_LIMIT = 1500


def in_code_block(text: str) -> str:
    """The text with an invisible space between backticks, so none of its own can end the code block it is shown in."""
    return text.replace("``", "`\u200b`")


class TracebackView(LayoutView):
    def __init__(self, traceback_str: str, file: discord.File | None = None) -> None:
        super().__init__(timeout=None)
        container = Container(accent_colour=NEUTRAL_COLOR)
        if file is None:
            container.add_item(TextDisplay(f"### Full traceback\n```py\n{in_code_block(traceback_str)}\n```"))
        else:
            container.add_item(
                TextDisplay(
                    f"### Full traceback\nThe end of it is below. The whole thing is attached.\n```py\n{in_code_block(traceback_str[-1800:])}\n```"
                )
            )
            container.add_item(discord.ui.File(file))
        self.add_item(container)
        self.stop()


class ErrorDisplayView(AuthorOnlyView):
    """The error message shown to the user, with a link to the support server and, when there is a traceback, a button that sends it privately. Only the person who hit the error can press it."""

    def __init__(
        self,
        title: str,
        description: str,
        traceback_str: str = "",
        author_id: int | None = None,
        reference: str = "",
    ) -> None:
        super().__init__(
            author_id=author_id,
            denied_message="Only the person who hit this error can see the traceback.",
        )
        self.traceback_str = traceback_str

        container = Container(accent_colour=ERROR_COLOR)
        container.add_item(TextDisplay(f"### {title}\n{description}"))
        container.add_item(Separator(spacing=discord.SeparatorSpacing.large))
        support = f"If this keeps happening, let the developer, Brandon, know in the [support server]({SUPPORT_URL}) or at {SUPPORT_EMAIL}."
        container.add_item(TextDisplay(f"{support}\n-# Reference: {reference}" if reference else support))
        fit_container_text(container)
        if traceback_str:
            container.add_item(Separator())
            container.add_item(ActionRow(make_button("Show traceback", callback=self._on_show_traceback)))
        self.add_item(container)
        if not traceback_str:
            self.stop()

    async def _on_show_traceback(self, interaction: discord.Interaction) -> None:
        attached = {}
        if not await can_see_details(interaction):
            view = error_view(
                "Only WordCounter's owner or an active administrator in an allowed server can view tracebacks."
            )
        elif len(in_code_block(self.traceback_str)) <= INLINE_TRACEBACK_LIMIT:
            view = TracebackView(self.traceback_str)
        else:
            file = discord.File(io.BytesIO(self.traceback_str.encode("utf-8")), filename="traceback.txt")
            view, attached = TracebackView(self.traceback_str, file), {"file": file}
        try:
            await interaction.response.send_message(view=view, ephemeral=True, **attached)
        except DISCORD_REST_ERRORS:
            log.warning("Could not show a traceback", exc_info=True)


# How long the owner check may wait when discord.py hasn't fetched the owner yet (a cold start), so the error reply still goes out inside Discord's 3 seconds.
OWNER_LOOKUP_SECONDS = 1.0


async def can_see_details(interaction: discord.Interaction) -> bool:
    """Whether the person may see an error's exception text and traceback: an active administrator in one of the servers the owner commands exist in, or the bot's owner anywhere (as in Botzilla's Errors.py). A failed or slow owner lookup counts as no."""
    if interaction_is_allowed_admin(interaction):
        return True
    if interaction.user is None:
        return False
    try:
        return bool(await asyncio.wait_for(interaction.client.is_owner(interaction.user), OWNER_LOOKUP_SECONDS))
    except Exception:
        log.debug("Owner lookup failed while handling an error", exc_info=True)
        return False


def original_of(error: BaseException) -> BaseException:
    """The error behind discord.py's wrapper: `.original` of a command that raised, and the cause of an option whose own code raised while it was turned into what the command takes."""
    if isinstance(error, app_commands.TransformerError) and error.__cause__ is not None:
        return error.__cause__
    return getattr(error, "original", error)


def is_expected(error: BaseException) -> bool:
    """Whether the error is something the person did or may not do, which needs an answer and no developer."""
    return isinstance(
        original_of(error),
        (
            app_commands.MissingPermissions,
            app_commands.BotMissingPermissions,
            app_commands.CommandOnCooldown,
            app_commands.CheckFailure,
            app_commands.TransformerError,
        ),
    )


def is_outdated(error: BaseException) -> bool:
    """Whether Discord sent a command as an older or a newer version of WordCounter had it, which lasts until the commands are synced and the person's app has loaded them."""
    return isinstance(error, (app_commands.CommandNotFound, app_commands.CommandSignatureMismatch))


def format_error_details(error: BaseException, detailed: bool = False) -> tuple[str, str, str]:
    """Returns (title, description, full traceback) for an error, with the secrets in them hidden (`redact_secrets`).

    discord.py wraps an exception raised in a command, so the traceback and the Discord API checks use the one behind it (`original_of`). Missing permissions, cooldowns, failed checks, options that can't be used, commands Discord has an older version of, Discord API errors and something that can't be reached right now get plain explanations. Anything else says that it was saved, and only with `detailed` shows its type and the start of its message, which can name file paths or the database host.
    """
    original = original_of(error)
    full_traceback = "".join(traceback.format_exception(type(original), original, original.__traceback__)).strip()
    if not full_traceback:
        full_traceback = f"{type(original).__name__}: {original}"
    full_traceback = redact_secrets(full_traceback)

    if isinstance(original, (app_commands.MissingPermissions, app_commands.BotMissingPermissions)):
        # Discord's settings say server where its API says guild.
        missing = ", ".join(
            perm.replace("_", " ").title().replace("Guild", "Server") for perm in original.missing_permissions
        )
        if isinstance(original, app_commands.MissingPermissions):
            return "Missing permissions", f"You need these permissions to use this command: `{missing}`", full_traceback
        return "Bot is missing permissions", f"WordCounter needs these permissions here: `{missing}`", full_traceback
    if isinstance(original, app_commands.CommandOnCooldown):
        return "Slow down", f"Try again in {original.retry_after:.1f}s.", full_traceback
    if isinstance(original, AdministratorsOnly):
        return REFUSED_TITLE, REFUSED_TEXT, full_traceback
    if isinstance(original, app_commands.CheckFailure):
        return (
            "Can't use that here",
            "This command isn't available here, or you don't meet its requirements.",
            full_traceback,
        )
    if isinstance(original, app_commands.TransformerError):
        return (
            "Can't use that option",
            "One of the options can't be used here, such as someone who isn't in this server or a channel that is gone. Pick another one and try again.",
            full_traceback,
        )
    if is_outdated(error):
        return (
            "This command has changed",
            "Discord is still showing an older version of it. Restart Discord, or try again later.",
            full_traceback,
        )
    if isinstance(original, discord.HTTPException):
        if original.status == 403:
            description = "Discord blocked the request. The bot is probably missing a permission or is below a role it needs to manage."
        elif original.status == 404:
            description = "The channel, message or member it needed couldn't be found."
        elif original.status == 429:
            description = "Discord is rate limiting this action. Wait a moment and try again."
        elif original.status >= 500:
            description = "Discord is having trouble right now. Try again later."
        elif detailed:
            answer = clip_text(redact_secrets(original.text or str(original)), DETAILS_LIMIT)
            description = f"Discord returned an error:\n> {code_span(answer)}"
        else:
            description = f"Discord returned an error ({original.status}). Try again in a moment."
        return "Discord API error", description, full_traceback
    if is_transient_error(original):
        return (
            "Temporarily unavailable",
            "WordCounter can't reach something it needs right now. Try again in a moment.",
            full_traceback,
        )

    if not detailed:
        return (
            "Something went wrong",
            "That couldn't be finished. The details were saved so the developer can look into it.",
            full_traceback,
        )
    details = clip_text(redact_secrets(str(original)).strip(), DETAILS_LIMIT) or "No details were given."
    return "Something went wrong", f"`{type(original).__name__}`: {details}", full_traceback


async def drop_thinking_message(interaction: discord.Interaction) -> bool:
    """After a public defer the first follow-up replaces Discord's "thinking" message and can't be private, so an error that arrives while that message is still there takes it away first (`make_room`). A reply that already holds real content, or that is private already, is left alone. Returns whether the next follow-up is sure to be private: False when Discord wouldn't say or the message can't be taken away. This runs while an error is being reported, so whatever it hits is swallowed."""
    try:
        original = await interaction.original_response()
        if original.flags.loading and not original.flags.ephemeral:
            await make_room(interaction)
    except discord.NotFound:
        # The answer was deleted, so there is nothing left for a follow-up to fill.
        return True
    except Exception:
        log.debug("Could not make sure that the thinking message is gone", exc_info=True)
        return False
    return True


async def handle_interaction_error(
    interaction: discord.Interaction, error: BaseException, context_name: str = "Command"
) -> None:
    """Logs an interaction error with the command, user, server and channel, then shows the user what is the matter: a plain card for something they did or may not do, an `ErrorDisplayView` for anything else. Slash commands, context menus, components and modals all end up here."""
    original = original_of(error)

    if interaction.command:
        command_name = interaction.command.name
    elif isinstance(interaction.data, dict) and interaction.data.get("name"):
        command_name = interaction.data["name"]
    else:
        command_name = context_name
    guild_info = f"'{interaction.guild.name}' ({interaction.guild_id})" if interaction.guild else "DMs"
    if is_hidden(interaction.channel):
        channel_info = f"hidden channel ({interaction.channel_id})"
    elif name := getattr(interaction.channel, "name", None):
        channel_info = f"#{name} ({interaction.channel_id})"
    else:
        channel_info = f"channel {interaction.channel_id}"
    what = (
        f"{context_name} '{command_name}' by {interaction.user} ({interaction.user.id}) in {guild_info}, {channel_info}"
    )

    # Error 10062 is "Unknown interaction", usually because the 3 second window to answer had passed, so there is nothing to reply to.
    if isinstance(original, discord.NotFound) and original.code == 10062:
        log.warning("Too late to answer %s: %s", what, original)
        return

    # Written in the log and shown to the person, so the developer can find the entry for a report.
    reference = secrets.token_hex(3)
    expected, detailed = is_expected(error), False
    if expected:
        log.info("Blocked %s: %s", what, format_error_details(error)[1])
    elif is_outdated(error):
        log.warning(
            "Error [%s] in %s: Discord has another version of it (%s: %s)",
            reference,
            what,
            type(original).__name__,
            original,
        )
    else:
        # With the error itself in `exc_info` and not pasted in as text, OutageLogFilter sees it, and counts one that belongs to an outage instead of logging a traceback for every command.
        log.error("Error [%s] in %s", reference, what, exc_info=(type(original), original, original.__traceback__))
        # Asked only here, because the owner may have to be looked up first, and the reply has 3 seconds.
        detailed = await can_see_details(interaction)

    def card(detailed: bool) -> LayoutView:
        title, description, full_traceback = format_error_details(error, detailed)
        if expected:
            return error_view(description, title=title)
        return ErrorDisplayView(title, description, full_traceback if detailed else "", interaction.user.id, reference)

    try:
        if not interaction.response.is_done():
            view = card(detailed)
            try:
                await interaction.response.send_message(view=view, ephemeral=True)
                view.interaction = interaction
                return
            except discord.InteractionResponded:
                log.debug("Something else answered first, so the error follows it")
        # Where everyone in the channel may see this follow-up, the exception text and the traceback stay out of it.
        view = card(await drop_thinking_message(interaction) and detailed)
        # The card is a message of its own here, so the interaction's first answer isn't what to grey out when its time is up.
        view.message = await interaction.followup.send(view=view, ephemeral=True, wait=True)
    except DISCORD_REST_ERRORS as send_error:
        log.warning("Could not show the error to the user: %s", send_error)


class ErrorHandler(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._put_back = None

    async def cog_load(self) -> None:
        self._put_back = discord_shims.install_error_hooks(
            self.bot.tree, command=self.tree_on_error, component=self.component_on_error, form=self.form_on_error
        )

    async def cog_unload(self) -> None:
        if self._put_back:
            self._put_back()

    async def component_on_error(
        self, view: discord.ui.View | LayoutView, interaction: discord.Interaction, error: Exception, item: Any
    ) -> None:
        item_name = getattr(item, "label", None) or getattr(item, "custom_id", None) or type(item).__name__
        await handle_interaction_error(interaction, error, f"component '{item_name}' in {type(view).__name__}")

    async def form_on_error(self, form: discord.ui.Modal, interaction: discord.Interaction, error: Exception) -> None:
        await handle_interaction_error(
            interaction, error, f"modal '{getattr(form, 'title', None) or type(form).__name__}'"
        )

    async def tree_on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        # discord.py runs a command's own error handler and then tree.on_error. The stock tree handler skips commands that handle their own errors, so this one does too, or the person would get two replies.
        if discord_shims.handles_own_errors(interaction.command):
            return
        await handle_interaction_error(interaction, error, "slash or context command")

    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, (commands.CommandNotFound, commands.NotOwner)):
            return
        if isinstance(error, commands.CheckFailure):
            log.info("Blocked prefix command '%s': %s", ctx.command, error)
            return
        original = original_of(error)
        log.error(
            "Error in prefix command '%s'",
            ctx.command,
            exc_info=(type(original), original, original.__traceback__),
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ErrorHandler(bot))
