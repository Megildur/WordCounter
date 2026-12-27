"""Reads the parsed code of every file and fails where a channel's or category's name is written without asking whether Discord hides the channel (tests/helpers/scan_channel_names.py). A menu or an answer uses `components.channel_name` or a mention; code that needs the name itself asks `components.is_hidden` about that channel first.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_channel_name_scan_check.py
"""

import os
import pathlib
import sys

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from scan_channel_names import told_names  # noqa: E402

FAILS = []

WEBSITE = "the website doesn't ask yet"
# What the scan finds and is let through, by file and function, and why. Each has to match something, or it is out of date.
FINE = {
    ("cogs/counter_cmds.py", "LeaderboardPaginator.format_page"): "what the leaderboard counts, not a Discord category",
    ("cogs/utils/discord_shims.py", "is_obfuscated_channel"): "the question itself",
    ("web/dashboard.py", "channel_label"): WEBSITE,
    ("web/dashboard.py", "channel_groups"): WEBSITE,
    ("web/pages.py", "command_reference"): "the command at the top of a group",
    ("web/rules_pages.py", "keyword_editor"): WEBSITE,
    ("web/rules_pages.py", "settings_json"): "a list of channel IDs",
    ("web/swearjar.py", "goal_channels"): WEBSITE,
}

# Ways to write a name that have to be found, and ways that are fine.
WRITTEN = {
    "a menu label": "def f(guild, id):\n    channel = guild.get_channel(id)\n    return Option(label=f'#{channel.name}')",
    "a fallback name": "def f(guild, id):\n    return getattr(guild.get_channel(id), 'name', 'Deleted channel')",
    "the channel in an f-string": "def f(interaction):\n    return f'Used in {interaction.channel}'",
    "a channel's category": "def f(channel):\n    return channel.category.name if channel.category else None",
    "a sorted loop": "def f(guild):\n    for one in sorted(guild.voice_channels, key=by):\n        show(one.name)",
    "a question about another channel": "def f(channel, other_channel):\n    return is_hidden(other_channel) or channel.name",
}
ASKED = {
    "is_hidden": "def f(channel):\n    return 'Hidden' if components.is_hidden(channel) else channel.name",
    "is_obfuscated_channel": "def f(category):\n    return None if is_obfuscated_channel(category) else category.name",
    "a mention": "def f(channel):\n    return f'{channel.mention} <#{channel.id}>'",
    "a log line": "def f(channel):\n    log.info(f'Left {channel.name}')",
    "a list of IDs": "def f(rule):\n    return [str(channel_id) for channel_id in rule.channels]",
}


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


for what, code in WRITTEN.items():
    check(told_names(code), f"the scan finds {what}")
for what, code in ASKED.items():
    check(not told_names(code), f"the scan lets {what} pass {told_names(code)}")

files = [
    *sorted(pathlib.Path().glob("*.py")),
    *(path for top in ("cogs", "web") for path in sorted(pathlib.Path(top).rglob("*.py"))),
]
found = [(path.as_posix(), told) for path in files for told in told_names(path.read_text(encoding="utf-8"))]
unasked = [
    f"{path}:{told.line} {told.where} writes {told.channel}'s name"
    for path, told in found
    if (path, told.where) not in FINE
]
check(len(files) > 60, f"every file is read ({len(files)})")
check(not unasked, f"no channel's name is written without asking whether it is hidden {unasked}")
unused = [" ".join(key) for key in FINE if key not in {(path, told.where) for path, told in found}]
check(not unused, f"every exception still matches something {unused}")

print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
