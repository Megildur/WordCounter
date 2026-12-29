"""Checks the home page's developer card. Its cache: a fetch that fails or finds nobody is tried again after FAILURE_TTL (a minute), not after the hour a fetch that worked is kept, a failed fetch keeps the user found before, the time is stamped before the fetch so page views during it don't fetch again, and a visitor who leaves during it doesn't count as a failure. Its fields: which avatar, tag, status and song are shown, from a fetched user, a member or nobody.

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
import discord  # noqa: E402

from web import developer as D  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def picture(url):
    return SimpleNamespace(url=url, with_size=lambda size: SimpleNamespace(url=f"{url}?size={size}"))


def spotify(title, artists):
    return discord.Spotify(
        details=title, state=artists, session_id="s", sync_id="t", party={}, assets={}, timestamps={}
    )


async def the_card():
    """The fields the home page shows, from a fetched user, from a member only, and from nobody."""
    member = SimpleNamespace(
        name="dev",
        global_name="Dev",
        status=discord.Status.idle,
        activities=[discord.CustomActivity(name="Fixing things"), spotify("Song", "Someone")],
        avatar=picture("global"),
        default_avatar=picture("default"),
        display_avatar=picture("one-server"),
        primary_guild=SimpleNamespace(tag=None, identity_enabled=None),
    )
    guild = SimpleNamespace(get_member=lambda user_id: member if user_id == D.DEVELOPER_ID else None)
    empty = SimpleNamespace(get_member=lambda _: None)

    async def card(user, guilds):
        async def fetch_user(user_id):
            return user

        with mock.patch.dict(D._cache, {"user": None, "at": float("-inf"), "found": False}):
            return await D.developer_profile(SimpleNamespace(fetch_user=fetch_user, guilds=guilds))

    shown = await card(None, [empty, guild])
    check(
        (shown["name"], shown["username"], shown["status"], shown["status_label"]) == ("Dev", "dev", "idle", "Idle")
        and (shown["custom_status"], shown["listening"]) == ("Fixing things", "Song by Someone"),
        f"without a fetched user the card is made from a member of a shared server ({shown})",
    )
    check(shown["avatar_url"] == "global?size=256", f"with the avatar shown everywhere, not that server's ({shown})")
    member.avatar = None
    shown = await card(None, [guild])
    check(shown["avatar_url"] == "default?size=256", f"or Discord's default one, without an avatar ({shown})")

    user = SimpleNamespace(
        name="fetched",
        global_name=None,
        avatar=picture("user"),
        default_avatar=picture("default"),
        display_avatar=picture("user"),
        avatar_decoration=picture("ring"),
        banner=picture("banner"),
        primary_guild=SimpleNamespace(tag="ABCD", identity_enabled=True),
    )
    shown = await card(user, [guild])
    check(
        (shown["avatar_url"], shown["decoration_url"], shown["banner_url"])
        == ("user?size=256", "ring", "banner?size=1024")
        and shown["username"] == "fetched"
        and shown["status"] == "idle",
        f"a fetched user gives the pictures, and the member the status ({shown})",
    )
    check(shown["tag"] == "ABCD", f"the tag is the one the developer wears on Discord ({shown['tag']})")
    user.primary_guild = SimpleNamespace(tag="ABCD", identity_enabled=False)
    shown = await card(user, [])
    check(
        shown["tag"] == D.DEFAULT_TAG and shown["status"] is None and shown["custom_status"] == D.DEFAULT_STATUS,
        f"a tag that is switched off isn't shown, and without a member there is no status ({shown})",
    )

    shown = await card(None, [])
    check(
        shown["avatar_url"] == D.FALLBACK_AVATAR and shown["name"] and shown["username"] and not shown["listening"],
        f"with nobody found the card has its fixed text ({shown})",
    )

    for title, artists, expected in (("Episode", "", "Episode"), ("", "Someone", None), ("", "", None)):
        member.activities = [spotify(title, artists)]
        listening = D._activities(member)[1]
        check(listening == expected, f"Spotify with title {title!r} and artist {artists!r} shows {listening!r}")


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

        clock[0] += D.PROFILE_TTL + 1
        answers.append(AttributeError("an answer discord.py can't read"))
        try:
            unreadable = await D._profile_user(bot)
        except AttributeError as error:
            unreadable = error
        check(unreadable is found, f"an answer discord.py can't read keeps the user found before ({unreadable!r})")

        clock[0] += D.PROFILE_TTL + 1
        started = asyncio.Event()

        async def never_ends(user_id):
            started.set()
            await asyncio.Event().wait()

        before = dict(D._cache)
        view = asyncio.create_task(D._profile_user(SimpleNamespace(fetch_user=never_ends)))
        await started.wait()
        view.cancel()
        await asyncio.gather(view, return_exceptions=True)
        check(
            view.cancelled() and D._cache == before,
            f"a visitor who leaves during the fetch doesn't count as a failed one ({D._cache}, before {before})",
        )

    check(D.FAILURE_TTL == 60 and D.PROFILE_TTL == 3600, "the failure wait is a minute and the profile is kept an hour")
    await the_card()
    print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
