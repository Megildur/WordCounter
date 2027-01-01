"""Verify Components V2 budgets: the 4,000-character guard on SectionMenu and Swear Jar channels, and every page of /settings at its fullest against Discord's limits."""

from __future__ import annotations
import asyncio
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import discord

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests" / "helpers"))

from wc_sqlite_db import make_db  # noqa: E402
from cogs.counter_cmds import SettingsMenuView  # noqa: E402
from cogs.utils import menus, rules  # noqa: E402
from cogs.utils.components import TEXT_BUDGET, fit_container_text, summarize_channels  # noqa: E402
from cogs.utils.menus import SectionMenu  # noqa: E402
from cogs.utils.settings_pages import KEYWORD_PAGES  # noqa: E402
from cogs.swear_jar import JarSettingsView  # noqa: E402


def _total_text(container: discord.ui.Container) -> int:
    total = 0
    for child in container.children:
        if isinstance(child, discord.ui.TextDisplay):
            total += len(child.content)
        elif isinstance(child, discord.ui.Section):
            for sub in child.children:
                if isinstance(sub, discord.ui.TextDisplay):
                    total += len(sub.content)
    return total


def _make_guild(channel_count: int) -> SimpleNamespace:
    channels = {}
    here = SimpleNamespace(id=999)
    for idx in range(channel_count):
        cid = 10_000_000_000_000_000 + idx
        channels[cid] = SimpleNamespace(
            id=cid,
            name=f"chan-{idx}",
            mention=f"<#{cid}>",
            guild=here,
            permissions_for=lambda who: discord.Permissions(view_channel=True),
        )
    return SimpleNamespace(
        default_role=SimpleNamespace(id=999, guild=here),
        id=999,
        name="Test Guild",
        icon=None,
        get_channel=lambda cid: channels.get(cid),
        roles=[],
        text_channels=[],
    )


class _HugeTabMenu(SectionMenu):
    sections = (("main", "Main", "Main tab"), ("other", "Other", "Other tab"))
    title = "Huge Menu"
    closed_hint = "Closed."

    def description(self) -> str:
        return "A" * 200

    def _populate_main_tab(self, container: discord.ui.Container) -> None:
        container.add_item(discord.ui.TextDisplay("line\n" * 600))
        container.add_item(discord.ui.TextDisplay("tail\n" * 500))


async def run_checks() -> None:
    guild = _make_guild(120)

    # 1. summarize_channels behavior (empty, within limit, over limit)
    assert summarize_channels(guild, [], limit=40, sep=", ", empty="None") == "None"
    five = summarize_channels(guild, [10_000_000_000_000_000 + i for i in range(5)], limit=40, sep=", ", empty="None")
    assert "and " not in five and five.count("<#") == 5
    many = summarize_channels(guild, [10_000_000_000_000_000 + i for i in range(120)], limit=40, sep=", ", empty="None")
    assert many.endswith("and 80 more"), many
    assert many.count("<#") == 40

    # 2. fit_container_text with Section header + multiple TextDisplays
    container = discord.ui.Container()
    container.add_item(
        discord.ui.Section(
            discord.ui.TextDisplay("Header " + "h" * 100), accessory=discord.ui.Thumbnail("https://example.com/a.png")
        )
    )
    container.add_item(discord.ui.TextDisplay("body1\n" * 700))
    container.add_item(discord.ui.TextDisplay("body2\n" * 300))
    container.add_item(discord.ui.TextDisplay("Footer note"))
    assert _total_text(container) > TEXT_BUDGET
    fit_container_text(container)
    total = _total_text(container)
    assert total <= TEXT_BUDGET, f"total {total} > {TEXT_BUDGET}"
    # Every TextDisplay remains non-empty
    for child in container.children:
        if isinstance(child, discord.ui.TextDisplay):
            assert len(child.content) >= 1

    # 3. SectionMenu.build_ui enforces TEXT_BUDGET
    menu = _HugeTabMenu(SimpleNamespace(), guild, author_id=1, denied_message="No")
    menu.status_banner = ("Status " + "s" * 300, discord.Colour.orange())
    menu.build_ui()
    containers = [item for item in menu.children if isinstance(item, discord.ui.Container)]
    assert len(containers) == 1
    assert _total_text(containers[0]) <= TEXT_BUDGET

    # 4. JarSettingsView._populate_channels_tab with 120 includes + 120 excludes stays well under 4,000 chars
    cog = SimpleNamespace(bot=SimpleNamespace(db=None), invalidate=lambda gid: None)
    jar_view = JarSettingsView(cog, guild, author_id=1)
    jar_view.active_tab = "channels"
    jar_view.settings = {"skip_age_restricted": False}
    jar_view.rules = {
        **{10_000_000_000_000_000 + i: "include" for i in range(120)},
        **{10_000_000_000_001_000 + i: "exclude" for i in range(120)},
    }
    jar_view.build_ui()
    jar_container = [item for item in jar_view.children if isinstance(item, discord.ui.Container)][0]
    jar_total = _total_text(jar_container)
    assert jar_total <= TEXT_BUDGET, f"jar_total {jar_total} > {TEXT_BUDGET}"
    tab_text = "\n".join(c.content for c in jar_container.children if isinstance(c, discord.ui.TextDisplay))
    assert "and 80 more" in tab_text

    # 5. Every page of /settings at its fullest: long keywords, the update note, full lists and a long banner
    pages = await settings_at_their_fullest(guild)

    print(f"wc_ui_budget_check: 5/5 checks passed ({pages} pages of /settings)")


