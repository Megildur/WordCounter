"""The /owner commands, registered only in the servers listed in `ALLOWED_GUILD_IDS`.

Syncing or clearing the slash command tree, loading and reloading extensions (all four answer privately), the data commands (delete_data, export_data, kept_data, blacklist; export_data is private unless `public`), and the live stats panel (stats_panel, which hands its work to cogs/stats_panel.py). The data commands find everything stored about a Discord user or server through `cogs/utils/stored_data.py`, and ban through `cogs/utils/blacklist.py`. `OwnerCog.interaction_check` checks for the Administrator permission before every command, on top of the group's Administrator default, because only members of the servers in `ALLOWED_GUILDS` can see the group at all.
"""

from __future__ import annotations
import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
import discord
from discord import app_commands
from discord.ext import commands
from cogs.utils import blacklist, stored_data
from cogs.utils.allowed_guilds import AdministratorsOnly, admin_or_refuse, interaction_is_allowed_admin
from cogs.utils.components import (
    BRAND_COLOR,
    ERROR_COLOR,
    NEUTRAL_COLOR,
    SUCCESS_COLOR,
    TEXT_BUDGET,
    WARNING_COLOR,
    ConfirmPanel,
    code_list,
    code_span,
    create_v2_container,
    create_v2_view,
    error_view,
    private_followup,
    safe_name,
)
from cogs.utils.config import ALLOWED_GUILD_IDS, PRIVACY_URL
from cogs.utils.resilience import DISCORD_REST_ERRORS
from paginator import ButtonPaginator

log = logging.getLogger(__name__)

ALLOWED_GUILDS = [discord.Object(id=guild_id) for guild_id in ALLOWED_GUILD_IDS]
# Kept in sync with main.py's CORE_EXTENSIONS so unloaded core extensions remain discoverable to `/owner ext load`.
CORE_EXTENSIONS = ("Quicksync", "Status", "Errors", "Server_log", "OwnerCommands", "web", "cogs.utils.timing")
WEBSITE = "web"
Kind = Literal["User", "Server"]
NO_PINGS = discord.AllowedMentions.none()
LISTED_TABLES = 40
# How long a ban waits to hear who the owners are when discord.py hasn't asked Discord yet. The command is deferred by then, so it can wait longer than an error card does (Errors.py).
OWNER_LOOKUP_SECONDS = 2.0
# A page of the blacklist holds at most this many bans and this many characters of them, because a reason can be 500 characters long and Discord takes 4,000 characters of text in one message, the heading included (Botzilla's /owner blacklist pages the same way).
BLACKLIST_PAGE = 10
BLACKLIST_CHARACTERS = 3500
# The cogs folder, found from this file so the bot can be started from any working directory.
COGS_DIR = Path(__file__).resolve().parent / "cogs"
# Autocomplete asks on every keystroke, so the cogs on disk are listed (in a worker thread) at most this often for it; /owner ext and /owner cogs list them afresh.
EXTENSION_CACHE_SECONDS = 30.0
_extension_cache: tuple[float, list[str]] = (0.0, [])
BAD_ID = "That isn't a Discord ID. Turn on Developer Mode in Discord's settings, then right-click the user or server and pick Copy ID."


def snowflake(raw: str) -> int | None:
    """Returns the user's or server's ID in `raw` as an int, or None if it isn't one. A pasted user mention (<@123>) is accepted, a channel's or a role's isn't, and the ID must be at least 15 digits and fit in the database's BIGINT columns."""
    digits = raw.strip()
    if digits.startswith("<@") and digits.endswith(">"):
        digits = digits[2:-1].removeprefix("!")
    if not (digits.isascii() and digits.isdigit()) or not 15 <= len(digits) <= 19:
        return None
    value = int(digits)
    return value if 0 < value < 2**63 else None


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


@dataclass(frozen=True)
class Target:
    """The user or server a data command is about: its ID, its kind (`blacklist.USER` or `blacklist.SERVER`) and a name when one could be found. `label` and `plain` write it out for messages and the log."""

    id: int
    kind: str
    name: str | None

    @property
    def what(self) -> str:
        return "server" if self.kind == blacklist.SERVER else "user"

    @property
    def label(self) -> str:
        if self.name:
            return f"{self.what} **{safe_name(self.name)}** (`{self.id}`)"
        return f"{self.what} `{self.id}`"

    @property
    def plain(self) -> str:
        return f"{self.what} {self.name} ({self.id})" if self.name else f"{self.what} {self.id}"


# True of everything a deletion keeps but a ban: the servers' choices (KEPT_ROWS) and the note in a past swears run (ID_LISTS).
KEPT_WHY = "kept so they aren't counted again"
KEPT_SECTION = f"{stored_data.KEPT_IN_POLICY} (`KEPT_POLICY`)"


