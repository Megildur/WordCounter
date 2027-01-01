"""Which channels a server counted at each moment, so /analyze_chat can count the older messages of a channel that was added after tracking or the swear jar was turned on.

The tracking lists and the swear jar's channel rules say what counts today. `list_history` has a row for each stretch in which an entry was on one of them, written in the same transaction as the change itself (`sync_statements`). A tracking or coverage period says when the server was counted, and the lists of that time say which of its channels were.
"""

from __future__ import annotations
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from typing import Any, NamedTuple
from cogs.utils.mysql import TABLE_OPTIONS

# started and ended are snowflakes, like those of tracking_periods, and ended is NULL while the entry is on its list. A list_name is one of LISTS, KNOWN, HAD_COUNTS or HAD_SWEARS.
LIST_HISTORY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS list_history (
    guild_id BIGINT NOT NULL, list_name VARCHAR(16) NOT NULL, channel_id BIGINT NOT NULL, started BIGINT NOT NULL,
    ended BIGINT, PRIMARY KEY (guild_id, list_name, channel_id, started))"""
    + TABLE_OPTIONS,
)

# What is on each list now, as (guild_id, channel_id) rows. `jar_age` is a setting rather than a list: its one row, for channel 0, says that the jar listens in age-restricted channels too.
LISTS = {
    "watched": "SELECT guild_id, channel_id FROM channels",
    "ignored": "SELECT guild_id, channel_id FROM `ignore`",
    "jar_include": "SELECT guild_id, channel_id FROM jar_channels WHERE rule = 'include'",
    "jar_exclude": "SELECT guild_id, channel_id FROM jar_channels WHERE rule = 'exclude'",
    "jar_age": "SELECT guild_id, 0 AS channel_id FROM jar_settings WHERE skip_age_restricted = 0",
}
# The server's one row that says from when on its lists are known. Before that, every channel is taken as counted, because nothing would be worse than counting it twice.
KNOWN = "known"
# The channels that held counts, or swears, when the table was made. They may have been on the lists before and taken off, so they are taken as counted until then.
HAD_COUNTS = "had_counts"
HAD_SWEARS = "had_swears"


def sync_statements(guild_id: int, now: int) -> list[tuple[str, list[tuple[Any, ...]]]]:
    """The statements, as (sql, rows), that bring a server's `list_history` in step with its lists after a change to any of them. They belong in the change's own transaction, after it."""
    statements: list[tuple[str, list[tuple[Any, ...]]]] = [
        (
            "INSERT INTO list_history (guild_id, list_name, channel_id, started, ended) SELECT ?, ?, 0, ?, NULL FROM DUAL WHERE NOT EXISTS (SELECT 1 FROM list_history WHERE guild_id = ? AND list_name = ?)",
            [(guild_id, KNOWN, now, guild_id, KNOWN)],
        )
    ]
    for name, listed in LISTS.items():
        statements += [
            (
                f"UPDATE list_history SET ended = ? WHERE guild_id = ? AND list_name = ? AND ended IS NULL AND channel_id NOT IN (SELECT listed.channel_id FROM ({listed}) AS listed WHERE listed.guild_id = ?)",
                [(now, guild_id, name, guild_id)],
            ),
            # An entry taken off and put back in this very millisecond has the same key, and goes on.
            (
                f"INSERT INTO list_history (guild_id, list_name, channel_id, started, ended) SELECT listed.guild_id, ?, listed.channel_id, ?, NULL FROM ({listed}) AS listed WHERE listed.guild_id = ? AND NOT EXISTS (SELECT 1 FROM list_history AS held WHERE held.guild_id = listed.guild_id AND held.list_name = ? AND held.channel_id = listed.channel_id AND held.ended IS NULL) ON DUPLICATE KEY UPDATE ended = NULL",
                [(name, now, guild_id, name)],
            ),
        ]
    return statements


def first_statements(now: int) -> list[tuple[str, tuple[Any, ...]]]:
    """The statements that fill a new table for every server: the lists as they are, taken as what they always were, and the channels that hold counts."""
    insert = "INSERT IGNORE INTO list_history (guild_id, list_name, channel_id, started, ended)"
    used = " UNION ".join(
        f"SELECT guild_id FROM {table}" for table in ("channels", "`ignore`", "jar_channels", "jar_settings", "server")
    )
    return [
        (f"{insert} SELECT used.guild_id, ?, 0, 0, NULL FROM ({used}) AS used", (KNOWN,)),
        *(
            (f"{insert} SELECT listed.guild_id, ?, listed.channel_id, 0, NULL FROM ({listed}) AS listed", (name,))
            for name, listed in LISTS.items()
        ),
        *(
            (f"{insert} SELECT DISTINCT guild_id, ?, channel_id, 0, ? FROM {table}", (name, now))
            for name, table in (
                (HAD_COUNTS, "monthly_user_stats"),
                (HAD_COUNTS, "monthly_user_keywords"),
                (HAD_SWEARS, "swears_channels"),
            )
        ),
    ]


def read_statement(guild_id: int) -> tuple[str, tuple[int]]:
    return "SELECT list_name, channel_id, started, ended FROM list_history WHERE guild_id = ?", (guild_id,)


class Lists(NamedTuple):
    """A server's lists at one moment, in the shape the channel checks take them."""

    watched: set[int]
    ignored: set[int]
    jar_rules: dict[int, str]
    skip_age_restricted: bool


