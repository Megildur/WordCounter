"""Counts that wait in memory for a moment before they are written, so a busy server doesn't take a database connection for every message.

`WordCounterDatabase.queue_activity` adds each message's changes here, and they are written together in one transaction: every couple of seconds, before every read of the counter tables and every reset or deletion (so those always see them applied first, in the order they happened), and when the bot shuts down. A crash or a kill can lose the last couple of seconds of counts.

The changes to one counter row are kept in the order they arrived, and a change joins the one before it when both only add or both only take away. That writes exactly the same counts: a count never goes below zero, which only matters where a subtraction follows an addition or the other way round, so those stay apart.

While the database is down the changes pile up, at most about ACTIVITY_LIMIT of them (database.py). Because they are merged as they arrive, an outage of hours holds about one change per row instead of one per message, and when the rows alone fill the memory a change that joins a waiting one is still taken (`fits`).
"""

from __future__ import annotations
from collections import OrderedDict
from typing import Any
from collections.abc import Callable, Iterable, Mapping

# (table, the values of the table's key columns, in the order the table lists them). A change is an int, or four ints for the monthly table's words, messages, attachments and emojis.
Key = tuple[str, tuple[Any, ...]]
Taken = dict[Key, list[Any]]


def _join(first: Any, second: Any) -> Any:
    """The one change that does what `first` and then `second` do, or None when the floor of zero keeps them apart: one of them adds and the other takes away, or one does both (an edit's four ints)."""
    if isinstance(first, int):
        return first + second if (first >= 0) == (second >= 0) else None
    parts = (*first, *second)
    if min(parts) >= 0 or max(parts) <= 0:
        return type(first)(a + b for a, b in zip(first, second))
    return None


# The most deletions of counts remembered at once. They only matter to the messages being worked on while one runs, so the oldest can go.
MAX_CLEARINGS = 5000


class Clearings:
    """The latest deletions of counts (a reset, a re-analysis, a wipe, somebody's data), so a message that was being worked on while one ran isn't counted after it. Its counts would come back, and `/analyze_chat`, which reads what is older than a reset again, would count it twice.

    What a deletion covers is (server, member, channel), with 0 for all of them.
    """

    def __init__(self) -> None:
        # What was deleted, to (the snowflake it deleted up to, which end it was in `ended`, or None while it runs).
        self.marks: OrderedDict[tuple[int, int, int], tuple[int, int | None]] = OrderedDict()
        # How many deletions have ended.
        self.ended = 0

    def begin(self, scope: tuple[int, int, int], before: int) -> None:
        self.marks[scope] = (before, None)
        self.marks.move_to_end(scope)
        while len(self.marks) > MAX_CLEARINGS:
            self.marks.popitem(last=False)

    def end(self, scope: tuple[int, int, int]) -> None:
        self.ended += 1
        if scope in self.marks:
            self.marks[scope] = (self.marks[scope][0], self.ended)

    def too_late(self, guild_id: int, user_id: int, channel_id: int, message_id: int, since: int | None) -> bool:
        """Whether a change for this message may no longer be written. `since` is what `ended` was before the change was worked out, so only a deletion that ran after that moment counts: an analysis may have counted the message again since an older one. None is for a message that was just sent, which nothing can have counted again."""
        for scope in (
            (guild_id, 0, 0),
            (guild_id, user_id, 0),
            (guild_id, 0, channel_id),
            (guild_id, user_id, channel_id),
            (0, user_id, 0),
        ):
            before, ended = self.marks.get(scope, (0, None))
            if message_id < before and (since is None or ended is None or ended > since):
                return True
        return False


class ActivityBuffer:
    """The waiting changes. `key_names` says, for each table, the names of its key columns, which `forget` uses to find a person's or a server's rows."""

    def __init__(self, key_names: Mapping[str, tuple[str, ...]]) -> None:
        self.key_names = key_names
        self.ops: Taken = {}
        # How many changes `ops` holds, all rows together.
        self.count = 0

    def __bool__(self) -> bool:
        return bool(self.ops)

    def add(self, key: Key, change: Any) -> None:
        changes = self.ops.get(key)
        if changes is None:
            self.ops[key] = [change]
        elif (joined := _join(changes[-1], change)) is not None:
            changes[-1] = joined
            return
        else:
            changes.append(change)
        self.count += 1

    def fits(self, changes: Iterable[tuple[Key, Any]], limit: int) -> bool:
        """Whether one message's changes may be added while at most `limit` are to wait. Below the limit they always may, and at it only when every one of them joins a change that is waiting already, so a message is taken whole or not at all."""
        return self.count < limit or all(
            key in self.ops and _join(self.ops[key][-1], change) is not None for key, change in changes
        )

    def take(self) -> Taken:
        """Hands over everything waiting and starts empty, so changes that arrive while it is being written wait for the next time."""
        taken, self.ops, self.count = self.ops, {}, 0
        return taken

    def restore(self, taken: Taken) -> None:
        """Puts back what `take` handed over when it couldn't be written, ahead of anything that arrived since, so each row's changes stay in order."""
        for key, changes in taken.items():
            since = self.ops.pop(key, [])
            self.count -= len(since)
            self.ops[key] = list(changes)
            self.count += len(changes)
            for change in since:
                self.add(key, change)

    def waiting(self, table: str, wanted: Mapping[str, Any]) -> int:
        """The sum of what is waiting for the rows of `table` whose key columns have the values in `wanted`."""
        names = self.key_names[table]
        return sum(
            sum(changes)
            for (name, values), changes in self.ops.items()
            if name == table and all(values[names.index(column)] == value for column, value in wanted.items())
        )

    def forget(self, column: str, target_id: int) -> int:
        """Drops every waiting change that has `target_id` in the key column `column`, the same rows `delete_by_id` removes from the database. Returns how many changes were dropped."""
        return self.drop(
            lambda table, values: any(
                name == column and value == target_id for name, value in zip(self.key_names[table], values)
            )
        )

    def drop(self, matches: Callable[[str, tuple[Any, ...]], bool]) -> int:
        """Drops every waiting change whose table and key values `matches` picks, and returns how many that was."""
        dropped = 0
        for key in list(self.ops):
            if matches(*key):
                dropped += len(self.ops.pop(key))
        self.count -= dropped
        return dropped
