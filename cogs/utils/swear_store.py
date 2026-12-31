"""The swear jar's tables and every query on them, mixed into WordCounterDatabase.

Tables: jar_settings (one row per server), jar_words (a server's changes to the default list), jar_channels (listen or skip rules), jar_members (balance and streak), jar_days (messages and fined flag per day), jar_fines (one row per fined message), jar_goals (at most one per server), jar_coverage (when the jar was on, so which message ids the swear counts already include) and jar_history (which of each channel's older messages /analyze_chat added to them), plus the swears_users and swears_channels counts behind the Swears leaderboard. Amounts are whole units (see jar.money). Public methods open their own database block. The underscore helpers at the bottom expect the caller to have one open, because a task can't open a second one.
"""

from __future__ import annotations
import itertools
import time
from typing import TYPE_CHECKING, Any, NamedTuple
from collections.abc import Callable, Iterable, Mapping, Sequence
from cogs.utils import list_history, sql_batch
from cogs.utils.jar import is_replaced
from cogs.utils.list_history import ListHistory
from cogs.utils.mysql import TABLE_OPTIONS, LostCommit, now_snowflake
from cogs.utils.swear_words import TIER_NAMES

if TYPE_CHECKING:
    from cogs.utils.jar import WordEdit

# jar_prune_fines deletes a message's fine record after this many days. After that the message menu says it can't tell whether the message was fined, and an edit isn't fined any more.
FINE_HISTORY_DAYS = 30
# How many days back run_daily will still credit missed days, and how long jar_days rows are kept.
DAY_HISTORY_DAYS = 14
# The most rows one statement that clears out old ones deletes.
PRUNE_BATCH = 5000
# Two `started_at` this close, in seconds, are the same goal's, so it doesn't matter how the driver and the server write the last digits of a DOUBLE.
SAME_START = 0.001

# Every jar_settings column except guild_id with its default, in the order jar_settings selects them. A server with no row gets these, so its jar is off.
JAR_DEFAULTS: dict[str, Any] = {
    "enabled": 0,
    "delete_mode": 0,
    "currency": "money",
    "unit_cents": 25,
    "token_name": "token",
    "token_plural": "tokens",
    "tokens_per_unit": 1,
    "tier1": 1,
    "tier2": 4,
    "tier3": 10,
    "skip_age_restricted": 1,
    "english": 1,
    "polish": 0,
    "potty_role_id": None,
    "clean_role_id": None,
    "processed_day": 0,
    "rotated_week": 0,
    "lifetime_fines": 0,
}
LANGUAGE_SETTING_COLUMNS = ("english", "polish")
# The roles the jar hands out: the week's Potty Mouth and the clean streak.
ROLE_COLUMNS = ("potty_role_id", "clean_role_id")


class DueJar(NamedTuple):
    """A server the daily pass has something to do in: the last day it was paid for, the last week its Potty Mouth role was looked at, whether it has that role, and whether nobody wrote on any of the days still to pay."""

    guild_id: int
    processed_day: int
    rotated_week: int
    potty: bool
    quiet: bool


def _usable(name: str, value: Any) -> bool:
    """False for a setting the jar can't work with: a price, or what a unit is worth, that isn't above zero, no name for the tokens, or an unknown currency."""
    if name in ("unit_cents", "tokens_per_unit", "tier1", "tier2", "tier3"):
        return isinstance(value, int) and value > 0
    if name in ("token_name", "token_plural"):
        return isinstance(value, str) and bool(value.strip())
    return name != "currency" or value in ("money", "tokens")


def settings_from(rows: Sequence[Sequence[Any]]) -> dict[str, Any]:
    """Returns a server's settings from its jar_settings row, read in the order of JAR_DEFAULTS, or the defaults when it has none. A value no form saves (a row changed by hand) is read as its default, so one damaged value can't stop the jar on every message."""
    if not rows:
        return dict(JAR_DEFAULTS)
    return {
        name: value if _usable(name, value) else default
        for (name, default), value in zip(JAR_DEFAULTS.items(), rows[0], strict=True)
    }


def word_rows(rows: Iterable[Sequence[Any]]) -> list[tuple[str, int, bool]]:
    """Returns a server's jar_words rows as (key, tier, removed), without those that have no word or a tier that doesn't exist. A default word whose row is left out keeps its own tier. A removed word needs no tier."""
    return [(word, tier, bool(removed)) for word, tier, removed in rows if word and (removed or tier in TIER_NAMES)]


# english and polish are also listed in ADDED_COLUMNS (database.py), which adds them to a jar_settings table made without them.
JAR_SCHEMA = tuple(
    statement + TABLE_OPTIONS
    for statement in (
        """CREATE TABLE IF NOT EXISTS jar_settings (
        guild_id BIGINT PRIMARY KEY, enabled INT NOT NULL DEFAULT 0, delete_mode INT NOT NULL DEFAULT 0,
        currency VARCHAR(16) NOT NULL DEFAULT 'money', unit_cents BIGINT NOT NULL DEFAULT 25,
        token_name VARCHAR(64) NOT NULL DEFAULT 'token', token_plural VARCHAR(64) NOT NULL DEFAULT 'tokens',
        tokens_per_unit BIGINT NOT NULL DEFAULT 1, tier1 INT NOT NULL DEFAULT 1, tier2 INT NOT NULL DEFAULT 4,
        tier3 INT NOT NULL DEFAULT 10, skip_age_restricted INT NOT NULL DEFAULT 1, potty_role_id BIGINT,
        clean_role_id BIGINT, processed_day BIGINT NOT NULL DEFAULT 0, rotated_week BIGINT NOT NULL DEFAULT 0,
        lifetime_fines BIGINT NOT NULL DEFAULT 0, english INT NOT NULL DEFAULT 1,
        polish INT NOT NULL DEFAULT 0)""",
        """CREATE TABLE IF NOT EXISTS jar_words (
        guild_id BIGINT NOT NULL, word VARCHAR(100) NOT NULL, tier INT NOT NULL, removed INT NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, word))""",
        """CREATE TABLE IF NOT EXISTS jar_channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, rule VARCHAR(16) NOT NULL,
        PRIMARY KEY (guild_id, channel_id))""",
        """CREATE TABLE IF NOT EXISTS jar_members (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, balance BIGINT NOT NULL DEFAULT 0,
        streak BIGINT NOT NULL DEFAULT 0, best_streak BIGINT NOT NULL DEFAULT 0, fines BIGINT NOT NULL DEFAULT 0,
        spam_until DOUBLE NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_jar_members_balance (guild_id, balance),
        INDEX idx_jar_members_streak (guild_id, streak))""",
        """CREATE TABLE IF NOT EXISTS jar_days (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, day BIGINT NOT NULL,
        messages BIGINT NOT NULL DEFAULT 0, fined INT NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id, day),
        INDEX idx_jar_days_day (guild_id, day),
        INDEX idx_jar_days_prune (day),
        INDEX idx_jar_days_user (user_id))""",
        """CREATE TABLE IF NOT EXISTS jar_fines (
        message_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
        channel_id BIGINT NOT NULL, swears BIGINT NOT NULL, amount BIGINT NOT NULL, fined_at DOUBLE NOT NULL, units BIGINT NULL,
        INDEX idx_jar_fines_guild (guild_id, fined_at),
        INDEX idx_jar_fines_at (fined_at),
        INDEX idx_jar_fines_member (guild_id, user_id, fined_at),
        INDEX idx_jar_fines_user (user_id))""",
        """CREATE TABLE IF NOT EXISTS jar_goals (
        guild_id BIGINT PRIMARY KEY, label VARCHAR(255) NOT NULL, target BIGINT NOT NULL, channel_id BIGINT,
        ping INT NOT NULL DEFAULT 0, progress BIGINT NOT NULL DEFAULT 0, started_at DOUBLE NOT NULL,
        completed_at DOUBLE)""",
        """CREATE TABLE IF NOT EXISTS jar_coverage (
        guild_id BIGINT NOT NULL, started BIGINT NOT NULL, ended BIGINT,
        PRIMARY KEY (guild_id, started))""",
        # The stretch of each channel and thread, as snowflakes, whose swears `/analyze_chat swears` has counted. One it couldn't read has no row, so a later run still counts it.
        """CREATE TABLE IF NOT EXISTS jar_history (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, started BIGINT NOT NULL, ended BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id, started))""",
        """CREATE TABLE IF NOT EXISTS swears_channels (
        guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, channel_id, user_id),
        INDEX idx_swears_channels_user (guild_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS swears_users (
        guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, count BIGINT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        INDEX idx_swears_users_rank (guild_id, count))""",
    )
)