def found_lines(found: stored_data.Found, room: int) -> str:
    """The tables with something stored, a line each, in at most `room` characters and LISTED_TABLES lines. The rest are left out by whole lines and counted."""
    # A row that only lists the id (in a saved analysis) stays, and the id is taken out of the members it has counted. What a deletion keeps (`Table.kept`) stays as it is.
    lines = []
    for table in found.tables:
        line = f"- `{table.name}`: {table.count:,}"
        if table.listed and table.kept < table.count:
            line += " (the row stays, only their ID is taken out of the members it has counted)"
        if table.kept:
            line += f" ({'all' if table.kept == table.count else f'{table.kept:,}'} kept: {KEPT_WHY})"
        lines.append(line)

    def listing(shown: int) -> str:
        rest = len(lines) - shown
        return "\n".join(lines[:shown] + ([f"- and {plural(rest, 'more table')}"] if rest else []))

    shown = min(len(lines), LISTED_TABLES)
    while shown and len(listing(shown)) > room:
        shown -= 1
    return listing(shown)


def deleted_text(deleted: stored_data.Deleted) -> str:
    rows, cleared = sum(deleted.removed.values()), sum(deleted.cleared.values())
    if not rows and not cleared:
        text = "No row is known to be deleted." if deleted.broke_off else "There were no rows left to delete."
    else:
        text = f"Deleted {plural(rows, 'row')} from {plural(len(deleted.removed), 'table')}." if rows else ""
        if cleared:
            text += f"{' ' if text else ''}Took the ID out of the lists in {plural(cleared, 'row')} that belong to a server, which stay."
    if deleted.broke_off:
        text += "\n**Not finished:** An error stopped it partway, so some of their data may still be stored. Run `/owner delete_data` to delete the rest."
    if deleted.kept:
        text += f"\nKept under {KEPT_SECTION}: {stored_data.kept_text(deleted.kept)}, {KEPT_WHY}. Their counts and stats in those servers were deleted with the rest."
    if left := sum(deleted.changing.values()):
        text += f"\n**Not finished:** {plural(left, 'row')} kept changing and still {'lists' if left == 1 else 'list'} the ID. Run `/owner delete_data` again to clear {'it' if left == 1 else 'them'}."
    if deleted.unstopped:
        text += f"\n{unstopped_text(deleted.unstopped)}"
    return text


def unstopped_text(cogs: list[str]) -> str:
    names = ", ".join(f"`{name}`" for name in cogs)
    return f"**Not finished:** {names} couldn't drop what was held in memory for them, so some of it may be saved again. Restart WordCounter, then run `/owner delete_data` once more: it says if anything came back."


def kept_view(target: Target, kept: dict[str, int], banned: stored_data.BlacklistEntry | None) -> discord.ui.LayoutView:
    """Builds the notice about what remains after a deletion: nothing, or the kept records (a ban, the servers' choices not to count a user, and the past swears runs that leave them out until they end) together with the Privacy Policy's text (`stored_data.KEPT_POLICY`)."""
    view = discord.ui.LayoutView()
    lines = [f"- {stored_data.kept_text({table: count})}, {KEPT_WHY}" for table, count in kept.items()]
    if banned is not None:
        lines.append(f"- A ban from using WordCounter, since <t:{int(banned.added_at)}:D>")
    if not lines:
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(f"### Nothing kept\nWordCounter stores nothing about {target.label} any more."),
                accent_colour=NEUTRAL_COLOR,
            )
        )
        view.stop()
        return view
    view.add_item(
        discord.ui.Container(
            discord.ui.TextDisplay(
                f"### Records WordCounter keeps\nEverything else WordCounter stored about {target.label} has been deleted. {'This record stays' if len(lines) == 1 else 'These records stay'}, and {'it' if len(lines) == 1 else 'they'} will not be deleted on request:\n"
                + "\n".join(lines)
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "**From WordCounter's Privacy Policy, section 09: What we keep after a deletion request**"
            ),
            discord.ui.TextDisplay(">>> " + "\n\n".join(stored_data.KEPT_POLICY)),
            discord.ui.TextDisplay(f"-# The whole policy: [Privacy Policy](<{PRIVACY_URL}#kept>)"),
            accent_colour=BRAND_COLOR,
        )
    )
    view.stop()
    return view


