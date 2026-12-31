"""The server banner through the real code: its settings kept valid (`checked`) and saved and read back on SQLite (banner_store), the fingerprint, the picture (960 x 540, nothing written in the band Discord covers, long and emoji-only names), the Level 2 and permission gate, what an update sends and how it backs off (cogs/server_banner.py over a fake server), that one server's trouble doesn't keep the others from being updated, that the title modal checks Manage Server again, what it collects (members who left, bots and voice time when it isn't counted are left out, and the Members total counts people only), and that the dashboard's banner page can be saved with its script on and then shows a fresh preview. Run from the WordCounter repo root:
.venv\\Scripts\\python.exe tests\\wc_server_banner_check.py
"""

import asyncio
import contextlib
import io
import os
import pathlib
import re
import sys
import types
from html.parser import HTMLParser
from unittest import mock

import discord
from asyncmy import errors as mysql_errors
from PIL import Image, ImageDraw

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
from live_message import Message, controls, http_error as http_error_of, words  # noqa: E402
from wc_sqlite_db import make_db  # noqa: E402
from cogs import server_banner as SB  # noqa: E402
from cogs.utils import banner_store, cards, lookup  # noqa: E402
from cogs.utils import server_banner as B  # noqa: E402
from cogs.utils.banner_store import BannerRow  # noqa: E402
from cogs.utils.mysql import LostCommit  # noqa: E402
from cogs.utils.rules import GuildRules  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


@contextlib.contextmanager
def at(now):
    """Puts both clocks the banner reads at `now`: the computer's, which says when one was sent, and the one that the refresh and the waits run on."""
    with mock.patch.object(SB.time, "time", lambda: now), mock.patch.object(SB.resilience, "clock", lambda: now):
        yield


def due_at(cog, row, now):
    with at(now):
        return cog._due(row)


def settings_checks():
    odd = B.checked(
        B.BannerSettings(
            text_metric="emojis",
            timeframe="year",
            accent="purple",
            refresh_minutes=1,
            title="  Our\n  stats  " + "x" * 60,
        )
    )
    check(
        (odd.text_metric, odd.timeframe, odd.accent, odd.refresh_minutes) == ("messages", "7d", "orange", 15)
        and odd.title.startswith("Our stats x")
        and len(odd.title) == B.TITLE_MAX,
        "unknown choices go back to their defaults, the refresh to the nearest one, the title to one trimmed line",
    )
    snapped = {
        minutes: B.checked(B.BannerSettings(refresh_minutes=minutes)).refresh_minutes
        for minutes in (*B.REFRESH_CHOICES, -5, 45, 50, 100, 1000, 99999)
    }
    check(
        snapped == {**{m: m for m in B.REFRESH_CHOICES}, -5: 15, 45: 30, 50: 60, 100: 60, 1000: 720, 99999: 1440},
        f"a refresh that isn't one of the choices becomes the nearest, so the menus always show the one that is set ({snapped})",
    )
    check(min(B.REFRESH_CHOICES) >= 10, "a banner never updates more than every 10 minutes")
    hidden = B.checked(B.BannerSettings(title="\u202eOur\x00 \x07st\u200bats\x9f\ud83d")).title
    check(hidden == "Our stats", f"a title keeps no control characters, hidden ones or half pairs ({hidden!a})")
    check(
        B.checked(B.BannerSettings(title="x" * 39 + " yes")).title == "x" * 39,
        "and doesn't end in a space where it is cut",
    )
    usual = "Top members · Last 30 days"
    found = {
        title: (B.BannerSettings(title=title, timeframe="30d").heading(), B.title_note(title))
        for title in ("", "Our stats", "Jose\u0301", "🔥🔥", "日本語", "Our 🔥 stats")
    }
    check(
        [heading for heading, _ in found.values()] == [usual, "Our stats", "Jose\u0301", usual, usual, "Our 🔥 stats"],
        f"a title that the banner's font can't write at all gives way to the usual one, time frame included ({found})",
    )
    check(
        [bool(note) for _, note in found.values()] == [False, False, False, True, True, True],
        f"and whoever sets one is told what is left out ({found})",
    )
    check(
        B.BannerSettings().heading() == "Top members · Last 7 days" and not B.BannerSettings().enabled,
        "off by default, with a default title",
    )


def data(value="10 messages", face="a", accent="orange"):
    return B.BannerData("T", (B.Block("Messages", (B.Entry(1, "Ann", value, face),)),), (("Members", "3"),), accent)


def fingerprint_checks():
    check(data().fingerprint() == data().fingerprint(), "equal banners have equal fingerprints")
    check(
        len(
            {
                data().fingerprint(),
                data("11 messages").fingerprint(),
                data(face="b").fingerprint(),
                data(accent="cyan").fingerprint(),
            }
        )
        == 4,
        "a new number, a new avatar or a new colour changes the fingerprint",
    )


def render_checks():
    face = pathlib.Path("assets/profile/avatar.png").read_bytes()
    long = "W" * 80
    for count in range(4):
        blocks = tuple(
            B.Block(
                f"Block {k}", (B.Entry(1, long, "1,204 messages"), B.Entry(2, "🔥🔥", "3h 05m"), B.Entry(3, "Zoë", "9"))
            )
            for k in range(count)
        )
        png = B.render(
            B.BannerData(
                "A title " * 10,
                blocks,
                (("Members", "1,234"), ("Messages", "9,999,999"), ("Voice time", "999h 59m")),
                "gold",
            ),
            B.Faces({1: face, 2: b"junk"}),
        )
        image = Image.open(io.BytesIO(png)).convert("RGB")
        backdrop = cards.scaled(f"server_banner_{count}.png").convert("RGB")
        clear = (0, 0, B.WIDTH, B.CLEAR * cards.SCALE)
        check(
            image.size == (B.WIDTH, B.HEIGHT)
            and backdrop.size == image.size
            and image.crop(clear).tobytes() == backdrop.crop(clear).tobytes(),
            f"{count} panels: 960 x 540, nothing written in the top {B.CLEAR * cards.SCALE} rows Discord covers, long and emoji-only names drawn",
        )
    wide = {}
    for text in ("M", "WWW", "Our stats", "W" * 30):
        room = round(cards.font(True, 30).getlength(text)) if len(text) < 30 else 200
        canvas = Image.new("RGB", (900, 120))
        B._write(ImageDraw.Draw(canvas), (450, 40), text, 30, room, cards.WHITE, anchor="ma")
        left, _, right, _ = Image.eval(canvas.convert("L"), lambda level: 255 if level else 0).getbbox()
        wide[text] = (right - left, room)
    check(
        all(drawn <= room for drawn, room in wide.values()),
        f"a text that only just fits keeps its outline inside the room it has too ({wide})",
    )
    check(
        B.panels(1) == [B.SOLO] and len(B.panels(3)) == 3 and B.panels(3)[-1][1] < 240,
        "the panels sit where the art tool draws them",
    )


class Guild:
    def __init__(self, features=("BANNER",), manage=True):
        self.id = 77
        self.features = list(features)
        self.me = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(manage_guild=manage))
        self.edits = []
        self.fail = None
        self.unavailable = False

    async def edit(self, **kwargs):
        if self.fail:
            raise self.fail
        self.edits.append(kwargs)


