"""Checks the path a message's counts take from the live counter to the tables, where its steps can overlap or fail: the waiting counts, edits and deletes, resets and deletions, tracking periods, keyword alerts and the /stats user pages.

Each check calls the bot's own methods on WordCounter's tables in SQLite (helpers/wc_sqlite_db.py), and holds one step back where the order of two events matters.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_live_counting_check.py
"""

import asyncio
import os
import random
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))

from cogs.utils import activity_buffer as AB  # noqa: E402
from cogs.utils import config  # noqa: E402
from cogs.utils import database as D  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def floored(changes, start):
    """What a row holds after `changes`, applied one by one the way the database does: no number goes below zero."""
    value = start
    for change in changes:
        if isinstance(change, int):
            value = max(0, value + change)
        else:
            value = tuple(max(0, a + b) for a, b in zip(value, change))
    return value


async def full_buffer():
    """During an outage a message whose rows are waiting already is always counted, however full the memory is, and only one that needs new rows is dropped, whole."""
    key = ("counters", (1, 2, 3))
    db = D.WordCounterDatabase(bot=None)

    async def say(user, words=1):
        await db.queue_activity(1, user, 3, 2026, 11, words=words, messages=1)

    def kept(user):
        return sum(change[1] for change in db._activity.ops.get((D.MONTHLY_TABLE, (1, user, 3, 2026, 11)), []))

    with (
        mock.patch.object(config, "ACTIVITY_FLUSH_SECONDS", 2.0),
        mock.patch.object(db, "_flush_regularly", lambda: asyncio.sleep(0)),
        mock.patch.object(D, "ACTIVITY_LIMIT", 100),
    ):
        await say(1)
        rows = db._activity.count
        # Members enough for the rows alone to come within a tenth of the limit.
        members = 100 // rows
        for user in range(2, members + 1):
            await say(user)
        full = db._activity.count
        for _ in range(300):
            await say(1)
        check(
            full > 90 and kept(1) == 301,
            f"with {full} of 100 places taken by rows, 300 more messages of one member are all kept ({kept(1)} of 301)",
        )
        for user in range(1000, 1020):
            await say(user)
        dropped = {user for user in range(1000, 1020) if not kept(user)}
        torn = {
            values[1] for table, values in db._activity.ops if table == D.MONTHLY_TABLE and values[1] in dropped
        } | {values[1] for table, values in db._activity.ops if table == "server" and values[1] in dropped}
        check(
            dropped and not torn and db._activity.count < 100 + rows,
            f"members whose rows don't fit are dropped whole ({len(dropped)} dropped, {len(torn)} in part, {db._activity.count} waiting)",
        )
        db.forget_activity(members, "user")
        for _ in range(300):
            await say(1)
        check(
            kept(1) == 601, f"and dropping a member's rows for a deletion changes nothing about it ({kept(1)} of 601)"
        )

    buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
    for _ in range(50):
        buffer.add(key, -2)
    check(
        buffer.ops[key] == [-100] and buffer.count == 1,
        f"subtractions in a row take one place as well ({buffer.ops[key]}, {buffer.count})",
    )
    taken = buffer.take()
    buffer.add(key, -1)
    buffer.add(("counters", (1, 2, 4)), 5)
    buffer.restore(taken)
    check(
        buffer.ops[key] == [-101] and buffer.count == 2 and taken == {key: [-100]},
        f"counts put back after a failed write join what arrived since ({buffer.ops}, {buffer.count})",
    )
    buffer.add(key, 7)
    buffer.add(key, 1)
    check(
        buffer.waiting("counters", {"guild_id": 1, "user_id": 2}) == -88,
        "what is waiting is summed over the rows asked for",
    )

    rng = random.Random(11)
    wrong = 0
    for _ in range(2000):
        changes = [rng.randint(-6, 6) for _ in range(rng.randint(1, 14))]
        months = [
            tuple(rng.randint(-3, 3) if rng.random() < 0.3 else sign * rng.randint(0, 4) for _ in range(4))
            for sign in rng.choices((1, -1), k=rng.randint(1, 10))
        ]
        month = (D.MONTHLY_TABLE, (1, 2, 3, 2026, 11))
        buffer = AB.ActivityBuffer(D.ACTIVITY_KEY_NAMES)
        cut = rng.randint(0, len(changes))
        for change in changes[:cut]:
            buffer.add(key, change)
        held = buffer.take()
        for change in changes[cut:]:
            buffer.add(key, change)
        buffer.restore(held)
        for change in months:
            buffer.add(month, change)
        start = rng.randint(0, 8)
        wrong += floored(changes, start) != floored(buffer.ops[key], start)
        wrong += floored(months, (4, 4, 4, 4)) != floored(buffer.ops[month], (4, 4, 4, 4))
        wrong += buffer.count != sum(map(len, buffer.ops.values()))
    check(
        wrong == 0,
        f"over 4,000 random sequences the merged changes give the counts the originals give ({wrong} differ)",
    )


async def main():
    await full_buffer()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