# The per-member tables, which jar_reset_members clears. The server's settings, words, rules, goal and coverage rows stay.
JAR_PLAYER_TABLES = ("jar_members", "jar_days", "jar_fines", "swears_channels", "swears_users")
# Every jar table, which `reset_entire_server` (database.py) deletes when the swear jar is reset along with, or instead of, the tracking side.
JAR_TABLES = (
    "jar_settings",
    "jar_words",
    "jar_channels",
    "jar_goals",
    "jar_coverage",
    "jar_history",
    *JAR_PLAYER_TABLES,
)

# Same shape as COUNT_TABLES in database.py, which includes these so get_leaderboard_page can read the swear counts like the others.
SWEAR_COUNT_TABLES: dict[str, tuple[tuple[str, ...], str]] = {
    "swears_channels": (("guild_id", "channel_id", "user_id"), "count"),
    "swears_users": (("guild_id", "user_id"), "count"),
}

# True for a jar_members row whose member was fined on a day after the last one paid. Their streak is over, but the row keeps it until the days before that fine are paid, because their bonuses go by it.
STREAK_ENDED = """EXISTS (SELECT 1 FROM jar_days d JOIN jar_settings s ON s.guild_id = d.guild_id
    WHERE d.guild_id = jar_members.guild_id AND d.user_id = jar_members.user_id AND d.fined = 1 AND d.day > s.processed_day)"""

# Each /swearjar top ranking as (the value shown, the rows it ranks, the order that puts the biggest first), which jar_leaderboard makes its queries from.
JAR_LEADERBOARDS = {
    "swears": ("count", "swears_users WHERE guild_id = ? AND count > 0", "count DESC"),
    "debt": ("-balance", "jar_members WHERE guild_id = ? AND balance < 0", "balance ASC"),
    "wallet": ("balance", "jar_members WHERE guild_id = ? AND balance > 0", "balance DESC"),
    "streak": ("streak", f"jar_members WHERE guild_id = ? AND streak > 0 AND NOT {STREAK_ENDED}", "streak DESC"),
}
# How many members a ranking lists. Everyone after them is only in its total.
JAR_TOP_ROWS = 1000

GOAL_COLUMNS = ("label", "target", "channel_id", "ping", "progress", "started_at", "completed_at")


def goal_statement(guild_id: int) -> tuple[str, Sequence[Any]]:
    """The read of a server's goal, for `run_many`. Its answer goes to `goal_from`."""
    return f"SELECT {', '.join(GOAL_COLUMNS)} FROM jar_goals WHERE guild_id = ?", (guild_id,)


def goal_from(rows: Sequence[Sequence[Any]]) -> dict[str, Any] | None:
    """A server's goal from the answer to `goal_statement`, or None when it has none."""
    return dict(zip(GOAL_COLUMNS, rows[0], strict=True)) if rows else None


def member_statements(guild_id: int, user_id: int, week_start: float) -> list[tuple[str, Sequence[Any]]]:
    """The three reads behind one member's jar, for `run_many`. Their answers go to `member_from`."""
    member = (guild_id, user_id)
    return [
        (
            f"SELECT balance, CASE WHEN {STREAK_ENDED} THEN 0 ELSE streak END, best_streak, fines, spam_until FROM jar_members WHERE guild_id = ? AND user_id = ?",
            member,
        ),
        ("SELECT count FROM swears_users WHERE guild_id = ? AND user_id = ?", member),
        (
            "SELECT SUM(amount) FROM jar_fines WHERE guild_id = ? AND user_id = ? AND fined_at >= ?",
            (*member, week_start),
        ),
    ]


def member_from(outcomes: Sequence[Any]) -> dict[str, Any]:
    """A member's jar from the answers to `member_statements`, with zeros for anyone with no rows.

    `balance` is in units and negative is debt. `fines` is all the units they have been fined, `swears` their counted swears, and `spam_until` a timestamp kept for display. `week_fines` is the units fined since the `week_start` asked for.
    """
    member_out, swears_out, week_out = outcomes
    balance, streak, best_streak, fines, spam_until = member_out.rows[0] if member_out.rows else (0, 0, 0, 0, 0.0)
    return {
        "balance": balance,
        "streak": streak,
        "best_streak": best_streak,
        "fines": fines,
        "spam_until": spam_until,
        "swears": swears_out.rows[0][0] if swears_out.rows else 0,
        "week_fines": (week_out.rows[0][0] if week_out.rows else None) or 0,
    }


# The member's row as jar_record_fine returns it, in the order its queries select it.
MEMBER_ROW = ("balance", "streak", "best_streak", "fines", "spam_until")

# What a message was fined for so far.
FINE_RECORD = "SELECT swears, amount, units FROM jar_fines WHERE message_id = ?"


class FineWrite(NamedTuple):
    """What `_write_fine` wrote. `record` is the message's row after it, as FINE_RECORD reads it, and the rest is what `jar_record_fine` returns."""

    record: tuple[int, int, int | None]
    member: dict[str, Any]
    reached: dict[str, Any] | None = None
    amount: int = 0
    spam: bool = False