class Db:
    def __init__(self):
        self.paused, self.uploads = [], []
        self.tracking = True
        # The rows of the servers whose banner is on.
        self.on = []

    async def has_tracking_enabled(self, guild_id):
        return self.tracking

    async def enabled_banners(self):
        return list(self.on)

    async def banner(self, guild_id):
        return next((row for row in self.on if row.guild_id == guild_id), BannerRow(guild_id))

    async def note_banner_paused(self, guild_id, reason):
        self.paused.append(reason)

    async def note_banner_upload(self, guild_id, fingerprint, at):
        self.uploads.append(fingerprint)


def http_error(status):
    return discord.HTTPException(types.SimpleNamespace(status=status, reason="x"), "refused")


async def send(cog, guild, row):
    """One update of a server whose saved banner is `row`."""
    cog.bot.db.on = [row]
    await cog.update(guild, row)


async def one_pass(cog, guild, row, now):
    """The loop's own pass at `now` over a server whose saved banner is `row`, and the error it left for `keep_running` to count, or None."""
    cog.bot.db.on, cog.bot.get_guild = [row], lambda _id: guild
    with at(now):
        try:
            await SB.ServerBanner.updates.coro.__wrapped__(cog)
        except Exception as error:
            return error
    return None


async def update_checks():
    bot = types.SimpleNamespace(db=Db(), blacklisted=set())
    cog = SB.ServerBanner(bot)
    on = B.BannerSettings(enabled=True)

    async def fixed(guild, settings):
        return data(), B.Faces({1: b"face"})

    cog.collect = fixed
    guild = Guild()
    await send(cog, guild, BannerRow(77, on))
    check(
        len(guild.edits) == 1
        and guild.edits[0]["banner"][:4] == b"\x89PNG"
        and bot.db.uploads == [data().fingerprint()],
        "an update sends a PNG and records its fingerprint",
    )
    await send(cog, guild, BannerRow(77, on, fingerprint=data().fingerprint()))
    check(len(guild.edits) == 1, "an unchanged banner isn't sent again")
    await send(cog, guild, BannerRow(77, on, fingerprint=data().fingerprint(), paused=B.PAUSED_PERMISSION))
    check(len(guild.edits) == 2, "a banner coming back from a pause is sent even when unchanged")
    low = Guild(features=())
    await send(cog, low, BannerRow(77, on))
    check(
        low.edits == [] and bot.db.paused[-1] == B.PAUSED_FEATURE,
        "below Level 2 nothing is sent and the banner is paused",
    )
    bot.db.paused.clear()
    await send(cog, low, BannerRow(77, on, paused=B.PAUSED_FEATURE))
    check(bot.db.paused == [], "an already paused banner isn't written again")
    no_perm = Guild(manage=False)
    await send(cog, no_perm, BannerRow(77, on))
    check(
        no_perm.edits == [] and bot.db.paused[-1] == B.PAUSED_PERMISSION,
        "without Manage Server nothing is sent and the banner is paused",
    )
    refused = Guild()
    refused.fail = discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "no")
    bot.db.paused.clear()
    with at(1000.0):
        await send(cog, refused, BannerRow(77, on))
        check(bot.db.paused == [B.PAUSED_PERMISSION], "a 403 pauses the banner like a lost permission")
        await send(cog, refused, BannerRow(77, on, paused=B.PAUSED_PERMISSION))
        check(
            bot.db.paused == [B.PAUSED_PERMISSION]
            and cog._backoff.waits.get(77, (0, 0))[0] == 1000.0 + 2 * SB.FIRST_BACKOFF,
            f"and while the cache still says the permission is there it is noted once and waits longer each time ({bot.db.paused}, {cog._backoff.waits})",
        )
        cog._backoff.clear(77)
        for asked, label in ((None, "a 429 waits RATE_LIMITED_WAIT"), (7200.0, "or longer when Discord asks for it")):
            refused.fail = http_error(429)
            if asked:
                refused.fail.response.headers = {"Retry-After": str(asked)}
            await send(cog, refused, BannerRow(77, on))
            check(cog._backoff.waits[77][0] == 1000.0 + (asked or SB.RATE_LIMITED_WAIT), label)
            cog._backoff.clear(77)
        refused.fail = discord.HTTPException(
            types.SimpleNamespace(status=400, reason="Bad Request"), {"code": 50035, "message": "Invalid Form Body"}
        )
        with mock.patch.object(SB.log, "warning") as logged:
            await send(cog, refused, BannerRow(77, on))
        line = logged.call_args.args[0] % logged.call_args.args[1:]
        check(
            "50035" in line and "Invalid Form Body" in line,
            f"a banner Discord doesn't take says why in the log ({line})",
        )
        cog._backoff.clear(77)
    now, waits, row = 1000.0, [], BannerRow(77, on)
    refused.fail = http_error(503)
    for _ in range(8):
        cog._tried.clear()
        await one_pass(cog, refused, row, now)
        waits.append(cog._backoff.waits[77][0] - now)
        now += waits[-1]
    first = SB.FIRST_BACKOFF
    check(
        waits[:3] == [first, 2 * first, 4 * first] and waits[-1] == SB.MAX_BACKOFF,
        f"a 5xx waits FIRST_BACKOFF, then twice as long each time, and never longer than MAX_BACKOFF ({waits})",
    )
    with mock.patch.object(SB.resilience, "clock", lambda: now - 1):
        for wall in (0.0, 4e9):
            with mock.patch.object(SB.time, "time", lambda wall=wall: wall):
                still = not cog._due(row)
            check(still, f"setting the computer's clock to {wall:.0f} doesn't end the wait")
    refused.fail = None
    await one_pass(cog, refused, row, now)
    check(77 not in cog._backoff.waits, "a banner that goes up again ends the backoff")
    # Through `update` itself, so the time it notes for the refresh is there too: a refused banner is due when its wait is over, whatever its refresh time.
    for minutes in (min(B.REFRESH_CHOICES), 30, max(B.REFRESH_CHOICES)):
        row = BannerRow(77, B.BannerSettings(enabled=True, refresh_minutes=minutes))
        for label, error, waits in (
            ("a 5xx", http_error(502), (SB.FIRST_BACKOFF, 2 * SB.FIRST_BACKOFF, 4 * SB.FIRST_BACKOFF)),
            ("a lost connection", ConnectionResetError("gone"), (SB.FIRST_BACKOFF, 2 * SB.FIRST_BACKOFF)),
            ("a 429", http_error(429), (SB.RATE_LIMITED_WAIT,)),
        ):
            cog._tried.clear()
            cog._backoff.clear(77)
            refused.fail = error
            now, due = 10_000.0, []
            for wait in waits:
                around = []
                await one_pass(cog, refused, row, now)
                for later in (now + wait - 1, now + wait):
                    with at(later):
                        around.append(cog._due(row))
                due.append(tuple(around))
                now += wait
            check(
                due == [(False, True)] * len(waits),
                f"after {label} a banner refreshed every {minutes} minutes is tried again when its wait is over ({due})",
            )
            refused.fail = None
            await one_pass(cog, refused, row, now)
            around = []
            for later in (now + minutes * 60 - 1, now + minutes * 60):
                with at(later):
                    around.append(cog._due(row))
            check(around == [False, True], f"and once it went up, at its refresh time ({around})")
    row = BannerRow(77, B.BannerSettings(enabled=True, refresh_minutes=30))
    cog._backoff.clear(77)
    cog._tried[77] = 1000.0
    check(
        not due_at(cog, row, 1000.0 + 29 * 60) and due_at(cog, row, 1000.0 + 30 * 60),
        "a banner is due once its refresh time has passed",
    )
    cog.refresh_soon(77)
    check(due_at(cog, row, 1001.0), "a settings change makes it due at once")
    cog._faces[(5, "k")] = b"x"
    cog._tried[77] = 1000.0
    await cog.forget_target(5, "user")
    check(
        (5, "k") not in cog._faces and due_at(cog, row, 1001.0),
        "forgetting a user drops their avatars and has every banner looked at again",
    )


