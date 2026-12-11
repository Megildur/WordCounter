"""Checks that messages keep being counted while the database is down (C-WC-1).

Every message reads its server's tracking settings and keywords, and the swear jar its JarState, each kept in memory for a short while. When a kept copy has expired and the database can't be reached, the expired copy is used (one warning for the outage, then counted quietly) instead of the read raising in every message handler; while the outage is known, the read isn't even tried; once the database answers again, the next read reads afresh. A server with nothing kept, or an error that isn't an outage (a missing table), still raises as before.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_outage_stale_check.py
"""

import asyncio
import os
import sys
from unittest import mock

sys.path.insert(0, os.getcwd())

from asyncmy import errors as mysql_errors  # noqa: E402

from cogs import swear_jar as J  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import resilience  # noqa: E402

FAILS = []
DOWN = mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def raises(coro):
    try:
        await coro
        return None
    except Exception as error:
        return error


async def settings_and_keywords():
    resilience._trackers.clear()
    db = D.WordCounterDatabase(bot=None)
    reads = {"config": 0, "keywords": 0}
    plan = {"config": [None], "keywords": [None]}

    async def read_config(guild_id, epoch):
        reads["config"] += 1
        error = plan["config"].pop(0) if plan["config"] else None
        if error is not None:
            raise error
        watched, ignored = ({1}, {9}) if reads["config"] == 1 else ({1, 2}, set())
        D._keep_bounded(db._config_kept, guild_id, (D.time.monotonic(), set(watched), set(ignored)))
        return watched, ignored

    async def read_keywords(guild_id, epoch):
        reads["keywords"] += 1
        error = plan["keywords"].pop(0) if plan["keywords"] else None
        if error is not None:
            raise error
        words = ["hello"] if reads["keywords"] == 1 else ["hello", "new"]
        D._keep_bounded(db._keywords_kept, guild_id, (D.time.monotonic(), list(words)))
        return words

    def expire():
        for store in (db._config_kept, db._keywords_kept):
            for guild_id, kept in list(store.items()):
                store[guild_id] = (kept[0] - D.KEPT_SECONDS - 1, *kept[1:])

    with (
        mock.patch.object(db, "_read_tracking_config", read_config),
        mock.patch.object(db, "_read_keywords", read_keywords),
    ):
        check(
            await db.get_guild_tracking_config(5) == ({1}, {9}) and await db.get_keywords(5) == ["hello"],
            "the first reads fill the kept copies",
        )
        expire()
        plan["config"], plan["keywords"] = [DOWN], [DOWN]
        config = await db.get_guild_tracking_config(5)
        keywords = await db.get_keywords(5)
        check(
            config == ({1}, {9}) and keywords == ["hello"],
            f"with the database down, the expired copies are used instead of raising ({config}, {keywords})",
        )
        outage = resilience.tracker("database")
        check(
            outage.offline and outage.failures == 1 and reads == {"config": 2, "keywords": 1},
            f"the failed read is counted on the database's outage, and the keywords, read after it, use their copy without trying ({outage.failures}, {reads})",
        )
        before = dict(reads)
        for _ in range(50):
            await db.get_guild_tracking_config(5)
            await db.get_keywords(5)
        check(
            reads == before,
            f"while the outage is known, 50 more messages don't try the database at all ({reads} reads)",
        )
        config[0].add(77)
        check(db._config_kept[5][1] == {1}, "callers get copies, so changing one doesn't change the kept settings")
        # The database is back: the read the outage skipped would now work.
        plan["keywords"].clear()
        outage.record_recovery()
        fresh_config, fresh_keywords = await db.get_guild_tracking_config(5), await db.get_keywords(5)
        check(
            fresh_config == ({1, 2}, set()) and fresh_keywords == ["hello", "new"],
            f"once the database answers again, the next read reads afresh ({fresh_config}, {fresh_keywords})",
        )

        resilience._trackers.clear()
        plan["config"] = [DOWN]
        error = await raises(db.get_guild_tracking_config(6))
        check(error is DOWN, "a server with nothing kept still raises, because there is nothing safe to answer with")
        expire()
        plan["config"] = [mysql_errors.ProgrammingError(1146, "Table 'channels' doesn't exist")]
        error = await raises(db.get_guild_tracking_config(5))
        check(
            isinstance(error, mysql_errors.ProgrammingError) and not resilience.tracker("database").offline,
            "an error that isn't an outage still raises, with the kept copy ignored",
        )


async def jar_state():
    resilience._trackers.clear()
    cog = J.SwearJar.__new__(J.SwearJar)
    cog.states, cog._building = {}, {}
    builds = []
    plan = [None, DOWN]

    async def build(guild_id):
        builds.append(guild_id)
        error = plan.pop(0) if plan else None
        if error is not None:
            raise error
        state = J.JarState({"enabled": True, "n": len(builds)})
        cog.states[guild_id] = state
        return state

    with mock.patch.object(cog, "_build_state", build):
        first = await cog.state(3)
        first.loaded_at -= J.STATE_TTL + 1
        second = await cog.state(3)
        check(
            second is first and resilience.tracker("database").offline,
            "with the database down, the swear jar uses the expired state instead of raising in every message",
        )
        await cog.state(3)
        check(len(builds) == 2, f"and doesn't try again while the outage is known ({len(builds)} builds)")
        resilience.tracker("database").record_recovery()
        third = await cog.state(3)
        check(third is not first and third.settings["n"] == 3, "after the outage the state is built afresh")
        plan.append(DOWN)
        error = await raises(cog.state(4))
        check(error is DOWN, "a server with no state yet still raises")


async def main():
    await settings_and_keywords()
    await jar_state()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
