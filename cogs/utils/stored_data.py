"""Finds, exports and deletes everything WordCounter stores about a Discord user or server, and holds the blacklist queries.

/owner delete_data, export_data, kept_data and blacklist use it, and /kept_data reads what a deletion keeps. It reads information_schema and searches every table with the column that holds that kind of ID (ID_COLUMNS: a user's is always `user_id`, a server's always `guild_id`), so a new table that uses those names is covered without changes here, and an ID of another kind (a channel's, a role's, or a user's given as a server's) never finds or deletes anything. `find_by_id` counts what it finds and reads the rows only for the export. The one other place a user's id is stored is the JSON lists named in ID_LISTS (the members a saved `/analyze_chat` run has counted, and those a saved past swears run leaves out), which are searched as well. Text that people typed isn't searched. The id search and the deletion skip the blacklist table (only the export shows the ban on the ID itself), a user's deletion keeps the servers' choices not to count them (KEPT_ROWS) and notes them in a past swears run that hasn't ended (ID_LISTS), and KEPT_POLICY is the text that says why.
"""

from __future__ import annotations
import asyncio
import contextlib
import datetime
import io
import json
import logging
import re
import time
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal
from cogs.utils import member_lookup
from cogs.utils.analytics_store import member_hours_delete
from cogs.utils.components import forget_name
from cogs.utils.mysql import TABLE_OPTIONS

log = logging.getLogger(__name__)

BLACKLIST_TABLE = "blacklist"
META_TABLE = "db_meta"
BLACKLIST_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS blacklist (
        target_id BIGINT PRIMARY KEY, kind VARCHAR(16) NOT NULL, reason TEXT,
        added_by BIGINT NOT NULL, added_at DOUBLE NOT NULL)"""
    + TABLE_OPTIONS,
)
BLACKLIST_COLUMNS = ("target_id", "kind", "reason", "added_by", "added_at")
BLACKLIST_READ = f"SELECT {', '.join(BLACKLIST_COLUMNS)} FROM blacklist WHERE target_id = ?"
# What an export shows in place of another person's ID.
HIDDEN = "(hidden: another person's)"
META_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS db_meta (
        name VARCHAR(64) PRIMARY KEY, value TEXT)"""
    + TABLE_OPTIONS,
)
INTEGER_TYPES = ("bigint", "int", "integer", "mediumint", "smallint", "tinyint")
Kind = Literal["user", "server"]
# The column that holds each kind of ID, in every table that names one. A table with another name for a person or a server isn't searched.
ID_COLUMNS: dict[str, str] = {"user": "user_id", "server": "guild_id"}
# Discord takes uploads up to 10 MB from bots. This leaves room to spare, and a bigger export is zipped.
UPLOAD_LIMIT = 8 * 1024 * 1024
# Where an export stops, because its rows are held in memory until it is sent: a million rows of daily counts take about 250 MB. Their zip passes UPLOAD_LIMIT at about 480,000 rows for a server and 690,000 for a member, so these only refuse an export that would have fitted when its rows are shorter or more alike than those.
EXPORT_ROWS = 1_000_000
EXPORT_CHARACTERS = 128_000_000
# How many rows of different tables one round trip reads, so the text is measured before much more of it is read. A table with more is read alone.
ROWS_A_READ = 20_000
# How many tables one round trip of an export reads. Each statement's answer waits for the ones before it, and the connection gives up on a round trip that stays silent for DATABASE_READ_SECONDS.
TABLES_A_TRIP = 25
# How often a deletion takes an ID out of a list that keeps changing under it before it gives up and says so.
TAKE_OUT_TRIES = 3
# How many rows of a table a deletion removes at a time, letting other writes through in between.
DELETE_BATCH = 5000
# How often a deletion looks for rows. The second look finds what a write that ran between two tables worked out from rows that were still there (the swear jar's daily pay turns a day into a balance).
DELETE_PASSES = 2
# How long a deletion waits for one cog to drop what it holds in memory. They only change memory, so one that takes this long is stuck.
COG_FORGET_SECONDS = 10.0
# A name that can stand between backticks in SQL as it is.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_]+")
# What a deletion keeps, as paragraphs. The privacy page shows them under "What we keep after a deletion request", and /owner kept_data and /kept_data quote them, so the wording is changed here and nowhere else. Drafted without a lawyer, like the rest of the policy.
KEPT_POLICY = (
    "When you ask us to delete your data, we delete everything WordCounter stores under your Discord ID, with two exceptions: a ban from using WordCounter, and a server's choice not to count your messages. They will not be deleted on request. A count of past swears under way also notes your ID until it ends.",
    "A ban: if we've banned your account or your server, we keep its ID, whether it's a user or a server, the reason we noted, who added the ban and when. We keep it for safety and security, so a deletion request can't undo the ban or be used to get around it. It stays until we lift the ban, when it's deleted.",
    "A server's choice not to count you: if a server's managers put you on its \"don't count this member\" list, or on the list of members a keyword leaves out, we keep that entry: your user ID, the server's ID and, for a keyword, the keyword. None of your counts stay with it. We keep it so that deleting your data doesn't start counting you again in a server that chose not to count you, which would mean collecting new data about you there. It stays until the server's managers take you off the list (in /settings or on the website), or until the server's data is deleted. A keyword that counts only the members picked isn't a choice not to count you: your place on its list is deleted with the rest of your data. You can check privately which of these entries name you with /kept_data in Discord, which names the keywords only for the server you use it in and only counts the entries in other servers.",
    "A count of past swears that hasn't ended: if your data is deleted while a server's past swears are being counted (/analyze_chat swears), we note your user ID, and nothing else, in every such count, because we can't tell where it would still find messages of yours. The note keeps a restart from counting your swears again. It's deleted when the count finishes, or with the server's swear jar or data. A paused count keeps it until then.",
    "Under the GDPR (and the UK GDPR, which uses the same article numbers), we keep these because of our legitimate interest (Article 6(1)(f)): for a ban, in keeping WordCounter and the servers that use it safe (Recital 49 recognises keeping a service secure against unlawful or malicious actions as a legitimate interest); for a server's choice not to count you, in respecting that choice and in not collecting data about you again after you asked us to delete it; for the note in a count of past swears, in the latter. The right to erasure doesn't reach them: they are still needed for the purpose they were kept for (Article 17(1)(a)), and keeping a ban, a choice not to count someone, or that note in force is an overriding legitimate ground for keeping it (Articles 17(1)(c) and 21(1)). You can still ask for a copy of them (Article 15) and complain to your data protection authority (Article 77).",
)