async def waiting_checks():
    """How soon a paused banner comes back, and what is kept in memory for servers that have no banner any more."""
    daily = B.BannerSettings(enabled=True, refresh_minutes=1440)

    async def fixed(guild, settings):
        return data(), B.Faces()

    back = {}
    for reason in (B.PAUSED_FEATURE, B.PAUSED_PERMISSION, B.PAUSED_TRACKING):
        guild, db = Guild(), Db()
        cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set()))
        cog.collect = fixed
        if reason == B.PAUSED_FEATURE:
            guild.features = []
        guild.me.guild_permissions.manage_guild = reason != B.PAUSED_PERMISSION
        db.tracking = reason != B.PAUSED_TRACKING
        paused = BannerRow(77, daily, fingerprint=data().fingerprint(), paused=reason)
        await one_pass(cog, guild, paused, 1000.0)
        before = len(guild.edits)
        guild.features, db.tracking = ["BANNER"], True
        guild.me.guild_permissions.manage_guild = True
        await one_pass(cog, guild, paused, 1060.0)
        back[reason] = (before, len(guild.edits))
    check(
        back == dict.fromkeys(back, (0, 1)) and len(back) == 3,
        f"a paused banner updated once a day comes back a minute after what it lacked is there, not a day later ({back})",
    )

    guild, db = Guild(), Db()
    cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set()))
    cog.collect = fixed
    cog._tried.update({5: 900.0, 6: 900.0})
    cog._backoff.waits.update({5: (9000.0, 1), 6: (9000.0, 2)})
    cog._previews[5] = SB.Preview(0.0, daily, b"")
    await one_pass(cog, guild, BannerRow(77, daily), 1000.0)
    check(
        set(cog._tried) == {77} and not cog._backoff.waits and not cog._previews,
        f"nothing is kept for servers without a banner ({cog._tried}, {cog._backoff.waits})",
    )
    cog._backoff.waits[77] = (9000.0, 1)
    db.on, cog.bot.get_guild = [BannerRow(77, daily)], lambda _id: None
    with at(1060.0):
        await SB.ServerBanner.updates.coro.__wrapped__(cog)
    check(not cog._tried and not cog._backoff.waits, "or for ones WordCounter isn't in")

    halfhourly = BannerRow(77, B.BannerSettings(enabled=True, refresh_minutes=30))
    sent = []
    for minute, wall in ((0, 5_000_000.0), (29, 9_000_000.0), (30, 1_000.0)):
        with (
            mock.patch.object(SB.time, "time", lambda wall=wall: wall),
            mock.patch.object(SB.resilience, "clock", lambda minute=minute: 1000.0 + minute * 60),
        ):
            db.on, cog.bot.get_guild = [halfhourly], lambda _id: guild
            before = len(guild.edits)
            await SB.ServerBanner.updates.coro.__wrapped__(cog)
            sent.append(len(guild.edits) - before)
    check(
        sent == [1, 0, 1],
        f"the refresh time goes by the time that passed, whatever the computer's clock is set to ({sent})",
    )


async def updates_checks():
    """One pass over every enabled banner, as the loop runs it."""
    on = B.BannerSettings(enabled=True, refresh_minutes=1440)
    guilds = {number: Guild() for number in (1, 2, 3)}
    for number, guild in guilds.items():
        guild.id = number
    db = Db()
    db.on = [BannerRow(number, on) for number in guilds]
    bot = types.SimpleNamespace(db=db, blacklisted=set(), get_guild=guilds.get)
    cog = SB.ServerBanner(bot)
    trouble = {}

    async def fixed(guild, settings):
        if guild.id in trouble:
            raise trouble[guild.id]
        return data(), B.Faces()

    cog.collect = fixed
    # The loop's body without `keep_running`, which would hide what it raises.
    run_once = SB.ServerBanner.updates.coro.__wrapped__

    def edits():
        return [len(guild.edits) for guild in guilds.values()]

    own, guilds[1].me = guilds[1].me, None
    with at(1000.0):
        await run_once(cog)
    check(
        edits() == [0, 1, 1] and db.paused == [],
        f"a server whose own member isn't in the cache is passed over, not paused, and the others are updated ({edits()}, {db.paused})",
    )
    guilds[1].me = own
    with at(1060.0):
        await run_once(cog)
    check(edits() == [1, 1, 1], f"and it is updated on the next pass once it is back ({edits()})")

    cog._tried.clear()
    trouble[1] = AttributeError("a bug over one server")
    with at(2000.0), mock.patch.object(SB.log, "exception") as logged:
        await run_once(cog)
        check(
            edits() == [1, 2, 2] and logged.call_count == 1 and not cog._busy,
            f"an error over one server is logged and the others are still updated ({edits()}, {logged.call_count} logged)",
        )
    with at(2060.0), mock.patch.object(SB.log, "exception") as logged:
        await run_once(cog)
        check(logged.call_count == 0, "and it waits before it is tried again, so it isn't logged every minute")
    trouble.clear()
    with at(2000.0 + SB.FIRST_BACKOFF):
        await run_once(cog)
    check(edits() == [2, 2, 2], f"then it is updated after FIRST_BACKOFF, not at its refresh time ({edits()})")

    cog._tried.clear()
    trouble[2] = mysql_errors.OperationalError(2013, "Lost connection to MySQL server during query")
    raised = None
    with at(9000.0):
        try:
            await run_once(cog)
        except Exception as error:
            raised = error
    check(
        raised is trouble[2] and edits() == [3, 2, 2] and not cog._busy,
        f"a database that went away ends the pass, so the loop counts the outage ({raised!r}, {edits()})",
    )
    trouble.clear()
    with at(9000.0 + SB.FIRST_BACKOFF):
        await run_once(cog)
    check(edits() == [3, 3, 3], f"and the banners it missed go up once it is back ({edits()})")

    for label, outage in (("a 5xx", http_error(502)), ("a lost connection", ConnectionResetError("gone"))):
        cog, db.on = SB.ServerBanner(bot), [BannerRow(number, on) for number in guilds]
        cog.collect, before, raised = fixed, edits(), None
        for guild in guilds.values():
            guild.fail = outage
        with at(20_000.0), mock.patch.object(SB.log, "warning") as logged:
            try:
                await run_once(cog)
            except Exception as error:
                raised = error
        check(
            raised is outage and list(cog._backoff.waits) == [1] and not cog._busy and logged.call_count == 0,
            f"{label} from Discord ends the pass at the first server, for the loop to count and log once ({raised!r}, {cog._backoff.waits})",
        )
        for guild in guilds.values():
            guild.fail = None
        with at(20_060.0):
            await run_once(cog)
        check(
            edits() == [before[0], before[1] + 1, before[2] + 1], f"and the others go up on the next pass ({edits()})"
        )


