"""The /owner commands, registered only in the servers listed in `ALLOWED_GUILD_IDS`.

Syncing or clearing the slash command tree, loading and reloading extensions (all four answer privately), the data commands (delete_data, export_data, kept_data, blacklist; export_data is private unless `public`), and the live stats panel (stats_panel, which hands its work to cogs/stats_panel.py). The data commands find everything stored about a Discord user or server through `cogs/utils/stored_data.py`, and ban through `cogs/utils/blacklist.py`. Every command checks for the Administrator permission itself, on top of the group's Administrator default, because only members of the servers in `ALLOWED_GUILDS` can see the group at all.
"""

from __future__ import annotations
import asyncio
import io
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
import discord
from discord import app_commands
from discord.ext import commands
from cogs.utils import blacklist, stored_data
from cogs.utils.components import (
    BRAND_COLOR,
    ERROR_COLOR,
    NEUTRAL_COLOR,
    SUCCESS_COLOR,
    WARNING_COLOR,
    AuthorOnlyView,
    acknowledge,
    code_span,
    create_v2_container,
    create_v2_view,
    error_view,
    forget_name,
    is_member_timed_out,
    make_button,
    private_followup,
    safe_name,
)
from cogs.utils.config import ALLOWED_GUILD_IDS, PRIVACY_URL
from paginator import ButtonPaginator

log = logging.getLogger(__name__)

ALLOWED_GUILDS = [discord.Object(id=guild_id) for guild_id in ALLOWED_GUILD_IDS]
# Kept in sync with main.py's CORE_EXTENSIONS so unloaded core extensions remain discoverable to `/owner ext load`.
CORE_EXTENSIONS = ("Quicksync", "Status", "Errors", "Server_log", "OwnerCommands", "web", "cogs.utils.timing")
Kind = Literal["User", "Server"]
NO_PINGS = discord.AllowedMentions.none()
LISTED_TABLES = 40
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
    """Returns the Discord ID in `raw` as an int, or None if it isn't one. A pasted mention such as <@123> is accepted, and the ID must be 15 to 20 digits that fit in 64 bits."""
    digits = raw.strip().strip("<@!#&>")
    if not (digits.isascii() and digits.isdigit()) or not 15 <= len(digits) <= 20:
        return None
    value = int(digits)
    return value if value < 2**64 else None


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


KEPT_WHY = "a server's choice not to count them, kept so they aren't counted again"
KEPT_SECTION = 'the Privacy Policy\'s "What we keep after a deletion request" (`KEPT_POLICY`)'


def found_lines(found: stored_data.Found) -> str:
    # A row that only lists the id (in a saved analysis) stays, and the id is taken out of its list. A kept exclusion (KEPT_ROWS) stays whole.
    lines = []
    for table in found.tables:
        line = f"- `{table.name}`: {table.count:,}"
        if table.listed:
            line += " (the row stays, only their ID is taken out of its lists)"
        if table.kept:
            line += f" ({'all' if table.kept == table.count else f'{table.kept:,}'} kept: {KEPT_WHY})"
        lines.append(line)
    if len(lines) > LISTED_TABLES:
        lines = lines[:LISTED_TABLES] + [f"- and {plural(len(lines) - LISTED_TABLES, 'more table')}"]
    return "\n".join(lines)


def deleted_text(deleted: stored_data.Deleted) -> str:
    rows, cleared = sum(deleted.removed.values()), sum(deleted.cleared.values())
    if not rows and not cleared:
        text = "There were no rows left to delete."
    else:
        text = f"Deleted {plural(rows, 'row')} from {plural(len(deleted.removed), 'table')}." if rows else ""
        if cleared:
            text += f"{' ' if text else ''}Took the ID out of the lists in {plural(cleared, 'row')} that belong to a server, which stay."
    if deleted.kept:
        text += f"\nKept under {KEPT_SECTION}: {stored_data.kept_text(deleted.kept)}, so the servers that chose not to count them still don't. Their counts and stats in those servers were deleted with the rest."
    return text


