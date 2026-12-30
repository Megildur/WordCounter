"""Verification checks for WordCounter Section 4 Commit 10 (WC 1.15, 1.16, 1.17 safe_money/cards.avatar, 4.2.6, README)."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import make_mocked_request  # noqa: E402
from OwnerCommands import CORE_EXTENSIONS, OwnerCog  # noqa: E402
from cogs.utils import cards, components  # noqa: E402
from cogs.utils.rules import Author, GuildRules, KeywordRule, Place, ServerRules  # noqa: E402
from web import dashboard  # noqa: E402


def test_owner_extensions_and_sync_clear() -> None:
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    main_core = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "CORE_EXTENSIONS":
                    main_core = ast.literal_eval(node.value)
    assert main_core == CORE_EXTENSIONS

    bot = MagicMock()
    bot.extensions = {}
    bot.unload_extension = AsyncMock()
    cog = OwnerCog(bot)
    listed = asyncio.run(cog.all_extensions())
    for name in CORE_EXTENSIONS:
        assert name in listed

    async def _run() -> None:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(spec=discord.Member)
        inter.user.guild_permissions = discord.Permissions(administrator=True)
        inter.user.is_timed_out = lambda: False
        inter.response = AsyncMock()
        inter.followup = AsyncMock()
        await cog.ext.callback(cog, inter, "unload", "OwnerCommands")
        bot.unload_extension.assert_not_awaited()
        sent_view = inter.followup.send.await_args.kwargs["view"]
        text = "\n".join(c.content for c in sent_view.children[0].children if isinstance(c, discord.ui.TextDisplay))
        assert "reload" in text.lower()

        inter.followup.send.reset_mock()
        bot.tree.get_commands.return_value = [MagicMock()]
        await cog.sync_clear.callback(cog, inter, "Global")
        clr_view = inter.followup.send.await_args.kwargs["view"]
        clr_text = "\n".join(c.content for c in clr_view.children[0].children if isinstance(c, discord.ui.TextDisplay))
        assert "empty tree" in clr_text.lower()
        assert "reload" in clr_text.lower()

    asyncio.run(_run())
    print("PASS test_owner_extensions_and_sync_clear")


def test_counting_and_cards() -> None:
    rules = ServerRules(GuildRules(), tuple(map(KeywordRule, ("c++", ":3", "#1", "love", "c++a"))))

    def measured(text):
        return rules.measure(text, 0, 0, Place(5, frozenset({5}), "text", True, True), Author(7))

    assert measured("HTTPS://example.com Http://a.b/c http://x.y").attachments == 3
    assert measured("I love c++ and :3 and #1!").keywords == {"c++": 1, ":3": 1, "#1": 1, "love": 1}
    assert measured("gloves c++b foo:3").keywords == {}

    async def _run() -> None:
        user = SimpleNamespace(display_avatar="https://cdn.discordapp.com/avatars/7/abc.png?size=1024")
        for error in (aiohttp.ClientError("cdn reset"), OSError("network down"), TimeoutError()):
            session = MagicMock()
            session.get.side_effect = error
            with patch.object(cards.http, "get_session", lambda session=session: session):
                assert await cards.avatar(user) is None
            assert session.get.call_count == 1

    asyncio.run(_run())
    print("PASS test_counting_and_cards")


async def test_dashboard_former_members() -> None:
    components._fetched_names[999111] = (10**12, "CachedFormer")
    guild = MagicMock(spec=discord.Guild)
    guild.id = 5
    guild.name = "Guild5"
    guild.icon = None
    guild.chunked = False
    guild.get_member.return_value = None

    bot = MagicMock()
    bot.get_user.side_effect = lambda uid: (
        SimpleNamespace(
            display_name="BotUser",
            display_avatar=SimpleNamespace(with_size=lambda _: SimpleNamespace(url="https://cdn/a.png")),
        )
        if uid == 888
        else None
    )
    assert dashboard.person(guild, 888, bot)["name"] == "BotUser"
    assert dashboard.person(guild, 999111, bot)["name"] == "CachedFormer"
    assert dashboard.person(guild, 777, bot)["name"] == "Former member"

    db = MagicMock()
    db.get_leaderboard = AsyncMock(
        side_effect=lambda metric, gid, cid: [(999111, 50)] if metric == "words" else [(999111, 10)]
    )
    db.get_member_totals_for_ids = AsyncMock(return_value=({999111: 50}, {999111: 10}))
    db.get_member_totals = AsyncMock(return_value=({999111: 50}, {999111: 10}))
    db.get_rules = AsyncMock(return_value=ServerRules())
    bot.db = db
    guild.members = []
    app = {"bot": bot}

    orig_member_access = dashboard.member_access
    orig_render = dashboard.render
    captured = {}

    def fake_render(req, tmpl, active, **ctx):
        captured["tmpl"] = tmpl
        captured["ctx"] = ctx
        return aiohttp.web.Response(text="ok")

    try:
        dashboard.member_access = AsyncMock(return_value=(guild, MagicMock(spec=discord.Member), True))
        dashboard.render = fake_render
        req = make_mocked_request("GET", "/dashboard/5/members?former=1", app=app)
        await dashboard.members(req)
        assert captured["ctx"]["showing_former"] is True
        assert captured["ctx"]["rows"][0]["name"] == "CachedFormer"
        assert captured["ctx"]["chunked"] is False
        # The former members list reads everyone's words and messages in one call, not two full leaderboards.
        assert db.get_member_totals.await_count == 1 and db.get_leaderboard.await_count == 0

        req2 = make_mocked_request("GET", "/dashboard/5/members?q=999111", app=app)
        await dashboard.members(req2)
        assert len(captured["ctx"]["rows"]) == 1
        assert captured["ctx"]["rows"][0]["id"] == 999111
    finally:
        dashboard.member_access = orig_member_access
        dashboard.render = orig_render

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "7. Set up website logins." in readme and "8. Sync slash commands." in readme
    assert (ROOT / "cogs" / "swear_jar.py").read_text(encoding="utf-8").count(
        "safe_money(settings, record['amount'])"
    ) == 1
    print("PASS test_dashboard_former_members")


async def test_dashboard_lists_counted_bots() -> None:
    """The Members page lists and finds other bots where the server counts them, and nowhere else; WordCounter, whose messages are never counted, is never on it."""

    def member(uid: int, name: str, is_bot: bool) -> SimpleNamespace:
        return SimpleNamespace(
            id=uid,
            name=name.lower(),
            display_name=name,
            bot=is_bot,
            display_avatar=SimpleNamespace(with_size=lambda _: SimpleNamespace(url="https://cdn/a.png")),
        )

    people = {m.id: m for m in (member(1, "Ann", False), member(50, "Helper", True), member(999, "WordCounter", True))}
    guild = SimpleNamespace(id=5, members=list(people.values()), get_member=people.get, chunked=True)
    db = MagicMock()
    db.get_member_totals_for_ids = AsyncMock(
        side_effect=lambda _gid, ids: ({uid: 7 for uid in ids if uid == 50}, {uid: 3 for uid in ids if uid == 50})
    )
    bot = SimpleNamespace(db=db, user=SimpleNamespace(id=999), blacklisted=set(), get_user=lambda _uid: None)
    shown = {}

    def fake_render(_req, _tmpl, _active, **ctx):
        shown.update(ctx)
        return aiohttp.web.Response(text="ok")

    with (
        patch.object(dashboard, "member_access", AsyncMock(return_value=(guild, None, True))),
        patch.object(dashboard, "render", fake_render),
        patch.object(dashboard, "guild_context", lambda *_: {}),
    ):
        for count_bots, query, expected in (
            (False, "", [(1, 0, 0)]),
            (False, "?q=50", []),
            (False, "?q=helper", []),
            (True, "", [(1, 0, 0), (50, 7, 3)]),
            (True, "?q=50", [(50, 7, 3)]),
            (True, "?q=helper", [(50, 7, 3)]),
            (True, "?q=999", []),
        ):
            db.get_rules = AsyncMock(return_value=ServerRules(GuildRules(count_bots=count_bots)))
            await dashboard.members(make_mocked_request("GET", f"/dashboard/5/members{query}", app={"bot": bot}))
            found = [(row["id"], row["words"], row["messages"]) for row in shown["rows"]]
            assert found == expected and shown["total"] == len(expected), (count_bots, query, found)
    print("PASS test_dashboard_lists_counted_bots")


if __name__ == "__main__":
    test_owner_extensions_and_sync_clear()
    test_counting_and_cards()
    asyncio.run(test_dashboard_former_members())
    asyncio.run(test_dashboard_lists_counted_bots())
    print("ALL CHECKS PASSED")