async def race_checks():
    """What happens while a banner is being drawn: somebody changes its settings, or asks for their data to be deleted."""
    on = B.BannerSettings(enabled=True)
    for label, meanwhile in (
        ("turned off", B.BannerSettings()),
        ("given another title", B.BannerSettings(enabled=True, title="Other")),
    ):
        db, guild = Db(), Guild()
        cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set()))
        db.on = [BannerRow(77, on)]

        async def changed(_guild, _settings, db=db, cog=cog, meanwhile=meanwhile):
            db.on = [BannerRow(77, meanwhile)]
            cog.refresh_soon(77)
            return data(), B.Faces()

        cog.collect = changed
        await cog.update(guild, BannerRow(77, on))
        check(
            guild.edits == [] and db.uploads == [] and 77 not in cog._tried,
            f"a banner {label} while it was being drawn isn't sent as it was, and is looked at again on the next pass ({len(guild.edits)} sent)",
        )

    db, guild = Db(), Guild()
    cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set()))

    async def deleted(_guild, _settings):
        await cog.forget_target(1, "user")
        return data(), B.Faces()

    cog.collect = deleted
    await send(cog, guild, BannerRow(77, on))
    check(
        guild.edits == [] and 77 not in cog._tried,
        f"a banner drawn from before somebody's data was deleted isn't sent, and is drawn again on the next pass ({len(guild.edits)} sent)",
    )


async def face_checks():
    """Avatars: kept once they are there, asked for again when they aren't, and never kept for somebody whose data was deleted meanwhile."""
    bot = types.SimpleNamespace(db=Db(), blacklisted=set())
    cog = SB.ServerBanner(bot)
    person = types.SimpleNamespace(id=1, display_avatar=types.SimpleNamespace(key="a"))
    answers, asked, hold = [], [], asyncio.Event()

    async def cdn(member):
        asked.append(member.id)
        await hold.wait()
        return answers.pop(0) if answers else b"face"

    async def settled():
        for _ in range(20):
            await asyncio.sleep(0)

    with mock.patch.object(cards, "avatar", cdn):
        hold.set()
        answers.append(None)
        got = [await cog._face(person) for _ in range(3)]
        check(
            got == [None, b"face", b"face"] and len(asked) == 2,
            f"an avatar that didn't arrive is asked for again, and one that did is kept ({got}, {len(asked)} asked)",
        )
        cog._faces.clear()
        asked.clear()
        hold.clear()
        both = [asyncio.create_task(cog._face(person)) for _ in range(4)]
        await settled()
        hold.set()
        await asyncio.gather(*both)
        check(asked == [1], f"banners drawn at the same time fetch an avatar once ({asked})")
        for label, forget in (
            ("whose data was deleted", lambda: cog.forget_target(1, "user")),
            ("who was banned", lambda: asyncio.sleep(0, bot.blacklisted.add(1))),
        ):
            cog._faces.clear()
            hold.clear()
            going = asyncio.create_task(cog._face(person))
            await settled()
            await forget()
            hold.set()
            await going
            await settled()
            check(
                not cog._faces,
                f"the avatar of somebody {label} while it was on its way isn't kept ({list(cog._faces)})",
            )

    row, guild = BannerRow(77, B.BannerSettings(enabled=True)), Guild()
    db, faces = bot.db, B.Faces({1: None})

    async def drawn(_guild, _settings):
        return data(), faces

    cog.collect = drawn
    await send(cog, guild, row)
    without = db.uploads[-1]
    await send(cog, guild, BannerRow(77, row.settings, fingerprint=without))
    check(len(guild.edits) == 1, "a banner sent without an avatar isn't sent again while the avatar is still missing")
    faces = B.Faces({1: pathlib.Path("assets/profile/avatar.png").read_bytes()})
    await send(cog, guild, BannerRow(77, row.settings, fingerprint=without))
    check(
        len(guild.edits) == 2 and db.uploads[-1] == data().fingerprint() != without,
        f"and it is sent once the avatar is there, though no number changed ({len(guild.edits)} sent)",
    )
    faces = B.Faces({1: None})
    await send(cog, guild, BannerRow(77, row.settings, fingerprint=data().fingerprint()))
    check(len(guild.edits) == 2, "and an avatar that can't be had for once doesn't take the one that is up away")


async def unnoted_upload_checks():
    """A banner that goes up but can't be noted in the database is sent again, with a wait that grows as after any other error."""
    guild, db = Guild(), Db()
    db.on = [BannerRow(77, B.BannerSettings(enabled=True, refresh_minutes=1440))]
    db.note_banner_upload = mock.AsyncMock(side_effect=ValueError("refused"))
    cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set(), get_guild=lambda _id: guild))

    async def fixed(_guild, _settings):
        return data(), B.Faces()

    cog.collect = fixed
    run_once = SB.ServerBanner.updates.coro.__wrapped__
    sent = []
    with mock.patch.object(SB.log, "exception"):
        for minute in range(180):
            before = len(guild.edits)
            with at(1_000_000.0 + minute * 60):
                await run_once(cog)
            if len(guild.edits) > before:
                sent.append(minute)
    check(
        sent == [0, 5, 15, 35, 75, 135],
        f"a banner that can't be noted is sent again after a wait that doubles up to an hour (at minutes {sent})",
    )


async def preview_checks():
    """Previews are drawn once for everyone who asks together, a few at a time, and kept for a moment."""
    cog = SB.ServerBanner(types.SimpleNamespace(db=Db(), blacklisted=set()))
    drawn, going, most, hold = [], 0, 0, asyncio.Event()

    async def slow(guild, settings):
        nonlocal going, most
        drawn.append(guild.id)
        going += 1
        most = max(most, going)
        try:
            await hold.wait()
            if guild.id == 13:
                raise ValueError("nothing to draw")
            return data(), B.Faces()
        finally:
            going -= 1

    async def settled():
        for _ in range(20):
            await asyncio.sleep(0)

    def server(number):
        guild = Guild()
        guild.id = number
        return guild

    cog.collect = slow
    guild, plain = server(77), B.BannerSettings()
    with at(1000.0):
        asked = [asyncio.create_task(cog.picture(guild, plain)) for _ in range(10)]
        await settled()
        # The one who asked first closes the page.
        asked[0].cancel()
        await settled()
        hold.set()
        got = await asyncio.gather(*asked, return_exceptions=True)
        check(
            drawn == [77] and isinstance(got[0], asyncio.CancelledError) and len({bytes(png) for png in got[1:]}) == 1,
            f"ten requests for one preview draw it once, also when the first one goes away ({drawn})",
        )
    drawn.clear()
    with at(1000.0 + SB.PREVIEW_SECONDS - 1):
        await cog.picture(guild, plain)
        check(drawn == [], "a preview is shown again for a moment without being drawn again")
        await cog.picture(guild, B.BannerSettings(title="Other"))
        check(drawn == [77], "but not after a setting changed")
        cog.refresh_soon(77)
        await cog.picture(guild, B.BannerSettings(title="Other"))
        check(len(drawn) == 2, "nor after the server's counts were reset")
        await cog.forget_target(5, "user")
        await cog.picture(guild, B.BannerSettings(title="Other"))
        check(len(drawn) == 3, "nor after somebody's data was deleted")
    with at(1000.0 + 3 * SB.PREVIEW_SECONDS):
        await cog.picture(guild, B.BannerSettings(title="Other"))
        check(len(drawn) == 4, "nor once that moment is over")

    drawn.clear()
    hold.clear()
    with at(2000.0):
        early = asyncio.create_task(cog.picture(guild, plain))
        await settled()
        await cog.forget_target(5, "user")
        late = asyncio.create_task(cog.picture(guild, plain))
        await settled()
        hold.set()
        await asyncio.gather(early, late)
        await cog.picture(guild, plain)
        check(
            len(drawn) == 2, f"a preview that began before a deletion isn't given to anyone who asks after it ({drawn})"
        )

    drawn.clear()
    hold.clear()
    most = 0
    with at(3000.0):
        asked = [asyncio.create_task(cog.picture(server(number), plain)) for number in range(10, 18)]
        await settled()
        waiting = len(drawn)
        hold.set()
        got = await asyncio.gather(*asked, return_exceptions=True)
        failed = [number for number, answer in zip(range(10, 18), got) if isinstance(answer, ValueError)]
        check(
            waiting == most == SB.PREVIEWS_AT_ONCE and len(drawn) == 8 and failed == [13],
            f"previews of eight servers are drawn {SB.PREVIEWS_AT_ONCE} at a time, and one that fails fails alone ({waiting}, {most}, {failed})",
        )
        with contextlib.suppress(ValueError):
            await cog.picture(server(13), plain)
        check(len(drawn) == 9, "a preview that failed is tried again the next time")
    with at(9000.0):
        await cog.picture(guild, plain)
        check(len(cog._previews) == 1, f"old previews don't stay in memory ({len(cog._previews)})")


