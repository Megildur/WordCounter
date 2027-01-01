"""Verify WordCounter Discord UI/API polish: paginator/menu lifecycle, leaderboard channels, Errors logging, and copy."""

from __future__ import annotations
import asyncio
import inspect
import logging
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import discord
from discord import app_commands

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "helpers"))

from wc_sqlite_db import make_db  # noqa: E402
import Errors  # noqa: E402
import OwnerCommands  # noqa: E402
from paginator import ButtonPaginator  # noqa: E402
from cogs.utils import lookup  # noqa: E402
from cogs.utils.menus import SectionMenu  # noqa: E402
from cogs.counter import Counter, UserStatsPaginator  # noqa: E402
from cogs.counter_cmds import Counter_Cmds, LeaderboardPaginator, SettingsMenuView  # noqa: E402
from cogs.swear_jar import JarSettingsView  # noqa: E402
from cogs.count import Menus  # noqa: E402
from cogs.utils.rules import GuildRules, ServerRules  # noqa: E402
from cogs.utils.server_settings import ANALYSIS_BUSY_MESSAGE, analysis_state  # noqa: E402


class _SampleMenu(SectionMenu):
    sections = (("main", "Main", "Main"), ("extra", "Extra", "Extra"))
    title = "Sample menu"
    closed_hint = "Reopen to edit."

    def _populate_main_tab(self, container: discord.ui.Container) -> None:
        container.add_item(discord.ui.ActionRow(discord.ui.UserSelect(placeholder="Pick a user")))

    def _populate_extra_tab(self, container: discord.ui.Container) -> None:
        container.add_item(discord.ui.TextDisplay("Extra"))


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _fake_interaction(guild_id=123, user_id=456, done=False):
    inter = MagicMock(spec=discord.Interaction)
    inter.guild_id = guild_id
    inter.guild = SimpleNamespace(id=guild_id, name="Test Guild") if guild_id else None
    inter.channel_id = 789
    inter.channel = SimpleNamespace(name="general")
    inter.user = SimpleNamespace(id=user_id, display_name="Tester", __str__=lambda s: "Tester")
    inter.app_permissions = SimpleNamespace(attach_files=True)
    inter.command = SimpleNamespace(name="testcmd")
    inter.data = {}
    inter.extras = {}
    answers = [AsyncMock() for _ in range(3)]
    send_message, defer, edit_message = answers
    inter.response = SimpleNamespace(
        is_done=lambda: done or any(answer.called for answer in answers),
        send_message=send_message,
        defer=defer,
        edit_message=edit_message,
    )
    inter.followup = SimpleNamespace(send=AsyncMock())
    inter.original_response = AsyncMock()
    inter.delete_original_response = AsyncMock()
    inter.edit_original_response = AsyncMock()
    return inter


async def settings_menu(guild: SimpleNamespace) -> None:
    """/settings labels a category as the swear jar does, shows the member and channel picked for a reset, and refuses to turn tracking off when the website does. `guild` has a category 50, "General"."""
    db, _ = make_db()
    running: set[int] = set()
    analyzer = SimpleNamespace(running_guilds=running)
    bot = SimpleNamespace(db=db, get_cog=lambda name: analyzer if name == "AnalyzeChat" else None)

    async def page(tab: str, **keeps) -> SettingsMenuView:
        view = SettingsMenuView(bot, guild, 1)
        view.active_tab = tab
        for name, value in keeps.items():
            setattr(view, name, value)
        await view.load_state()
        view.build_ui()
        return view

    def selects(view, kind=discord.ui.Select):
        return [item for item in view.walk_children() if isinstance(item, kind)]

    for tracked in ("picked", "whole"):
        if tracked == "whole":
            await db.enable_whole_server(guild.id)
            await db.add_ignored_channels(guild.id, [50])
        else:
            await db.add_watched_channels(guild.id, [50])
        view = await page("channels")
        labels = [option.label for select in selects(view) for option in select.options]
        assert "General (category)" in labels, f"{tracked}: {labels}"

    # A category name as long as Discord allows still says that it is a category, in both menus.
    category, jar = guild.get_channel(50), SimpleNamespace(bot=bot, invalidate=lambda guild_id: None)
    with patch.object(category, "name", "G" * 100):
        jar_view = JarSettingsView(jar, guild, 1)
        jar_view.active_tab, jar_view.settings, jar_view.rules = "channels", {"skip_age_restricted": False}, {50: "x"}
        jar_view.build_ui()
        for view in (await page("channels"), jar_view):
            (label,) = [o.label for select in selects(view) for o in select.options if o.value == "50"]
            what = type(view).__name__
            assert label.startswith("GGG") and label.endswith(" (category)") and len(label) <= 100, f"{what}: {label}"

    view = await page("reset", selected_reset_user_id=7, selected_reset_channel_id=8)
    for kind, picked in ((discord.ui.UserSelect, 7), (discord.ui.ChannelSelect, 8)):
        shown = [value.id for value in selects(view, kind)[0].default_values]
        assert shown == [picked], f"the reset page shows {shown} in its {kind.__name__}"

    # The website turns its button off while `analysis_state(...).running`, and a run that is only saved doesn't stop it.
    for now_running, saved in ((True, None), (False, "server"), (False, None)):
        await db.enable_whole_server(guild.id)
        (running.add if now_running else running.discard)(guild.id)
        with patch.object(db, "saved_analysis", AsyncMock(return_value=saved)):
            refused = (await analysis_state(bot, guild.id)).running
            view = await page("overview")
            press = _fake_interaction(guild_id=guild.id, user_id=1)
            press.guild = guild
            await view._confirm_disable_server(press)
        still_on = await db.has_tracking_enabled(guild.id)
        assert still_on == refused == now_running, f"running {now_running}, saved {saved}: tracking on is {still_on}"
        said = view.current.status_banner[0]
        assert (said == ANALYSIS_BUSY_MESSAGE) == refused, said


