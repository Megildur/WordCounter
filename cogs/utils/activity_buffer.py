"""Counts that wait in memory for a moment before they are written, so a busy server doesn't take a database connection for every message.

`WordCounterDatabase.queue_activity` adds each message's changes here, and they are written together in one transaction: every couple of seconds, before every read of the counter tables and every reset or deletion (so those always see them applied first, in the order they happened), and when the bot shuts down. A crash or a kill can lose the last couple of seconds of counts.

The changes to one counter row are kept in the order they arrived. When they are all additions they are summed into one upsert, which is the same as applying them one by one. When any of them takes a count away (a deleted or shortened message), they are applied one after another as before, because a count never goes below zero and so the order matters.

While the database is down the changes pile up, at most ACTIVITY_LIMIT of them (database.py). When that many are waiting, `make_room` merges each row's neighbouring additions into one change (`compact`), which writes exactly the same counts, so an outage of hours holds about one change per row instead of one per message and nothing is dropped unless the rows themselves reach the limit.
"""

from __future__ import annotations
from typing import Any
from collections.abc import Callable, Mapping

# (table, the values of the table's key columns, in the order the table lists them). A change is an int, or four ints for the monthly table's words, messages, attachments and emojis.
Key = tuple[str, tuple[Any, ...]]
Taken = dict[Key, list[Any]]


def _adds(change: Any) -> bool:
    """Whether a change only adds (an int, or the monthly table's four ints, none below zero)."""
    return change >= 0 if isinstance(change, int) else all(part >= 0 for part in change)


def _plus(first: Any, second: Any) -> Any:
    return first + second if isinstance(first, int) else type(first)(a + b for a, b in zip(first, second))


class ActivityBuffer:
    """The waiting changes. `key_names` says, for each table, the names of its key columns, which `forget` uses to find a person's or a server's rows."""

    def __init__(self, key_names: Mapping[str, tuple[str, ...]]) -> None:
        self.key_names = key_names
        self.ops: Taken = {}
        self.count = 0
        # How many changes were waiting after the last compact, so `make_room` merges again only once enough new ones have arrived.
        self.compacted_at = 0

    def __bool__(self) -> bool:
        return bool(self.ops)

    def add(self, key: Key, change: Any) -> None:
        self.ops.setdefault(key, []).append(change)
        self.count += 1

    def take(self) -> Taken:
        """Hands over everything waiting and starts empty, so changes that arrive while it is being written wait for the next time."""
        taken, self.ops, self.count, self.compacted_at = self.ops, {}, 0, 0
        return taken

    def compact(self) -> int:
        """Merges each row's neighbouring additions into one change and returns how many changes that saved. Applying additions one by one gives the same counts as applying their sum, because only a subtraction can meet the floor of zero, so subtractions and their order are kept as they are."""
        saved = 0
        for key, changes in self.ops.items():
            merged: list[Any] = []
            for change in changes:
                if merged and _adds(change) and _adds(merged[-1]):
                    merged[-1] = _plus(merged[-1], change)
                else:
                    merged.append(change)
            saved += len(changes) - len(merged)
            self.ops[key] = merged
        self.count -= saved
        self.compacted_at = self.count
        return saved

    def make_room(self, limit: int) -> bool:
        """Called when `limit` changes are waiting: compacts, but only once a tenth of `limit` has arrived since the last compact, so a buffer whose rows alone fill it isn't walked through at every message. Returns whether there is room again."""
        if self.count - self.compacted_at >= max(1, limit // 10):
            self.compact()
        return self.count < limit

    def restore(self, taken: Taken) -> None:
        """Puts back what `take` handed over when it couldn't be written, ahead of anything that arrived since, so each row's changes stay in order."""
        for key, changes in taken.items():
            self.ops[key] = changes + self.ops.get(key, [])
            self.count += len(changes)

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
        # Dropping rows lowers the watermark too, so later additions can compact again once they reach the limit.
        self.compacted_at = min(self.compacted_at, self.count)
        return dropped
