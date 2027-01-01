"""Per-message caches: callers that ask while an expired value is read again share one read, a change committed meanwhile makes later callers read afresh, and a cancelled caller doesn't cancel the read for the others. The same for the swear jar's state, where invalidate drops a build that began before the change.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_single_flight_check.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.path.insert(0, os.getcwd())
from cogs.utils import database as D  # noqa: E402
from cogs import swear_jar as J  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from wc_standin import StandIn, locks  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Rows:
    def __init__(self, rows):
        self.rows = rows

    async def fetchall(self):
        return self.rows


class SlowDB:
    """Answers after a pause, from `self.channels`, counting the reads."""

    def __init__(self):
        self.reads = 0
        self.channels = [(11,)]
        self.gate = asyncio.Event()

    async def execute(self, sql, args=()):
        keywords = sql.startswith("SELECT keyword FROM keyword ")
        if "FROM channels" in sql or keywords:
            self.reads += 1
            await self.gate.wait()
        return Rows(list(self.channels) if "FROM channels" in sql else [("hello",)] if keywords else [])

    async def run_many(self, statements):
        """As Session.run_many: each statement's rows, in order (one pause for the batch, as one round trip)."""
        out = []
        for sql, args in statements:
            out.append(type("Outcome", (), {"rows": await (await self.execute(sql, args)).fetchall()})())
        return out


def database():
    db = D.WordCounterDatabase.__new__(D.WordCounterDatabase)
    db._config_kept, db._keywords_kept, db._kept_epoch, db._kept_reads = {}, {}, 0, {}
    db._rules_kept = {}
    locks(db)
    db.db_session = StandIn(db, SlowDB())

    async def connected():
        pass

    db.ensure_connected = connected
    return db


async def main():
    db = database()
    callers = [asyncio.create_task(db.get_guild_tracking_config(5)) for _ in range(50)]
    await asyncio.sleep(0.01)
    db.db_session.session.gate.set()
    answers = await asyncio.gather(*callers)
    check(
        db.db_session.session.reads == 1 and all(a == ({11}, set()) for a in answers),
        f"50 messages at once read the tracking settings once ({db.db_session.session.reads} reads)",
    )
    check(len({id(a[0]) for a in answers}) == 50, "each caller gets its own copy of the sets")
    check(not db._kept_reads, "nothing is left in flight afterwards")

    # A change committed while a read runs: callers after it don't take the older rows.
    db = database()
    first = asyncio.create_task(db.get_guild_tracking_config(5))
    await asyncio.sleep(0.01)
    db.db_session.session.channels = [(11,), (12,)]
    db.forget_kept()
    after = asyncio.create_task(db.get_guild_tracking_config(5))
    await asyncio.sleep(0.01)
    db.db_session.session.gate.set()
    await first
    check(
        (await after)[0] == {11, 12} and db.db_session.session.reads == 2,
        "a caller after a committed change starts its own read and sees the change",
    )
    check(
        5 not in db._config_kept or db._config_kept[5][1] == {11, 12},
        "the read that began before the change isn't kept",
    )

    # A caller that is cancelled doesn't cancel the read the others wait for.
    db = database()
    first = asyncio.create_task(db.get_keywords(5))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(db.get_keywords(5))
    await asyncio.sleep(0.01)
    first.cancel()
    db.db_session.session.gate.set()
    check(
        await second == ["hello"] and db.db_session.session.reads == 1,
        "the second caller still gets the keywords when the first is cancelled",
    )

    # Swear jar state: one build for many messages, and invalidate drops a build that began before a change.
    builds = {"n": 0}
    gate = asyncio.Event()

    class JarDB:
        async def jar_bundle(self, guild_id, **_):
            builds["n"] += 1
            await gate.wait()
            return {"settings": {"enabled": 0}}

    jar = J.SwearJar(SimpleNamespace(db=JarDB(), tree=MagicMock()))
    many = [asyncio.create_task(jar.state(5)) for _ in range(30)]
    await asyncio.sleep(0.01)
    gate.set()
    states = await asyncio.gather(*many)
    check(
        builds["n"] == 1 and len({id(s) for s in states}) == 1 and 5 in jar.states,
        f"30 messages at once build the jar state once ({builds['n']} builds)",
    )
    gate.clear()
    jar.states.clear()
    old = asyncio.create_task(jar.state(5))
    await asyncio.sleep(0.01)
    jar.invalidate(5)
    gate.set()
    await old
    check(5 not in jar.states, "a build that began before invalidate isn't kept")
    await jar.state(5)
    check(builds["n"] == 3 and 5 in jar.states, "the next message builds it again and keeps it")
    kept = []
    for steps in range(8):
        jar.states.clear()
        old = asyncio.create_task(jar.state(5))
        for _ in range(steps):
            await asyncio.sleep(0)
        jar.invalidate(5)
        await old
        # With no step taken the read itself begins after the change, so it may be kept.
        if steps and 5 in jar.states:
            kept.append(steps)
    check(not kept, f"nor is one kept that a change caught at any step, also before its first (kept after {kept})")
    print()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")


asyncio.run(main())
sys.exit(1 if FAILS else 0)
