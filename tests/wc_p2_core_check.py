"""Verification checks for WordCounter Section 4 Commit 9 (WC 1.12, 1.13, 1.14, 1.17 analyze_chat)."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
import sys
from unittest.mock import AsyncMock, MagicMock

import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import make_mocked_request  # noqa: E402
from cogs.analyze_chat import AnalysisCancelled, AnalyzeChat, AnalyzeConfirmView, LiveCoverage, Progress  # noqa: E402
from cogs.counter_cmds import SettingsMenuView  # noqa: E402
from cogs.swear_jar import JarSettingsView  # noqa: E402
from cogs.utils.components import code_span  # noqa: E402
from cogs.utils.rules import Author, KeywordChange, ServerRules  # noqa: E402
from web.dashboard import settings_action  # noqa: E402


def _text_dumps(view: discord.ui.LayoutView) -> str:
    parts = []
    for child in view.children:
        if isinstance(child, discord.ui.Container):
            for item in child.children:
                if isinstance(item, discord.ui.TextDisplay):
                    parts.append(item.content)
        elif isinstance(child, discord.ui.TextDisplay):
            parts.append(child.content)
    return "\n".join(parts)


async def test_keywords_budget_and_web() -> None:
    bot = MagicMock()
    bot.db = MagicMock()
    guild = MagicMock(spec=discord.Guild)
    guild.id = 10
    guild.name = "TestGuild"
    guild.icon = None

    long_keywords = [f"keyword_{i:03d}" for i in range(350)]  # > 4000 chars joined
    bot.db.get_keywords = AsyncMock(return_value=long_keywords)
    view = SettingsMenuView(bot, guild, 42)
    view.active_tab = "keywords"
    view.keywords = long_keywords
    view.build_ui()

    edit_btn = None
    for row in view.children[0].children:
        if isinstance(row, discord.ui.ActionRow):
            for comp in row.children:
                if isinstance(comp, discord.ui.Button) and comp.label == "Edit list":
                    edit_btn = comp
    assert edit_btn is not None and edit_btn.disabled is True
    assert "over 4,000 characters" in _text_dumps(view)

    inter = MagicMock(spec=discord.Interaction)
    inter.response = AsyncMock()
    inter.edit_original_response = AsyncMock()
    view.load_state = AsyncMock()
    view.refresh_and_edit = AsyncMock()
    await view._open_bulk_keyword_modal(inter)
    inter.response.send_modal.assert_not_awaited()
    view.refresh_and_edit.assert_awaited_once()
    assert "over 4,000 characters" in view.refresh_and_edit.await_args.kwargs["status_banner"][0]

    # Web allows > 2000 chars up to 16000 without truncating and rejects > 16000 cleanly.
    db = MagicMock()
    db.get_guild_tracking_config = AsyncMock(return_value=({1}, set()))
    db.replace_keywords = AsyncMock(return_value=KeywordChange([], [], [], [], [], []))
    app = {"bot": SimpleNamespace(db=db, blacklisted=set(), get_cog=lambda _: None)}

    import web.dashboard as dash

    orig_member_access = dash.member_access
    orig_read_form = dash.read_form
    try:
        dash.member_access = AsyncMock(return_value=(guild, MagicMock(spec=discord.Member), True))
        payload_3k = ", ".join(f"word{i}" for i in range(400))
        assert len(payload_3k) > 2000
        dash.read_form = AsyncMock(return_value=({"action": "keywords", "keywords": payload_3k}, True))
        resp = await settings_action(make_mocked_request("POST", "/dashboard/10/settings", app=app))
        assert resp.headers["Location"] == "/dashboard/10/settings?msg=keywords_saved"
        saved = db.replace_keywords.await_args.args[1]
        assert "word399" in saved

        db.replace_keywords.reset_mock()
        dash.read_form = AsyncMock(return_value=({"action": "keywords", "keywords": "a" * 16001}, True))
        resp2 = await settings_action(make_mocked_request("POST", "/dashboard/10/settings", app=app))
        assert resp2.headers["Location"] == "/dashboard/10/settings?msg=keywords_too_long"
        db.replace_keywords.assert_not_awaited()
    finally:
        dash.member_access = orig_member_access
        dash.read_form = orig_read_form

    html = (ROOT / "web" / "templates" / "server_settings.html").read_text(encoding="utf-8")
    assert 'maxlength="16000"' in html
    print("PASS test_keywords_budget_and_web")


async def test_swear_jar_goal_and_perms() -> None:
    bot = MagicMock()
    bot.db = MagicMock()
    bot.db.jar_goal = AsyncMock(return_value=None)
    bot.db.jar_set_goal = AsyncMock()
    bot.db.jar_update_goal = AsyncMock()
    bot.db.jar_update = AsyncMock()
    cog = MagicMock()
    cog.bot = bot

    guild = MagicMock(spec=discord.Guild)
    guild.id = 20
    guild.name = "JarGuild"
    guild.icon = None
    guild.me = None
    guild.get_channel.return_value = None

    view = JarSettingsView(cog, guild, 99)
    view.settings = {"currency": "money", "unit_cents": 25, "delete_mode": False}
    view.goal = None
    view.refresh_and_edit = AsyncMock()
    bot.db.jar_bundle = AsyncMock(return_value={"settings": view.settings, "goal": None})

    inter = MagicMock(spec=discord.Interaction)
    inter.response = AsyncMock()
    inter.channel = MagicMock(spec=discord.VoiceChannel)
    inter.channel_id = 555

    # guild.me is None should not crash delete_mode or toggle_goal_ping
    await view._toggle_delete_mode(inter)
    bot.db.jar_update.assert_not_awaited()

    await view._save_goal(inter, ["Pizza", "10"])
    bot.db.jar_set_goal.assert_awaited_once()
    assert bot.db.jar_set_goal.await_args.args[3] is None

    # Thread falls back to parent TextChannel when bot can post there.
    me = MagicMock(spec=discord.Member)
    me.guild_permissions = discord.Permissions(mention_everyone=True)
    guild.me = me
    parent = MagicMock(spec=discord.TextChannel)
    parent.id = 777
    parent.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True, mention_everyone=False
    )
    thread = MagicMock(spec=discord.Thread)
    thread.parent = parent
    inter.channel = thread
    bot.db.jar_set_goal.reset_mock()
    await view._save_goal(inter, ["Cake", "20"])
    assert bot.db.jar_set_goal.await_args.args[3] == 777

    # Channel-level mention_everyone denies ping even if guild_permissions has mention_everyone.
    view.goal = {"channel_id": 777, "ping": False, "completed_at": None}
    bot.db.jar_goal.return_value = view.goal
    guild.get_channel.return_value = parent
    await view._toggle_goal_ping(inter)
    bot.db.jar_update_goal.assert_not_awaited()
    print("PASS test_swear_jar_goal_and_perms")


async def test_analyze_chat_fixes() -> None:
    bot = MagicMock()
    bot.blacklisted = set()
    bot.db = MagicMock()
    cog = AnalyzeChat(bot)

    guild = MagicMock(spec=discord.Guild)
    guild.id = 30
    guild.me = None
    assert await cog._crawl_targets(guild, MagicMock(), Progress()) == []

    # Mismatched interrupted run refuses cleanly and does not clear/start.
    bot.db.saved_analysis = AsyncMock(return_value="server")
    bot.db.has_tracking_enabled = AsyncMock(return_value=True)
    bot.db.get_rules = AsyncMock(return_value=ServerRules())
    bot.db.get_analysis_run = AsyncMock(return_value={"kind": "server", "members": {1}})
    inter = MagicMock(spec=discord.Interaction)
    inter.guild = guild
    inter.user = MagicMock(id=1)
    inter.response = MagicMock()
    inter.response.is_done.return_value = True
    inter.followup = AsyncMock()
    resumed = await cog._resume_interrupted(inter, "swears")
    assert resumed is True
    assert guild.id not in cog.running_guilds
    sent_view = inter.followup.send.await_args.kwargs["view"]
    assert "/analyze_chat whole_server" in _text_dumps(sent_view)

    # _search_window stops immediately when target is forgotten.
    cog._reserve(guild.id)
    await cog.forget_target(42, "user")
    cog._search = AsyncMock()
    try:
        await cog._search_window(
            guild, Author(42), 999999, set(), MagicMock(), LiveCoverage(set(), {}, 1), MagicMock(), Progress()
        )
        raise AssertionError("Expected AnalysisCancelled")
    except AnalysisCancelled:
        pass
    cog._search.assert_not_awaited()
    cog._finished(guild.id)

    # run_server and run_swears catch setup errors and update status instead of sticking on Starting.
    bot.db.saved_analysis = AsyncMock(return_value=None)
    cog._pending_members = AsyncMock(side_effect=RuntimeError("boom"))
    inter.message = MagicMock()
    inter.message.edit = AsyncMock()
    await cog.run_server(inter)
    assert guild.id not in cog.running_guilds
    assert "unexpected error" in _text_dumps(inter.message.edit.await_args.kwargs["view"])

    inter.message.edit.reset_mock()
    bot.db.jar_counted = AsyncMock(side_effect=RuntimeError("boom2"))
    await cog.run_swears(inter)
    assert guild.id not in cog.running_guilds
    assert "unexpected error" in _text_dumps(inter.message.edit.await_args.kwargs["view"])

    # AnalyzeConfirmView uses code_span for keywords with backticks.
    confirm = AnalyzeConfirmView(cog, 1, ["a`b"], LiveCoverage(set(), {}, 1), swears=False)
    text = _text_dumps(confirm)
    assert code_span("a`b") in text and f"`{'a`b'}`" not in text.replace(code_span("a`b"), "")
    print("PASS test_analyze_chat_fixes")


async def test_members_after_a_reconnect() -> None:
    """A new gateway session replaces the server while its member list is coming, which ends the old list where it was: the analysis takes the new server's list, so nobody is left out."""
    servers = {}
    bot = SimpleNamespace(
        blacklisted={4},
        get_guild=servers.get,
        db=SimpleNamespace(
            get_analyzed_users=AsyncMock(return_value={3}), get_rules=AsyncMock(return_value=ServerRules())
        ),
    )
    cog = AnalyzeChat.__new__(AnalyzeChat)
    cog.bot = bot

    def server(chunked: bool = False) -> SimpleNamespace:
        made = SimpleNamespace(id=1, chunked=chunked, members=[])
        made.chunk = AsyncMock(side_effect=lambda: fill(made, 5))
        return made

    def fill(made: SimpleNamespace, count: int) -> None:
        made.members = [SimpleNamespace(id=n, bot=n == 5) for n in range(1, count + 1)]

    async def pending(guild: SimpleNamespace) -> tuple[list[int], int]:
        members, done = await cog._pending_members(guild)
        return [member.id for member in members], done

    whole = ([1, 2], 1)
    usual = servers[1] = server()
    assert await pending(usual) == whole and usual.chunk.await_count == 1

    old, new = server(), server()

    def reconnect() -> None:
        fill(old, 1)
        servers[1] = new

    servers[1] = old
    old.chunk = AsyncMock(side_effect=reconnect)
    assert await pending(old) == whole, "the list a reconnect cut off was used"
    assert new.chunk.await_count == 1

    # Discord's own count can stay off, so a list that never looks whole is asked for once and used; one server after another that is replaced ends too.
    servers[1] = server()
    replaced = [servers[1]]

    def again() -> None:
        replaced.append(server())
        replaced[-1].chunk = AsyncMock(side_effect=again)
        servers[1] = replaced[-1]

    servers[1].chunk = AsyncMock(side_effect=again)
    await pending(servers[1])
    assert len(replaced) == 3

    # Removed from the server meanwhile: what came is all there is, and the run stops by itself.
    gone = servers[1] = server()
    gone.chunk = AsyncMock(side_effect=lambda: (fill(gone, 2), servers.clear()))
    assert await pending(gone) == ([1, 2], 0)
    print("PASS test_members_after_a_reconnect")


async def main() -> None:
    await test_keywords_budget_and_web()
    await test_swear_jar_goal_and_perms()
    await test_analyze_chat_fixes()
    await test_members_after_a_reconnect()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
