"""The fake databases the other tests use, held against the driver itself: fake_mysql.py takes the same calls as asyncmy's own cursor, writes values into SQL as it does and refuses what it refuses, and asyncmy_wire.py cuts a query into the statements the server would run. Also that both files are the same in Botzilla and WordCounter, which share them. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_fake_mysql_check.py
"""

import asyncio
import datetime
import decimal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent / "helpers"
sys.path.insert(0, str(HERE))

from asyncmy import errors  # noqa: E402

import asyncmy_wire as W  # noqa: E402
from fake_mysql import FakePool, split_statements, translate  # noqa: E402

# The folder of the same files in the other bot, when its repo is beside this one.
TWIN = HERE.parents[2] / "botzilla" / "tests"

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


# What a cursor is called with: (the query, its arguments after it).
CALLS = (
    ("SELECT '100%%'", ((),)),
    ("SELECT '100%%'", (None,)),
    ("SELECT '100%%'", ()),
    ("SELECT '100%'", (None,)),
    ("SELECT '100%'", ((),)),
    ("SELECT '100% of it'", ((),)),
    ("SELECT %s", ((),)),
    ("SELECT 1", ((5,),)),
    ("SELECT %s, %s", ((5,),)),
    ("SELECT %s, '50%%'", ((5,),)),
    ("SELECT '%%s', %s", (("a",),)),
)

VALUES = (
    "plain",
    "it's",
    "a\\b",
    "ends with \\",
    "\\' both",
    "two\nlines\r\n",
    'a "quote"',
    "one;\ntwo; three",
    "100% %s %%",
    "RAND() or IF(a, b, c) FOR UPDATE",
    "",
    None,
    True,
    5,
    -7,
    2.5,
    b"\x00\xffraw'",
    decimal.Decimal("1.50"),
    datetime.date(2026, 1, 2),
    datetime.datetime(2026, 1, 2, 3, 4, 5),
    datetime.datetime(2026, 1, 2, 3, 4, 5, 600),
    (1, "a'b", None),
)


async def outcome(call):
    """What a call gave, or the kind of error it ended with."""
    try:
        return await call
    except Exception as error:
        return type(error)


async def same_calls():
    for sql, args in CALLS:

        async def driver():
            conn = W.make_connection()
            await conn.cursor().execute(sql, *args)
            return conn.wire.trips[-1]

        async def fake():
            cursor = FakePool().acquire().cursor()
            await cursor.execute(sql, *args)
            return await cursor.fetchone()

        sent, got = await outcome(driver()), await outcome(fake())
        shown = f"execute({', '.join(map(repr, (sql, *args)))})"
        if isinstance(sent, type):
            check(got is sent, f"{shown} raises {sent.__name__}, as the driver does ({got})")
        else:
            pool = FakePool()
            expected = pool.db.execute(translate(sent)).fetchone()
            check(got == expected, f"{shown} runs {sent!r}, as the driver does ({got})")


async def same_text():
    driver = W.make_connection().cursor()
    for value in VALUES:
        fake = FakePool().acquire().cursor()
        written = driver.mogrify("SELECT %s", (value,))
        check(fake.mogrify("SELECT %s", (value,)) == written, f"mogrify writes {value!r} as the driver does: {written}")
        if isinstance(value, tuple):
            continue
        await fake.execute(written)
        read = (await fake.fetchone())[0]
        kept = (
            str(value)
            if isinstance(value, datetime.date)
            else float(value)
            if isinstance(value, decimal.Decimal)
            else value
        )
        check(read == kept, f"and {value!r} is read back unchanged ({read!r})")
    named = ("SELECT %(a)s, '5%%'", {"a": "x'y"})
    check(
        FakePool().acquire().cursor().mogrify(*named) == driver.mogrify(*named),
        "mogrify takes named values as the driver does",
    )


async def several_statements():
    texts = [value for value in VALUES if isinstance(value, str)]
    driver = W.make_connection().cursor()
    query = ";\n".join(driver.mogrify("SELECT %s", (text,)) for text in texts)

    check(
        split_statements(query) == [driver.mogrify("SELECT %s", (text,)) for text in texts],
        "a query is cut only at the semicolons outside its strings",
    )
    check(
        split_statements("SELECT 'it''s; one'; SELECT 2;") == ["SELECT 'it''s; one'", "SELECT 2"], "'' is a quote too"
    )
    check(
        split_statements('SELECT "a;b"; SELECT `c;d`') == ['SELECT "a;b"', "SELECT `c;d`"],
        'text in "" and names in `` are kept whole',
    )

    fake = FakePool().acquire().cursor()
    await fake.execute(query)
    read = [(await fake.fetchone())[0]]
    while await fake.nextset():
        read.append((await fake.fetchone())[0])
    check(read == texts, f"the fake runs each statement and reads each text back ({len(read)} of {len(texts)})")

    asked = []

    def answer(sql):
        asked.append(sql)
        return [(len(asked),)]

    cursor = W.make_connection(answer).cursor()
    await cursor.execute(query)
    results = 1
    while await cursor.nextset():
        results += 1
    check(
        results == len(texts) and asked == split_statements(query),
        f"the wire cuts the query at the same places ({results} results of {len(texts)})",
    )


async def translations():
    pool = FakePool()
    cursor = pool.acquire().cursor()
    await cursor.execute(
        "CREATE TABLE notes (id INT PRIMARY KEY, body VARCHAR(50) NOT NULL DEFAULT 'it\\'s', hits INT)"
    )
    await cursor.execute("INSERT INTO notes (id, hits) VALUES (%s, %s)", (1, 3))
    await cursor.execute("SELECT body, IF(hits > 2, 'many', 'few') FROM notes")
    check(await cursor.fetchone() == ("it's", "many"), "a quote in a default and MySQL's IF() work")
    await cursor.execute("SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()")
    check(await cursor.fetchall() == [("notes", 0)], "the table list with row estimates works")

    conn = pool.acquire()
    await conn.commit()
    await conn.cursor().execute("UPDATE notes SET hits = 9")
    conn.close()
    await cursor.execute("SELECT hits FROM notes")
    check(await cursor.fetchone() == (3,), "close() drops what wasn't committed, as the server does")

    for error, sql in (
        (errors.ProgrammingError, "SELECT 1 FROM missing"),
        (errors.IntegrityError, "INSERT INTO notes (id) VALUES (1)"),
    ):
        check(await outcome(cursor.execute(sql)) is error, f"{sql} raises the driver's {error.__name__}")
    for value in ([1], {1}, frozenset({1}), bytearray(b"x")):
        check(
            await outcome(cursor.execute("SELECT %s", (value,))) is TypeError,
            f"a {type(value).__name__} value is refused, as the bots pass only tuples",
        )


def same_files():
    if not TWIN.is_dir():
        print(f"NOTE the other bot's repo isn't beside this one ({TWIN}), so the shared files weren't compared")
        return
    for name in ("fake_mysql.py", "asyncmy_wire.py"):
        check((HERE / name).read_bytes() == (TWIN / name).read_bytes(), f"{name} is the same file in both bots")


async def main():
    await same_calls()
    await same_text()
    await several_statements()
    await translations()


asyncio.run(main())
same_files()
print()
print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
