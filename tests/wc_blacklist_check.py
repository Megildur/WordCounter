"""Bans, on the real tables: a ban and the lifting of one take effect whatever happens to the database's answer, and what /owner blacklist says about them is what happened.

Each case calls the command as Discord does and presses the button it was answered with. Runs the real code on SQLite. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_blacklist_check.py
"""

import asyncio
import contextlib
import os
import sys
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from wc_owner_data_check import ADMIN, ALICE, BOB, FAILS, G, HOME, O, Press, S, check, fill, make_bot, watched  # noqa: E402
from wc_sqlite_db import Block, SqliteSession, make_db  # noqa: E402
from cogs.utils import blacklist, mysql  # noqa: E402

BAN_WRITES = ("INSERT INTO blacklist", "DELETE FROM blacklist")


@contextlib.contextmanager
def losing_the_answer(*, saved):
    """The connection drops while a ban is written or lifted: after the database `saved` it, so only its answer is lost, or before."""
    execute, commit, leave = SqliteSession.execute, SqliteSession.commit, Block.__aexit__

    async def noting(self, sql, args=()):
        if " ".join(sql.split()).startswith(BAN_WRITES):
            self.ban_written = True
        return await execute(self, sql, args)

    def lose(session):
        if saved:
            session.conn.commit()
        else:
            session.conn.rollback()
        session.ban_written = False
        raise mysql.LostCommit(2013, "Lost connection")

    async def committing(self):
        if getattr(self, "ban_written", False):
            lose(self)
        await commit(self)

    async def leaving(self, kind, error, trace):
        session = self.owner.db
        try:
            if kind is None and getattr(session, "ban_written", False):
                lose(session)
        finally:
            await leave(self, kind, error, trace)

    with (
        patch.object(SqliteSession, "execute", noting),
        patch.object(SqliteSession, "commit", committing),
        patch.object(Block, "__aexit__", leaving),
    ):
        yield


async def ban(bot, kind, target_id, *, press_it=True):
    """/owner blacklist Add, and its button when it offers one. Returns what the command answered and the press on its button, or None when there was no button to press."""
    asked = Press()
    await O.OwnerCog.blacklist.callback(O.OwnerCog(bot), asked, "Add", kind, str(target_id), "spam")
    panel = asked.shown[-1]
    if not isinstance(panel, O.DataConfirmView) or not press_it:
        return asked, None
    pressed = Press()
    await panel.confirmed(pressed)
    return asked, pressed


async def lift(bot, target_id):
    asked = Press()
    await O.OwnerCog.blacklist.callback(O.OwnerCog(bot), asked, "Remove", None, str(target_id), None)
    return asked


def banned(conn, target_id):
    return conn.execute("SELECT COUNT(*) FROM blacklist WHERE target_id = ?", (target_id,)).fetchone()[0] == 1


def rows_of(conn, user_id):
    return sum(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (user_id,)).fetchone()[0]
        for table in ("server", "daily_counts", "web_sessions")
    )


async def log_in(db, user_id):
    """Signs someone in on the website and reads the session once, so it is kept in memory too."""
    await db.create_web_session(f"token{user_id}", user_id, 3600)
    await db.web_session_user(f"token{user_id}")


async def a_ban_whose_answer_is_lost():
    """A ban the database saved without its answer arriving is in force, and one it didn't save changes nothing."""
    db, conn = make_db()
    fill(conn)
    await log_in(db, ALICE)
    bot = make_bot(db, users={ALICE})
    with losing_the_answer(saved=True):
        _, pressed = await ban(bot, "User", ALICE)
    check(banned(conn, ALICE) and ALICE in bot.blacklisted, "a saved ban whose answer was lost is in force")
    check(rows_of(conn, ALICE) == 0, "with their data deleted")
    check(await db.web_session_user(f"token{ALICE}") is None, "and their login ended")
    check(pressed.text.startswith("### Blacklisted"), f"which is what it says ({pressed.text})")

    db, conn = make_db()
    fill(conn)
    before = rows_of(conn, ALICE)
    bot = make_bot(db, users={ALICE})
    with losing_the_answer(saved=False):
        _, pressed = await ban(bot, "User", ALICE)
    check(not banned(conn, ALICE) and ALICE not in bot.blacklisted, "a ban that wasn't saved isn't in force")
    check(rows_of(conn, ALICE) == before, "and their data is still there")
    check(
        "Not blacklisted" in pressed.text and "Nothing was deleted" in pressed.text,
        f"which is what it says ({pressed.text})",
    )