async def title_modal_checks():
    """The title modal can be sent long after the panel opened it, so it asks again whether the person may manage the server now."""

    def person(manage=True, timed_out=False):
        return types.SimpleNamespace(
            id=5,
            guild_permissions=types.SimpleNamespace(manage_guild=manage),
            is_timed_out=lambda: timed_out,
        )

    answers = {}
    for label, user, guild in (
        ("a manager", person(), Guild()),
        ("someone who lost Manage Server", person(manage=False), Guild()),
        ("a manager in timeout", person(timed_out=True), Guild()),
    ):
        db, _ = make_db()
        before = await db.save_banner_settings(77, B.BannerSettings(enabled=True, title="Before"))
        cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set(), get_guild=lambda _id, guild=guild: guild))
        cog._tried[77] = 1000.0
        panel = SB.BannerPanel(cog, guild, 5, before, None)
        modal = SB.TitleModal(panel)
        modal.text._value = "After"
        interaction = mock.MagicMock(guild=guild, user=user, guild_id=77, extras={})
        interaction.response = mock.AsyncMock()
        interaction.response.is_done = mock.Mock(return_value=False)
        interaction.edit_original_response = mock.AsyncMock()
        interaction.created_at = discord.utils.utcnow()
        if await modal.interaction_check(interaction):
            await modal.on_submit(interaction)
        told = interaction.response.send_message.await_args
        answers[label] = (
            (await db.banner(77)).settings.title,
            panel.settings.title,
            77 in cog._tried,
            told is not None and told.kwargs.get("ephemeral") is True,
        )
    check(
        answers
        == {
            "a manager": ("After", "After", False, False),
            "someone who lost Manage Server": ("Before", "Before", True, True),
            "a manager in timeout": ("Before", "Before", True, True),
        },
        f"the title modal saves only for someone who can manage the server when it is sent, and tells the others why ({answers})",
    )

    told = {}
    for label, error in (("lost", LostCommit(2013, "lost")), ("refused", mysql_errors.OperationalError(1213, "x"))):
        db, _ = make_db()
        db.save_banner_settings = mock.AsyncMock(side_effect=error)
        panel = SB.BannerPanel(
            SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set())), Guild(), 5, B.BannerSettings(), None
        )
        interaction = mock.MagicMock(extras={})
        interaction.response = mock.AsyncMock()
        interaction.response.is_done = mock.Mock(return_value=False)
        interaction.edit_original_response = mock.AsyncMock()
        interaction.created_at = discord.utils.utcnow()
        with mock.patch.object(SB.log, "warning"):
            await panel.save(interaction, "The banner is on.", enabled=True)
        told[label] = panel.banner
    check(
        "may or may not have been saved" in told["lost"] and "couldn't be saved" in told["refused"],
        f"a save whose answer was lost isn't called failed, and a refused one is ({told})",
    )


async def collect_checks():
    rules = GuildRules(track_voice=False)
    db = types.SimpleNamespace(get_rules=mock.AsyncMock(return_value=types.SimpleNamespace(settings=rules)))
    bot = types.SimpleNamespace(db=db, blacklisted=set())
    cog = SB.ServerBanner(bot)

    def member(uid, bot_=False):
        return types.SimpleNamespace(
            id=uid, bot=bot_, display_name=f"M{uid}", display_avatar=types.SimpleNamespace(key=f"k{uid}")
        )

    present = {1: member(1), 2: member(2), 9: member(9, True), 4: member(4), 5: member(5), 6: member(6), 7: member(7)}
    present[7].roles = [types.SimpleNamespace(id=70)]
    rules = GuildRules(track_voice=False, ignored_users=frozenset({6}), ignored_roles=frozenset({70}))
    db.get_rules.return_value = types.SimpleNamespace(settings=rules)
    bot.blacklisted.add(5)
    # Seven members, one of them a bot, and Discord's count agrees.
    guild = types.SimpleNamespace(
        id=77,
        member_count=7,
        members=list(present.values()),
        get_member=present.get,
        channels=[],
        default_role=types.SimpleNamespace(id=77),
    )
    asked = []

    async def fake_together(db_, queries):
        asked.extend((query.metric, query.view, query.timeframe) for query in queries)
        rows = [(3, 900), (9, 800), (6, 700), (7, 600), (1, 500), (5, 450), (2, 400), (4, 300)]
        return [lookup.Result(query, lookup.Window("all"), total=12345, rows=rows) for query in queries]

    async def no_face(user):
        return None

    with (
        mock.patch.object(lookup, "together", fake_together),
        mock.patch.object(cards, "avatar", no_face),
    ):
        found, faces = await cog.collect(guild, B.BannerSettings(timeframe="30d"))
        names = [entry.name for entry in found.blocks[0].entries]
        check(
            names == ["M1", "M2", "M4"],
            "members who left, bots, ignored members and roles and banned users are left out, three at most",
        )
        check(
            [b.heading for b in found.blocks] == ["Messages", "Overall"],
            "no voice panel while the server doesn't count voice time",
        )
        check(
            found.counters == (("Members", "6"), ("Messages", "12,345")),
            "the totals: members (bots left out) and messages, no voice time",
        )
        check(
            all(tf == "30d" for _, _, tf in asked) and set(faces.by_user) == {1, 2, 4},
            "every lookup uses the banner's time frame",
        )
        rules = GuildRules(track_voice=True)
        db.get_rules.return_value = types.SimpleNamespace(settings=rules)
        found, _ = await cog.collect(guild, B.BannerSettings(show_text=False, show_overall=False))
        check(
            [b.heading for b in found.blocks] == ["Voice time"]
            and found.blocks[0].entries[0].value == "11m"
            and found.counters[-1] == ("Voice time", "3h 25m"),
            "with voice time counted it gets a panel and a total, as durations",
        )