KEPT_IN_POLICY = 'the Privacy Policy\'s "What we keep after a deletion request"'


@dataclass(frozen=True)
class KeptRows:
    """Rows of a server's settings that hold a member's ID so the server leaves them uncounted. Deleting that member's data keeps them (KEPT_POLICY), so the member isn't counted again; the server's own ID still deletes them, and its managers can remove them at any time. `keeps` is an SQL condition, without `?`, true for the rows of `table` that are kept; empty keeps every row with the ID in `column`. `one` and `several` name a kept row in the commands that list them, and `detail` is the column that says what the row is about (a keyword), if any."""

    table: str
    column: str
    keeps: str
    one: str
    several: str
    detail: str = ""


# The exclusions a user's data deletion keeps. A keyword's member list is kept only while the keyword leaves its members out (people_mode 'ignore'): an "only these members" list is a choice to count them, which a deletion request ends.
KEPT_ROWS: dict[str, KeptRows] = {
    kept.table: kept
    for kept in (
        KeptRows(
            "count_ignored_users",
            "user_id",
            "",
            '"don\'t count this member" entry',
            '"don\'t count this member" entries',
        ),
        KeptRows(
            "keyword_users",
            "user_id",
            "EXISTS (SELECT 1 FROM `keyword` AS kw WHERE kw.guild_id = `keyword_users`.guild_id AND kw.keyword = `keyword_users`.keyword AND kw.people_mode = 'ignore')",
            "keyword that leaves this member out",
            "keywords that leave this member out",
            detail="keyword",
        ),
    )
}


class TooBig(Exception):
    """More is stored about this ID than an export can hold."""


def id_column(target_id: int, kind: str) -> str:
    """The column an ID of this kind is looked for in. It raises for a kind there is none of and for a number no Discord ID can be, so a mistake in a caller never turns into a search of the wrong rows (0 marks "the whole server" in some tables)."""
    column = ID_COLUMNS.get(kind)
    if column is None:
        raise ValueError(f"an ID is a user's or a server's, not a {kind}'s")
    if not 0 < target_id < 2**63:
        raise ValueError("that number can't be a Discord ID")
    return column


def deleted_rows(table: str, kind: str) -> str | None:
    """The WHERE condition, with one `?` for the ID, of the rows of `table` that deleting a user's or a server's data removes, or None when it removes none of them. It is every row with the ID in the column for its kind, except a user's KEPT_ROWS."""
    column = ID_COLUMNS[kind]
    kept = KEPT_ROWS.get(table)
    if kept is None or kept.column != column:
        return f"`{column}` = ?"
    return f"`{column}` = ? AND NOT {kept.keeps}" if kept.keeps else None


def _counting(table: str, kind: str, target_id: int) -> tuple[str, tuple[int, ...]]:
    """The statement that counts the rows of `table` an ID is in and, for a user's KEPT_ROWS table, how many of them a deletion removes, which `_counted` reads."""
    column = ID_COLUMNS[kind]
    kept = KEPT_ROWS.get(table)
    more = ""
    if kept is not None and kept.column == column:
        more = f", COUNT(CASE WHEN NOT {kept.keeps} THEN 1 END)" if kept.keeps else ", 0"
    return f"SELECT COUNT(*){more} FROM `{table}` WHERE `{column}` = ?", (target_id,)