async def lifting_whose_answer_is_lost():
    """A lifted ban whose answer was lost is lifted in memory as well, also when the command is run again after it."""
    db, conn = make_db()
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot = make_bot(db, users={ALICE})
    bot.blacklisted.add(ALICE)
    with losing_the_answer(saved=True):
        answered = await lift(bot, ALICE)
    check(
        not banned(conn, ALICE) and ALICE not in bot.blacklisted and "Ban lifted" in answered.text,
        f"a ban deleted without an answer is lifted ({answered.text})",
    )

    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot.blacklisted.add(ALICE)
    with losing_the_answer(saved=False), contextlib.suppress(mysql.LostCommit):
        await lift(bot, ALICE)
    check(banned(conn, ALICE) and ALICE in bot.blacklisted, "one that is still saved stays in force")

    conn.execute("DELETE FROM blacklist")
    conn.commit()
    answered = await lift(bot, ALICE)
    check(
        ALICE not in bot.blacklisted and "Ban lifted" in answered.text,
        f"a ban that only memory still has is lifted ({answered.text})",
    )
    answered = await lift(bot, ALICE)
    check("Not blacklisted" in answered.text, f"and then there is none ({answered.text})")


async def banning_again():
    """Someone banned already gets the ban in force if memory missed it, and is told about data that is left."""
    db, conn = make_db()
    fill(conn)
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot = make_bot(db, users={ALICE})
    asked, pressed = await ban(bot, "User", ALICE)
    check(pressed is None and "Already blacklisted" in asked.text, f"a second ban asks nothing ({asked.text})")
    check(ALICE in bot.blacklisted, "and a ban memory missed is in force from then on")
    check(
        "still stores data" in asked.text and "/owner delete_data" in asked.text,
        f"data that is left is named, with how to delete it ({asked.text})",
    )
    await S.delete(bot, ALICE, "user")
    asked, _ = await ban(bot, "User", ALICE)
    check("still stores data" not in asked.text, f"with nothing left it isn't ({asked.text})")
    conn.execute("INSERT INTO count_ignored_users (guild_id, user_id) VALUES (?, ?)", (G, ALICE))
    conn.commit()
    asked, _ = await ban(bot, "User", ALICE)
    check("still stores data" not in asked.text, f"nor when only what a deletion keeps is left ({asked.text})")


