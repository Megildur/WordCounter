"""Finds, exports and deletes everything WordCounter stores about a Discord user or server, and holds the blacklist queries.

/owner delete_data, export_data, kept_data and blacklist use it, and /kept_data reads what a deletion keeps. It reads information_schema and searches every integer column whose name ends in `_id`, so any table with such a column is covered without changes here. `find_by_id` counts what it finds and reads the rows only for the export. That is why Discord ids must be stored in `..._id` integer columns. The one other place a user's id is stored is the JSON lists named in ID_LISTS (the members a saved `/analyze_chat` run has counted), which are searched as well. Text that people typed isn't searched. The id search and the deletion skip the blacklist table, a user's deletion keeps the servers' choices not to count them (KEPT_ROWS), and KEPT_POLICY is the text that says why.
"""

from __future__ import annotations
import datetime
import io
import json
import time
import zipfile
from dataclasses import dataclass, field
from typing import Any
from cogs.utils.analytics_store import member_hours_delete
from cogs.utils.mysql import TABLE_OPTIONS

BLACKLIST_TABLE = "blacklist"
META_TABLE = "db_meta"
BLACKLIST_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS blacklist (
        target_id BIGINT PRIMARY KEY, kind VARCHAR(16) NOT NULL, reason TEXT,
        added_by BIGINT NOT NULL, added_at DOUBLE NOT NULL)"""
    + TABLE_OPTIONS,
)
META_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS db_meta (
        name VARCHAR(64) PRIMARY KEY, value TEXT)"""
    + TABLE_OPTIONS,
)
INTEGER_TYPES = ("bigint", "int", "integer", "mediumint", "smallint", "tinyint")
UPLOAD_LIMIT = 8 * 1024 * 1024
# What a deletion keeps, as paragraphs. The privacy page shows them under "What we keep after a deletion request", and /owner kept_data and /kept_data quote them, so the wording is changed here and nowhere else. Drafted without a lawyer, like the rest of the policy.
KEPT_POLICY = (
    "When you ask us to delete your data, we delete everything WordCounter stores under your Discord ID, with two exceptions: a ban from using WordCounter, and a server's choice not to count your messages. They will not be deleted on request.",
    "A ban: if we've banned your account or your server, we keep its ID, whether it's a user or a server, the reason we noted, who added the ban and when. We keep it for safety and security, so a deletion request can't undo the ban or be used to get around it. It stays until we lift the ban, when it's deleted.",
    "A server's choice not to count you: if a server's managers put you on its \"don't count this member\" list, or on the list of members a keyword leaves out, we keep that entry: your user ID, the server's ID and, for a keyword, the keyword. None of your counts stay with it. We keep it so that deleting your data doesn't start counting you again in a server that chose not to count you, which would mean collecting new data about you there. It stays until the server's managers take you off the list (in /settings or on the website), or until the server's data is deleted. A keyword that counts only the members picked isn't a choice not to count you: your place on its list is deleted with the rest of your data. You can check privately which of these entries name you with /kept_data in Discord, which names the keywords only for the server you use it in and only counts the entries in other servers.",
    "Under the GDPR (and the UK GDPR, which uses the same article numbers), we keep both because of our legitimate interest (Article 6(1)(f)): for a ban, in keeping WordCounter and the servers that use it safe (Recital 49 recognises keeping a service secure against unlawful or malicious actions as a legitimate interest); for a server's choice not to count you, in respecting that choice and in not collecting data about you again after you asked us to delete it. The right to erasure doesn't reach them: they are still needed for the purpose they were kept for (Article 17(1)(a)), and keeping a ban, or a choice not to count someone, in force is an overriding legitimate ground for keeping it (Articles 17(1)(c) and 21(1)). You can still ask for a copy of them (Article 15) and complain to your data protection authority (Article 77).",
)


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


def deleted_rows(table: str, columns: list[str]) -> tuple[str, int]:
    """The WHERE condition of the rows of `table` that deleting an ID removes, given its `_id` columns, and how many `?` it takes (each is the ID). It is every row with the ID in any of them, except the KEPT_ROWS a user's ID alone names."""
    kept = KEPT_ROWS.get(table)
    if kept is None or kept.column not in columns:
        return " OR ".join(f"`{column}` = ?" for column in columns), len(columns)
    parts = [f"`{column}` = ?" for column in columns if column != kept.column]
    if kept.keeps:
        parts.append(f"(`{kept.column}` = ? AND NOT {kept.keeps})")
    # A table whose only `_id` column is the kept one keeps every row, so nothing matches.
    return " OR ".join(parts) or "1 = 0", len(parts)