def _counted(rows: list[tuple[Any, ...]]) -> tuple[int, int]:
    """(rows with the ID, how many of them a deletion removes) from the answer to `_counting`."""
    row = rows[0] if rows else (0,)
    total = int(row[0] or 0)
    return total, int(row[1] or 0) if len(row) > 1 else total


@dataclass(frozen=True)
class IdList:
    table: str
    # A text column that holds a JSON object, as json.dumps writes it.
    column: str
    # The columns that make a row unique, so one row can be updated alone.
    keys: tuple[str, ...]
    # The names in that object whose value is a JSON list of user ids, which a deletion takes the id out of.
    lists: tuple[str, ...]
    # The name of one more list, which a deletion adds the id to and so keeps it in.
    noted: str
    # SQL that is true for the rows that have that list.
    notes: str
    # What one or several rows that note the id are called, for `kept_text`.
    one: str
    several: str


# User ids kept inside JSON text, which the integer search can't see. The row belongs to a server, so deleting a user takes only their id out of these lists and keeps the row. A saved past swears run has no list of the members it counts, so the deletion also notes the id in it: without that, a restart in the middle of the run would count the swears of someone whose data was just deleted. The note is part of the row, which is deleted when the run ends. `CrawlRun.state()` in cogs/analyze_chat.py writes this format and reads it back when a run resumes, so a change there must change it here too.
ID_LISTS: tuple[IdList, ...] = (
    IdList(
        "analysis_runs",
        "totals",
        ("guild_id",),
        ("credited", "swear_members"),
        noted="left_out",
        notes="kind = 'swears'",
        one="unfinished past swears analysis that leaves this member out until it ends",
        several="unfinished past swears analyses that leave this member out until they end",
    ),
)
# What `kept_text` calls one or several kept rows of each table.
KEPT_NAMES = {kept.table: (kept.one, kept.several) for kept in (*KEPT_ROWS.values(), *ID_LISTS)}


@dataclass
class Table:
    """The rows of one table that mention an id. `count` is how many there are and `matched` names where in them the id is: the column for its kind, or the ID_LISTS lists that have it. `kept` is how many of them a deletion leaves as they are (KEPT_ROWS, and the rows that only note the id for ID_LISTS). `listed` holds the ID_LISTS lists among them, written `column.list`: such a row belongs to a server and only lists the id. `columns` and `rows` stay empty unless `find_by_id` was asked for the rows."""

    name: str
    count: int
    matched: list[str]
    kept: int = 0
    listed: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)


@dataclass
class Found:
    target_id: int
    tables: list[Table]
    # Whether the tables carry their rows, which only the export needs.
    has_rows: bool = False

    @property
    def rows(self) -> int:
        """How many rows the id is in, counted over every table."""
        return sum(table.count for table in self.tables)

    @property
    def empty(self) -> bool:
        return not self.tables

    @property
    def left_to_delete(self) -> bool:
        """Whether a deletion would still remove or change anything: every row found but those it keeps as they are."""
        return any(table.count > table.kept for table in self.tables)

    def kept(self) -> dict[str, int]:
        """{table: rows} of what a deletion keeps (KEPT_ROWS, and the rows that only note the id for ID_LISTS)."""
        return {table.name: table.kept for table in self.tables if table.kept}


@dataclass
class Deleted:
    """What a deletion did, as {table: rows}: `removed` are rows deleted, `cleared` are rows that stay and lost only the id from a list in them (ID_LISTS), `kept` are rows that go on naming the id (KEPT_ROWS, and the ID_LISTS rows that note it), and `changing` are rows that still list the id, because something else changed them each time it was taken out. `unstopped` names the cogs that couldn't drop what they hold in memory for the id, so they may save some of it again. `broke_off` is whether an error stopped it before the end: what it names is gone for good, and the rest may still be there."""

    removed: dict[str, int] = field(default_factory=dict)
    cleared: dict[str, int] = field(default_factory=dict)
    kept: dict[str, int] = field(default_factory=dict)
    changing: dict[str, int] = field(default_factory=dict)
    unstopped: list[str] = field(default_factory=list)
    broke_off: bool = False

    @property
    def unfinished(self) -> bool:
        """Whether the deletion left something it should have removed, or may have."""
        return bool(self.changing or self.unstopped or self.broke_off)


async def forget_in_memory(bot: Any, target_id: int, kind: Kind) -> list[str]:
    """Drops what the bot holds in memory for a user or a server, which deleting rows can't reach: the counts waiting for the next write, what is kept of rows that were read (`forget_copies`), the name looked up for the leaderboards, what Discord said about who is in a server, and whatever a cog keeps. A cog that keeps something about people or servers has an async `forget_target(target_id, kind)` that drops it. Returns the names of the cogs whose `forget_target` failed or didn't end within COG_FORGET_SECONDS (logged)."""
    unstopped = []
    bot.db.forget_activity(target_id, kind)
    bot.db.forget_copies(target_id, kind)
    forget_name(target_id)
    if kind == "user":
        member_lookup.forget(user_id=target_id)
    else:
        member_lookup.forget(target_id)
    for name, cog in list(bot.cogs.items()):
        forget_target = getattr(cog, "forget_target", None)
        if forget_target is None:
            continue
        try:
            async with asyncio.timeout(COG_FORGET_SECONDS):
                await forget_target(target_id, kind)
        except Exception:
            log.exception("%s couldn't drop what it holds in memory for a deletion", name)
            unstopped.append(name)
    return unstopped


