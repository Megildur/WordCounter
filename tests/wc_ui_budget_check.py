"""Verify Components V2 4,000-character budget guards on SectionMenu and Swear Jar channels."""

from __future__ import annotations
import asyncio
import pathlib
import sys
from types import SimpleNamespace
import discord

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cogs.utils.components import TEXT_BUDGET, fit_container_text, summarize_channels  # noqa: E402
from cogs.utils.menus import SectionMenu  # noqa: E402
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

    print("wc_ui_budget_check: 4/4 checks passed")


if __name__ == "__main__":
    asyncio.run(run_checks())