async def run_checks() -> None:
    # 1. ButtonPaginator.on_timeout disables all select types and non-link buttons
    select = discord.ui.UserSelect(placeholder="Pick user")
    pag = ButtonPaginator(["Page 1", "Page 2"], author_id=1)
    pag.extra_rows = lambda: [discord.ui.ActionRow(select)]  # type: ignore[method-assign]
    await pag.get_page_kwargs("Page 1")
    edited_views = []
    pag.message = SimpleNamespace(edit=AsyncMock(side_effect=lambda view: edited_views.append(view)))
    await pag.on_timeout()
    assert select.disabled is True
    assert len(edited_views) == 1

    # 2. Single-page ButtonPaginator skips original_response()
    single = ButtonPaginator(["Only page"], author_id=1)
    inter1 = _fake_interaction(done=False)
    await single.start(inter1)
    assert single.is_finished()
    inter1.response.send_message.assert_awaited_once()
    inter1.original_response.assert_not_called()

    # 3. SectionMenu._on_close_menu edits directly (no delete_original_response) and on_timeout disables selects
    guild = SimpleNamespace(
        id=1, name="G", icon=None, get_channel=lambda cid: None, get_channel_or_thread=lambda cid: None
    )
    menu = _SampleMenu(SimpleNamespace(), guild, author_id=1, denied_message="No")
    menu.build_ui()
    menu.message = SimpleNamespace(edit=AsyncMock())
    await menu.on_timeout()
    menu.message_check = True
    selects = [c for c in menu.walk_children() if isinstance(c, discord.ui.UserSelect)]
    assert selects and all(s.disabled for s in selects)

    menu2 = _SampleMenu(SimpleNamespace(), guild, author_id=1, denied_message="No")
    menu2.build_ui()
    inter_close = _fake_interaction(done=False)
    await menu2._on_close_menu(inter_close)
    assert menu2.is_finished()
    inter_close.delete_original_response.assert_not_called()
    inter_close.response.defer.assert_awaited_once()
    inter_close.edit_original_response.assert_awaited_once()

    # 4. /leaderboard channel annotation includes TextChannel, ForumChannel, VoiceChannel and description mentions swears
    lb_cmd = Counter_Cmds.leaderboard
    assert "swears" in lb_cmd.description.lower()
    assert len(lb_cmd.description) <= 100
    ann = inspect.get_annotations(lb_cmd.callback, eval_str=True)["channel"]
    ann_args = getattr(ann, "__args__", ())
    assert set(ann_args) >= {discord.TextChannel, discord.ForumChannel, discord.VoiceChannel}, ann_args
    ch_types = set(lb_cmd._params["channel"].channel_types)
    assert ch_types >= {
        discord.ChannelType.text,
        discord.ChannelType.news,
        discord.ChannelType.forum,
        discord.ChannelType.voice,
    }, ch_types

    # 5. Channel monthly history capped at 24 and UserStatsPaginator channels capped at 20
    rows_30 = [(2026 - (i // 12), 12 - (i % 12), 100, 10, 1, 2, 0 if i else 3600) for i in range(30)]
    fake_bot = SimpleNamespace(db=SimpleNamespace(get_rules=AsyncMock(return_value=ServerRules())))
    lb = LeaderboardPaginator(fake_bot, guild, 1, SimpleNamespace(id=55, mention="<#55>"))
    nobody = lookup.Result(lookup.Query(1), lookup.Window("all"), rows=[], history=rows_30)
    with patch.object(lookup, "run", AsyncMock(return_value=nobody)) as run:
        await lb.load("words")
    assert run.call_args.args[1].history_of == 55
    assert len(lb.history) == 1
    assert "…and 6 more month(s)" in lb.history[0][1]
    first, second, *_ = lb.history[0][1].split("\n")
    assert first.endswith(" · 1h 00m in voice") and second.endswith("2 emojis"), (first, second)

    months = [
        {
            "year": 2026,
            "month": 11,
            "words": 500,
            "messages": 10,
            "attachments": 0,
            "emojis": 0,
            "channels": {100 + i: {"words": 100 - i, "messages": 1, "attachments": 0, "emojis": 0} for i in range(25)},
        }
    ]
    member = SimpleNamespace(id=1, mention="<@1>", display_name="User")
    seen_by_all = SimpleNamespace(guild=guild, permissions_for=lambda _: discord.Permissions(view_channel=True))
    guild.default_role, guild.get_channel_or_thread = SimpleNamespace(id=1, guild=guild), lambda _: seen_by_all
    usp = UserStatsPaginator(guild, member, 1, (500, 10, 0, 0, []), months)
    page_container = usp.format_page(months[0])
    rendered = "\n".join(c.content for c in page_container.children if isinstance(c, discord.ui.TextDisplay))
    assert "…and 5 more channel(s)" in rendered

    # 6. counter.py errors are ephemeral & /stats user details says Newer and Older
    assert "Newer and Older" in Counter.user_stats_slash.extras["details"]
    assert "Previous and Next" not in Counter.user_stats_slash.extras["details"]
    # The lookup menus: outside a server the answer is a private error; with tracking off, Keyword Counts answers privately after a public defer (the loading message is deleted first).
    menus = Menus.__new__(Menus)
    rules_off = AsyncMock(return_value=ServerRules(GuildRules(private_replies=False)))
    menus.cog = SimpleNamespace(
        bot=SimpleNamespace(db=SimpleNamespace(has_tracking_enabled=AsyncMock(return_value=False), get_rules=rules_off))
    )
    inter_dm = _fake_interaction(guild_id=None)
    await menus.message_stats_callback(inter_dm, SimpleNamespace(author=SimpleNamespace(bot=False)))
    assert inter_dm.response.send_message.call_args.kwargs.get("ephemeral") is True
    inter_off = _fake_interaction(guild_id=123)
    inter_off.guild = SimpleNamespace(
        id=123, name="Test Guild", get_channel=lambda cid: None, get_channel_or_thread=lambda cid: None
    )
    inter_off.channel = None
    await menus.keyword_counts_callback(inter_off, SimpleNamespace(id=5, mention="<@5>"))
    inter_off.delete_original_response.assert_awaited_once()
    assert inter_off.followup.send.call_args.kwargs.get("ephemeral") is True

    # 7. JarSettingsView category label in remove select
    cat = MagicMock(spec=discord.CategoryChannel)
    cat.name = "General"
    cat.is_obfuscated = lambda: False
    cat.permissions_for = lambda who: discord.Permissions(view_channel=True)
    jar_guild = SimpleNamespace(id=1, name="G", icon=None, get_channel=lambda cid: cat if cid == 50 else None)
    jar_guild.default_role = SimpleNamespace(id=1, guild=jar_guild)
    cat.guild = jar_guild
    jar_view = JarSettingsView(SimpleNamespace(bot=SimpleNamespace(db=None), invalidate=lambda g: None), jar_guild, 1)
    jar_view.settings = {"skip_age_restricted": False}
    jar_view.rules = {50: "include"}
    c = discord.ui.Container()
    jar_view._populate_channels_tab(c)
    select_opts = [
        opt.label
        for row in c.children
        if isinstance(row, discord.ui.ActionRow)
        for child in row.children
        if isinstance(child, discord.ui.Select)
        for opt in child.options
    ]
    assert "General (category)" in select_opts, select_opts
    await settings_menu(jar_guild)

    # 8. Errors.py logs MissingPermissions/CheckFailure/CommandOnCooldown at INFO without traceback, stops static ErrorDisplayView
    static_err = Errors.ErrorDisplayView("Title", "Desc", traceback_str="", author_id=1)
    assert static_err.is_finished()
    assert OwnerCommands.kept_view(SimpleNamespace(label="user"), {}, None).is_finished()
    assert OwnerCommands.kept_view(SimpleNamespace(label="user"), {"count_ignored_users": 1}, None).is_finished()

    handler = _CaptureHandler()
    Errors.log.addHandler(handler)
    old_level = Errors.log.level
    Errors.log.setLevel(logging.INFO)
    try:
        for err in (
            app_commands.MissingPermissions(["manage_guild"]),
            app_commands.CommandOnCooldown(app_commands.Cooldown(1, 5.0), 2.5),
            app_commands.CheckFailure("nope"),
        ):
            await Errors.handle_interaction_error(_fake_interaction(), err)
        assert len(handler.records) == 3
        assert all(r.levelno == logging.INFO for r in handler.records)
        assert all("Traceback" not in r.getMessage() for r in handler.records)
    finally:
        Errors.log.removeHandler(handler)
        Errors.log.setLevel(old_level)

    print("wc_ui_parity_check: 8/8 checks passed")


if __name__ == "__main__":
    asyncio.run(run_checks())
