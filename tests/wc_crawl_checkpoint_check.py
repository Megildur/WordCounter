"""Checks that /analyze_chat keeps every count when the database fails while it saves (C-WC-2).

`CrawlRun.flush` folds the unsaved counts into the totals before the write, so a write that fails would lose them or stop the run without `restore`, which puts them back (the monthly breakdown and swears included, added to what was counted since), so the next write saves exactly what a write that never failed would have. A checkpoint that can't reach the database restores and lets the crawl read on; the final write restores and tries again after a growing wait. A COMMIT that failed may have saved the checkpoint, so the database raises CommitOutcomeUnknown, which isn't an outage error: the run stops and resumes from the database, and nothing is written twice. An error before the COMMIT is raised as it is.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_crawl_checkpoint_check.py
"""

import asyncio
import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

from asyncmy import errors as mysql_errors  # noqa: E402

from cogs import analyze_chat as A  # noqa: E402
from cogs.utils import database as D  # noqa: E402
from cogs.utils import resilience  # noqa: E402
from cogs.utils.counting import MessageStats  # noqa: E402

FAILS = []
DOWN = mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query")
NOV = datetime(2026, 11, 3, tzinfo=timezone.utc)
OCT = datetime(2026, 10, 3, tzinfo=timezone.utc)


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def stats(words, keywords=None):
    return MessageStats(words, 1, 2, keywords or {})


def new_run(kind="members"):
    record = {
        "totals": json.dumps({"messages": 5, "words": 50, "credited": [9]}),
        "kind": kind,
        "members": {1, 2},
        "cutoff": 10**18,
        "channels": {},
    }
    run = A.CrawlRun(77, record, A.LiveCoverage([], {}, 10**18), set())
    return run


def count(run, plan):
    for user_id, channel_id, when, words, keywords in plan:
        run.tally(user_id).add(channel_id, when, stats(words, keywords))
        run.swears[user_id][channel_id] += 1


def snapshot(results):
    # Every part of each member's activity: the months, keywords by month, and the daily breakdowns.
    return {
        user_id: tuple(
            {key: list(value) if isinstance(value, list) else value for key, value in part.items()} for part in activity
        )
        for user_id, activity in results.items()
    }


FIRST = [(1, 100, NOV, 3, {"hi": 1}), (1, 100, NOV, 4, {}), (2, 200, OCT, 7, {"hi": 2})]
SECOND = [(1, 100, NOV, 5, {"hi": 1}), (2, 201, NOV, 1, {})]


def restore_unit():
    reference = new_run()
    count(reference, FIRST + SECOND)
    expected = snapshot(reference.flush())
    expected_swears = reference.flush_swears()

    run = new_run()
    count(run, FIRST)
    run.flush()
    run.flush_swears()
    count(run, SECOND)
    run.restore()
    check(
        run.totals.messages == 5 and run.totals.words == 50 and run.credited == {9} and run.swear_total == 0,
        f"restore puts the totals back as they were before the failed flush ({run.totals.messages} messages, credited {run.credited})",
    )
    got = snapshot(run.flush())
    got_swears = run.flush_swears()
    check(
        got == expected,
        f"the next flush hands over the failed counts and the ones read since, the monthly breakdown included, exactly once ({got == expected})",
    )
    check(
        got_swears == expected_swears and run.swear_total == reference.swear_total == 5,
        f"swears too ({got_swears}, total {run.swear_total})",
    )
    check(
        run.totals.totals() == reference.totals.totals() and run.credited == reference.credited,
        "and the totals end up what a write that never failed would have saved",
    )
    run.restore()
    run.restore()
    again = snapshot(run.flush())
    check(
        again == expected and run.totals.totals() == reference.totals.totals(),
        "restoring twice never adds the counts twice",
    )


class CheckpointDb:
    def __init__(self, plan):
        self.plan = list(plan)
        self.saved = []

    async def checkpoint_analysis_run(
        self, guild_id, results, cursors, finished, read, state, swears, should_skip=None
    ):
        error = self.plan.pop(0) if self.plan else None
        if error is not None:
            raise error
        self.saved.append(
            (
                snapshot({user_id: results[user_id] for user_id in results}),
                {user_id: swears[user_id] for user_id in swears},
                json.loads(state()),
            )
        )
        return True


def cog_with(db):
    cog = A.AnalyzeChat.__new__(A.AnalyzeChat)
    cog.bot = SimpleNamespace(db=db, blacklisted=set())
    cog.forgotten = set()
    return cog