def counted_server(open_channels=(11, 12), closed_channels=(21, 22)):
    """A server of three members on a real database, with 7 days of counts in channels everyone sees (11, and voice 12) and in staff channels (21, and voice 22)."""
    db, conn = make_db()
    guild = types.SimpleNamespace(id=77, member_count=3)
    guild.default_role = types.SimpleNamespace(id=77, guild=guild)
    guild.channels = [
        types.SimpleNamespace(
            id=number, guild=guild, permissions_for=lambda _who, sees=sees: discord.Permissions(view_channel=sees)
        )
        for numbers, sees in ((open_channels, True), (closed_channels, False))
        for number in numbers
    ]
    people_here = {
        number: types.SimpleNamespace(
            id=number, bot=False, display_name=f"M{number}", display_avatar=types.SimpleNamespace(key=f"k{number}")
        )
        for number in (1, 2, 3)
    }
    guild.members, guild.get_member = list(people_here.values()), people_here.get
    day = lookup.window("7d", 0).high
    for user, channel, metric, count in (
        (1, 11, "messages", 10),
        (2, 11, "messages", 20),
        (3, 21, "messages", 5000),
        (1, 21, "messages", 700),
        (1, 12, "voice", 3600),
        (3, 22, "voice", 360000),
    ):
        conn.execute(
            "INSERT INTO daily_counts (guild_id, user_id, channel_id, day, metric, count) VALUES (77, ?, ?, ?, ?, ?)",
            (user, channel, day, metric, count),
        )
    conn.commit()
    return db, conn, guild


def shown_by(found):
    """What a collected banner says: each panel's names with their values, and the totals."""
    return (
        {block.heading: [(entry.name, entry.value) for entry in block.entries] for block in found.blocks},
        dict(found.counters),
    )


async def public_checks():
    """Anyone can see a server's banner, so it counts only what happens where everyone can look, and only while the server counts it."""

    async def no_face(user):
        return None

    async def collected(guild, voice, settings=None):
        db.get_rules = mock.AsyncMock(
            return_value=types.SimpleNamespace(settings=GuildRules(track_messages=True, track_voice=voice))
        )
        cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set()))
        with mock.patch.object(cards, "avatar", no_face):
            return shown_by((await cog.collect(guild, settings or B.BannerSettings()))[0])

    db, _, guild = counted_server()
    found = await collected(guild, True)
    check(
        found
        == (
            {
                "Messages": [("M2", "20 messages"), ("M1", "10 messages")],
                "Voice time": [("M1", "1h 00m")],
                "Overall": [("M1", "70 points"), ("M2", "20 points")],
            },
            {"Members": "3", "Messages": "30", "Voice time": "1h 00m"},
        ),
        f"messages and voice time in channels that not everyone can see are on no panel and in no total ({found})",
    )
    found = await collected(guild, False)
    check(
        found
        == (
            {
                "Messages": [("M2", "20 messages"), ("M1", "10 messages")],
                "Overall": [("M2", "20 points"), ("M1", "10 points")],
            },
            {"Members": "3", "Messages": "30"},
        ),
        f"a server that stopped counting voice time has none in its overall points either ({found})",
    )
    trips = {}
    session = type(db.db_session)
    enter = session.__aenter__
    for label, voice, settings in (
        ("everything", True, B.BannerSettings()),
        ("words", True, B.BannerSettings(text_metric="words")),
        ("no voice time", False, B.BannerSettings()),
        ("only totals", True, B.BannerSettings(show_text=False, show_voice=False, show_overall=False)),
        (
            "only the title",
            True,
            B.BannerSettings(show_text=False, show_voice=False, show_overall=False, show_counters=False),
        ),
    ):
        opened = []

        async def counted(block):
            entered = await enter(block)
            run_many = entered.run_many

            async def noted(statements):
                opened.append([sql for sql, _ in statements])
                return await run_many(statements)

            entered.run_many = noted
            return entered

        with mock.patch.object(session, "__aenter__", counted):
            found = await collected(guild, voice, settings)
        trips[label] = [len(opened), sum(map(len, opened)), len({sql for sqls in opened for sql in sqls}), found[1]]
    check(
        all(count <= 1 for count, *_ in trips.values()) and trips["only the title"][0] == 0,
        f"all of a banner's numbers are read in one round trip, and none when it shows none ({trips})",
    )
    check(
        trips["only totals"][3] == {"Members": "3", "Messages": "30", "Voice time": "1h 00m"}
        and trips["words"][3] == {"Members": "3", "Words": "0", "Voice time": "1h 00m"}
        and trips["only totals"][1] == 2,
        f"totals without their panels are read as totals only ({trips})",
    )
    db, _, guild = counted_server(open_channels=(), closed_channels=(11, 12, 21, 22))
    found = await collected(guild, True)
    check(
        not any(found[0].values()) and found[1] == {"Members": "3", "Messages": "0", "Voice time": "0s"},
        f"a server where everyone sees no channel at all gets an empty banner, not the whole server's numbers ({found})",
    )

    guild, on = Guild(), B.BannerSettings(enabled=True)
    db = Db()
    db.tracking = False
    cog = SB.ServerBanner(types.SimpleNamespace(db=db, blacklisted=set()))
    cog.collect = mock.AsyncMock(return_value=(data(), B.Faces()))
    await send(cog, guild, BannerRow(77, on))
    check(
        guild.edits == [] and db.paused == [B.PAUSED_TRACKING] and cog.collect.await_count == 0,
        f"with the server's tracking off the banner is paused, and no old numbers are sent ({db.paused})",
    )
    await send(cog, guild, BannerRow(77, on, paused=B.PAUSED_TRACKING))
    check(db.paused == [B.PAUSED_TRACKING], "which is noted once")
    db.tracking = True
    await send(cog, guild, BannerRow(77, on, fingerprint=data().fingerprint(), paused=B.PAUSED_TRACKING))
    check(len(guild.edits) == 1, "and it goes up again once tracking is back on")
    said = B.status_text(guild, on, None, tracking=False)
    check(
        "tracking" in said and "On." not in said and B.status_text(guild, on, None).startswith("On."),
        f"the status says that tracking is off ({said})",
    )