async def delete(bot: Any, target_id: int, kind: Kind, deleted: Deleted | None = None) -> Deleted:
    """Deletes everything stored about a user or a server, in the database (`delete_by_id`) and in memory. The memory is cleared before the delete, so nothing starts saving the ID again while it runs, and again after it, even when it failed, for what came in or was read from the old rows meanwhile. The tables go one after another, so an error partway leaves some of them deleted: it is raised, and a caller that tells somebody what was done passes its own `deleted`, which is filled in on the way."""
    if deleted is None:
        deleted = Deleted()
    deleted.broke_off = True
    try:
        deleted.unstopped = await forget_in_memory(bot, target_id, kind)
        await bot.db.delete_by_id(target_id, kind, deleted)
        deleted.broke_off = False
    finally:
        again = await forget_in_memory(bot, target_id, kind)
        deleted.unstopped += [name for name in again if name not in deleted.unstopped]
    return deleted


def kept_text(kept: dict[str, int]) -> str:
    """Names what a deletion kept, as "2 \"don't count this member\" entries and 1 keyword that leaves this member out", or "" for nothing."""
    parts = []
    for table, count in kept.items():
        one, several = KEPT_NAMES.get(table, (f"row of {table}", f"rows of {table}"))
        parts.append(f"{count:,} {one if count == 1 else several}")
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + (parts[-1] if parts else "")


@dataclass(frozen=True)
class KeptEntry:
    """One kept entry that names a user: the server, the table (a KEPT_ROWS key, or an ID_LISTS table for a saved run that leaves them out) and, for a keyword's list, the keyword."""

    guild_id: int
    table: str
    keyword: str | None = None


@dataclass(frozen=True)
class BlacklistEntry:
    """A row of the blacklist table. `kind` is "user" or "server"."""

    target_id: int
    kind: str
    reason: str | None
    added_by: int
    added_at: float


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def summary(found: Found) -> str:
    if found.empty:
        return "nothing"
    return f"{_plural(found.rows, 'row')} in {_plural(len({table.name for table in found.tables}), 'table')}"


def _show(value: Any) -> str:
    if value is None:
        return "(empty)"
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    return str(value).replace("\n", "\n        ")


def report_lines(found: Found, heading: str) -> Iterator[str]:
    """The export as plain text, each line made only when it is asked for: the heading, a summary line, then each table's rows. `found` must come from `find_by_id(..., rows=True)`: a count-only result raises instead of exporting empty tables."""
    if not found.has_rows:
        raise ValueError("an export needs find_by_id(..., rows=True), which reads the rows")
    return _lines(found, heading)


def _lines(found: Found, heading: str) -> Iterator[str]:
    now = datetime.datetime.now(datetime.UTC)
    yield heading
    yield f"Exported {now:%Y-%m-%d %H:%M} UTC: {summary(found)}."
    yield ""
    for table in found.tables:
        yield f"== {table.name}: {_plural(table.count, 'row')} =="
        yield f"Found in: {', '.join(table.matched)}."
        if table.name == BLACKLIST_TABLE:
            yield f"This is a ban from using WordCounter, so a deletion request keeps it, and it stays until we lift it ({KEPT_IN_POLICY}). Where added_by is about another person, who stays private, it is hidden."
        elif table.listed:
            yield f"Each row belongs to a server and only lists this ID in an analysis of its past messages that hasn't ended, so this export shows only those lists, with just this ID in each. Deleting takes the ID out of the lists of members it has counted and keeps the row. \"left_out\" names the members whose data was deleted while the server's past swears were counted: it stays after a deletion request, so they aren't counted again, and is deleted when that analysis ends ({KEPT_IN_POLICY})."
        elif table.kept:
            yield f"{_plural(table.kept, 'row')} of these stay after a deletion request: a server's choice not to count this member, kept so they aren't counted again ({KEPT_IN_POLICY})."
        for number, row in enumerate(table.rows, 1):
            yield f"  Row {number}"
            yield from (f"    {name}: {_show(value)}" for name, value in zip(table.columns, row))
        yield ""