class DataConfirmView(ConfirmPanel):
    """The confirm panel for /owner delete_data and, with `ban=True`, /owner blacklist. It lists what was found and what the button will do, and only the administrator who ran the command can press it."""

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        target: Target,
        found: stored_data.Found,
        *,
        ban: bool = False,
        reason: str | None = None,
    ) -> None:
        who = f"{target.label[0].upper()}{target.label[1:]}"
        if ban:
            title = f"Blacklist this {target.what}?"
            if target.kind == blacklist.SERVER and target.name is None:
                # Only a server WordCounter is in has a name here (`_target`).
                does = "WordCounter isn't in a server with that ID, so check it. If it's ever added there, it will ignore everything that happens there, and answer its commands and buttons with a notice that the server is banned."
            elif target.kind == blacklist.SERVER:
                does = "WordCounter stays in the server but ignores everything that happens there, and answers its commands and buttons with a notice that the server is banned."
            else:
                does = "WordCounter stops counting their messages in every server, ignores everything they do, and answers their commands and buttons with a notice that they're banned. In servers where the swear jar removes swearing, it still removes theirs, without a fine."
            description = f"{who}.\n{does}"
            if reason:
                description += f"\n**Reason:** {safe_name(reason)}"
            if found.empty:
                description += "\n**Their data:** nothing stored."
                confirm = "Blacklist"
            else:
                description += f"\n**Their data:** {stored_data.summary(found)}, deleted with the ban."
                confirm = "Blacklist and delete data"
        else:
            title = f"Delete everything stored about this {target.what}?"
            description = f"WordCounter stores {stored_data.summary(found)} for {target.label}."
            confirm = "Delete everything"
        stays = ""
        if found.kept():
            stays = f"\n**Stays:** {stored_data.kept_text(found.kept())} ({KEPT_WHY}, under {KEPT_SECTION})."
        footer = "This can't be undone." + (" Lifting the ban later doesn't bring the data back." if ban else "")
        if not found.empty:
            # The table list gets what the other lines leave of the card, so none of them is cut off: a card that is too long loses its end, which says what stays. The last ten characters are the marks and line breaks around the parts.
            room = TEXT_BUDGET - len(title) - len(description) - len(stays) - len(footer) - 10
            description += "\n" + found_lines(found, room)
        description += stays
        super().__init__(title, description, author_id=author_id, confirm_label=confirm, footer=footer)
        self.bot, self.target, self.found, self.ban, self.reason = bot, target, found, ban, reason

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await super().interaction_check(interaction) and await admin_or_refuse(interaction)

    async def confirmed(self, interaction: discord.Interaction) -> None:
        # Defer first: the delete searches every table, which can take longer than the 3 seconds Discord gives for a reply.
        if not await self._took_press(interaction):
            return
        if self.ban:
            # The ban goes in first, saved and in `bot.blacklisted`. From then on this ID's events are screened (`blacklist.screen`), and a message, a fine or voice time already being worked on looks again before it saves, so nothing new is saved for it. The delete never touches the blacklist table.
            try:
                await blacklist.add(self.bot, self.target.id, self.target.kind, self.reason, interaction.user.id)
            except Exception:
                log.exception("Couldn't save a ban")
                text = "The database didn't confirm the ban, so it may not have been saved. Nothing was deleted. Run `/owner blacklist` again in a moment."
                await self._show(interaction, create_v2_view("Not blacklisted", text, color=ERROR_COLOR))
                return
        deleted = stored_data.Deleted()
        try:
            await stored_data.delete(self.bot, self.target.id, self.target.kind, deleted)
        except Exception:
            # The administrator is shown what was done before it broke off, because that part is gone and a ban made above stands.
            log.exception("Deleting the data of a %s broke off", self.target.what)
        # No ID in the log: a deletion that left the ID in a log file for 90 days would not be a deletion, and the Privacy Policy lists what the log can hold.
        log.info(
            "%s a %s: deleted %s, took the ID out of %s",
            "Blacklisted" if self.ban else "Deleted the data of",
            self.target.what,
            deleted.removed,
            deleted.cleared,
        )
        color = WARNING_COLOR if deleted.unfinished else SUCCESS_COLOR
        if self.ban:
            who = f"{self.target.label[0].upper()}{self.target.label[1:]}"
            view = create_v2_view(
                "Blacklisted", f"{who} can't use WordCounter any more.\n{deleted_text(deleted)}", color=color
            )
        else:
            title = "Deletion not finished" if deleted.unfinished else "Data deleted"
            view = create_v2_view(title, f"For {self.target.label}: {deleted_text(deleted)}", color=color)
        await self._show(interaction, view)

    async def _show(self, interaction: discord.Interaction, view: discord.ui.LayoutView) -> None:
        """Shows how it ended. A press can only be answered for 15 minutes, which a big deletion can outlast, and what was done stands whether or not Discord shows it, so a refusal is logged and not raised."""
        try:
            await interaction.edit_original_response(view=view)
        except DISCORD_REST_ERRORS:
            log.warning("Couldn't show the result of a deletion or a ban", exc_info=True)


def _cog_files() -> list[str]:
    return sorted(f"cogs.{path.stem}" for path in COGS_DIR.glob("*.py"))


async def cog_extensions(*, fresh: bool = False) -> list[str]:
    """The cogs in the cogs folder as extension names, listed in a worker thread. Without `fresh`, a listing made in the last EXTENSION_CACHE_SECONDS is reused."""
    global _extension_cache
    listed_at, names = _extension_cache
    if fresh or not listed_at or time.monotonic() - listed_at > EXTENSION_CACHE_SECONDS:
        names = await asyncio.to_thread(_cog_files)
        _extension_cache = (time.monotonic(), names)
    return list(names)


def blacklist_pages(lines: list[str]) -> list[list[str]]:
    """The blacklist's lines in pages of at most BLACKLIST_PAGE lines and BLACKLIST_CHARACTERS characters (one line longer than that still gets a page of its own)."""
    chunks: list[list[str]] = [[]]
    size = 0
    for line in lines:
        if chunks[-1] and (len(chunks[-1]) == BLACKLIST_PAGE or size + len(line) > BLACKLIST_CHARACTERS):
            chunks.append([])
            size = 0
        chunks[-1].append(line)
        size += len(line) + 1
    return chunks