async def settings_at_their_fullest(guild: SimpleNamespace) -> int:
    """Draws each page with everything it can hold, and checks that it is within Discord's limits before `fit_container_text` has to cut anything, so no page loses its last lines. Returns how many pages were drawn."""
    db, conn = make_db()
    channels = [10_000_000_000_000_000 + number for number in range(120)]
    longest = f"{'w' * 218}"
    keywords = [f"{number:02d}{longest}" for number in range(60)]
    await db.add_keywords(guild.id, keywords)
    conn.execute(
        "INSERT INTO guild_settings (guild_id, name, value) VALUES (?, ?, '1')", (guild.id, rules.UPDATE_NOTICE)
    )
    await db.save_settings(
        guild.id,
        {"ignore_prefixes": "! ? . $"},
        ignored_roles=channels[: rules.MAX_RULE_TARGETS],
        ignored_users=channels[: rules.MAX_RULE_TARGETS],
        command_channels=channels[: rules.MAX_RULE_TARGETS],
    )
    full_rule = rules.KeywordRule(
        keywords[0],
        channel_mode="only",
        people_mode="only",
        alert_mode="milestone",
        channels=frozenset(channels[: rules.MAX_RULE_TARGETS]),
        roles=frozenset(channels[: rules.MAX_RULE_TARGETS]),
        users=frozenset(channels[: rules.MAX_RULE_TARGETS]),
    )
    assert await db.save_keyword_rule(guild.id, full_rule) is None
    bot = SimpleNamespace(db=db, get_cog=lambda name: None)
    drawn = [(key, None) for key, _, _ in SettingsMenuView.sections]
    drawn += [("keyword", page) for page in KEYWORD_PAGES]
    # What the page says after all the 25 keywords its menu offers were removed at once.
    view = SettingsMenuView(bot, guild, 1)
    view.active_tab = "keywords"
    await view.load_state()
    view.build_ui()
    selects = [i for i in view.walk_children() if isinstance(i, discord.ui.Select)]
    remove = next((i for i in selects if i.placeholder.startswith("Remove")), None)
    assert remove is not None, "long keywords can't be removed from the keywords page"
    response = SimpleNamespace(is_done=lambda: True)
    press = SimpleNamespace(
        response=response,
        edit_original_response=AsyncMock(),
        data={"values": [option.value for option in remove.options]},
    )
    await remove.callback(press)
    banner = view.current.status_banner
    assert banner[0].startswith("Removed 25"), banner
    await db.add_keywords(guild.id, keywords)
    await db.save_keyword_rule(guild.id, full_rule)
    for tracked in ("whole", "picked"):
        if tracked == "whole":
            await db.enable_whole_server(guild.id)
            await db.add_ignored_channels(guild.id, channels)
        else:
            await db.switch_to_specific_mode(guild.id)
            await db.add_watched_channels(guild.id, channels)
        for tab, keyword_page in drawn:
            view = SettingsMenuView(bot, guild, 1)
            view.active_tab, view.status_banner = tab, banner
            if keyword_page:
                view.keyword_name, view.keyword_page = keywords[0], keyword_page
            await view.load_state()
            with patch.object(menus, "fit_container_text", lambda container: None):
                view.build_ui()
            box = view.children[0]
            what = f"{tab} {keyword_page or ''} ({tracked})"
            count, text = 1 + sum(1 for _ in box.walk_children()), _total_text(box)
            assert count <= 40, f"{what} has {count} components"
            assert text <= TEXT_BUDGET, f"{what} has {text} characters"
            for control in box.walk_children():
                options = getattr(control, "options", [])
                assert len(options) <= 25, f"{what} has a menu with {len(options)} choices"
                assert len({option.value for option in options}) == len(options), f"{what} has a choice twice"
                assert all(max(len(o.label), len(o.value), len(o.description or "")) <= 100 for o in options), what
                assert len(getattr(control, "label", None) or "") <= 80, f"{what}: {control.label}"
    return 2 * len(drawn)


if __name__ == "__main__":
    asyncio.run(run_checks())