def pack(lines: Iterable[str], stem: str) -> tuple[str, bytes] | None:
    """Returns (file name, bytes) for an export: a .txt if it fits UPLOAD_LIMIT, otherwise a .zip, or None if even the zip is too big. The lines go into the zip one at a time and stop at the limit, so the whole text is never in memory at once. Blocking for a big export: call it with asyncio.to_thread."""
    lines = iter(lines)
    plain = bytearray()
    for line in lines:
        plain += line.encode("utf-8") + b"\n"
        if len(plain) > UPLOAD_LIMIT:
            break
    else:
        return f"{stem}.txt", bytes(plain)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive, archive.open(f"{stem}.txt", "w") as file:
        file.write(plain)
        for line in lines:
            file.write(line.encode("utf-8") + b"\n")
            if buffer.tell() > UPLOAD_LIMIT:
                return None
    packed = buffer.getvalue()
    return (f"{stem}.zip", packed) if len(packed) <= UPLOAD_LIMIT else None


def _text(value: Any) -> str:
    return bytes(value).decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)


def json_object(raw: Any) -> dict[str, Any] | None:
    """The JSON object in a stored column, or None when there is none or it isn't an object. `CrawlRun` reads its saved totals with it too."""
    if not raw:
        return None
    try:
        value = json.loads(_text(raw))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _holding(raw: Any, names: Iterable[str], target_id: int) -> list[str]:
    """Which of these lists in an ID_LISTS column have the id as one whole item, so 12 never matches 123."""
    data = json_object(raw) or {}
    return [
        name
        for name in names
        if isinstance(data.get(name), list) and any(str(item) == str(target_id) for item in data[name])
    ]


def _reads(tables: Iterable[Table]) -> Iterator[list[Table]]:
    """The tables split into round trips of at most TABLES_A_TRIP tables and ROWS_A_READ rows."""
    group: list[Table] = []
    held = 0
    for table in tables:
        if group and (len(group) == TABLES_A_TRIP or held + table.count > ROWS_A_READ):
            yield group
            group, held = [], 0
        group.append(table)
        held += table.count
    if group:
        yield group


def _characters(tables: Iterable[Table]) -> int:
    """About how long these tables' rows are as text."""
    return sum(
        len(name) + len(value if isinstance(value, (str, bytes)) else str(value))
        for table in tables
        for row in table.rows
        for name, value in zip(table.columns, row)
    )