# The group only exists in ALLOWED_GUILDS and defaults to Administrators. The cog's interaction_check asks for the Administrator permission again when a command runs, because a server can change who sees a command in its Integrations settings.
@app_commands.guilds(*ALLOWED_GUILDS)
@app_commands.default_permissions(administrator=True)
class OwnerCog(commands.GroupCog, group_name="owner"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # True while /owner sync, sync_clear, ext or cogs works (_one_at_a_time).
        self.changing = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Runs before every /owner command. discord.py doesn't run it for autocomplete or for a panel's buttons, so `ext_autocomplete` and `DataConfirmView` ask for themselves."""
        if not interaction_is_allowed_admin(interaction):
            raise AdministratorsOnly
        return True

    async def _one_at_a_time(
        self, interaction: discord.Interaction, work: Callable[..., Awaitable[None]], *args: str
    ) -> None:
        """Defers privately and runs `work(interaction, *args)`, unless a sync, clear or reload is still running: a sync during a reload would publish a command list with the reloading commands missing."""
        await interaction.response.defer(ephemeral=True)
        if self.changing:
            await interaction.followup.send(
                view=create_v2_view(
                    "Nothing was changed",
                    "A sync, clear or reload is still running. Try again when it has answered.",
                    color=WARNING_COLOR,
                ),
                ephemeral=True,
            )
            return
        self.changing = True
        try:
            await work(interaction, *args)
        finally:
            self.changing = False

    async def all_extensions(self, *, fresh: bool = False) -> list[str]:
        """Every extension /owner ext and /owner cogs may name: the cogs on disk (see cog_extensions), the core ones and whatever is loaded."""
        found = set(await cog_extensions(fresh=fresh))
        return sorted(found | set(CORE_EXTENSIONS) | set(self.bot.extensions))

    @app_commands.command(name="sync", description="Sync slash commands")
    async def sync(self, interaction: discord.Interaction, sync_type: Literal["Global", "Guild"]) -> None:
        await self._one_at_a_time(interaction, self._sync, sync_type)

    async def _sync(self, interaction: discord.Interaction, sync_type: str) -> None:
        # After the defer this first follow-up becomes the original response, which is what edit_original_response changes below.
        await interaction.followup.send(
            view=create_v2_view(f"Syncing commands ({sync_type})", "This can take a few seconds.", color=WARNING_COLOR),
            ephemeral=True,
        )
        # Each allowed server gets its own copy of the server commands, so the counts add up across them, and one that fails leaves the others to be synced.
        places = [None] if sync_type == "Global" else ALLOWED_GUILDS
        synced, failed = [], []
        for guild in places:
            try:
                synced.extend(await self.bot.tree.sync(guild=guild))
            except DISCORD_REST_ERRORS as error:
                log.warning("Command sync (%s) failed", guild.id if guild else sync_type, exc_info=error)
                failed.append((guild, error))

        names = sorted({c.name for c in synced})
        if failed and len(failed) == len(places):
            error = failed[-1][1]
            problem = (
                f"Discord didn't accept the sync (HTTP {error.status})."
                if isinstance(error, discord.HTTPException)
                else "Discord couldn't be reached."
            )
            view = create_v2_view("Sync failed", f"{problem} The details are in the log.", color=ERROR_COLOR)
        else:
            if sync_type == "Global":
                target = "globally"
            elif failed:
                target = f"to {len(places) - len(failed)} of {len(places)} allowed servers"
            else:
                target = f"to {len(places)} allowed server(s)"
            log.info("Synced %s commands %s: %s", len(synced), target, ", ".join(names))
            text = f"Synced **{len(synced)}** command(s) {target}.\n\n{code_list(names) or 'No commands found.'}"
            if failed:
                servers = ", ".join(self._server_label(guild.id) for guild, _ in failed)
                text += f"\n\n**Failed:** {servers}. The details are in the log."
            view = create_v2_view(
                "Some servers failed" if failed else "Commands synced",
                text,
                color=WARNING_COLOR if failed else SUCCESS_COLOR,
            )
        try:
            await interaction.edit_original_response(view=view)
        except DISCORD_REST_ERRORS:
            log.warning("Couldn't show the result of a command sync", exc_info=True)

    def _server_label(self, guild_id: int) -> str:
        guild = self.bot.get_guild(guild_id)
        return f"**{safe_name(guild.name)}** (`{guild_id}`)" if guild is not None else f"`{guild_id}`"

    @app_commands.command(name="sync_clear", description="Remove every command from the tree")
    async def sync_clear(self, interaction: discord.Interaction, clear_type: Literal["Global", "Guild"]) -> None:
        await self._one_at_a_time(interaction, self._sync_clear, clear_type)

    async def _sync_clear(self, interaction: discord.Interaction, clear_type: str) -> None:
        # clear_commands only empties the bot's local command tree. Discord keeps its copy until a sync is run.
        if clear_type == "Global":
            removed = len(self.bot.tree.get_commands())
            self.bot.tree.clear_commands(guild=None)
            target = "globally"
            after = "Nothing changes on Discord until you sync, and a Global sync right now would push an empty tree."
            footer = (
                "To bring them back, reload the cogs with /owner cogs or restart the bot before running /owner sync."
            )
        else:
            # The /owner group is the only command registered to a server, so the bot no longer knows the one in this server. The other allowed servers keep theirs.
            removed = len(self.bot.tree.get_commands(guild=interaction.guild))
            self.bot.tree.clear_commands(guild=interaction.guild)
            target = f"from **{safe_name(interaction.guild.name)}**"
            after = "`/owner` no longer works here, although Discord goes on showing it until a sync, and a Guild sync or `!wcquicksync` right now would push an empty tree to this server."
            footer = "To bring it back, restart the bot, or run /owner ext reload OwnerCommands in another allowed server, before syncing."
        log.info("Cleared %s commands %s", removed, target.replace("**", ""))
        await interaction.followup.send(
            view=create_v2_view(
                "Commands cleared",
                f"Removed **{removed}** command(s) {target} from the local command tree. {after}",
                footer=footer,
                color=SUCCESS_COLOR,
            ),
            ephemeral=True,
        )

    @app_commands.command(name="ext", description="Load, unload or reload an extension")
    async def ext(
        self, interaction: discord.Interaction, action: Literal["load", "unload", "reload"], extension: str
    ) -> None:
        await self._one_at_a_time(interaction, self._ext, action, extension)

    async def _ext(self, interaction: discord.Interaction, action: str, extension: str) -> None:
        if action == "unload" and extension.strip().lower() == __name__.lower():
            await interaction.followup.send(
                view=create_v2_view(
                    "Couldn't unload `OwnerCommands`",
                    "Unloading `OwnerCommands` would turn off `/owner` commands until the bot restarts. Use `reload` instead.",
                    color=ERROR_COLOR,
                ),
                ephemeral=True,
            )
            return
        # A name is imported as a module when it is loaded, so only a cog on disk or one that is already loaded is accepted.
        if extension not in await self.all_extensions(fresh=True):
            await interaction.followup.send(
                view=create_v2_view(
                    f"Couldn't {action} an extension",
                    f"No extension is named {code_span(extension[:100])}. Pick one from the list that shows as you type.",
                    color=ERROR_COLOR,
                ),
                ephemeral=True,
            )
            return
        handlers = {
            "load": self.bot.load_extension,
            "unload": self.bot.unload_extension,
            "reload": self.bot.reload_extension,
        }
        try:
            await handlers[action](extension)
        except commands.ExtensionAlreadyLoaded:
            problem = "It's already loaded."
        except commands.ExtensionNotLoaded:
            problem = "It isn't loaded."
        except commands.ExtensionNotFound:
            problem = "No extension with that name exists."
        except commands.NoEntryPointError:
            problem = "It has no `setup` function, so it isn't an extension."
        except commands.ExtensionError as error:
            # ExtensionFailed keeps what went wrong in the extension as `original`, whose traceback names the line.
            log.warning("Extension %s failed to %s", extension, action, exc_info=getattr(error, "original", error))
            problem = "It failed during setup. The error is in the log."
        else:
            problem = ""

        if problem:
            view = create_v2_view(f"Couldn't {action} `{extension}`", problem, color=ERROR_COLOR)
        else:
            view = create_v2_view(
                f"{action.capitalize()}ed `{extension}`",
                "Done.",
                color=WARNING_COLOR if action == "unload" else SUCCESS_COLOR,
            )
        await interaction.followup.send(view=view, ephemeral=True)

    @ext.autocomplete("extension")
    async def ext_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not interaction_is_allowed_admin(interaction):
            return []
        # Discord shows at most 25 autocomplete choices.
        return [
            app_commands.Choice(name=name, value=name)
            for name in await self.all_extensions()
            if current.lower() in name.lower()
        ][:25]

    @app_commands.command(
        name="cogs", description="Reload every loaded extension but the website, and load any new cogs"
    )
    async def cogs(self, interaction: discord.Interaction) -> None:
        await self._one_at_a_time(interaction, self._cogs)

    async def _cogs(self, interaction: discord.Interaction) -> None:
        results = {"Reloaded": [], "Loaded": [], "Failed": []}
        extensions = await self.all_extensions(fresh=True)
        # Reloading the website closes it for its visitors and reads only the package's own file again, so a running one is left alone.
        if website_left := WEBSITE in self.bot.extensions:
            extensions.remove(WEBSITE)
        # This module goes last: reloading it replaces this cog, and `changing` with it, so a sync could start beside the reloads after it.
        extensions.sort(key=lambda name: name == __name__)
        for name in extensions:
            try:
                if name in self.bot.extensions:
                    await self.bot.reload_extension(name)
                    results["Reloaded"].append(name)
                else:
                    await self.bot.load_extension(name)
                    results["Loaded"].append(name)
            except commands.ExtensionError as error:
                log.warning("Extension %s failed", name, exc_info=getattr(error, "original", error))
                results["Failed"].append(name)

        parts = [f"**{label}**\n{code_list(names)}" for label, names in results.items() if names]
        if website_left:
            parts.append(f"`{WEBSITE}` keeps running as it is. `/owner ext` reloads it.")
        await interaction.followup.send(
            view=create_v2_view(
                "Extensions",
                "\n\n".join(parts) or "Nothing to do.",
                footer=f"Processed {len(extensions)} extension(s)",
                color=ERROR_COLOR if results["Failed"] else SUCCESS_COLOR,
            ),
            ephemeral=True,
        )

    @app_commands.command(
        name="stats_panel", description="Post WordCounter's live stats in a channel, move it, or take it down"
    )
    @app_commands.describe(
        channel="Where to post the panel (moves it if this server already has one). Leave empty to see where it is",
        remove="Take the panel down",
    )
    async def stats_panel(
        self, interaction: discord.Interaction, channel: discord.TextChannel | None = None, remove: bool = False
    ) -> None:
        cog = self.bot.get_cog("StatsPanel")
        if cog is None:
            await interaction.response.send_message(
                view=error_view("The StatsPanel module isn't loaded.", title="The stats panel isn't running"),
                ephemeral=True,
            )
            return
        await cog.owner_panel(interaction, channel, remove)

    async def _user_name(self, user_id: int) -> str | None:
        """Returns the user's name, None when no such user exists, or "" when Discord couldn't be asked, so None and "" mean different things."""
        user = self.bot.get_user(user_id)
        if user is not None:
            return user.name
        try:
            return (await self.bot.fetch_user(user_id)).name
        except discord.NotFound:
            return None
        except DISCORD_REST_ERRORS:
            return ""

    async def _target(self, kind: str, raw: str) -> tuple[Target | None, str]:
        """Checks an ID and returns (Target, "") or (None, the reason it was refused).

        WordCounter's own ID is refused. An ID of the wrong kind is refused when it can be told apart: one the bot can see is a channel's, a role's or (for a user) a server's, a Server ID that is really a user's, or a User ID that no user has and nothing is stored under: someone who deleted their account can still ask for their data. That user and a server the bot isn't in are accepted without a name.
        """
        target_id = snowflake(raw)
        if target_id is None:
            return None, BAD_ID
        if self.bot.user is not None and target_id == self.bot.user.id:
            return None, "That's WordCounter's own ID."
        guild = self.bot.get_guild(target_id)
        if kind == "Server" and guild is not None:
            return Target(target_id, blacklist.SERVER, guild.name), ""
        if kind == "User" and guild is not None:
            return None, "That ID is a server's. Pick **Server** instead."
        # Copy ID sits in the same menu for a channel, a role, a user and a server.
        where = "the server's name or icon" if kind == "Server" else "the user"
        if self.bot.get_channel(target_id) is not None:
            return None, f"That ID is a channel's. Right-click {where} and copy its ID instead."
        if any(server.get_role(target_id) is not None for server in self.bot.guilds):
            return None, f"That ID is a role's. Right-click {where} and copy its ID instead."
        name = await self._user_name(target_id)
        if kind == "Server":
            if name:
                return None, "That ID is a user's. Pick **User** instead."
            return Target(target_id, blacklist.SERVER, None), ""
        if name is None and await blacklist.entry(self.bot, target_id) is None:
            if (await self.bot.db.find_by_id(target_id, blacklist.USER)).empty:
                return (
                    None,
                    "No Discord user has that ID, and nothing is stored under it. If it's a server's, pick **Server** instead.",
                )
        return Target(target_id, blacklist.USER, name or None), ""

    @app_commands.command(name="delete_data", description="Delete everything WordCounter stores about a user or server")
    @app_commands.describe(kind="Whether the ID is a user's or a server's", target_id="The user's or server's ID")
    @app_commands.rename(target_id="id")
    async def delete_data(self, interaction: discord.Interaction, kind: Kind, target_id: str) -> None:
        # The lookups below ask Discord for the user and read every table, so defer first.
        await interaction.response.defer(ephemeral=True)
        target, problem = await self._target(kind, target_id)
        if target is None:
            await interaction.followup.send(view=error_view(problem, title="Can't use that ID"), ephemeral=True)
            return
        found = await self.bot.db.find_by_id(target.id, target.kind)
        if not found.left_to_delete:
            if found.empty:
                title = "Nothing to delete"
                text = f"WordCounter has nothing stored about {target.label} that a deletion removes."
            else:
                title = "Nothing left to delete"
                text = f"WordCounter only keeps {stored_data.kept_text(found.kept())} for {target.label}: {KEPT_WHY}, under {KEPT_SECTION}. A deletion leaves them, and `/owner kept_data` posts what stays and why."
            # Memory can hold what no table has yet (a saved copy, a count on its way), so it is cleared without asking: there is nothing left to lose.
            unstopped = await stored_data.forget_in_memory(self.bot, target.id, target.kind)
            text += "\n" + (unstopped_text(unstopped) if unstopped else "Anything held in memory for them was dropped.")
            view = create_v2_view(title, text, color=WARNING_COLOR if unstopped else NEUTRAL_COLOR)
            await interaction.followup.send(view=view, ephemeral=True)
            return
        view = DataConfirmView(self.bot, interaction.user.id, target, found)
        await interaction.followup.send(view=view, ephemeral=True)
        view.interaction = interaction

    @app_commands.command(
        name="export_data", description="Export a text file of everything WordCounter stores about a user or server"
    )
    @app_commands.describe(
        kind="Whether the ID is a user's or a server's",
        target_id="The user's or server's ID",
        public="Post the file publicly in this channel instead of a private reply",
    )
    @app_commands.rename(target_id="id")
    async def export_data(
        self, interaction: discord.Interaction, kind: Kind, target_id: str, public: bool = False
    ) -> None:
        missing = error_view(
            "WordCounter needs **Attach Files** in this channel to post the export.", title="Missing permission"
        )
        # A public post always needs the channel's Attach Files. A private reply often carries its file without it, so that one is tried, and explained when Discord refuses it.
        if public and not interaction.app_permissions.attach_files:
            await interaction.response.send_message(view=missing, ephemeral=True)
            return
        # Looking the ID up can ask Discord for the user, so defer first; after a public defer the problems still go out privately with `private_followup`.
        ephemeral = not public
        await interaction.response.defer(ephemeral=ephemeral)
        target, problem = await self._target(kind, target_id)
        if target is None:
            await private_followup(interaction, error_view(problem, title="Can't use that ID"), public_defer=public)
            return
        too_big = create_v2_view(
            "Too big to upload",
            f"More is stored about {target.label} than one export holds: a file small enough for Discord once it is zipped, made from at most {stored_data.EXPORT_ROWS:,} rows or {stored_data.EXPORT_CHARACTERS:,} characters. It has to be exported from the database by hand.",
            color=ERROR_COLOR,
        )
        try:
            found = await self.bot.db.find_by_id(target.id, target.kind, rows=True)
        except stored_data.TooBig:
            await private_followup(interaction, too_big, public_defer=public)
            return
        if found.empty:
            view = create_v2_view(
                "Nothing stored", f"WordCounter has nothing stored about {target.label}.", color=NEUTRAL_COLOR
            )
            await interaction.followup.send(view=view, allowed_mentions=NO_PINGS, ephemeral=ephemeral)
            return
        heading = f"Everything WordCounter stores about {target.plain}"
        stem = f"wordcounter-{target.what}-{target.id}"
        # Writing and zipping a large report is CPU work, so it runs in a thread. `pack` returns None when even the zip is over Discord's upload limit.
        packed = await asyncio.to_thread(stored_data.pack, stored_data.report_lines(found, heading), stem)
        if packed is None:
            await private_followup(interaction, too_big, public_defer=public)
            return
        filename, data = packed
        summary = stored_data.summary(found)
        note = "Every row with its columns, table by table." + (
            " Zipped to fit Discord's upload limit." if filename.endswith(".zip") else ""
        )
        view = discord.ui.LayoutView()
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(f"### Stored data\n{summary[:1].upper()}{summary[1:]} for {target.label}."),
                discord.ui.File(f"attachment://{filename}"),
                discord.ui.TextDisplay(f"-# {note}"),
                accent_colour=BRAND_COLOR,
            )
        )
        view.stop()
        try:
            await interaction.followup.send(
                view=view,
                file=discord.File(io.BytesIO(data), filename=filename),
                allowed_mentions=NO_PINGS,
                ephemeral=ephemeral,
            )
        except discord.Forbidden:
            await private_followup(interaction, missing, public_defer=public)
            return
        except discord.HTTPException as error:
            # Discord's own limit, should it ever be under UPLOAD_LIMIT.
            if error.status != 413:
                raise
            await private_followup(interaction, too_big, public_defer=public)
            return
        log.info("Exported the data of a %s: %s", target.what, summary)

    @app_commands.command(
        name="kept_data",
        description="Post what WordCounter keeps after a deletion, quoting the Privacy Policy and the GDPR",
    )
    @app_commands.describe(kind="Whether the ID is a user's or a server's", target_id="The user's or server's ID")
    @app_commands.rename(target_id="id")
    async def kept_data(self, interaction: discord.Interaction, kind: Kind, target_id: str) -> None:
        # Looking the ID up can ask Discord for the user, and the check reads every table, so defer first. The post is public, so the problems go out privately with `private_followup`.
        await interaction.response.defer()
        target, problem = await self._target(kind, target_id)
        if target is None:
            await private_followup(interaction, error_view(problem, title="Can't use that ID"))
            return
        found = await self.bot.db.find_by_id(target.id, target.kind)
        if found.left_to_delete:
            await private_followup(
                interaction,
                error_view(
                    f"WordCounter still stores data about {target.label} that a deletion removes. Delete it with `/owner delete_data` first, then post this.",
                    title="Not deleted yet",
                ),
            )
            return
        view = kept_view(target, found.kept(), await blacklist.entry(self.bot, target.id))
        await interaction.followup.send(view=view, allowed_mentions=NO_PINGS)

    @app_commands.command(
        name="blacklist", description="Ban a user or server from using WordCounter, lift a ban, or list bans"
    )
    @app_commands.describe(
        action="Add a ban (deletes their data), remove one, or list them",
        kind="For Add: whether the ID is a user's or a server's",
        target_id="For Add and Remove: the user's or server's ID",
        reason="For Add: kept with the ban, for you",
    )
    @app_commands.rename(target_id="id")
    async def blacklist(
        self,
        interaction: discord.Interaction,
        action: Literal["Add", "Remove", "List"],
        kind: Kind | None = None,
        target_id: str | None = None,
        reason: app_commands.Range[str, 1, 500] | None = None,
    ) -> None:
        if action == "List":
            await self._blacklist_list(interaction)
            return
        if not target_id:
            await interaction.response.send_message(
                view=error_view(
                    f"To {action.lower()} a ban, give the user's or server's ID in **id**.", title="Add the ID"
                ),
                ephemeral=True,
            )
            return
        if action == "Remove":
            await self._blacklist_remove(interaction, target_id)
            return
        if kind is None:
            await interaction.response.send_message(
                view=error_view("Pick in **kind** whether the ID is a user's or a server's.", title="User or server?"),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        target, problem = await self._target(kind, target_id)
        if target is not None:
            problem = await self._protected(target, interaction.user.id)
        if problem:
            await interaction.followup.send(view=error_view(problem, title="Can't blacklist that"), ephemeral=True)
            return
        entry = await blacklist.entry(self.bot, target.id)
        found = await self.bot.db.find_by_id(target.id, target.kind)
        if entry is not None:
            text = (
                f"{target.label[0].upper()}{target.label[1:]} has been blacklisted since <t:{int(entry.added_at)}:D>."
            )
            if found.left_to_delete:
                # The deletion that goes with a ban can break off after the ban was saved.
                text += "\nWordCounter still stores data about them that a deletion removes. Use `/owner delete_data` to delete it."
            view = create_v2_view("Already blacklisted", text, color=NEUTRAL_COLOR)
            await interaction.followup.send(view=view, ephemeral=True)
            return
        view = DataConfirmView(self.bot, interaction.user.id, target, found, ban=True, reason=reason)
        await interaction.followup.send(view=view, ephemeral=True)
        view.interaction = interaction

    async def _protected(self, target: Target, asked_by: int) -> str:
        """Returns why the administrator `asked_by` can't ban this target (themselves, an owner, someone while Discord can't say who the owners are, or a server where the owner commands live), or an empty string when they can."""
        if target.kind == blacklist.USER:
            if target.id == asked_by:
                return "That's your own ID."
            try:
                owner = await asyncio.wait_for(
                    self.bot.is_owner(discord.Object(id=target.id)), timeout=OWNER_LOOKUP_SECONDS
                )
            except DISCORD_REST_ERRORS as error:
                log.warning("Couldn't ask Discord who the owners are before a ban: %r", error)
                return "Couldn't check whether that's an owner. Try again in a moment."
            if owner:
                return "That's an owner of WordCounter."
        if target.kind == blacklist.SERVER and target.id in ALLOWED_GUILD_IDS:
            return "That server is in `ALLOWED_GUILDS`, where the owner commands live."
        return ""

    async def _blacklist_remove(self, interaction: discord.Interaction, raw: str) -> None:
        target_id = snowflake(raw)
        if target_id is None:
            await interaction.response.send_message(view=error_view(BAD_ID, title="Can't use that ID"), ephemeral=True)
            return
        # The look-up and the write wait for the database (the delete also waits for any count being written), which can take longer than the 3 seconds Discord gives for a reply, so defer first.
        await interaction.response.defer(ephemeral=True)
        in_force = target_id in blacklist.ids(self.bot)
        entry = await blacklist.entry(self.bot, target_id)
        if entry is None and not in_force:
            await interaction.followup.send(
                view=create_v2_view("Not blacklisted", f"`{target_id}` isn't on the blacklist.", color=NEUTRAL_COLOR),
                ephemeral=True,
            )
            return
        if entry is not None:
            await blacklist.remove(self.bot, target_id)
        # A ban that was in force without a saved one was deleted by an earlier try that lost its answer, and reading the list lifted it.
        kind = entry.kind if entry is not None else "ID"
        # The ban record is deleted when a ban is lifted, so its ID isn't kept in the log either.
        log.info("Lifted the blacklist on a %s", kind)
        view = create_v2_view(
            "Ban lifted",
            f"The {kind} `{target_id}` can use WordCounter again. The data deleted with the ban doesn't come back.",
            color=SUCCESS_COLOR,
        )
        await interaction.followup.send(view=view, ephemeral=True)

    async def _blacklist_list(self, interaction: discord.Interaction) -> None:
        # Private from the start, so the reply after the database read is a plain follow-up.
        await interaction.response.defer(ephemeral=True)
        entries = await self.bot.db.blacklist_entries()
        if not entries:
            await interaction.followup.send(
                view=create_v2_view(
                    "Nobody is blacklisted", "Every user and server can use WordCounter.", color=NEUTRAL_COLOR
                ),
                ephemeral=True,
            )
            return
        lines = []
        for entry in entries:
            # get_guild and get_user only read the cache, so someone the bot can't see is listed by ID alone.
            found = (
                self.bot.get_guild(entry.target_id)
                if entry.kind == blacklist.SERVER
                else self.bot.get_user(entry.target_id)
            )
            line = f"**{entry.kind.capitalize()}** `{entry.target_id}`"
            if getattr(found, "name", None):
                line += f" {safe_name(found.name)}"
            line += f" · since <t:{int(entry.added_at)}:D>"
            if entry.reason:
                line += f"\n-# {safe_name(entry.reason)}"
            lines.append(line)
        count = "1 user or server can't" if len(entries) == 1 else f"{len(entries):,} users and servers can't"
        pages = [
            create_v2_container("Blacklist", f"{count} use WordCounter.\n\n" + "\n".join(chunk), color=BRAND_COLOR)
            for chunk in blacklist_pages(lines)
        ]
        await ButtonPaginator(pages, author_id=interaction.user.id).start(interaction, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    if not ALLOWED_GUILD_IDS:
        log.error("ALLOWED_GUILDS is empty; skipping OwnerCog registration so /owner is never registered globally")
        return
    await bot.add_cog(OwnerCog(bot), guilds=[discord.Object(id=gid) for gid in ALLOWED_GUILD_IDS])