async def a_deletion_that_breaks_off():
    """When the delete fails partway, the card says what is gone, that the rest may be left, and that the ban stands. The login ends with the ban itself."""

    def breaking(text):
        if text.startswith("DELETE FROM `server`"):
            raise OSError("gone")

    for as_ban in (True, False):
        db, conn = make_db()
        fill(conn)
        await log_in(db, ALICE)
        bot = make_bot(db, users={ALICE})
        with watched(db, breaking):
            if as_ban:
                _, pressed = await ban(bot, "User", ALICE)
            else:
                asked = Press()
                await O.OwnerCog.delete_data.callback(O.OwnerCog(bot), asked, "User", str(ALICE))
                pressed = Press()
                await asked.shown[-1].confirmed(pressed)
        what = "a ban" if as_ban else "a deletion"
        check(
            "Deleted 2 rows from 1 table" in pressed.text and "Not finished" in pressed.text,
            f"{what} that breaks off says what is gone and that it isn't all ({pressed.text})",
        )
        check("Run `/owner delete_data`" in pressed.text, "and how to delete the rest")
        if as_ban:
            check("can't use WordCounter any more" in pressed.text, "with the ban in force")
            check(banned(conn, ALICE) and ALICE in bot.blacklisted, "as it is")
        else:
            check("Deletion not finished" in pressed.text, "under a title that says so")

    db, conn = make_db()
    fill(conn)
    await log_in(db, ALICE)
    await log_in(db, BOB)
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    left = [user for (user,) in conn.execute("SELECT user_id FROM web_sessions")]
    check(left == [BOB], f"the ban itself deletes their logins, and nobody else's ({left})")

    def at_once(text):
        if text.startswith("SELECT COUNT(*)"):
            raise OSError("gone")

    bot = make_bot(db, users={BOB})
    asked, _ = await ban(bot, "User", BOB, press_it=False)
    with watched(db, at_once):
        pressed = Press()
        await asked.shown[-1].confirmed(pressed)
    check(
        "No row is known to be deleted" in pressed.text and "Not finished" in pressed.text,
        f"one that fails before it deleted anything doesn't say there was nothing ({pressed.text})",
    )


async def two_at_once():
    """Reading a ban while it is being lifted can't put it back in memory."""
    db, conn = make_db()
    await db.add_to_blacklist(ALICE, "user", None, ADMIN)
    bot = make_bot(db)
    bot.blacklisted.add(ALICE)
    read, go_on = asyncio.Event(), asyncio.Event()
    real = db.blacklist_entry

    async def slow(target_id):
        entry = await real(target_id)
        read.set()
        await go_on.wait()
        return entry

    with patch.object(db, "blacklist_entry", slow):
        reading = asyncio.create_task(blacklist.entry(bot, ALICE))
        await asyncio.wait_for(read.wait(), 5)
        lifting = asyncio.create_task(blacklist.remove(bot, ALICE))
        for _ in range(5):
            await asyncio.sleep(0)
        go_on.set()
        await asyncio.wait_for(asyncio.gather(reading, lifting), 5)
    check(not banned(conn, ALICE) and ALICE not in bot.blacklisted, "a ban read while it is lifted stays lifted")


async def bans_that_lock_out():
    """An owner, the administrator who asks and a server with the owner commands can't be banned, and neither can someone while Discord can't say who the owners are."""

    async def never(user):
        await asyncio.sleep(3600)

    for name, kind, target_id, is_owner, says in (
        ("an owner", "User", ALICE, AsyncMock(return_value=True), "an owner of WordCounter"),
        ("yourself", "User", ADMIN, AsyncMock(return_value=False), "your own ID"),
        ("a server with /owner", "Server", HOME, AsyncMock(return_value=False), "ALLOWED_GUILDS"),
        ("someone while the look-up fails", "User", ALICE, AsyncMock(side_effect=TimeoutError()), "Try again"),
        ("someone while the look-up hangs", "User", ALICE, never, "Try again"),
    ):
        db, conn = make_db()
        bot = make_bot(db, users={ALICE, ADMIN})
        bot.is_owner = is_owner
        with patch.object(O, "OWNER_LOOKUP_SECONDS", 0.05, create=True):
            asked, _ = await asyncio.wait_for(ban(bot, kind, target_id), 5)
        check(
            not banned(conn, target_id) and "Can't blacklist that" in asked.text and says in asked.text,
            f"banning {name} is refused ({asked.text.splitlines()[-1:]})",
        )


async def main() -> int:
    for case in (
        bans_that_lock_out,
        a_ban_whose_answer_is_lost,
        lifting_whose_answer_is_lost,
        banning_again,
        a_deletion_that_breaks_off,
        two_at_once,
    ):
        try:
            await case()
        except Exception as error:
            check(False, f"{case.__name__} raised {type(error).__name__}: {error}")
    print(f"\nFAILED: {len(FAILS)} checks" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