def kept_view(target: Target, kept: dict[str, int], banned: stored_data.BlacklistEntry | None) -> discord.ui.LayoutView:
    """Builds the notice about what remains after a deletion: nothing, or the kept records (a ban, and the servers' choices not to count a user: KEPT_ROWS) together with the Privacy Policy's text (`stored_data.KEPT_POLICY`)."""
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


class DataConfirmView(AuthorOnlyView):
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
        super().__init__(author_id=author_id, timeout=600)
        self.bot, self.target, self.found, self.ban, self.reason = bot, target, found, ban, reason
        # Guards against a rapid double-click firing _confirm or _cancel twice before Discord disables the button.
        self._busy = False
        # The command sets this after sending the panel, so on_timeout can edit that response.
        self.interaction: discord.Interaction | None = None
        who = f"{target.label[0].upper()}{target.label[1:]}"
        if ban:
            title = f"Blacklist this {target.what}?"
            if target.kind == blacklist.SERVER:
                does = "WordCounter stays in the server but ignores everything that happens there, and answers its commands and buttons with a notice that the server is banned."
            else:
                does = "WordCounter stops counting their messages in every server, ignores everything they do, and answers their commands and buttons with a notice that they're banned."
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
        if not found.empty:
            description += "\n" + found_lines(found)
        if found.kept():
            description += f"\n**Stays:** {stored_data.kept_text(found.kept())} ({KEPT_WHY}, under {KEPT_SECTION})."
        footer = "This can't be undone." + (" Lifting the ban later doesn't bring the data back." if ban else "")
        self.confirm_button = make_button(confirm, discord.ButtonStyle.danger, self._confirm)
        self.cancel_button = make_button("Cancel", callback=self._cancel)
        self.add_item(
            create_v2_container(
                title,
                description,
                footer=footer,
                color=ERROR_COLOR,
                action_rows=[discord.ui.ActionRow(self.confirm_button, self.cancel_button)],
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        guild, member = interaction.guild, interaction.user
        if (
            guild is not None
            and guild.id in ALLOWED_GUILD_IDS
            and isinstance(member, discord.Member)
            and member.guild_permissions.administrator
            and not is_member_timed_out(member)
        ):
            return True
        await interaction.response.send_message(
            view=error_view(
                "Only active administrators in an allowed server can use this.", title="Administrators only"
            ),
            ephemeral=True,
        )
        return False

    async def _confirm(self, interaction: discord.Interaction) -> None:
        if self._busy:
            await acknowledge(interaction, "a duplicate confirm press")
            return
        self._busy = True
        self.stop()
        # Defer first: the delete searches every table, which can take longer than the 3 seconds Discord gives for a reply.
        await interaction.response.defer()
        if self.ban:
            # The ban goes in first, saved and in `bot.blacklisted`. From then on this ID's events are screened (`blacklist.screen`), so the live counter stops saving anything new for it. The delete never touches the blacklist table.
            await self.bot.db.add_to_blacklist(self.target.id, self.target.kind, self.reason, interaction.user.id)
            self.bot.blacklisted.add(self.target.id)
        # Counts that are only in memory, waiting for the next batch, can't be reached by the database delete, so they are dropped first.
        self.bot.db.forget_activity(self.target.id)
        # Voice time keeps each call's open stretch in memory until it is settled, so the stretches of this ID are dropped unsaved, before the delete and again after it, like the jar's counts.
        voice = self.bot.get_cog("VoiceTime")
        if voice is not None:
            voice.forget(self.target.id)
        # The swear jar also keeps counts in memory before it saves them, which the database delete can't reach, so it is told to forget this ID, before the delete and again after it: a day-count write that starts after the first call leaves the ID out, one already waiting for the database's flush lock is ahead of the delete, which takes that lock too and removes what it wrote, and the second call drops counts that came in meanwhile.
        jar = self.bot.get_cog("SwearJar")
        if jar is not None:
            jar.forget(self.target.id)
        # A running /analyze_chat keeps counts in memory too, until its next checkpoint, and would save them (and mark the member analyzed) after the delete. It is told before the delete and checks again when its own write gets the database's flush lock, which the delete holds too. It is told again after the delete, like the jar, because a run that was interrupted and resumed while the delete was working read the saved row before the ID was taken out of it.
        analysis = self.bot.get_cog("AnalyzeChat")
        if analysis is not None:
            analysis.forget(self.target.id)
        deleted = await self.bot.db.delete_by_id(self.target.id)
        if jar is not None:
            jar.forget(self.target.id)
        if analysis is not None:
            analysis.forget(self.target.id)
        if voice is not None:
            voice.forget(self.target.id)
        # The leaderboards keep the names they looked up for an hour.
        forget_name(self.target.id)
        # The banners show members by name and avatar, so the avatars kept for this ID are dropped and every banner is looked at again on the next pass.
        banner = self.bot.get_cog("ServerBanner")
        if banner is not None:
            banner.forget(self.target.id)
        # No ID in the log: a deletion that left the ID in a log file for 90 days would not be a deletion, and the Privacy Policy lists what the log can hold.
        log.info(
            "%s a %s: deleted %s, took the ID out of %s",
            "Blacklisted" if self.ban else "Deleted the data of",
            self.target.what,
            deleted.removed,
            deleted.cleared,
        )
        if self.ban:
            who = f"{self.target.label[0].upper()}{self.target.label[1:]}"
            view = create_v2_view(
                "Blacklisted", f"{who} can't use WordCounter any more.\n{deleted_text(deleted)}", color=SUCCESS_COLOR
            )
        else:
            view = create_v2_view(
                "Data deleted", f"For {self.target.label}: {deleted_text(deleted)}", color=SUCCESS_COLOR
            )
        await interaction.edit_original_response(view=view)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        if self._busy:
            await acknowledge(interaction, "a duplicate cancel press")
            return
        self._busy = True
        self.stop()
        await interaction.response.edit_message(
            view=create_v2_view("Cancelled", "Nothing was changed.", color=NEUTRAL_COLOR)
        )

    async def on_timeout(self) -> None:
        if self.interaction is None:
            return
        self.confirm_button.disabled = self.cancel_button.disabled = True
        try:
            await self.interaction.edit_original_response(view=self)
        except discord.HTTPException as error:
            log.debug("Could not disable a timed-out confirm panel: %s", error)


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


def code_list(names: list[str], limit: int = 1500) -> str:
    """Joins names as inline code, cut at `limit` characters on a comma and ended with an ellipsis, so a long list still fits in a message."""
    text = ", ".join(f"`{name}`" for name in names)
    return text if len(text) <= limit else text[:limit].rsplit(",", 1)[0] + ", …"


# The group only exists in ALLOWED_GUILDS and defaults to Administrators. Every command also checks for the Administrator permission when it runs, because a server can change who sees a command in its Integrations settings.
@app_commands.guilds(*ALLOWED_GUILDS)
@app_commands.default_permissions(administrator=True)
class OwnerCog(commands.GroupCog, group_name="owner"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def all_extensions(self, *, fresh: bool = False) -> list[str]:
        """Every extension /owner ext and /owner cogs may name: the cogs on disk (see cog_extensions), the core ones and whatever is loaded."""
        found = set(await cog_extensions(fresh=fresh))
        return sorted(found | set(CORE_EXTENSIONS) | set(self.bot.extensions))

    @app_commands.command(name="sync", description="Sync slash commands")
    async def sync(self, interaction: discord.Interaction, sync_type: Literal["Global", "Guild"]) -> None:
        if not await self._admin_only(interaction):
            return
        # Private, like every /owner command: the command list and any error stay with the person who ran it.
        await interaction.response.defer(ephemeral=True)
        # After the defer this first follow-up becomes the original response, which is what edit_original_response changes below.
        await interaction.followup.send(
            view=create_v2_view(f"Syncing commands ({sync_type})", "This can take a few seconds.", color=WARNING_COLOR),
            ephemeral=True,
        )
        try:
            if sync_type == "Global":
                synced = await self.bot.tree.sync()
                target = "globally"
            else:
                # Each allowed server gets its own copy of the server commands, so the counts add up across them.
                synced = []
                for guild in ALLOWED_GUILDS:
                    synced.extend(await self.bot.tree.sync(guild=guild))
                target = f"to {len(ALLOWED_GUILDS)} allowed server(s)"
        except discord.HTTPException as error:
            log.warning("Command sync (%s) failed", sync_type, exc_info=error)
            await interaction.edit_original_response(
                view=create_v2_view(
                    "Sync failed",
                    f"Discord didn't accept the sync (HTTP {error.status}). The details are in the log.",
                    color=ERROR_COLOR,
                )
            )
            return

        names = sorted({c.name for c in synced})
        log.info("Synced %s commands %s: %s", len(synced), target, ", ".join(names))
        await interaction.edit_original_response(
            view=create_v2_view(
                "Commands synced",
                f"Synced **{len(synced)}** command(s) {target}.\n\n{code_list(names) or 'No commands found.'}",
                color=SUCCESS_COLOR,
            )
        )

    @app_commands.command(name="sync_clear", description="Remove every command from the tree")
    async def sync_clear(self, interaction: discord.Interaction, clear_type: Literal["Global", "Guild"]) -> None:
        if not await self._admin_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        # clear_commands only empties the bot's local command tree. Discord keeps its copy until a sync is run.
        if clear_type == "Global":
            removed = len(self.bot.tree.get_commands())
            self.bot.tree.clear_commands(guild=None)
            target = "globally"
        else:
            removed = len(self.bot.tree.get_commands(guild=interaction.guild))
            self.bot.tree.clear_commands(guild=interaction.guild)
            target = f"from **{safe_name(interaction.guild.name)}**"
        log.info("Cleared %s commands %s", removed, target.replace("**", ""))
        await interaction.followup.send(
            view=create_v2_view(
                "Commands cleared",
                f"Removed **{removed}** command(s) {target} from the local command tree. Nothing changes on Discord until you sync, and syncing right now would push an empty tree (including `/owner`).",
                footer="Reload cogs (/owner ext reload) or restart the bot before running /owner sync or !wcquicksync",
                color=SUCCESS_COLOR,
            ),
            ephemeral=True,
        )

    @app_commands.command(name="ext", description="Load, unload or reload an extension")
    async def ext(
        self, interaction: discord.Interaction, action: Literal["load", "unload", "reload"], extension: str
    ) -> None:
        if not await self._admin_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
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
        except commands.ExtensionFailed as error:
            log.warning("Extension %s failed to %s: %s", extension, action, error)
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
        guild = interaction.guild
        if (
            guild is None
            or guild.id not in ALLOWED_GUILD_IDS
            or not interaction.permissions.administrator
            or is_member_timed_out(interaction.user)
        ):
            return []
        # Discord shows at most 25 autocomplete choices.
        return [
            app_commands.Choice(name=name, value=name)
            for name in await self.all_extensions()
            if current.lower() in name.lower()
        ][:25]

    @app_commands.command(name="cogs", description="Reload every loaded extension and load any new cogs")
    async def cogs(self, interaction: discord.Interaction) -> None:
        if not await self._admin_only(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        results = {"Reloaded": [], "Loaded": [], "Failed": []}
        extensions = await self.all_extensions(fresh=True)
        for name in extensions:
            try:
                if name in self.bot.extensions:
                    await self.bot.reload_extension(name)
                    results["Reloaded"].append(name)
                else:
                    await self.bot.load_extension(name)
                    results["Loaded"].append(name)
            except commands.ExtensionError as error:
                log.warning("Extension %s failed: %s", name, error)
                results["Failed"].append(name)

        body = "\n\n".join(f"**{label}**\n{code_list(names)}" for label, names in results.items() if names)
        await interaction.followup.send(
            view=create_v2_view(
                "Extensions",
                body or "Nothing to do.",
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
        if not await self._admin_only(interaction):
            return
        cog = self.bot.get_cog("StatsPanel")
        if cog is None:
            await interaction.response.send_message(
                view=error_view("The StatsPanel module isn't loaded.", title="The stats panel isn't running"),
                ephemeral=True,
            )
            return
        await cog.owner_panel(interaction, channel, remove)

    async def _admin_only(self, interaction: discord.Interaction) -> bool:
        """Returns True for an active administrator in an allowed server. Otherwise it answers with an "Administrators only" notice and returns False, so call it before anything else replies."""
        guild = interaction.guild
        if (
            guild is not None
            and guild.id in ALLOWED_GUILD_IDS
            and interaction.permissions.administrator
            and not is_member_timed_out(interaction.user)
        ):
            return True
        await interaction.response.send_message(
            view=error_view("Only server administrators can use this.", title="Administrators only"), ephemeral=True
        )
        return False

    async def _user_name(self, user_id: int) -> str | None:
        """Returns the user's name, None when no such user exists, or "" when Discord couldn't be asked, so None and "" mean different things."""
        user = self.bot.get_user(user_id)
        if user is not None:
            return user.name
        try:
            return (await self.bot.fetch_user(user_id)).name
        except discord.NotFound:
            return None
        except discord.HTTPException:
            return ""

    async def _target(self, kind: str, raw: str) -> tuple[Target | None, str]:
        """Checks an ID and returns (Target, "") or (None, the reason it was refused).

        WordCounter's own ID is refused. An ID of the wrong kind is refused when it can be told apart: a Server ID that is really a user's, or a User ID that no user has. A server the bot isn't in is accepted without a name.
        """
        target_id = snowflake(raw)
        if target_id is None:
            return None, BAD_ID
        if self.bot.user is not None and target_id == self.bot.user.id:
            return None, "That's WordCounter's own ID."
        if kind == "Server":
            guild = self.bot.get_guild(target_id)
            if guild is None and await self._user_name(target_id):
                return None, "That ID is a user's. Pick **User** instead."
            return Target(target_id, blacklist.SERVER, guild.name if guild else None), ""
        name = await self._user_name(target_id)
        if name is None:
            return None, "No Discord user has that ID. If it's a server's, pick **Server** instead."
        return Target(target_id, blacklist.USER, name or None), ""

    @app_commands.command(name="delete_data", description="Delete everything WordCounter stores about a user or server")
    @app_commands.describe(kind="Whether the ID is a user's or a server's", target_id="The user's or server's ID")
    @app_commands.rename(target_id="id")
    async def delete_data(self, interaction: discord.Interaction, kind: Kind, target_id: str) -> None:
        if not await self._admin_only(interaction):
            return
        # The lookups below ask Discord for the user and read every table, so defer first.
        await interaction.response.defer(ephemeral=True)
        target, problem = await self._target(kind, target_id)
        if target is None:
            await interaction.followup.send(view=error_view(problem, title="Can't use that ID"), ephemeral=True)
            return
        found = await self.bot.db.find_by_id(target.id)
        if found.empty:
            view = create_v2_view(
                "Nothing stored", f"WordCounter has nothing stored about {target.label}.", color=NEUTRAL_COLOR
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return
        if not found.left_to_delete:
            view = create_v2_view(
                "Nothing left to delete",
                f"WordCounter only keeps {stored_data.kept_text(found.kept())} for {target.label}: {KEPT_WHY}, under {KEPT_SECTION}. A deletion leaves them, and `/owner kept_data` posts what stays and why.",
                color=NEUTRAL_COLOR,
            )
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
        if not await self._admin_only(interaction):
            return
        # Only a public post needs the channel's Attach Files; a private reply carries its file either way.
        if public and not interaction.app_permissions.attach_files:
            await interaction.response.send_message(
                view=error_view(
                    "WordCounter needs **Attach Files** in this channel to post the export.", title="Missing permission"
                ),
                ephemeral=True,
            )
            return
        # Looking the ID up can ask Discord for the user, so defer first; after a public defer the problems still go out privately with `private_followup`.
        ephemeral = not public
        await interaction.response.defer(ephemeral=ephemeral)
        target, problem = await self._target(kind, target_id)
        if target is None:
            await private_followup(interaction, error_view(problem, title="Can't use that ID"), public_defer=public)
            return
        found = await self.bot.db.find_by_id(target.id, rows=True)
        if found.empty:
            view = create_v2_view(
                "Nothing stored", f"WordCounter has nothing stored about {target.label}.", color=NEUTRAL_COLOR
            )
            await interaction.followup.send(view=view, allowed_mentions=NO_PINGS, ephemeral=ephemeral)
            return
        heading = f"Everything WordCounter stores about {target.plain}"
        stem = f"wordcounter-{target.what}-{target.id}"
        # Writing and zipping a large report is CPU work, so it runs in a thread. `pack` returns None when even the zip is over Discord's upload limit.
        packed = await asyncio.to_thread(lambda: stored_data.pack(stored_data.report(found, heading), stem))
        if packed is None:
            view = create_v2_view(
                "Too big to upload",
                "Even zipped, the export is larger than Discord lets WordCounter upload.",
                color=ERROR_COLOR,
            )
            await interaction.followup.send(view=view, allowed_mentions=NO_PINGS, ephemeral=ephemeral)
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
        await interaction.followup.send(
            view=view,
            file=discord.File(io.BytesIO(data), filename=filename),
            allowed_mentions=NO_PINGS,
            ephemeral=ephemeral,
        )
        log.info("Exported the data of a %s: %s", target.what, summary)

    @app_commands.command(
        name="kept_data",
        description="Post what WordCounter keeps after a deletion, quoting the Privacy Policy and the GDPR",
    )
    @app_commands.describe(kind="Whether the ID is a user's or a server's", target_id="The user's or server's ID")
    @app_commands.rename(target_id="id")
    async def kept_data(self, interaction: discord.Interaction, kind: Kind, target_id: str) -> None:
        if not await self._admin_only(interaction):
            return
        # Looking the ID up can ask Discord for the user, and the check reads every table, so defer first. The post is public, so the problems go out privately with `private_followup`.
        await interaction.response.defer()
        target, problem = await self._target(kind, target_id)
        if target is None:
            await private_followup(interaction, error_view(problem, title="Can't use that ID"))
            return
        found = await self.bot.db.find_by_id(target.id)
        if found.left_to_delete:
            await private_followup(
                interaction,
                error_view(
                    f"WordCounter still stores data about {target.label} that a deletion removes. Delete it with `/owner delete_data` first, then post this.",
                    title="Not deleted yet",
                ),
            )
            return
        view = kept_view(target, found.kept(), await self.bot.db.blacklist_entry(target.id))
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
        if not await self._admin_only(interaction):
            return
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
            problem = await self._protected(target)
        if problem:
            await interaction.followup.send(view=error_view(problem, title="Can't blacklist that"), ephemeral=True)
            return
        entry = await self.bot.db.blacklist_entry(target.id)
        if entry is not None:
            who = f"{target.label[0].upper()}{target.label[1:]}"
            view = create_v2_view(
                "Already blacklisted",
                f"{who} has been blacklisted since <t:{int(entry.added_at)}:D>.",
                color=NEUTRAL_COLOR,
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return
        found = await self.bot.db.find_by_id(target.id)
        view = DataConfirmView(self.bot, interaction.user.id, target, found, ban=True, reason=reason)
        await interaction.followup.send(view=view, ephemeral=True)
        view.interaction = interaction

    async def _protected(self, target: Target) -> str:
        """Returns why this target can't be banned (an owner, or a server where the owner commands live), or an empty string when it can."""
        if target.kind == blacklist.USER and await self.bot.is_owner(discord.Object(id=target.id)):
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
        entry = await self.bot.db.blacklist_entry(target_id)
        if entry is None:
            await interaction.followup.send(
                view=create_v2_view("Not blacklisted", f"`{target_id}` isn't on the blacklist.", color=NEUTRAL_COLOR),
                ephemeral=True,
            )
            return
        await self.bot.db.remove_from_blacklist(target_id)
        # `bot.blacklisted` is what screens events while the bot runs, so it changes together with the table.
        self.bot.blacklisted.discard(target_id)
        # The ban record is deleted when a ban is lifted, so its ID isn't kept in the log either.
        log.info("Lifted the blacklist on a %s", entry.kind)
        view = create_v2_view(
            "Ban lifted",
            f"The {entry.kind} `{target_id}` can use WordCounter again. The data deleted with the ban doesn't come back.",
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