@dataclass(frozen=True)
class IdList:
    table: str
    # A text column that holds a JSON object, as json.dumps writes it.
    column: str
    # The columns that make a row unique, so one row can be updated alone.
    keys: tuple[str, ...]
    # The names in that object whose value is a JSON list of user ids.
    lists: tuple[str, ...]


# User ids kept inside JSON text, which the integer search can't see. The row belongs to a server, so deleting a user takes only their id out of these lists and keeps the row. `CrawlRun.state()` in cogs/analyze_chat.py writes this format and reads it back when a run resumes, so a change there must change it here too.
ID_LISTS: tuple[IdList, ...] = (IdList("analysis_runs", "totals", ("guild_id",), ("credited", "swear_members")),)


@dataclass
class Table:
    """The rows of one table that mention an id. `count` is how many there are and `matched` lists the id columns that held it. `kept` is how many of them a deletion keeps (KEPT_ROWS). `listed` holds the ID_LISTS lists among them, written `column.list`: such a row belongs to a server and only lists the id. `columns` and `rows` stay empty unless `find_by_id` was asked for the rows."""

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
        """Whether a deletion would still remove or change anything: every row found but those it keeps (KEPT_ROWS)."""
        return any(table.count > table.kept for table in self.tables)

    def kept(self) -> dict[str, int]:
        """{table: rows} of what a deletion keeps (KEPT_ROWS)."""
        return {table.name: table.kept for table in self.tables if table.kept}


@dataclass
class Deleted:
    """What `delete_by_id` did, as {table: rows}: `removed` are rows deleted, `cleared` are rows that stay and lost only the id from a list in them (ID_LISTS), `kept` are rows that name the id and stay whole (KEPT_ROWS)."""

    removed: dict[str, int] = field(default_factory=dict)
    cleared: dict[str, int] = field(default_factory=dict)
    kept: dict[str, int] = field(default_factory=dict)


def kept_text(kept: dict[str, int]) -> str:
    """Names what a deletion kept, as "2 \"don't count this member\" entries and 1 keyword that leaves this member out", or "" for nothing."""
    parts = []
    for table, count in kept.items():
        names = KEPT_ROWS.get(table)
        one, several = (names.one, names.several) if names else (f"row of {table}", f"rows of {table}")
        parts.append(f"{count:,} {one if count == 1 else several}")
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + (parts[-1] if parts else "")


@dataclass(frozen=True)
class KeptEntry:
    """One kept exclusion that names a user: the server, the table (a KEPT_ROWS key) and, for a keyword's list, the keyword."""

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


def report(found: Found, heading: str) -> str:
    """Renders what was found as plain text for the export file: the heading, a summary line, then each table's rows. `found` must come from `find_by_id(..., rows=True)`: a count-only result raises instead of exporting empty tables."""
    if not found.has_rows:
        raise ValueError("report() needs find_by_id(..., rows=True), which reads the rows")
    now = datetime.datetime.now(datetime.UTC)
    lines = [heading, f"Exported {now:%Y-%m-%d %H:%M} UTC: {summary(found)}.", ""]
    for table in found.tables:
        lines.append(f"== {table.name}: {_plural(table.count, 'row')} ==")
        lines.append(f"Found in: {', '.join(table.matched)}.")
        if table.kept:
            lines.append(
                f"{_plural(table.kept, 'row')} of these stay after a deletion request: a server's choice not to count this member, kept so they aren't counted again (the Privacy Policy's \"What we keep after a deletion request\")."
            )
        if table.listed:
            lines.append(
                "The row belongs to a server and only lists this ID among the members a saved analysis has counted: deleting takes the ID out of the list and keeps the row, and this export shows only those lists, with just this ID in each."
            )
        for number, row in enumerate(table.rows, 1):
            lines.append(f"  Row {number}")
            lines.extend(f"    {name}: {_show(value)}" for name, value in zip(table.columns, row))
        lines.append("")
    return "\n".join(lines)


def pack(text: str, stem: str) -> tuple[str, bytes] | None:
    """Returns (file name, bytes) for an export: a .txt if it fits UPLOAD_LIMIT, otherwise a .zip, or None if even the zip is too big."""
    data = text.encode("utf-8")
    if len(data) <= UPLOAD_LIMIT:
        return f"{stem}.txt", data
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{stem}.txt", data)
    packed = buffer.getvalue()
    return (f"{stem}.zip", packed) if len(packed) <= UPLOAD_LIMIT else None


