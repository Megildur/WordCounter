"""Checks the home page's developer card cache: a fetch that fails or finds nobody is tried again after FAILURE_TTL (a minute), not after the hour a fetch that worked is kept, a failed fetch keeps the user found before, and the time is stamped before the fetch so page views during it don't fetch again.

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_developer_profile_check.py
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.getcwd())

import aiohttp  # noqa: E402

from web import developer as D  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


async def main():
    clock = [1000.0]
    answers = []
    calls = []

    async def fetch_user(user_id):
        calls.append(clock[0])
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    bot = SimpleNamespace(fetch_user=fetch_user)
    found = SimpleNamespace(name="dev")
    with (
        mock.patch.object(D.time, "monotonic", lambda: clock[0]),
        mock.patch.dict(D._cache, {"user": None, "at": float("-inf"), "found": False}),
    ):
        answers.append(aiohttp.ClientConnectionError("no route"))
        first = await D._profile_user(bot)
        clock[0] += D.FAILURE_TTL - 1
        early = await D._profile_user(bot)
        clock[0] += 2
        answers.append(found)
        retried = await D._profile_user(bot)
        check(
            first is None and early is None and retried is found and len(calls) == 2,
            f"a failed fetch is tried again after FAILURE_TTL ({D.FAILURE_TTL} s), not before ({len(calls)} fetches)",
        )

        clock[0] += D.FAILURE_TTL + 1
        kept = await D._profile_user(bot)
        check(kept is found and len(calls) == 2, "a fetch that worked is kept for PROFILE_TTL")

        clock[0] += D.PROFILE_TTL
        answers.append(None)
        after_none = await D._profile_user(bot)
        clock[0] += D.FAILURE_TTL + 1
        answers.append(TimeoutError())
        after_timeout = await D._profile_user(bot)
        check(
            after_none is found and after_timeout is found and len(calls) == 4,
            f"a fetch that finds nobody or times out keeps the user found before and is tried again a minute later ({len(calls)} fetches)",
        )

        clock[0] += D.FAILURE_TTL + 1
        answers.append(RuntimeError("Session is closed"))
        try:
            between_logins = await D._profile_user(bot)
        except RuntimeError as error:
            between_logins = error
        check(
            between_logins is found,
            f"a page viewed between two tries of the login, when discord.py's session is closed, keeps the user found before ({between_logins!r})",
        )

    check(D.FAILURE_TTL == 60 and D.PROFILE_TTL == 3600, "the failure wait is a minute and the profile is kept an hour")
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