# A stretch of time as (start, end) snowflakes, end None while it goes on.
Span = tuple[int, int | None]


class ListHistory:
    """A server's `list_history` rows, for asking when a channel wasn't counted. With no rows nothing is known, and every channel is taken as counted."""

    def __init__(self, rows: Iterable[Sequence[Any]] = ()) -> None:
        self._held: dict[tuple[str, int], int] = {}
        entries: list[tuple[str, int, int, int | None]] = []
        known: list[int] = []
        for name, channel_id, started, ended in rows:
            if name == KNOWN:
                known.append(started)
            elif name in (HAD_COUNTS, HAD_SWEARS):
                self._held[(name, channel_id)] = ended or 0
            elif name in LISTS:
                entries.append((name, channel_id, started, ended))
        # When each channel, thread or category was last put on a list or taken off one.
        self.changed: dict[int, int] = {}
        for _name, channel_id, started, ended in entries:
            self.changed[channel_id] = max(self.changed.get(channel_id, 0), started, ended or 0)
        self.stretches: list[tuple[int, int | None, Lists]] = []
        if not known:
            return
        since = min(known)
        moments = sorted(
            {since, *(at for *_, started, ended in entries for at in (started, ended) if at and at > since)}
        )
        # What goes on a list (1) or comes off it (-1) at each moment, so the stretches are made in one pass: a busy server has thousands of changes.
        changes: defaultdict[int, list[tuple[str, int, int]]] = defaultdict(list)
        for name, channel_id, started, ended in entries:
            on = max(started, since)
            if ended is None or ended > on:
                changes[on].append((name, channel_id, 1))
                if ended is not None:
                    changes[ended].append((name, channel_id, -1))
        # How many rows say each channel is on each list now.
        now: dict[str, Counter[int]] = {name: Counter() for name in LISTS}
        for start, end in zip(moments, [*moments[1:], None]):
            for name, channel_id, change in changes[start]:
                now[name][channel_id] += change
                if not now[name][channel_id]:
                    del now[name][channel_id]
            rules = {**dict.fromkeys(now["jar_include"], "include"), **dict.fromkeys(now["jar_exclude"], "exclude")}
            lists = Lists(set(now["watched"]), set(now["ignored"]), rules, not now["jar_age"])
            self.stretches.append((start, end, lists))

    def left_out(self, counted: Callable[[Lists], bool], channel_id: int, *, swears: bool = False) -> list[Span]:
        """The stretches in which a channel wasn't counted, oldest first. `counted` says whether some lists count it, and `channel_id` is the channel its counts are stored under."""
        held_until = self._held.get((HAD_SWEARS if swears else HAD_COUNTS, channel_id), 0)
        spans: list[Span] = []
        for start, end, lists in self.stretches:
            if (end is not None and end <= held_until) or counted(lists):
                continue
            start = max(start, held_until)
            if spans and spans[-1][1] == start:
                start = spans.pop()[0]
            spans.append((start, end))
        return spans