async def store_checks():
    db, _ = make_db()
    check((await db.banner(5)) == BannerRow(5), "a server with no row has the defaults")
    saved = await db.save_banner_settings(
        5, B.BannerSettings(enabled=True, accent="nope", title="Hi 🎉", refresh_minutes=60)
    )
    await db.note_banner_upload(5, "f" * 64, 123.0)
    row = await db.banner(5)
    check(
        saved.accent == "orange" and row.settings == saved and row.fingerprint == "f" * 64 and row.uploaded_at == 123.0,
        "settings are saved checked and read back",
    )
    await db.save_banner_settings(5, row.settings)
    check(
        (await db.banner(5)).fingerprint is None,
        "saving the settings forgets the last fingerprint, so the next update sends",
    )
    await db.note_banner_paused(5, B.PAUSED_FEATURE)
    await db.save_banner_settings(6, B.BannerSettings())
    enabled = await db.enabled_banners()
    check(
        [r.guild_id for r in enabled] == [5] and enabled[0].paused == B.PAUSED_FEATURE,
        "only enabled banners are listed, with why they're paused",
    )
    await db.reset_entire_server(5, counts=True, jar=False)
    check((await db.banner(5)) == BannerRow(5), "a stats and settings wipe deletes the banner settings")

    for label, write in (
        ("saving the settings", lambda: db.save_banner_settings(5, B.BannerSettings(enabled=True))),
        ("changing one of them", lambda: db.change_banner_settings(5, title="Late")),
        ("noting a sent banner", lambda: db.note_banner_upload(5, "f" * 64, 1.0)),
        ("noting a pause", lambda: db.note_banner_paused(5, B.PAUSED_FEATURE)),
    ):
        async with db._guild_lock(5):
            writing = asyncio.create_task(write())
            for _ in range(50):
                await asyncio.sleep(0)
            waited = not writing.done()
        await writing
        check(waited, f"{label} waits for a deletion of the server's data that is under way")

    both = await asyncio.gather(
        db.change_banner_settings(8, enabled=True),
        db.change_banner_settings(8, accent="cyan"),
        db.change_banner_settings(8, title="  Ours "),
    )
    row = await db.banner(8)
    check(
        row.settings == B.BannerSettings(enabled=True, accent="cyan", title="Ours") == both[-1].settings,
        f"changes made at the same moment are all kept, whoever's comes last ({row.settings})",
    )
    await db.note_banner_upload(8, "f" * 64, 123.0)
    changed = await db.change_banner_settings(8, timeframe="30d")
    check(
        changed == await db.banner(8) and changed.uploaded_at == 123.0 and changed.fingerprint is None,
        f"a change returns the row as it is now ({changed})",
    )
    broken = banner_store._row((5, 1, 1, 1, 1, 1, "messages", "7d", None, "orange", None, None, None, None))
    check(
        broken.settings == B.BannerSettings(enabled=True),
        f"a row with a value missing has its default there, and doesn't stop the other servers' banners ({broken.settings})",
    )


async def panel_checks():
    """The /banner panel on a message, pressed through discord.py's own view store."""
    state = discord.Client(intents=discord.Intents.none())._connection
    guild = Guild()
    owner = types.SimpleNamespace(id=5, guild=guild, guild_permissions=discord.Permissions.all())
    numbers = iter(range(900, 1000))

    async def opened(**settings):
        db, _ = make_db()
        await db.enable_whole_server(77)
        await db.save_banner_settings(77, B.BannerSettings(**settings))
        bot = types.SimpleNamespace(db=db, blacklisted=set(), get_guild=lambda _id: guild)
        cog = SB.ServerBanner(bot)
        row = await db.banner(77)
        panel = SB.BannerPanel(cog, guild, 5, row.settings, row.uploaded_at)
        message = Message(state, panel, user=owner, message_id=next(numbers))

        async def edit(*, view, **kwargs):
            await message.edit(view, kwargs)

        panel.message = types.SimpleNamespace(id=message.id, edit=edit)
        return cog, db, panel, message

    def menu(message, words_on_it):
        return next(
            item.custom_id
            for item in controls(message.on_screen)
            if words_on_it in (getattr(item, "placeholder", None) or "")
        )

    def pick(message, words_on_it, *values, **kwargs):
        return message.press(custom_id=menu(message, words_on_it), values=values, **kwargs)

    _, db, panel, message = await opened()
    message.gate = asyncio.Event()
    turned, coloured = message.press("Turn on"), pick(message, "Colour", "cyan")
    await asyncio.sleep(0.05)
    message.gate.set()
    await turned.done()
    await coloured.done()
    saved = (await db.banner(77)).settings
    check(
        (saved.enabled, saved.accent) == (True, "cyan") and panel.settings == saved,
        f"two controls used at the same moment are both saved, and the panel shows both ({saved}, {panel.settings})",
    )

    for title, told in (("🔥🔥", True), ("Our stats", False)):
        *_, message = await opened(title=title)
        shown = words(message.on_screen)
        check(
            (B.title_note(title) in shown and "Top members · Last 7 days" in shown) if told else title in shown,
            f"the panel shows the title the banner has, and says when it isn't the one that was typed ({shown})",
        )

    hint = "Voice time shows once the server counts it"
    for counted in (False, True):
        _, db, panel, message = await opened()
        rules = types.SimpleNamespace(settings=GuildRules(track_voice=counted))
        db.get_rules = mock.AsyncMock(return_value=rules)
        await pick(message, "Colour", "cyan").done()
        shown = words(message.on_screen)
        check((hint in shown) != counted, f"the panel mentions counting voice time only while it is off ({shown})")

    _, db, panel, message = await opened()
    message.gate = asyncio.Event()
    twice = [message.press("Turn on"), message.press("Turn on")]
    await asyncio.sleep(0.05)
    message.gate.set()
    for press in twice:
        await press.done()
    check((await db.banner(77)).settings.enabled, "a double click on Turn on leaves the banner on")

    _, db, panel, message = await opened()
    await db.note_banner_upload(77, "f" * 64, 1700000000.0)
    await db.save_banner_settings(77, B.BannerSettings(title="From the website", show_voice=False, enabled=True))
    await pick(message, "Time frame", "30d").done()
    saved = (await db.banner(77)).settings
    check(
        saved == B.BannerSettings(title="From the website", show_voice=False, enabled=True, timeframe="30d"),
        f"a change saves only what was changed, over what the website saved meanwhile ({saved})",
    )
    check(
        "From the website" in words(message.on_screen) and "<t:1700000000:R>" in words(message.on_screen),
        "and the panel then shows how the banner stands now",
    )
    await db.save_banner_settings(77, B.BannerSettings(show_counters=False))
    await pick(message, "What it shows", "text", "overall", "counters").done()
    saved = (await db.banner(77)).settings
    check(
        (saved.show_text, saved.show_voice, saved.show_overall, saved.show_counters) == (True, True, True, False),
        f"and the menu of what it shows changes only what was picked or taken away in it ({saved})",
    )

    _, db, panel, message = await opened()
    message.fail = http_error_of(500, 0, "Discord is down")
    refused = pick(message, "Colour", "pink")
    await refused.done()
    check(
        (await db.banner(77)).settings.accent == "pink"
        and refused.told
        and "Saved" in refused.told[0]
        and all(message.heard(item.custom_id, item.type.value) for item in controls(message.on_screen)),
        f"when Discord refuses the redraw the person is told that it was saved, and the panel goes on working ({refused.told})",
    )
    await message.press("Turn on").done()
    saved = (await db.banner(77)).settings
    check((saved.enabled, saved.accent) == (True, "pink"), f"and its next change keeps the one before ({saved})")

    _, db, panel, message = await opened()
    await message.press("Turn on", too_late=True).done()
    check(
        (await db.banner(77)).settings.enabled and "Turn off" in [name for name, *_ in message.drawn],
        "a press that came too late to answer is saved, and shown through the message",
    )

    cog, db, panel, message = await opened()
    drawing, asked = asyncio.Event(), []

    async def slow(_guild, _settings):
        asked.append(1)
        await drawing.wait()
        return b"\x89PNG"

    cog.picture = slow
    presses = [message.press("Preview") for _ in range(3)]
    await asyncio.sleep(0.05)
    told = [list(press.told) for press in presses]
    drawing.set()
    for press in presses:
        await press.done()
    check(
        len(asked) == 1 and sum("preview" in " ".join(one).lower() for one in told) == 2,
        f"one preview is drawn at a time, and a second press meanwhile says so ({len(asked)} drawn, {told})",
    )
    check("Banner preview" in " ".join(presses[0].told), f"and the preview comes ({presses[0].told})")
    late = message.press("Preview", too_late=True)
    await late.done()
    check(
        len(asked) == 1 and not panel._previewing,
        f"a Preview that came too late to answer draws nothing, and the next one can be pressed ({len(asked)} drawn)",
    )
    refused = message.press("Preview")

    async def no_files(*, view=None, file=None, **_kwargs):
        if file is not None:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), {"code": 50013, "message": "no"})
        refused.told.append(words(view))

    refused.followup = types.SimpleNamespace(send=no_files)
    await refused.done()
    check(
        "Attach Files" in " ".join(refused.told),
        f"a preview Discord won't let it send says what is missing ({refused.told})",
    )

    cog, db, panel, message = await opened()
    db.change_banner_settings = mock.AsyncMock(side_effect=mysql_errors.OperationalError(2013, "gone"))
    cog.picture = mock.AsyncMock(side_effect=ValueError("no art"))
    with mock.patch.object(SB.log, "warning") as logged:
        await message.press("Turn on").done()
        await message.press("Preview").done()
    check(
        len(logged.call_args_list) == 2 and all(call.kwargs.get("exc_info") for call in logged.call_args_list),
        f"what went wrong is logged with its error, so an outage is counted and a bug can be found ({logged.call_args_list})",
    )
    check("couldn't be saved" in words(message.on_screen), "and the panel says that nothing was saved")