# These add to the stored count and take no placeholders in the update part, so the same text works with execute and executemany.
SWEAR_CHANNEL_UPSERT = """INSERT INTO swears_channels (guild_id, channel_id, user_id, count) VALUES (?, ?, ?, ?)
    ON DUPLICATE KEY UPDATE count = count + VALUES(count)"""
SWEAR_USER_UPSERT = """INSERT INTO swears_users (guild_id, user_id, count) VALUES (?, ?, ?)
    ON DUPLICATE KEY UPDATE count = count + VALUES(count)"""

SwearCounts = Mapping[int, Mapping[int, int]]


class SwearJarQueries:
    """The jar's queries, as a mixin for WordCounterDatabase, which supplies the connection, db_session, the locks, _write and _fetch_value. A block that reads a server's jar rows and writes back what it worked out (languages, words, fines, daily pay) holds that server's `_guild_lock`, and so do the writes that change a server's jar rows (settings, words, channel rules, the goal, turning the jar on or off, member resets); jar day counts, fines and daily pay (which write the swear counts and jar day rows) turning the jar on or off and the resets also hold `_flush_lock`, after the server's lock. What the daily pass does for every server at once (`jar_pass_quiet`, the pruning) holds `_flush_lock` alone, and changes only rows that still are as it expects."""

    async def jar_settings(self, guild_id: int) -> dict[str, Any]:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                f"SELECT {', '.join(JAR_DEFAULTS)} FROM jar_settings WHERE guild_id = ?", (guild_id,)
            )
            return settings_from(await cursor.fetchall())

    async def jar_update(self, guild_id: int, **fields: Any) -> None:
        # The column names go into the SQL text, so only names from JAR_DEFAULTS are accepted.
        unknown = set(fields) - set(JAR_DEFAULTS)
        if unknown:
            raise ValueError(f"unknown swear jar settings: {', '.join(sorted(unknown))}")
        if not fields:
            return
        columns = ", ".join(fields)
        marks = ", ".join("?" * len(fields))
        # _write runs executemany, which only fills the VALUES list, so the update part reuses the inserted values with VALUES(column).
        updates = ", ".join(f"{name} = VALUES({name})" for name in fields)
        await self._write(
            [
                (
                    f"INSERT INTO jar_settings (guild_id, {columns}) VALUES (?, {marks}) ON DUPLICATE KEY UPDATE {updates}",
                    [(guild_id, *fields.values())],
                )
            ],
            guild=guild_id,
            kept_guild=guild_id if "skip_age_restricted" in fields else None,
            sync_lists="skip_age_restricted" in fields,
        )

    async def jar_set_language(self, guild_id: int, column: str, enabled: bool) -> bool:
        """Toggles a swear jar language under the server's lock, returning False if turning it off would leave none enabled."""
        if column not in LANGUAGE_SETTING_COLUMNS:
            raise ValueError(f"unknown swear jar language setting: {column}")
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            cursor = await self.db.execute(
                f"SELECT {', '.join(LANGUAGE_SETTING_COLUMNS)} FROM jar_settings WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cursor.fetchone()
            current = (
                dict(zip(LANGUAGE_SETTING_COLUMNS, row))
                if row
                else {c: JAR_DEFAULTS[c] for c in LANGUAGE_SETTING_COLUMNS}
            )
            if not enabled and not any(current[other] for other in LANGUAGE_SETTING_COLUMNS if other != column):
                return False
            await self.db.execute(
                f"INSERT INTO jar_settings (guild_id, {column}) VALUES (?, ?) ON DUPLICATE KEY UPDATE {column} = VALUES({column})",
                (guild_id, int(enabled)),
            )
            await self.db.commit()
        return True

    async def jar_set_roles(self, guild_id: int, **roles: int | None) -> dict[str, int | None] | None:
        """Saves the roles the jar hands out (`ROLE_COLUMNS`, None for no role). One that isn't passed stays as it is. Returns the roles there were until then, by column, or None, with nothing changed, when one role would be both of them, because each of the two is taken from people who should keep the other."""
        unknown = set(roles) - set(ROLE_COLUMNS)
        if unknown:
            raise ValueError(f"unknown swear jar roles: {', '.join(sorted(unknown))}")
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            cursor = await self.db.execute(
                f"SELECT {', '.join(ROLE_COLUMNS)} FROM jar_settings WHERE guild_id = ?", (guild_id,)
            )
            saved = dict(zip(ROLE_COLUMNS, await cursor.fetchone() or (None, None), strict=True))
            potty, clean = (saved | roles).values()
            if potty and potty == clean:
                return None
            await self.db.execute(
                """INSERT INTO jar_settings (guild_id, potty_role_id, clean_role_id) VALUES (?, ?, ?)
                ON DUPLICATE KEY UPDATE potty_role_id = VALUES(potty_role_id), clean_role_id = VALUES(clean_role_id)""",
                (guild_id, potty, clean),
            )
            await self.db.commit()
        return saved

    async def jar_set_enabled(self, guild_id: int, enabled: bool, today: int, week: int) -> None:
        """Turns a server's jar on or off, and opens or closes its coverage period. `today` and `week` are only used when turning it on, and turning on a jar that is on changes nothing."""
        await self.ensure_connected()
        # The flush lock too: turning a jar off reads and writes the rows `jar_pass_quiet` changes for many servers at once, and MySQL would end one of the two as a deadlock.
        async with self._guild_lock(guild_id), self._flush_lock:
            # Taken under the locks, so the switch that waited for another one is also the later one in the coverage periods.
            stamp = now_snowflake()
            statements: list[tuple[str, Sequence[Sequence[Any]]]]
            if enabled:
                statements = [
                    # processed_day starts at yesterday so earlier days are never credited, and rotated_week is raised to this week so the Potty Mouth role first moves next Monday. A jar that is on keeps both, because what comes after them still has to be done. MySQL applies SET assignments from left to right, so enabled comes last to be read as it was.
                    (
                        """INSERT INTO jar_settings (guild_id, enabled, processed_day, rotated_week) VALUES (?, 1, ?, ?)
                        ON DUPLICATE KEY UPDATE
                        processed_day = CASE WHEN enabled = 1 THEN processed_day ELSE VALUES(processed_day) END,
                        rotated_week = CASE WHEN enabled = 1 THEN rotated_week ELSE GREATEST(rotated_week, VALUES(rotated_week)) END,
                        enabled = 1""",
                        [(guild_id, today - 1, week)],
                    ),
                    # Opens a coverage period that starts now (as a snowflake), unless one is already open. It starts after the last one ended, also when that was in this same millisecond or the clock was set back.
                    (
                        """INSERT INTO jar_coverage (guild_id, started, ended)
                        SELECT ?, GREATEST(?, COALESCE(MAX(ended), 0) + 1), NULL FROM jar_coverage WHERE guild_id = ?
                        HAVING COUNT(*) = COUNT(ended)""",
                        [(guild_id, stamp, guild_id)],
                    ),
                ]
            else:
                statements = [
                    # The days since the last one paid never will be, so the streaks they ended are ended here.
                    (f"UPDATE jar_members SET streak = 0 WHERE guild_id = ? AND {STREAK_ENDED}", [(guild_id,)]),
                    ("UPDATE jar_settings SET enabled = 0 WHERE guild_id = ?", [(guild_id,)]),
                    (
                        "UPDATE jar_coverage SET ended = GREATEST(started, ?) WHERE guild_id = ? AND ended IS NULL",
                        [(stamp, guild_id)],
                    ),
                ]
            # The jar's lists too: a wipe of the jar takes them without a note, and only a jar that is on needs them.
            await self._write(statements, kept_guild=guild_id, lock_held=True, sync_lists=True)

    async def jar_due_guilds(self, today: int, current_week: int) -> list[DueJar]:
        """Returns the servers whose jar is on and that still have a finished day to credit or this week's Potty Mouth role to move."""
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                """SELECT guild_id, processed_day, rotated_week, potty_role_id IS NOT NULL,
                NOT EXISTS (SELECT 1 FROM jar_days d WHERE d.guild_id = jar_settings.guild_id
                AND d.day > jar_settings.processed_day AND d.day < ?)
                FROM jar_settings WHERE enabled = 1 AND (processed_day < ? OR rotated_week < ?)""",
                (today, today - 1, current_week),
            )
            return [
                DueJar(guild_id, processed_day, rotated_week, bool(potty), bool(quiet))
                for guild_id, processed_day, rotated_week, potty, quiet in await cursor.fetchall()
            ]

    async def jar_pass_quiet(self, guild_ids: Sequence[int], day: int, week: int) -> None:
        """Marks the finished days up to `day` as paid in those of these servers where nobody wrote on any of them, and `week` as looked at in those with no Potty Mouth role, all in one round trip. Each server is asked again as it is written, under the flush lock that every day count and fine is saved under, so one where something came in meanwhile stays due."""
        if not guild_ids:
            return
        statements: list[tuple[str, Sequence[Any]]] = []
        for chunk in itertools.batched(guild_ids, 500, strict=False):
            servers = f"guild_id IN ({', '.join('?' * len(chunk))}) AND enabled = 1"
            statements += [
                (
                    f"""UPDATE jar_settings SET processed_day = ? WHERE {servers} AND processed_day < ?
                    AND NOT EXISTS (SELECT 1 FROM jar_days d WHERE d.guild_id = jar_settings.guild_id
                    AND d.day > jar_settings.processed_day AND d.day <= ?)""",
                    (day, *chunk, day, day),
                ),
                (
                    f"UPDATE jar_settings SET rotated_week = ? WHERE {servers} AND rotated_week < ? AND potty_role_id IS NULL",
                    (week, *chunk, week),
                ),
            ]
        await self.ensure_connected()
        async with self._flush_lock, self.db_session:
            await self.db.run_many(statements)
            await self.db.commit()

    async def jar_edit_words(
        self, guild_id: int, plan: Callable[[list[tuple[str, int, bool]], dict[str, Any]], WordEdit]
    ) -> WordEdit:
        """Edits a server's word list by what it is at that moment, all of it or nothing, and returns the edit. `plan` works it out from the server's (key, tier, removed) rows and its settings while the server's lock is held, so no other change to the list or the languages comes in between."""
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            words, jar = await self.db.run_many(
                [
                    ("SELECT word, tier, removed FROM jar_words WHERE guild_id = ? ORDER BY word", (guild_id,)),
                    (f"SELECT {', '.join(JAR_DEFAULTS)} FROM jar_settings WHERE guild_id = ?", (guild_id,)),
                ]
            )
            edit = plan(word_rows(words.rows), settings_from(jar.rows))
            statements = sql_batch.many_rows(
                """INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE tier = VALUES(tier), removed = VALUES(removed)""",
                [(guild_id, word, tier, int(removed)) for word, tier, removed in edit.changes],
                mark="?",
            )
            if edit.forget:
                marks = ", ".join("?" * len(edit.forget))
                statements.append(
                    (f"DELETE FROM jar_words WHERE guild_id = ? AND word IN ({marks})", (guild_id, *edit.forget))
                )
            if statements:
                await self.db.run_many(statements)
                await self.db.commit()
        return edit

    async def jar_reset_words(self, guild_id: int) -> None:
        await self._write([("DELETE FROM jar_words WHERE guild_id = ?", [(guild_id,)])], guild=guild_id)

    async def jar_set_channel_rule(self, guild_id: int, channel_ids: Iterable[int], rule: str | None) -> None:
        if rule is None:
            await self._write(
                [
                    (
                        "DELETE FROM jar_channels WHERE guild_id = ? AND channel_id = ?",
                        [(guild_id, cid) for cid in channel_ids],
                    )
                ],
                kept_guild=guild_id,
                sync_lists=True,
            )
            return
        await self._write(
            [
                (
                    """INSERT INTO jar_channels (guild_id, channel_id, rule) VALUES (?, ?, ?)
            ON DUPLICATE KEY UPDATE rule = VALUES(rule)""",
                    [(guild_id, cid, rule) for cid in channel_ids],
                )
            ],
            kept_guild=guild_id,
            sync_lists=True,
        )

    async def jar_clear_channel_rules(self, guild_id: int) -> None:
        await self._write(
            [("DELETE FROM jar_channels WHERE guild_id = ?", [(guild_id,)])], kept_guild=guild_id, sync_lists=True
        )

    async def jar_member(self, guild_id: int, user_id: int, week_start: float) -> dict[str, Any]:
        """Returns a member's jar as a dict (see `member_from`). `week_start` is the timestamp their week's fines are added up from."""
        await self.ensure_connected()
        async with self.db_session:
            return member_from(await self.db.run_many(member_statements(guild_id, user_id, week_start)))

    async def jar_bundle(
        self,
        guild_id: int,
        *,
        include_goal: bool = False,
        include_tracking: bool = False,
        include_coverage: bool = False,
        include_analysis: bool = False,
    ) -> dict[str, Any]:
        """Reads a server's swear jar configuration in one round trip, with whatever else is asked for: the goal, the tracking settings, the coverage, and the kind of the server's saved analysis ("analysis", as `saved_analysis`)."""
        await self.ensure_connected()
        statements: list[tuple[str, Sequence[Any]]] = [
            (f"SELECT {', '.join(JAR_DEFAULTS)} FROM jar_settings WHERE guild_id = ?", (guild_id,)),
            ("SELECT word, tier, removed FROM jar_words WHERE guild_id = ? ORDER BY word", (guild_id,)),
            ("SELECT channel_id, rule FROM jar_channels WHERE guild_id = ?", (guild_id,)),
        ]
        if include_goal:
            statements.append(goal_statement(guild_id))
        if include_tracking:
            statements.append(("SELECT channel_id FROM channels WHERE guild_id = ?", (guild_id,)))
            statements.append(("SELECT channel_id FROM `ignore` WHERE guild_id = ?", (guild_id,)))
        if include_coverage:
            statements.append(("SELECT started, ended FROM jar_coverage WHERE guild_id = ?", (guild_id,)))
        if include_analysis:
            statements.append(("SELECT kind FROM analysis_runs WHERE guild_id = ?", (guild_id,)))

        async with self.db_session:
            outcomes = await self.db.run_many(statements)
        idx = 0
        settings = settings_from(outcomes[idx].rows)
        idx += 1
        overrides = word_rows(outcomes[idx].rows)
        idx += 1
        rules = {channel_id: rule for channel_id, rule in outcomes[idx].rows}
        idx += 1
        bundle: dict[str, Any] = {"settings": settings, "overrides": overrides, "rules": rules}
        if include_goal:
            bundle["goal"] = goal_from(outcomes[idx].rows)
            idx += 1
        if include_tracking:
            watched_rows = outcomes[idx].rows
            idx += 1
            ignored_rows = outcomes[idx].rows
            idx += 1
            bundle["watched"] = {row[0] for row in watched_rows}
            bundle["ignored"] = {row[0] for row in ignored_rows}
        if include_coverage:
            cov_rows = outcomes[idx].rows
            idx += 1
            bundle["coverage"] = [(row[0], row[1]) for row in cov_rows]
        if include_analysis:
            bundle["analysis"] = next((row[0] for row in outcomes[idx].rows), None)
        return bundle

    async def jar_lookup(
        self,
        guild_id: int,
        *,
        member: int | None = None,
        week_start: float = 0,
        message: int | None = None,
        goal: bool = False,
    ) -> dict[str, Any]:
        """Reads what a jar command answers from in one round trip, as a dict with the server's "settings" and whatever else was asked for: "member" (as `jar_member`, with `week_start`), "fine" (the swears and the amount in units a message was fined for, or None if it wasn't or its record has been pruned) and "goal" (as `jar_goal`)."""
        statements: list[tuple[str, Sequence[Any]]] = [
            (f"SELECT {', '.join(JAR_DEFAULTS)} FROM jar_settings WHERE guild_id = ?", (guild_id,))
        ]
        if member is not None:
            statements += member_statements(guild_id, member, week_start)
        if message is not None:
            statements.append(("SELECT swears, amount FROM jar_fines WHERE message_id = ?", (message,)))
        if goal:
            statements.append(goal_statement(guild_id))
        await self.ensure_connected()
        async with self.db_session:
            outcomes = iter(await self.db.run_many(statements))
        found: dict[str, Any] = {"settings": settings_from(next(outcomes).rows)}
        if member is not None:
            found["member"] = member_from(list(itertools.islice(outcomes, 3)))
        if message is not None:
            fines = next(outcomes).rows
            found["fine"] = dict(zip(("swears", "amount"), fines[0], strict=True)) if fines else None
        if goal:
            found["goal"] = goal_from(next(outcomes).rows)
        return found

    async def jar_record_fine(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        message_id: int,
        *,
        swears: int,
        amount: int,
        day: int,
        spam_multiplier: int = 1,
        may_save: Callable[[], bool] | None = None,
        on_fine: Callable[[float], tuple[bool, float]] | None = None,
        on_saved: Callable[[float], None] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int, bool]:
        """Atomically checks any prior fine for `message_id` and records the increase in one transaction.

        `swears` and `amount` are the message's total swears and unmultiplied fine units. When an increase is owed, `on_fine(now)` (if given) supplies `(spam, spam_until)` and changes nothing, and `on_saved(now)` is called once the fine is committed, so a fine that couldn't be saved never counts toward the spam rule. All of it runs while the server's lock is held, so two edits of one message, or a fine and the day's pay, never interleave; other servers' fines run meanwhile. The flush lock is held too, because the fine writes the swear counts and a jar day row, so a data deletion or reset that holds it never has a fine land between its count and its delete.

        `day` is the UTC day the fine belongs to. A fine that waited for those locks behind a reset, a deletion or the jar being turned off must not bring the rows back: `may_save()` is asked once the locks are held, and nothing is written for a server whose jar isn't on. Returns `(member_row, completed_goal, delta_amount, spam)`, or `(None, None, 0, False)` when the message has no new swears and owes nothing new, or nothing may be saved. An edit to more swears that cost no more together is counted without a fine: it returns the member's row with a `delta_amount` of 0, calls neither `on_fine` nor `on_saved`, and leaves the streak alone.

        When the answer to the commit was lost, the message's row says whether the fine was saved: a saved one is returned like any other, and one that wasn't raises the error, as does a database that can't be asked.
        """
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self._flush_lock:
            if may_save is not None and not may_save():
                return None, None, 0, False
            now = time.time()
            fine = None
            try:
                async with self.db_session:
                    fine = await self._write_fine(
                        (guild_id, user_id),
                        channel_id,
                        message_id,
                        swears=swears,
                        amount=amount,
                        day=day,
                        now=now,
                        spam_multiplier=spam_multiplier,
                        on_fine=on_fine,
                    )
                    if fine is None:
                        return None, None, 0, False
                    await self.db.commit()
            except LostCommit:
                # The locks are still held, so the message's row is as this fine left it, or as it was before.
                if fine is None or await self._fine_record(message_id) != fine.record:
                    raise
            if fine.amount and on_saved is not None:
                on_saved(now)
        return fine.member, fine.reached, fine.amount, fine.spam

    async def _fine_record(self, message_id: int) -> tuple[int, int, int | None] | None:
        """What a message was fined for by now, as `FineWrite.record`, or None when it wasn't."""
        async with self.db_session:
            cursor = await self.db.execute(FINE_RECORD, (message_id,))
            rows = await cursor.fetchall()
        return tuple(rows[0]) if rows else None

    async def _write_fine(
        self,
        member: tuple[int, int],
        channel_id: int,
        message_id: int,
        *,
        swears: int,
        amount: int,
        day: int,
        now: float,
        spam_multiplier: int,
        on_fine: Callable[[float], tuple[bool, float]] | None,
    ) -> FineWrite | None:
        """The reads and writes of `jar_record_fine` for a (guild_id, user_id), in the caller's open block, which commits them. Returns None when there is nothing to write."""
        # The writes use execute rather than _write, so the update parts can take placeholders of their own.
        guild_id, user_id = member
        fine_out, jar_out = await self.db.run_many(
            [
                (FINE_RECORD, (message_id,)),
                ("SELECT enabled, processed_day FROM jar_settings WHERE guild_id = ?", (guild_id,)),
            ]
        )
        enabled, processed = jar_out.rows[0] if jar_out.rows else (0, 0)
        if not enabled:
            return None
        existing = fine_out.rows[0] if fine_out.rows else None
        prev_swears, prev_amount, saved_units = existing or (0, 0, None)
        # `amount` is what was charged, doubled during a spam penalty, so an edit is measured against the fine before doubling (`units`). A row from before that column has only `amount`.
        prev_units = prev_amount if saved_units is None else saved_units
        delta_swears = max(0, swears - prev_swears)
        raw_delta = max(0, amount - prev_units)
        swear_counts: list[tuple[str, Sequence[Any]]] = (
            [
                (SWEAR_CHANNEL_UPSERT, (guild_id, channel_id, user_id, delta_swears)),
                (SWEAR_USER_UPSERT, (*member, delta_swears)),
            ]
            if delta_swears
            else []
        )
        if raw_delta <= 0:
            if not swear_counts:
                return None
            # The edit swapped a dear word for more cheaper ones: they count as swears, and nothing is charged for them.
            *_, member_out = await self.db.run_many(
                [
                    ("UPDATE jar_fines SET swears = ? WHERE message_id = ?", (swears, message_id)),
                    *swear_counts,
                    (
                        "SELECT balance, streak, best_streak, fines, spam_until FROM jar_members WHERE guild_id = ? AND user_id = ?",
                        member,
                    ),
                ]
            )
            row = dict(zip(MEMBER_ROW, member_out.rows[0], strict=True))
            return FineWrite((swears, prev_amount, saved_units), row)
        spam, spam_until = on_fine(now) if on_fine is not None else (False, 0.0)
        delta_amount = raw_delta * (spam_multiplier if spam else 1)
        record = (prev_swears + delta_swears, prev_amount + delta_amount, amount)
        statements: list[tuple[str, Sequence[Any]]] = [
            # On an edit only swears, amount and units change. fined_at keeps the time of the first fine, which the weekly totals use.
            (
                """INSERT INTO jar_fines (message_id, guild_id, user_id, channel_id, swears, amount, units, fined_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE swears = VALUES(swears), amount = VALUES(amount), units = VALUES(units)""",
                (message_id, guild_id, user_id, channel_id, *record, now),
            ),
            # A new member starts at minus the fine and an existing one loses it. Either way the streak is over (best_streak stays) and spam_until only moves forward. While an earlier day still waits for its pay, as in the minutes after midnight, the row keeps the streak for that pay, which ends it (see STREAK_ENDED).
            (
                f"""INSERT INTO jar_members (guild_id, user_id, balance, streak, best_streak, fines, spam_until)
                VALUES (?, ?, ?, 0, 0, ?, ?)
                ON DUPLICATE KEY UPDATE balance = balance - ?,{" streak = 0," if day <= processed + 1 else ""}
                fines = fines + ?, spam_until = GREATEST(spam_until, VALUES(spam_until))""",
                (*member, -delta_amount, delta_amount, spam_until, delta_amount, delta_amount),
            ),
            # Marks the day as fined so it isn't paid back, and leaves its message count alone.
            (
                """INSERT INTO jar_days (guild_id, user_id, day, messages, fined) VALUES (?, ?, ?, 0, 1)
                ON DUPLICATE KEY UPDATE fined = 1""",
                (*member, day),
            ),
        ]
        # Empty when an edit only raised the price, for example by swapping a mild word for a pricier one.
        statements += swear_counts
        statements.append(
            (
                "UPDATE jar_settings SET lifetime_fines = lifetime_fines + ? WHERE guild_id = ?",
                (delta_amount, guild_id),
            )
        )
        goal_update_index = len(statements)
        # MySQL applies SET assignments from left to right, so completed_at has to come before progress to be compared with the old progress. Only an open goal is touched.
        statements.append(
            (
                """UPDATE jar_goals SET completed_at = CASE WHEN progress + ? >= target THEN ? ELSE NULL END,
                progress = progress + ?
                WHERE guild_id = ? AND completed_at IS NULL""",
                (delta_amount, now, delta_amount, guild_id),
            )
        )
        goal_select_index = len(statements)
        statements.append(goal_statement(guild_id))
        member_select_index = len(statements)
        statements.append(
            (
                "SELECT balance, 0, best_streak, fines, spam_until FROM jar_members WHERE guild_id = ? AND user_id = ?",
                member,
            )
        )
        outcomes = await self.db.run_many(statements)
        reached = None
        # The connection uses the FOUND_ROWS flag, so rowcount counts matched rows and is non-zero whenever a goal was open.
        if outcomes[goal_update_index].rowcount:
            reached = goal_from(outcomes[goal_select_index].rows)
            # `completed_at` is non-None iff this very update reached `target` (checking `is None` avoids float/DOUBLE rounding mismatches).
            if reached and reached["completed_at"] is None:
                reached = None
        row = dict(zip(MEMBER_ROW, outcomes[member_select_index].rows[0], strict=True))
        return FineWrite(record, row, reached, delta_amount, spam)

    async def jar_add_day_messages(self, counts: Mapping[tuple[int, int, int], int]) -> None:
        """Adds message counts, {(guild_id, user_id, day): messages}, to jar_days. A new row starts unfined, and an existing row keeps its fined flag.

        `counts` is read under the flush lock, which resets and deletions hold too: what the caller takes out of it for one of them isn't written after it, and what was written before goes with the rest.
        """
        await self.ensure_connected()
        async with self._flush_lock, self.db_session:
            rows = [(guild_id, user_id, day, messages, 0) for (guild_id, user_id, day), messages in counts.items()]
            if not rows:
                return
            await self.db.run_many(
                sql_batch.many_rows(
                    """INSERT INTO jar_days (guild_id, user_id, day, messages, fined) VALUES (?, ?, ?, ?, ?)
                    ON DUPLICATE KEY UPDATE messages = messages + VALUES(messages)""",
                    rows,
                    mark="?",
                )
            )
            await self.db.commit()

    async def jar_credit_day(
        self, guild_id: int, day: int, active_messages: int, credit_for: Callable[[int], int]
    ) -> list[tuple[int, int]] | None:
        """Pays one finished day to every member who was active and clean in it. Returns (user_id, new streak) for each, or None with nothing written when the server's jar isn't on or the day was processed already, so a reset, a deletion or a second pass that came first is never undone or paid twice.

        A member counts if they sent at least `active_messages` messages that day and weren't fined. Their streak goes up by one and `credit_for(streak)` units are added to their balance. Members who didn't qualify keep their streak, because only a fine ends it. A fine on this day, on one that was skipped before it or on the next one does so here, after this day's pay, which still goes by the streak it was earned with; anyone fined on a later day is returned with a streak of 0. The day is also saved as processed and old jar_days rows are deleted. It holds the server's lock and then the flush lock, because it reads and deletes jar day rows, which `jar_add_day_messages`, the resets and data deletions write under the flush lock. The writes go in one round trip, since the flush lock also holds back the waiting counts.
        """
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self._flush_lock, self.db_session:
            jar_out, active_out, fined_out = await self.db.run_many(
                [
                    ("SELECT enabled, processed_day FROM jar_settings WHERE guild_id = ?", (guild_id,)),
                    (
                        """SELECT d.user_id, COALESCE(m.balance, 0), COALESCE(m.streak, 0), COALESCE(m.best_streak, 0)
                        FROM jar_days d LEFT JOIN jar_members m ON m.guild_id = d.guild_id AND m.user_id = d.user_id
                        WHERE d.guild_id = ? AND d.day = ? AND d.fined = 0 AND d.messages >= ?""",
                        (guild_id, day, active_messages),
                    ),
                    (
                        """SELECT user_id, day FROM jar_days WHERE guild_id = ? AND fined = 1
                        AND day > (SELECT processed_day FROM jar_settings WHERE guild_id = ?)""",
                        (guild_id, guild_id),
                    ),
                ]
            )
            enabled, processed = jar_out.rows[0] if jar_out.rows else (0, 0)
            if not enabled or processed >= day:
                return None
            fined_days: dict[int, list[int]] = {}
            for user_id, fined_day in fined_out.rows:
                fined_days.setdefault(user_id, []).append(fined_day)
            credited = []
            rows = []
            for user_id, balance, streak, best in active_out.rows:
                fines = fined_days.get(user_id, ())
                # Days further back than DAY_HISTORY_DAYS are skipped, and a fine on one of them ended the streak before this day.
                streak = 1 if any(fined < day for fined in fines) else streak + 1
                ended = any(fined > day for fined in fines)
                kept = 0 if day + 1 in fines else streak
                rows.append((guild_id, user_id, balance + credit_for(streak), kept, max(best, streak)))
                credited.append((user_id, 0 if ended else streak))
            # The new totals are worked out above and saved as absolute values, because a multi-row insert can't take placeholders in the update part. The server's lock is held throughout, and every fine and member reset for the server takes it too, so nothing changes the balances in between.
            await self.db.run_many(
                [
                    (
                        """UPDATE jar_members SET streak = 0 WHERE guild_id = ? AND streak > 0 AND user_id IN
                        (SELECT user_id FROM jar_days WHERE guild_id = ? AND fined = 1 AND day > ? AND day <= ?)""",
                        (guild_id, guild_id, processed, day + 1),
                    ),
                    *sql_batch.many_rows(
                        """INSERT INTO jar_members (guild_id, user_id, balance, streak, best_streak) VALUES (?, ?, ?, ?, ?)
                    ON DUPLICATE KEY UPDATE balance = VALUES(balance), streak = VALUES(streak),
                    best_streak = VALUES(best_streak)""",
                        rows,
                        mark="?",
                    ),
                    ("UPDATE jar_settings SET processed_day = ? WHERE guild_id = ?", (day, guild_id)),
                    ("DELETE FROM jar_days WHERE guild_id = ? AND day < ?", (guild_id, day - DAY_HISTORY_DAYS)),
                ]
            )
            await self.db.commit()
        return credited

    async def jar_mark_week(self, guild_id: int, week: int) -> None:
        """Notes that the server's Potty Mouth role was looked at for `week`. Only in a server whose jar is on: one that was wiped meanwhile gets no settings row again."""
        await self._write(
            [("UPDATE jar_settings SET rotated_week = ? WHERE guild_id = ? AND enabled = 1", [(week, guild_id)])],
            guild=guild_id,
        )

    async def jar_top_fined(self, guild_id: int, since: float, until: float) -> int | None:
        """Returns the user id fined the most units from timestamp `since` up to `until`, or None. A tie goes to whoever was fined last."""
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                """SELECT user_id FROM jar_fines WHERE guild_id = ? AND fined_at >= ? AND fined_at < ?
                GROUP BY user_id ORDER BY SUM(amount) DESC, MAX(fined_at) DESC LIMIT 1""",
                (guild_id, since, until),
            )
            row = await cursor.fetchone()
        return row[0] if row else None

    async def jar_prune_fines(self) -> None:
        """Deletes the fine records older than FINE_HISTORY_DAYS, in every server."""
        await self._prune("jar_fines", "fined_at", time.time() - FINE_HISTORY_DAYS * 86400)

    async def jar_prune_days(self, today: int) -> None:
        """Deletes the day counts no server needs any more. `jar_credit_day` does so for the server it pays; this is for one whose jar is off, that WordCounter left, or where nobody writes. The first day kept is the oldest one the daily pay on `today` still goes by."""
        before = today - DAY_HISTORY_DAYS
        await self.ensure_connected()
        async with self._flush_lock, self.db_session:
            # A fined day after the last one paid is all that says that streak is over (STREAK_ENDED), so the streak is ended for good before the day goes.
            cursor = await self.db.execute(
                """SELECT DISTINCT d.guild_id, d.user_id FROM jar_days d JOIN jar_settings s ON s.guild_id = d.guild_id
                WHERE d.day < ? AND d.fined = 1 AND d.day > s.processed_day""",
                (before,),
            )
            ended = await cursor.fetchall()
            if ended:
                await self.db.run_many(
                    [("UPDATE jar_members SET streak = 0 WHERE guild_id = ? AND user_id = ?", tuple(m)) for m in ended]
                )
                await self.db.commit()
        await self._prune("jar_days", "day", before)

    async def _prune(self, table: str, column: str, before: float) -> None:
        """Deletes a table's rows whose `column` is lower than `before`, a batch at a time, so no statement holds the table long and fines can be saved in between. `column` needs an index of its own."""
        await self.ensure_connected()
        while True:
            async with self._flush_lock, self.db_session:
                cursor = await self.db.execute(f"DELETE FROM {table} WHERE {column} < ? LIMIT {PRUNE_BATCH}", (before,))
                gone = cursor.rowcount or 0
                await self.db.commit()
            if gone < PRUNE_BATCH:
                return

    async def jar_leaderboard(self, guild_id: int, kind: str) -> tuple[list[tuple[int, int]], int]:
        """Returns the first JAR_TOP_ROWS (user_id, value) rows of a ranking, biggest first, and how many members it has, in one round trip. `kind` is a key of JAR_LEADERBOARDS. Debt is returned as a positive amount, and members who are level are in the order every other ranking has them. Swears are written as they are fined, never held with the waiting counts, so nothing is flushed first."""
        value, ranked, order = JAR_LEADERBOARDS[kind]
        await self.ensure_connected()
        async with self.db_session:
            listed, total = await self.db.run_many(
                [
                    (
                        f"SELECT user_id, {value} FROM {ranked} ORDER BY {order}, user_id DESC LIMIT {JAR_TOP_ROWS}",
                        (guild_id,),
                    ),
                    (f"SELECT COUNT(*) FROM {ranked}", (guild_id,)),
                ]
            )
        return listed.rows, total.rows[0][0]

    async def jar_goal(self, guild_id: int) -> dict[str, Any] | None:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(*goal_statement(guild_id))
            return goal_from(await cursor.fetchall())

    async def jar_set_goal(
        self, guild_id: int, label: str, target: int, channel_id: int | None, ping: bool, *, over: float | None = None
    ) -> bool:
        """Sets the server's one goal, which starts from zero, even when an admin only changes the running one. Returns False and saves nothing when the running goal has collected something by now, unless it is the one set at `over`, whose replacing was agreed to."""
        await self.ensure_connected()
        # A fine, and any other goal, is written under the same lock, so nothing comes between the look and the write.
        async with self._guild_lock(guild_id), self.db_session:
            goal = goal_from(await (await self.db.execute(*goal_statement(guild_id))).fetchall())
            if is_replaced(goal) and (over is None or abs(goal["started_at"] - over) > SAME_START):
                return False
            await self.db.execute(
                """INSERT INTO jar_goals (guild_id, label, target, channel_id, ping, progress, started_at, completed_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, NULL)
            ON DUPLICATE KEY UPDATE label = VALUES(label), target = VALUES(target),
            channel_id = VALUES(channel_id), ping = VALUES(ping), progress = 0, started_at = VALUES(started_at),
            completed_at = NULL""",
                (guild_id, label, target, channel_id, int(ping), time.time()),
            )
            await self.db.commit()
            return True

    async def jar_update_goal(self, guild_id: int, started_at: float | None = None, **fields: int | None) -> bool:
        """Changes where the running goal is announced (`channel_id`, None for no channel) and whether that pings @everyone (`ping`), or with `started_at` only those of the goal that was set then. One that isn't passed stays as it is. Returns False when no such goal is running."""
        unknown = set(fields) - {"channel_id", "ping"}
        if unknown:
            raise ValueError(f"not for changing in a goal: {', '.join(sorted(unknown))}")
        # With nothing to change it still says whether a goal is running.
        changes = ", ".join(f"{name} = ?" for name in fields) or "guild_id = guild_id"
        values = [value if value is None else int(value) for value in fields.values()]
        return await self._change_running_goal(f"UPDATE jar_goals SET {changes}", values, guild_id, started_at)

    async def jar_end_goal(self, guild_id: int, started_at: float | None = None) -> bool:
        """Deletes the running goal, or with `started_at` only the one that was set then. Returns False when no such goal is running, so one that was reached meanwhile stays the last goal."""
        return await self._change_running_goal("DELETE FROM jar_goals", (), guild_id, started_at)

    async def _change_running_goal(
        self, change: str, values: Sequence[Any], guild_id: int, started_at: float | None = None
    ) -> bool:
        where, values = "guild_id = ? AND completed_at IS NULL", [*values, guild_id]
        if started_at is not None:
            where += " AND started_at BETWEEN ? AND ?"
            values += [started_at - SAME_START, started_at + SAME_START]
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            # MySQL counts the rows a statement matched here (FOUND_ROWS), also those that say so already.
            cursor = await self.db.execute(f"{change} WHERE {where}", tuple(values))
            await self.db.commit()
            return cursor.rowcount > 0

    async def jar_reset_members(
        self, guild_id: int, user_id: int | None = None, *, before: Callable[[], None] | None = None
    ) -> None:
        """Deletes one member's jar data, or every member's when `user_id` is None. Called through resets.py, whose two functions can't mistake one for the other.

        Resetting everyone also zeroes lifetime_fines and the progress of a running goal; one that was reached stays reached, or the next fines would fill and announce it again. Settings, words, rules and coverage stay, so past swears aren't counted again. Raises AnalysisBusy, with nothing changed, while an analysis that counts swears is saved for the server, since it would add them again when it resumes (`_free_for_reset`, which calls `before`).
        """
        scope = "guild_id = ?" + (" AND user_id = ?" if user_id is not None else "")
        params = (guild_id,) + ((user_id,) if user_id is not None else ())
        statements: list[tuple[str, Sequence[Sequence[Any]]]] = [
            (f"DELETE FROM `{table}` WHERE {scope}", [params]) for table in JAR_PLAYER_TABLES
        ]
        if user_id is None:
            statements += [
                ("UPDATE jar_settings SET lifetime_fines = 0 WHERE guild_id = ?", [(guild_id,)]),
                ("UPDATE jar_goals SET progress = 0 WHERE guild_id = ? AND completed_at IS NULL", [(guild_id,)]),
            ]
        await self.ensure_connected()
        async with self._free_for_reset(guild_id, before, saved=" AND kind = 'swears'"):
            await self._write(statements, guild=guild_id, drain=True, lock_held=True)

    async def jar_counted(
        self, guild_id: int
    ) -> tuple[list[tuple[int, int | None]], dict[int, list[tuple[int, int]]], ListHistory]:
        """Returns what the swear counts already include, in one round trip: the coverage periods, for each channel and thread the stretches /analyze_chat counted, as {channel_id: [(started, ended)]}, and which channels the jar listened in when. Read under the server's lock, so a reset that was let through before the analysis claimed the server is finished.

        A coverage period is (started, ended) in snowflakes that compare with message ids, ended being None while it is open. One is open while the jar is on, and every earlier on and off stretch leaves a closed one. A period starting at 0 is history that /analyze_chat added in every channel at once, from before jar_history kept it for each. The analysis skips messages inside any of them.
        """
        await self.ensure_connected()
        async with self._guild_lock(guild_id), self.db_session:
            periods, stretches, lists = await self.db.run_many(
                [
                    ("SELECT started, ended FROM jar_coverage WHERE guild_id = ?", (guild_id,)),
                    ("SELECT channel_id, started, ended FROM jar_history WHERE guild_id = ?", (guild_id,)),
                    list_history.read_statement(guild_id),
                ]
            )
        history: dict[int, list[tuple[int, int]]] = {}
        for channel_id, started, ended in stretches.rows:
            history.setdefault(channel_id, []).append((started, ended))
        return [(row[0], row[1]) for row in periods.rows], history, ListHistory(lists.rows)

    async def _write_swear_counts(self, session: Any, guild_id: int, counts: SwearCounts) -> None:
        """Adds swears found by /analyze_chat to the stored counts. `counts` is {user_id: {channel_id: swears}}. `session` is the caller's open block, or a batch planned for it."""
        channel_rows = [
            (guild_id, channel_id, user_id, count)
            for user_id, channels in counts.items()
            for channel_id, count in channels.items()
            if count > 0
        ]
        user_rows = [
            (guild_id, user_id, sum(channels.values()))
            for user_id, channels in counts.items()
            if sum(channels.values()) > 0
        ]
        await session.executemany(SWEAR_CHANNEL_UPSERT, channel_rows)
        await session.executemany(SWEAR_USER_UPSERT, user_rows)

    async def _add_swear_history(self, session: Any, guild_id: int, stretches: Iterable[tuple[int, int, int]]) -> None:
        """Records the (channel_id, started, ended) stretches whose swears /analyze_chat has counted. `session` is the caller's open block, or a batch planned for it."""
        await session.executemany(
            """INSERT INTO jar_history (guild_id, channel_id, started, ended) VALUES (?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE ended = GREATEST(ended, VALUES(ended))""",
            [(guild_id, *stretch) for stretch in stretches],
        )