class StoredDataQueries:
    async def _schema_columns(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """Returns ({table: integer _id columns}, {table: all columns in ordinal order}) for the database's real tables: a view only shows other tables' rows. One whose name isn't plain letters, digits and underscores is none of WordCounter's, and is logged and left out, because the names go into the SQL. The caller must have a block open."""
        cursor = await self.db.execute(
            """SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN (SELECT TABLE_NAME FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE') ORDER BY TABLE_NAME, ORDINAL_POSITION"""
        )
        id_cols: dict[str, list[str]] = {}
        all_cols: dict[str, list[str]] = {}
        odd: set[str] = set()
        for row in await cursor.fetchall():
            # information_schema can answer with bytes, depending on the server's version and the connection's character set.
            table, column, kind = (_text(value) for value in row)
            # The blacklist is kept on purpose (see KEPT_POLICY), and db_meta is internal bookkeeping.
            if table in (BLACKLIST_TABLE, META_TABLE):
                continue
            if not _PLAIN_NAME.fullmatch(table):
                odd.add(table)
                continue
            all_cols.setdefault(table, []).append(column)
            if column.endswith("_id") and kind.lower() in INTEGER_TYPES:
                id_cols.setdefault(table, []).append(column)
        if odd:
            log.warning("Not searched for stored data, because of their names: %s", ", ".join(map(repr, sorted(odd))))
        return id_cols, all_cols

    async def _id_columns(self) -> dict[str, list[str]]:
        """Returns {table: its integer columns whose names end in _id} for the whole database. The caller must have a block open."""
        id_cols, _ = await self._schema_columns()
        return id_cols

    async def _listing_rows(self, entry: IdList, user_id: int) -> list[tuple[Any, ...]]:
        """The rows of an ID_LISTS table that list or note the user, as the key columns followed by the JSON column. The LIKE only narrows the search, because it also finds an id that merely contains these digits, so every row is checked with `_holding`. The caller must have a block open."""
        picks = ", ".join(f"`{column}`" for column in (*entry.keys, entry.column))
        # The percent signs are in the argument, because the session doubles any in the SQL text.
        cursor = await self.db.execute(
            f"SELECT {picks} FROM `{entry.table}` WHERE `{entry.column}` LIKE ?", (f"%{user_id}%",)
        )
        names = (*entry.lists, entry.noted)
        return [tuple(row) for row in await cursor.fetchall() if _holding(row[-1], names, user_id)]

    async def find_by_id(self, target_id: int, kind: Kind, *, rows: bool = False) -> Found:
        """Returns every table that holds a user's or a server's id in the column for its kind (ID_COLUMNS) or, for a user, in a list of ID_LISTS, with how many rows it has there. The rows themselves are read only with `rows=True`, which the export needs and the confirm panels and /owner kept_data don't, so a big server costs no memory. A ban on the id is about them as well, so it is among the rows, with whoever added it hidden, but it is never counted without them, because a deletion doesn't touch it. With `rows=True` it raises TooBig when they are more than an export holds: by their number before any is read, and by their length after each round trip."""
        column = id_column(target_id, kind)
        await self.ensure_connected()
        tables: list[Table] = []
        # The waiting counts are written first, so they are found too.
        await self.flush_activity()
        async with self.db_session:
            id_columns, all_columns = await self._schema_columns()
            # One round trip counts every table, and for a KEPT_ROWS table how many rows a deletion keeps; with `rows=True`, only the tables with hits are read after it.
            names = [name for name, columns in id_columns.items() if column in columns]
            outcomes = await self.db.run_many([_counting(name, kind, target_id) for name in names]) if names else []
            for name, outcome in zip(names, outcomes):
                total, removed = _counted(outcome.rows)
                if total:
                    tables.append(Table(name, total, [column], kept=total - removed))
            banned: list[tuple[Any, ...]] = []
            if rows:
                if sum(table.count for table in tables) > EXPORT_ROWS:
                    raise TooBig
                characters = 0
                # The ban is read with the first tables, or alone when no table has the id.
                extra = [(BLACKLIST_READ, (target_id,))]
                for group in list(_reads(tables)) or [[]]:
                    outcomes = await self.db.run_many(
                        [
                            *((f"SELECT * FROM `{table.name}` WHERE `{column}` = ?", (target_id,)) for table in group),
                            *extra,
                        ]
                    )
                    for outcome in outcomes[len(group) :]:
                        banned = [
                            tuple(
                                HIDDEN if name == "added_by" else value for name, value in zip(BLACKLIST_COLUMNS, row)
                            )
                            for row in outcome.rows
                        ]
                    extra = []
                    for table, outcome in zip(group, outcomes):
                        table.columns = list(all_columns.get(table.name, ()))
                        table.rows = [tuple(row) for row in outcome.rows]
                        # Rows can come and go between the two reads, and the file must say how many it holds.
                        table.kept = min(table.kept, len(table.rows))
                        table.count = len(table.rows)
                    characters += await asyncio.to_thread(_characters, group)
                    if characters > EXPORT_CHARACTERS:
                        raise TooBig
                tables = [table for table in tables if table.count]
            for entry in ID_LISTS if kind == "user" else ():
                if entry.table not in id_columns:
                    continue
                hits = await self._listing_rows(entry, target_id)
                if not hits:
                    continue
                names = (*entry.lists, entry.noted)
                matched = [
                    f"{entry.column}.{name}"
                    for name in names
                    if any(_holding(row[-1], (name,), target_id) for row in hits)
                ]
                # A row that only notes the id is what a deletion made of it, so there is nothing left to delete in it.
                noted = sum(1 for row in hits if not _holding(row[-1], entry.lists, target_id))
                table = Table(entry.table, len(hits), matched, kept=noted, listed=matched)
                if rows:
                    # Only the lists, each with just this id: the other members are other people's data, and the counts in the same JSON belong to the server.
                    table.columns = [*entry.keys, entry.column]
                    table.rows = [
                        (
                            *row[:-1],
                            json.dumps(
                                {name: [target_id] if _holding(row[-1], (name,), target_id) else [] for name in names}
                            ),
                        )
                        for row in hits
                    ]
                tables.append(table)
            if banned:
                tables.append(
                    Table(BLACKLIST_TABLE, len(banned), ["target_id"], len(banned), [], list(BLACKLIST_COLUMNS), banned)
                )
        return Found(target_id, tables, has_rows=rows)

    async def _take_out(self, entry: IdList, target_id: int) -> tuple[int, int, int]:
        """Takes a user's id out of every list of an ID_LISTS table that holds it, notes it in every row that has a `noted` list, and keeps the rows, which belong to a server. Everything else in the JSON stays as it was, unless it can't be read: then the note takes its place. Returns (how many rows lost the id from a list, how many note it, how many couldn't be changed). The write names the JSON as it was read, so a row another connection changed in between isn't overwritten: it is read again, up to TAKE_OUT_TRIES times. Commits what the block has written so far. The caller must have a block open."""
        changed = kept = left = 0
        picks = f"({entry.notes}), `{entry.column}`"
        where = " AND ".join(f"`{key}` = ?" for key in entry.keys)
        cursor = await self.db.execute(
            f"SELECT {', '.join(f'`{key}`' for key in entry.keys)}, {picks} FROM `{entry.table}` WHERE `{entry.column}` LIKE ? OR {entry.notes}",
            (f"%{target_id}%",),
        )
        for *keys, notes, raw in await cursor.fetchall():
            for _ in range(TAKE_OUT_TRIES):
                holding = _holding(raw, entry.lists, target_id)
                to_note = notes and not _holding(raw, (entry.noted,), target_id)
                if not holding and not to_note:
                    kept += bool(notes)
                    break
                data = json_object(raw) or {}
                for name in holding:
                    data[name] = [item for item in data[name] if str(item) != str(target_id)]
                if to_note:
                    noted = data.get(entry.noted)
                    data[entry.noted] = [*(noted if isinstance(noted, list) else ()), target_id]
                cursor = await self.db.execute(
                    f"UPDATE `{entry.table}` SET `{entry.column}` = ? WHERE {where} AND `{entry.column}` = ?",
                    (json.dumps(data), *keys, raw),
                )
                # Inside the transaction the next read would show the row as it was at the first one, so it ends here.
                await self.db.commit()
                if cursor.rowcount and cursor.rowcount > 0:
                    changed += bool(holding)
                    kept += bool(notes)
                    break
                cursor = await self.db.execute(f"SELECT {picks} FROM `{entry.table}` WHERE {where}", tuple(keys))
                notes, raw = await cursor.fetchone() or (False, None)
            else:
                left += bool(
                    _holding(raw, entry.lists, target_id) or (notes and not _holding(raw, (entry.noted,), target_id))
                )
        return changed, kept, left

    async def _rows_to_delete(self, names: list[str], target_id: int, kind: Kind, deleted: Deleted) -> list[str]:
        """Which of the tables `names` hold rows a deletion removes, counted in one round trip, with the rows it keeps noted in `deleted.kept`."""
        if not names:
            return []
        async with self.db_session:
            counts = await self.db.run_many([_counting(name, kind, target_id) for name in names])
        hits = []
        deleted.kept.clear()
        for name, outcome in zip(names, counts):
            total, removed = _counted(outcome.rows)
            if removed:
                hits.append(name)
            if total > removed:
                deleted.kept[name] = total - removed
        return hits

    async def _delete_rows(self, name: str, target_id: int, kind: Kind, deleted: Deleted, *, hours: bool) -> None:
        """Deletes an id's rows from one table, a DELETE_BATCH at a time with each batch saved on its own, and adds them to `deleted.removed`. With `hours`, a member's daily counts take the hourly counts they are part of along."""
        while True:
            hours_gone = 0
            async with self._flush_lock, self.db_session:
                if hours and kind == "user" and name == "daily_counts":
                    # The hourly counts name no member, so the days of the channels this one wrote in go, found through the daily counts deleted next, in the same transaction.
                    hours_gone = (await self.db.execute(*member_hours_delete(target_id))).rowcount or 0
                    hours = False
                cursor = await self.db.execute(
                    f"DELETE FROM `{name}` WHERE {deleted_rows(name, kind)} LIMIT {DELETE_BATCH}", (target_id,)
                )
                gone = cursor.rowcount or 0
            for table, count in (("hourly_counts", hours_gone), (name, gone)):
                if count > 0:
                    deleted.removed[table] = deleted.removed.get(table, 0) + count
            if gone < DELETE_BATCH:
                return

    async def delete_by_id(self, target_id: int, kind: Kind, deleted: Deleted | None = None) -> Deleted:
        """The database's part of `delete`, noted in `deleted` when one is given and returned. Deletes every row find_by_id would return for an id of this kind, and the hourly counts a member's messages are part of (analytics_store.member_hours_delete), except, for a user, the rows of ID_LISTS, which stay and only lose the id from their lists, or note it so it isn't counted again, and the KEPT_ROWS, which stay whole (both kinds that go on naming the id are counted in `kept`). The blacklist table is not touched.

        It holds the id's own lock throughout (a server's is the one its read-then-write blocks take) and `_flush_lock` only for one batch of one table at a time, so messages go on being counted while a big server's rows are counted and deleted. A batch is saved before it is noted in `deleted`, so when an error stops the rest, `deleted` says what is gone for good. The id's waiting counts are dropped under the flush lock before the first look, and so is what messages sent before it still add, so none of them land after it.
        """
        column = id_column(target_id, kind)
        if deleted is None:
            deleted = Deleted()
        try:
            await self.ensure_connected()
            async with self._guild_lock(target_id), contextlib.AsyncExitStack() as held:
                async with self._flush_lock:
                    # Messages sent before this moment and still being worked on aren't counted either, until the last table is done.
                    held.enter_context(self.clearing(user_id=target_id) if kind == "user" else self.clearing(target_id))
                    self.forget_activity(target_id, kind)
                async with self.db_session:
                    id_columns = await self._id_columns()
                names = [name for name, columns in id_columns.items() if column in columns]
                for _ in range(DELETE_PASSES):
                    hits = await self._rows_to_delete(names, target_id, kind, deleted)
                    if not hits:
                        break
                    for name in hits:
                        await self._delete_rows(name, target_id, kind, deleted, hours="hourly_counts" in id_columns)
                # An interrupted run isn't running in memory for `AnalyzeChat.forget_target` to clean, and a resume reads its members back from this row.
                for entry in ID_LISTS if kind == "user" else ():
                    if entry.table in id_columns:
                        async with self._flush_lock, self.db_session:
                            changed, kept, left = await self._take_out(entry, target_id)
                        deleted.changing.pop(entry.table, None)
                        if changed:
                            deleted.cleared[entry.table] = changed
                        if kept:
                            deleted.kept[entry.table] = kept
                        if left:
                            deleted.changing[entry.table] = left
        finally:
            # Also when the deletion fails part-way, because a ban has already been recorded by then and the logins and lists of a banned person must not outlive it.
            self.forget_copies(target_id, kind)
        return deleted

    def forget_copies(self, target_id: int, kind: Kind) -> None:
        """Drops what memory keeps of rows a deletion of this ID removes, so nothing goes on being answered from them: the servers' settings and rules, running totals, the numbers added up over every server, website logins and server lists, and who has seen the update note."""
        self.forget_kept()
        # A person's counts are in every server, so every kept running total is out of date.
        self.note_counts_cleared()
        # A website login whose rows are gone must stop working now, not when its look-up expires from memory, and a deleted server leaves everyone's server list too.
        if kind == "user":
            self.forget_web_sessions(target_id)
        else:
            self.drop_web_server(target_id)
        self.forget_update_notice_seen(target_id)

    async def kept_entries(self, user_id: int) -> list[KeptEntry]:
        """Every kept entry that names the user, sorted by server, for /kept_data: the exclusions (KEPT_ROWS), whether or not they asked for a deletion, and the saved runs that leave them out since one (ID_LISTS)."""
        await self.ensure_connected()
        kinds = list(KEPT_ROWS.values())
        # The LIKE only narrows the search, as in `_listing_rows`.
        noting = [
            (
                f"SELECT guild_id, `{entry.column}` FROM `{entry.table}` WHERE {entry.notes} AND `{entry.column}` LIKE ?",
                (f"%{user_id}%",),
            )
            for entry in ID_LISTS
        ]
        async with self.db_session:
            outcomes = await self.db.run_many(
                [
                    (
                        f"SELECT guild_id{f', `{kept.detail}`' if kept.detail else ''} FROM `{kept.table}` WHERE `{kept.column}` = ?{f' AND {kept.keeps}' if kept.keeps else ''}",
                        (user_id,),
                    )
                    for kept in kinds
                ]
                + noting
            )
        entries = [
            KeptEntry(int(row[0]), kept.table, _text(row[1]) if kept.detail else None)
            for kept, outcome in zip(kinds, outcomes)
            for row in outcome.rows
        ]
        entries += [
            KeptEntry(int(row[0]), entry.table)
            for entry, outcome in zip(ID_LISTS, outcomes[len(kinds) :])
            for row in outcome.rows
            if _holding(row[1], (entry.noted,), user_id)
        ]
        return sorted(entries, key=lambda entry: (entry.guild_id, entry.table, entry.keyword or ""))

    async def blacklisted_ids(self) -> set[int]:
        """Returns every banned user and server id, for `initialize_database` on a new database. It doesn't call `ensure_connected`, which refuses everyone until the start-up that is waiting for this answer is done."""
        async with self.db_session:
            cursor = await self.db.execute("SELECT target_id FROM blacklist")
            return {row[0] for row in await cursor.fetchall()}

    async def blacklist_entry(self, target_id: int) -> BlacklistEntry | None:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(BLACKLIST_READ, (target_id,))
            row = await cursor.fetchone()
        return BlacklistEntry(*row) if row else None

    async def blacklist_entries(self) -> list[BlacklistEntry]:
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute(
                "SELECT target_id, kind, reason, added_by, added_at FROM blacklist ORDER BY added_at DESC"
            )
            return [BlacklistEntry(*row) for row in await cursor.fetchall()]

    async def add_to_blacklist(self, target_id: int, kind: str, reason: str | None, added_by: int) -> None:
        """Saves a ban and ends a banned user's website logins with it, so they are gone even when deleting the rest of their data fails. Banning an id that is already banned only changes the reason: who added it and when stay as they were. `blacklist.add` calls this and puts the ban in force."""
        statements = [
            (
                """INSERT INTO blacklist (target_id, kind, reason, added_by, added_at) VALUES (?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE reason = VALUES(reason)""",
                [(target_id, kind, reason, added_by, time.time())],
            )
        ]
        if kind == "user":
            statements.append(("DELETE FROM web_sessions WHERE user_id = ?", [(target_id,)]))
        try:
            await self._write(statements)
        finally:
            # What is kept in memory goes at once instead of when ALIVE_SECONDS pass, and also when the write raises, because the ban can be saved without its answer arriving.
            if kind == "user":
                self.forget_web_sessions(target_id)
            else:
                self.drop_web_server(target_id)

    async def remove_from_blacklist(self, target_id: int) -> bool:
        """Lifts a ban. Returns True if the id was on the list. `blacklist.remove` calls this and lets them back in."""
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute("DELETE FROM blacklist WHERE target_id = ?", (target_id,))
            await self.db.commit()
            return cursor.rowcount > 0