def gate_checks():
    check(
        B.gate(Guild(features=())) == B.PAUSED_FEATURE
        and B.gate(Guild(manage=False)) == B.PAUSED_PERMISSION
        and B.gate(Guild()) == "",
        "the gate names what's missing",
    )
    unknown = Guild()
    unknown.me = None
    check(
        B.gate(unknown) == B.PAUSED_PERMISSION
        and "Manage Server" in B.status_text(unknown, B.BannerSettings(enabled=True), None),
        "without WordCounter's own member in the cache the gate stays closed instead of raising",
    )
    off = B.status_text(Guild(features=()), B.BannerSettings(), None)
    check(off.startswith("Off.") and "Level 2 (7 boosts)" in off, "below Level 2 the status says what Discord needs")
    on = B.status_text(Guild(), B.BannerSettings(enabled=True), 1700000000.0)
    check(
        "<t:1700000000:R>" in on
        and "<t:" not in B.status_text(Guild(), B.BannerSettings(enabled=True), 1.0, discord_time=False),
        "the website's status has no Discord timestamp",
    )


async def save_form_checks():
    from web import banner as web_banner

    helps = {
        title: next(f for f in web_banner.banner_fields(B.BannerSettings(title=title)) if f["name"] == "title")["help"]
        for title in ("🔥🔥", "Our stats")
    }
    check(
        B.title_note("🔥🔥") in helps["🔥🔥"] and "font" not in helps["Our stats"],
        f"the website says so beside the title too ({helps})",
    )

    saved = []

    async def save(guild_id, settings):
        saved.append(settings.refresh_minutes)

    bot = types.SimpleNamespace(db=types.SimpleNamespace(save_banner_settings=save), get_cog=lambda name: None)
    request = types.SimpleNamespace(app={"bot": bot})
    guild = types.SimpleNamespace(id=5)
    answers = []
    for value in ("60", "\u00b2", "\u0663\u0660", "9" * 5000, "-5", ""):

        async def form(_request, value=value):
            return {"refresh_minutes": value}, True

        async def access(_request):
            return guild, None, True

        with mock.patch.object(web_banner, "member_access", access), mock.patch.object(web_banner, "read_form", form):
            answers.append((await web_banner.banner_save(request)).status)
    default = B.BannerSettings().refresh_minutes
    check(
        answers == [302] * 6 and saved == [60, default, default, default, default, default],
        f"the banner form takes plain digits only: a superscript, Arabic digits, 5,000 digits, a minus or nothing save the default instead of a server error ({answers}, {saved})",
    )


class SaveRows(HTMLParser):
    """Whether each `.save-row` of a template sits in a form the dashboard's script tracks. Such a form gets the bar with Save changes in it, and its own button is hidden."""

    def __init__(self):
        super().__init__()
        self.tracked = False
        self.rows = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.tracked = "data-track" in attrs
        if "save-row" in (attrs.get("class") or "").split():
            self.rows.append(self.tracked)

    def handle_endtag(self, tag):
        if tag == "form":
            self.tracked = False


async def page_checks():
    from web import banner as web_banner

    rows = {}
    for path in sorted(pathlib.Path("web/templates").rglob("*.html")):
        parser = SaveRows()
        parser.feed(path.read_text(encoding="utf-8"))
        if parser.rows:
            rows[path.name] = parser.rows
    check(
        rows.get("server_banner.html") == [True],
        "the banner's form is one the dashboard's script tracks, so changing it brings up Save changes",
    )
    check(all(all(found) for found in rows.values()), f"and so is every other form with a save row ({rows})")

    css = re.sub(r"/\*.*?\*/", "", pathlib.Path("web/static/css/style.css").read_text(encoding="utf-8"), flags=re.S)
    hiding = [
        selector.strip()
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if re.search(r"display:\s*none", body)
        for selector in selectors.split(",")
        if ".save-row" in selector
    ]
    check(
        hiding and all("form[data-track]" in selector for selector in hiding),
        f"with the script on, a save button is hidden only in a form it tracks ({hiding})",
    )

    guild = types.SimpleNamespace(id=1, features=["BANNER"], me=None)
    row = BannerRow(1)
    db = types.SimpleNamespace(
        banner=mock.AsyncMock(return_value=row), has_tracking_enabled=mock.AsyncMock(return_value=True)
    )
    bot = types.SimpleNamespace(db=db, get_cog=lambda _name: object())
    shown = []

    async def access(_request):
        return guild, None, True

    with (
        mock.patch.object(web_banner, "member_access", access),
        mock.patch.object(web_banner, "guild_context", lambda *_args: {}),
        mock.patch.object(web_banner, "render", lambda *_args, **context: shown.append(context["version"])),
    ):
        for _ in range(2):
            await web_banner.banner_page(types.SimpleNamespace(app={"bot": bot}))
    check(
        len(set(shown)) == 2,
        f"a page redrawn in place after a save asks for the preview at a new address, so the browser doesn't keep the old picture ({shown})",
    )


async def main():
    settings_checks()
    fingerprint_checks()
    render_checks()
    await update_checks()
    await waiting_checks()
    await updates_checks()
    await race_checks()
    await face_checks()
    await unnoted_upload_checks()
    await preview_checks()
    await title_modal_checks()
    await collect_checks()
    await public_checks()
    await store_checks()
    await panel_checks()
    gate_checks()
    await save_form_checks()
    await page_checks()


asyncio.run(main())
print("\nALL PASSED" if not FAILS else f"\nFAILED {len(FAILS)}")
sys.exit(1 if FAILS else 0)