async def checkpoints():
    resilience._trackers.clear()
    db = CheckpointDb([DOWN, DOWN, None])
    cog = cog_with(db)
    run = new_run()
    progress = A.Progress()
    count(run, FIRST)
    await cog._checkpoint(run, progress)
    count(run, SECOND[:1])
    await cog._checkpoint(run, progress)
    count(run, SECOND[1:])
    check(
        not db.saved and resilience.tracker("database").offline and resilience.tracker("database").failures == 2,
        "two checkpoints that can't reach the database don't stop the crawl and are counted on the outage",
    )
    await cog._checkpoint(run, progress)
    reference = new_run()
    count(reference, FIRST + SECOND)
    expected = snapshot(reference.flush())
    check(
        len(db.saved) == 1 and db.saved[0][0] == expected,
        "the next checkpoint saves every count read since the last one that worked, once",
    )
    check(
        db.saved[0][2]["messages"] == 5 + 5 and db.saved[0][2]["swears"] == 5,
        f"and the totals saved with it match ({db.saved[0][2]['messages']} messages, {db.saved[0][2]['swears']} swears)",
    )

    for error, what in (
        (D.CommitOutcomeUnknown("x"), "a COMMIT whose outcome isn't known"),
        (mysql_errors.ProgrammingError(1146, "missing table"), "an error that isn't an outage"),
    ):
        cog = cog_with(CheckpointDb([error]))
        run = new_run()
        count(run, FIRST)
        try:
            await cog._checkpoint(run, A.Progress())
            raised = None
        except Exception as caught:
            raised = caught
        check(raised is error, f"{what} still stops the run, which resumes from the database")


class FakeSession:
    def __init__(self, fail_on):
        self.fail_on = fail_on

    async def execute(self, sql, args=()):
        if self.fail_on == "execute":
            raise DOWN
        return SimpleNamespace(rowcount=1)

    async def executemany(self, sql, rows):
        return None

    async def run_many(self, statements):
        return []

    async def commit(self):
        if self.fail_on == "commit":
            raise DOWN


class NoBlock:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


async def commit_outcome():
    for fail_on, expect in (("execute", mysql_errors.OperationalError), ("commit", D.CommitOutcomeUnknown)):
        db = D.WordCounterDatabase(bot=None)
        db.pool = object()
        session = FakeSession(fail_on)

        async def nothing(*a, **k):
            return None

        with (
            mock.patch.object(D.WordCounterDatabase, "db", new=property(lambda self: session)),
            mock.patch.object(db, "db_session", NoBlock()),
            mock.patch.object(db, "_flush_held", nothing),
            mock.patch.object(db, "_write_results", nothing),
            mock.patch.object(db, "_mark_analyzed", nothing),
        ):
            for name, call in (
                ("checkpoint", lambda: db.checkpoint_analysis_run(1, {}, {}, {}, 0, lambda: "{}")),
                ("final write", lambda: db.finish_analysis_run(1, {}, [])),
            ):
                try:
                    await call()
                    raised = None
                except Exception as error:
                    raised = error
                check(
                    type(raised) is expect
                    and (expect is not D.CommitOutcomeUnknown or not resilience.is_transient_error(raised)),
                    f"a {name} that fails at its {fail_on} raises {expect.__name__}{' (not an outage error, so it is never written again)' if fail_on == 'commit' else ' as it is'}",
                )


async def final_write_retries():
    resilience._trackers.clear()
    guild = SimpleNamespace(id=77)
    finals = []
    plan = [DOWN, DOWN, None]

    class Db:
        async def get_analysis_run(self, guild_id):
            return {
                "totals": json.dumps({"messages": 5, "words": 50, "credited": [9]}),
                "kind": "members",
                "members": {1, 2},
                "cutoff": 10**18,
                "channels": {},
                "started_at": 0,
                "messages_read": 0,
            }

        async def finish_analysis_run(
            self, guild_id, results, user_ids, swears, before, should_skip=None, reanalysis_since=None
        ):
            finals.append(snapshot({user_id: results[user_id] for user_id in results}))
            error = plan.pop(0) if plan else None
            if error is not None:
                raise error
            return True

    cog = cog_with(Db())
    cog.running_guilds = set()
    cog._closed, cog._tasks = False, set()
    shown, waits, ran = [], [], []

    async def crawl(guild, run, scope, keywords, progress):
        ran.append(run)
        count(run, FIRST + SECOND)

    async def load_scope(guild):
        return None, []

    async def coverage(guild_id, cutoff):
        return A.LiveCoverage([], {}, cutoff)

    @contextlib.asynccontextmanager
    async def live_status(status, render):
        yield

    async def sleep(seconds):
        waits.append(seconds)

    async def show(view):
        shown.append(view)

    status = SimpleNamespace(show=show)
    with (
        mock.patch.object(cog, "_crawl", crawl),
        mock.patch.object(cog, "_load_scope", load_scope),
        mock.patch.object(cog, "_coverage", coverage),
        mock.patch.object(cog, "_live_status", live_status),
        mock.patch.object(cog, "_summary_view", lambda *a: "summary"),
        mock.patch.object(A.asyncio, "sleep", sleep),
        mock.patch.object(A.resilience.Backoff, "next_delay", lambda self: 5.0),
    ):
        await cog._run_crawl(guild, status)
    reference = new_run()
    count(reference, FIRST + SECOND)
    expected = snapshot(reference.flush())
    check(
        len(finals) == 3 and finals[0] == finals[1] == finals[2] == expected,
        f"a final write that can't reach the database is tried again with every count, until it works ({len(finals)} tries)",
    )
    check(
        waits == [5.0, 5.0] and shown == ["summary"],
        f"with a wait between tries, and the summary shows once it is saved ({waits}, {shown})",
    )
    check(
        ran and ran[0].totals.messages == 10,
        f"the totals shown are counted once ({ran[0].totals.messages if ran else None} messages)",
    )


async def main():
    restore_unit()
    await checkpoints()
    await commit_outcome()
    await final_write_retries()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