def _text(value: Any) -> str:
    return bytes(value).decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)


def _object(raw: Any) -> dict[str, Any] | None:
    """The JSON object in a stored column, or None when there is none or it isn't an object, which `CrawlRun` couldn't read either."""
    if not raw:
        return None
    try:
        value = json.loads(_text(raw))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _holding(raw: Any, entry: IdList, target_id: int) -> list[str]:
    """The names of the entry's lists that have the id as one whole item, so 12 never matches 123."""
    data = _object(raw) or {}
    return [
        name
        for name in entry.lists
        if isinstance(data.get(name), list) and any(str(item) == str(target_id) for item in data[name])
    ]


class StoredDataQueries:
    async def _schema_columns(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """Returns ({table: integer _id columns}, {table: all columns in ordinal order}) for the database. The caller must have a block open."""
        cursor = await self.db.execute(
            """SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"""
        )
        id_cols: dict[str, list[str]] = {}
        all_cols: dict[str, list[str]] = {}
        for table, column, kind in await cursor.fetchall():
            # The blacklist is kept on purpose (see KEPT_POLICY), and db_meta is internal bookkeeping.
            if table in (BLACKLIST_TABLE, META_TABLE):
                continue
            all_cols.setdefault(table, []).append(column)
            if column.endswith("_id") and str(kind).lower() in INTEGER_TYPES:
                id_cols.setdefault(table, []).append(column)
        return id_cols, all_cols

    async def _id_columns(self) -> dict[str, list[str]]:
        """Returns {table: its integer columns whose names end in _id} for the whole database. The caller must have a block open."""
        id_cols, _ = await self._schema_columns()
        return id_cols

    async def _listing_rows(self, entry: IdList, target_id: int, id_columns: list[str]) -> list[tuple[Any, ...]]:
        """The rows of an ID_LISTS table that list the id, as the key columns followed by the JSON column. The LIKE only narrows the search, because it also finds an id that merely contains these digits, so every row is checked with `_holding`. A row the integer search already found (a server's own run) is left out, so it counts once. The caller must have a block open."""
        picks = ", ".join(f"`{column}`" for column in (*entry.keys, entry.column))
        # A NULL integer column would turn the whole condition into NULL and hide the row, hence the COALESCE. The percent signs are in the argument, because the session doubles any in the SQL text.
        found_already = " OR ".join(f"`{column}` = ?" for column in id_columns)
        skip = f" AND COALESCE(({found_already}), 0) = 0" if id_columns else ""
        cursor = await self.db.execute(
            f"SELECT {picks} FROM `{entry.table}` WHERE `{entry.column}` LIKE ?{skip}",
            (f"%{target_id}%", *(target_id,) * len(id_columns)),
        )
        return [tuple(row) for row in await cursor.fetchall() if _holding(row[-1], entry, target_id)]

    async def find_by_id(self, target_id: int, *, rows: bool = False) -> Found:
        """Returns every table that holds `target_id` in any `_id` column, or in a list of ID_LISTS, for a user id or a server id, with how many rows it has there. The rows themselves are read only with `rows=True`, which the export needs and the confirm panels and /owner kept_data don't, so a big server costs no memory."""
        await self.ensure_connected()
        tables: list[Table] = []
        # The waiting counts are written first, so they are found too.
        await self.flush_activity()
        async with self.db_session:
            id_columns, all_columns = await self._schema_columns()
            # One round trip counts every table and says which columns held the id, and for a KEPT_ROWS table how many rows a deletion keeps; when `rows=True`, only tables with hits are fetched in a second batch.
            names = list(id_columns)
            statements = []
            for name in names:
                columns = id_columns[name]
                kept_sql, kept_params = "", ()
                if name in KEPT_ROWS:
                    removed, marks = deleted_rows(name, columns)
                    kept_sql, kept_params = f", COUNT(CASE WHEN NOT ({removed}) THEN 1 END)", (target_id,) * marks
                statements.append(
                    (
                        f"SELECT COUNT(*){''.join(f', COUNT(CASE WHEN `{column}` = ? THEN 1 END)' for column in columns)}{kept_sql} FROM `{name}` "
                        f"WHERE {' OR '.join(f'`{column}` = ?' for column in columns)}",
                        (target_id,) * len(columns) + kept_params + (target_id,) * len(columns),
                    )
                )
            outcomes = await self.db.run_many(statements) if names else []
            matching: list[tuple[str, Table]] = []
            for name, outcome in zip(names, outcomes):
                columns = id_columns[name]
                total, *per_column = outcome.rows[0]
                kept = int(per_column.pop() or 0) if name in KEPT_ROWS else 0
                if total:
                    table = Table(name, int(total), [column for column, n in zip(columns, per_column) if n], kept=kept)
                    tables.append(table)
                    matching.append((name, table))
            if rows and matching:
                row_outcomes = await self.db.run_many(
                    [
                        (
                            f"SELECT * FROM `{name}` WHERE {' OR '.join(f'`{column}` = ?' for column in id_columns[name])}",
                            (target_id,) * len(id_columns[name]),
                        )
                        for name, _ in matching
                    ]
                )
                for (name, table), outcome in zip(matching, row_outcomes):
                    table.columns = list(all_columns.get(name, ()))
                    table.rows = [tuple(row) for row in outcome.rows]
            for entry in ID_LISTS:
                if entry.table not in id_columns:
                    continue
                hits = await self._listing_rows(entry, target_id, id_columns[entry.table])
                if not hits:
                    continue
                matched = [
                    f"{entry.column}.{name}"
                    for name in entry.lists
                    if any(name in _holding(row[-1], entry, target_id) for row in hits)
                ]
                table = Table(entry.table, len(hits), matched, listed=matched)
                if rows:
                    # Only the lists, each with just this id: the other members are other people's data, and the counts in the same JSON belong to the server.
                    table.columns = [*entry.keys, entry.column]
                    table.rows = [
                        (
                            *row[:-1],
                            json.dumps(
                                {
                                    name: [target_id] if name in _holding(row[-1], entry, target_id) else []
                                    for name in entry.lists
                                }
                            ),
                        )
                        for row in hits
                    ]
                tables.append(table)
        return Found(target_id, tables, has_rows=rows)

    async def _take_out(self, entry: IdList, target_id: int, id_columns: list[str]) -> int:
        """Takes the id out of every list of an ID_LISTS table that holds it and keeps the rows, which belong to a server. Everything else in the JSON stays as it was. Returns how many rows changed. The write names the JSON as it was read, so a row another connection changed in between isn't overwritten (it is then left as it is and not counted). The caller must have a block open."""
        changed = 0
        where = " AND ".join(f"`{key}` = ?" for key in entry.keys)
        for *keys, raw in await self._listing_rows(entry, target_id, id_columns):
            data = _object(raw)
            for name in _holding(raw, entry, target_id):
                data[name] = [item for item in data[name] if str(item) != str(target_id)]
            cursor = await self.db.execute(
                f"UPDATE `{entry.table}` SET `{entry.column}` = ? WHERE {where} AND `{entry.column}` = ?",
                (json.dumps(data), *keys, raw),
            )
            if cursor.rowcount and cursor.rowcount > 0:
                changed += 1
        return changed

    async def delete_by_id(self, target_id: int) -> Deleted:
        """Deletes every row find_by_id would return, and the hourly counts a member's messages are part of (analytics_store.member_hours_delete), except the rows of ID_LISTS, which stay and only lose the id from their lists, and the KEPT_ROWS that only a user's id names, which stay whole (counted in `kept`). The blacklist table is not touched.

        It holds the id's own lock (a server's is the one its read-then-write blocks take) and then `_flush_lock`, so no write to the counter tables runs meanwhile, and the id's waiting counts are dropped under it before the delete, so none of them land after it.
        """
        deleted = Deleted()
        try:
            await self.ensure_connected()
            async with self._guild_lock(target_id), self._flush_lock, self.db_session:
                forget_activity = getattr(self, "forget_activity", None)
                if forget_activity is not None:
                    forget_activity(target_id)
                id_columns = await self._id_columns()
                names = list(id_columns)
                removes = {name: deleted_rows(name, id_columns[name]) for name in names}
                # Count first in 1 RT, then DELETE in 1 RT only on tables that actually hold `target_id`. A KEPT_ROWS table is also asked how many rows it keeps: (rows removed, every row with the id).
                count_statements = []
                for name in names:
                    removed, marks = removes[name]
                    if name in KEPT_ROWS:
                        columns = id_columns[name]
                        count_statements.append(
                            (
                                f"SELECT COUNT(CASE WHEN {removed} THEN 1 END), COUNT(*) FROM `{name}` WHERE {' OR '.join(f'`{column}` = ?' for column in columns)}",
                                (target_id,) * (marks + len(columns)),
                            )
                        )
                    else:
                        count_statements.append(
                            (f"SELECT COUNT(*) FROM `{name}` WHERE {removed}", (target_id,) * marks)
                        )
                count_outcomes = await self.db.run_many(count_statements) if names else []
                hit_names = []
                for name, outcome in zip(names, count_outcomes):
                    row = outcome.rows[0] if outcome.rows else (0,)
                    if row[0]:
                        hit_names.append(name)
                    if name in KEPT_ROWS and int(row[1] or 0) > int(row[0] or 0):
                        deleted.kept[name] = int(row[1]) - int(row[0] or 0)
                if "daily_counts" in hit_names and "hourly_counts" in id_columns:
                    # The hourly counts name no member, so the days of the channels this one wrote in go, found through the daily counts deleted next.
                    hours = await self.db.execute(*member_hours_delete(target_id))
                    if hours.rowcount and hours.rowcount > 0:
                        deleted.removed["hourly_counts"] = hours.rowcount
                if hit_names:
                    del_outcomes = await self.db.run_many(
                        [
                            (f"DELETE FROM `{name}` WHERE {removes[name][0]}", (target_id,) * removes[name][1])
                            for name in hit_names
                        ]
                    )
                    for name, outcome in zip(hit_names, del_outcomes):
                        if outcome.rowcount and outcome.rowcount > 0:
                            deleted.removed[name] = deleted.removed.get(name, 0) + outcome.rowcount
                # After the deletes, so a server's own run is gone and not rewritten. An interrupted run isn't running in memory for `AnalyzeChat.forget` to clean, and a resume reads its members back from this row.
                for entry in ID_LISTS:
                    if entry.table in id_columns:
                        changed = await self._take_out(entry, target_id, id_columns[entry.table])
                        if changed:
                            deleted.cleared[entry.table] = changed
                await self.db.commit()
        finally:
            forget_kept = getattr(self, "forget_kept", None)
            if forget_kept is not None:
                forget_kept()
            # A person's counts are in every server, so every kept running total is out of date.
            note_counts_cleared = getattr(self, "note_counts_cleared", None)
            if note_counts_cleared is not None:
                note_counts_cleared()
            # A website login whose rows were just deleted must stop working now, not when its look-up expires from memory, and a deleted server leaves everyone's server list too. This runs even when the deletion fails part-way, because a ban has already been recorded by then and the logins and lists of a banned person must not outlive it.
            self.forget_web_sessions(target_id)
            self.drop_web_server(target_id)
            # Who has seen the update note is kept in memory too, beside its rows in update_notice_seen, which the deletion removes.
            forget_seen = getattr(self, "forget_update_notice_seen", None)
            if forget_seen is not None:
                forget_seen(target_id)
        return deleted

    async def kept_entries(self, user_id: int) -> list[KeptEntry]:
        """Every kept exclusion that names the user (KEPT_ROWS), whether or not they asked for a deletion, sorted by server, for /kept_data."""
        await self.ensure_connected()
        kinds = list(KEPT_ROWS.values())
        async with self.db_session:
            outcomes = await self.db.run_many(
                [
                    (
                        f"SELECT guild_id{f', `{kept.detail}`' if kept.detail else ''} FROM `{kept.table}` WHERE `{kept.column}` = ?{f' AND {kept.keeps}' if kept.keeps else ''}",
                        (user_id,),
                    )
                    for kept in kinds
                ]
            )
        entries = [
            KeptEntry(int(row[0]), kept.table, _text(row[1]) if kept.detail else None)
            for kept, outcome in zip(kinds, outcomes)
            for row in outcome.rows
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
            cursor = await self.db.execute(
                "SELECT target_id, kind, reason, added_by, added_at FROM blacklist WHERE target_id = ?", (target_id,)
            )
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
        # Banning an id that is already banned only changes the reason. Who added it and when stay as they were.
        await self._write(
            [
                (
                    """INSERT INTO blacklist (target_id, kind, reason, added_by, added_at) VALUES (?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE reason = VALUES(reason)""",
                    [(target_id, kind, reason, added_by, time.time())],
                )
            ]
        )
        # Drop cached website sessions or server lists right away instead of waiting for ALIVE_SECONDS to pass.
        if kind == "user":
            self.forget_web_sessions(target_id)
        else:
            self.drop_web_server(target_id)

    async def remove_from_blacklist(self, target_id: int) -> bool:
        """Lifts a ban. Returns True if the id was on the list."""
        await self.ensure_connected()
        async with self.db_session:
            cursor = await self.db.execute("DELETE FROM blacklist WHERE target_id = ?", (target_id,))
            await self.db.commit()
            return cursor.rowcount > 0
