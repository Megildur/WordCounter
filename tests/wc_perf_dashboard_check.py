"""Checks WordCounter dashboard member bundle, targeted /members totals, and paginated /leaderboard."""

import asyncio
import os
import sys
import types
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
import discord

sys.path.insert(0, os.getcwd())
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)
from cogs.utils import database as D
from cogs.utils.sql_batch import Outcome
import web as wc_web
from web import auth, banner as web_banner, dashboard
from cogs.utils.banner_store import BannerRow
from cogs.utils.rules import KeywordRule, rule_fields
from cogs.utils.server_banner import BannerSettings

FAILS = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class RecordingSession:
    def __init__(self, handler):
        self.handler = handler
        self.batches = []

    async def run_many(self, statements):
        batch = [(sql, tuple(params)) for sql, params in statements]
        self.batches.append(batch)
        return [self.handler(sql, params) for sql, params in batch]


class RecordingLock:
    def __init__(self, db, handler):
        self.db = db
        self.handler = handler
        self.acquires = 0
        self.sessions = []

    async def __aenter__(self):
        self.acquires += 1
        s = RecordingSession(self.handler)
        self.sessions.append(s)
        self.db.db = s
        return s

    async def __aexit__(self, *args):
        self.db.db = None
        return False


def make_db(handler):
    db = D.WordCounterDatabase(types.SimpleNamespace())
    lock = RecordingLock(db, handler)
    db.db_session = lock
    db.ensure_connected = lambda: _ret(None)
    return db, lock


async def _ret(val):
    return val


def make_guild(member_count=30):
    perms = discord.Permissions(manage_guild=True)
    members = []
    for uid in range(1, member_count + 1):
        name = f"User{uid:02d}"
        m = types.SimpleNamespace(
            id=uid,
            name=name.lower(),
            display_name=name,
            bot=False,
            guild_permissions=perms if uid == 1 else discord.Permissions.none(),
            is_timed_out=lambda: False,
            display_avatar=types.SimpleNamespace(
                with_size=lambda s: types.SimpleNamespace(url=f"https://cdn.example/{s}.png")
            ),
        )
        members.append(m)
    ch = types.SimpleNamespace(id=501, name="general", type=discord.ChannelType.text, category=None, position=0)
    guild = types.SimpleNamespace(
        id=77,
        name="Test Guild",
        icon=None,
        chunked=True,
        members=members,
        channels=[ch],
        text_channels=[ch],
        get_member=lambda uid: next((m for m in members if m.id == uid), None),
        get_channel=lambda cid: ch if cid == 501 else None,
        by_category=lambda: [(None, [ch])],
        roles=[],
    )
    return guild


async def main() -> int:
    def handler(sql, params):
        if "FROM server WHERE guild_id = ? AND user_id = ?" in sql:
            return Outcome(1, [(250,)], 0)
        if "FROM message_user WHERE guild_id = ? AND user_id = ?" in sql:
            return Outcome(1, [(12,)], 0)
        if "FROM attachments_users" in sql or "FROM emojis_users" in sql:
            return Outcome(1, [(3,)], 0)
        if "FROM keyword_user" in sql:
            return Outcome(1, [("python", 5)], 0)
        if "FROM keyword " in sql:
            # Every column the rules are read with, as the table holds them for a keyword nobody changed.
            plain = [getattr(KeywordRule("python"), name) for name in rule_fields()] if "match_mode" in sql else []
            return Outcome(1, [("python", *plain)], 0)
        if "FROM monthly_user_stats" in sql:
            return Outcome(1, [(2026, 11, 501, 250, 12, 3, 3)], 0)
        if "FROM monthly_user_keywords" in sql:
            return Outcome(1, [(2026, 11, 501, "python", 5)], 0)
        if "FROM jar_settings" in sql:
            return Outcome(1, [(1, 0, "money", 25, "token", "tokens", 1, 1, 4, 10, 1, 1, 0, None, None, 0, 0, 0)], 0)
        if "FROM jar_members" in sql:
            return Outcome(1, [(-2, 1, 3, 2, 0.0)], 0)
        if "FROM swears_users" in sql:
            return Outcome(1, [(2,)], 0)
        if "FROM jar_fines" in sql:
            return Outcome(1, [(2,)], 0)
        if "FROM channels" in sql or "FROM analyzed_users" in sql:
            return Outcome(1, [(1,)], 0)
        if "user_id IN" in sql and "FROM server" in sql:
            return Outcome(1, [(uid, uid * 10) for uid in params[1:]], 0)
        if "user_id IN" in sql and "FROM message_user" in sql:
            return Outcome(1, [(uid, uid) for uid in params[1:]], 0)
        if sql.startswith("SELECT COUNT(*)"):
            return Outcome(1, [(40,)], 0)
        if "LIMIT ? OFFSET ?" in sql:
            limit, offset = params[-2], params[-1]
            return Outcome(1, [(offset + i + 1, 100 - (offset + i)) for i in range(min(limit, 40 - offset))], 0)
        return Outcome(0, [], 0)

    db, lock = make_db(handler)
    db.web_session_user = mock.AsyncMock(return_value=1)
    db.web_servers = lambda uid: []

    guild = make_guild(30)
    bot = types.SimpleNamespace(
        application_id=123456,
        user=types.SimpleNamespace(id=999),
        guilds=[guild],
        blacklisted=set(),
        db=db,
        get_guild=lambda gid: guild if gid == 77 else None,
        get_user=lambda uid: None,
        get_cog=lambda name: None,
    )
    app = wc_web.create_app(bot)

    # The member page reads the saved analysis with everything else, so a read of its own is a mistake.
    own_read = mock.AsyncMock(side_effect=AssertionError("the analysis must not be read by itself!"))
    with mock.patch.object(dashboard, "analysis_state", own_read):
        async with TestClient(TestServer(app)) as client:
            base_user = {"id": "1", "username": "u1", "name": "User01", "avatar_url": "https://cdn.example/1.png"}
            sid = auth.new_session_id()
            cookies = {auth.SESSION_COOKIE: auth.sign_session(base_user, sid)}

            # 1. own_stats -> 1 lock hold, 1 run_many batch
            lock.acquires = 0
            lock.sessions.clear()
            r1 = await client.get("/dashboard/77", cookies=cookies)
            html1 = await r1.text()
            check(
                r1.status == 200 and lock.acquires == 1 and len(lock.sessions[-1].batches) == 1,
                f"own_stats runs in 1 lock hold and 1 run_many RT (status={r1.status}, locks={lock.acquires})",
            )
            check("250" in html1 and "python" in html1, "own_stats renders bundled stats and keywords")

            # 2. member_page -> 1 lock hold, 1 run_many batch
            lock.acquires = 0
            lock.sessions.clear()
            r2 = await client.get("/dashboard/77/members/2", cookies=cookies)
            html2 = await r2.text()
            check(
                r2.status == 200 and lock.acquires == 1 and len(lock.sessions[-1].batches) == 1,
                f"member_page runs in 1 lock hold and 1 run_many RT (status={r2.status}, locks={lock.acquires})",
            )
            check("User02" in html2 and "250" in html2, "member_page renders target member bundled stats")

            # 3. /members -> queries only the 25 visible IDs (the server's rules are kept in memory)
            await db.get_rules(77)
            lock.acquires = 0
            lock.sessions.clear()
            r3 = await client.get("/dashboard/77/members", cookies=cookies)
            html3 = await r3.text()
            in_params = lock.sessions[-1].batches[0][0][1]
            check(
                r3.status == 200 and lock.acquires == 1 and len(in_params) == 26,
                f"/members queries only 25 displayed user IDs in 1 RT (status={r3.status}, params={len(in_params)})",
            )
            check(
                "User01" in html3 and "User25" in html3 and "User26" not in html3, "/members renders page 1 of 25 users"
            )

            # 4. /leaderboard -> SQL LIMIT/OFFSET + COUNT(*) in 1 RT, and clamps page=99 to page 2
            lock.acquires = 0
            lock.sessions.clear()
            r4 = await client.get("/dashboard/77/leaderboard?page=1", cookies=cookies)
            check(
                r4.status == 200 and lock.acquires == 1 and "LIMIT ? OFFSET ?" in lock.sessions[-1].batches[0][1][0],
                f"/leaderboard page 1 uses SQL LIMIT/OFFSET in 1 RT (status={r4.status}, locks={lock.acquires})",
            )

            lock.acquires = 0
            lock.sessions.clear()
            for page in (99, 2**63 - 1):
                lock.acquires = 0
                lock.sessions.clear()
                r5 = await client.get(f"/dashboard/77/leaderboard?page={page}", cookies=cookies)
                text5 = await r5.text()
                offsets = [
                    params[-1] for batch in lock.sessions[-1].batches for sql, params in batch if "OFFSET" in sql
                ]
                check(
                    r5.status == 200
                    and lock.acquires == 1
                    and "page 2 of 2" in text5
                    and offsets[-1] == 25
                    and max(offsets) < 2**63,
                    f"/leaderboard shows the last page for page {page}, in one database block (status={r5.status}, locks={lock.acquires}, offsets={offsets})",
                )

            # 5. the voice time leaderboard pages in SQL like the others and shows durations
            lock.sessions.clear()
            r6 = await client.get("/dashboard/77/leaderboard?metric=voice", cookies=cookies)
            html6 = await r6.text()
            check(
                r6.status == 200
                and "FROM voice_users" in lock.sessions[-1].batches[0][1][0]
                and '<td class="num">1m</td>' in html6
                and "Voice time in the whole server" in html6,
                f"/leaderboard?metric=voice reads voice_users and shows durations (status={r6.status})",
            )

            # 6. the overall leaderboard is lookup.overall's ranking, paged in Python
            async def fake_overall(db_, query):
                return dashboard.lookup.Result(query, dashboard.lookup.Window("all"), rows=[(2, 70), (3, 50)])

            with mock.patch.object(dashboard.lookup, "overall", fake_overall):
                r7 = await client.get("/dashboard/77/leaderboard?metric=overall", cookies=cookies)
                html7 = await r7.text()
            check(
                r7.status == 200
                and html7.index("User02") < html7.index("User03")
                and '<td class="num">70</td>' in html7
                and "Overall in the whole server" in html7
                and "are ranked" not in html7,
                f"/leaderboard?metric=overall ranks by overall points (status={r7.status})",
            )

            async def full(db_, query):
                rows = [(uid, 5000 - uid) for uid in range(1, dashboard.lookup.RANK_LIMIT + 1)]
                return dashboard.lookup.Result(query, dashboard.lookup.Window("all"), rows=rows)

            with mock.patch.object(dashboard.lookup, "overall", full):
                html7 = await (await client.get("/dashboard/77/leaderboard?metric=overall", cookies=cookies)).text()
            check("Only the first 1,000 members are ranked." in html7, "and says so when it ends at 1,000 members")

            # 7. the server banner page, its save and its preview picture
            guild.features = []
            db.banner = mock.AsyncMock(return_value=BannerRow(77))
            db.save_banner_settings = mock.AsyncMock()
            r8 = await client.get("/dashboard/77/banner", cookies=cookies)
            html8 = await r8.text()
            check(
                r8.status == 200
                and "Level 2 (7 boosts)" in html8
                and 'name="refresh_minutes"' in html8
                and "banner.png" not in html8,
                f"/banner shows the settings and what Discord needs, and no preview without the cog (status={r8.status})",
            )
            check(
                html8.count("Server Boost Level 2") == 1,
                f"it says once that a banner needs Level 2 ({html8.count('Server Boost Level 2')} times)",
            )
            check('data-field="_"' in html8, "a save that is refused has a place on the page to say why")
            guild.features = ["BANNER"]
            guild.me = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(manage_guild=True))
            db.has_tracking_enabled = mock.AsyncMock(return_value=True)
            db.banner.return_value = BannerRow(77, BannerSettings(enabled=True), uploaded_at=1700000000.0)
            up = await (await client.get("/dashboard/77/banner", cookies=cookies)).text()
            check(
                "Last sent November 14, 2023 at 22:13 UTC." in up,
                "a banner that is up says when it was last sent, in UTC",
            )
            db.banner.return_value = BannerRow(77)
            guild.features = []
            token = auth.csrf_token({**base_user, "sid": sid})
            form = {
                "csrf": token,
                "enabled": "1",
                "show_voice": "1",
                "timeframe": "30d",
                "refresh_minutes": "5",
                "accent": "pink",
                "title": "Hi",
            }
            r9 = await client.post("/dashboard/77/banner", data=form, cookies=cookies, allow_redirects=False)
            saved = db.save_banner_settings.await_args.args[1] if db.save_banner_settings.await_args else None
            check(
                r9.status == 302
                and r9.headers["Location"].endswith("msg=banner_kept")
                and saved is not None
                and (saved.enabled, saved.show_text, saved.show_voice, saved.timeframe, saved.accent, saved.title)
                == (True, False, True, "30d", "pink", "Hi"),
                f"saving the banner form keeps what was ticked and picked (status={r9.status})",
            )
            guild.features = ["BANNER"]
            guild.me = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(manage_guild=True))
            codes = []
            for sent in (form, {name: value for name, value in form.items() if name != "enabled"}):
                saved_to = await client.post("/dashboard/77/banner", data=sent, cookies=cookies, allow_redirects=False)
                codes.append(saved_to.headers["Location"].rpartition("=")[2])
            check(
                codes == ["banner_saved", "banner_kept"],
                f"only a banner that is on and that Discord takes is said to change in a minute or two ({codes})",
            )
            guild.features = []
            pictures = types.SimpleNamespace(
                picture=mock.AsyncMock(return_value=b"\x89PNGfake"), refresh_soon=lambda gid: None
            )
            bot.get_cog = lambda name: pictures if name == "ServerBanner" else None
            r10 = await client.get("/dashboard/77/banner.png", cookies=cookies)
            check(
                r10.status == 200
                and r10.content_type == "image/png"
                and "no-store" in r10.headers.get("Cache-Control", "")
                and await r10.read() == b"\x89PNGfake",
                f"the preview is the cog's picture, never cached (status={r10.status})",
            )
            head = await client.head("/dashboard/77/banner.png", cookies=cookies)
            check(
                head.status == 200 and head.content_type == "image/png" and pictures.picture.await_count == 1,
                f"asking only for the preview's headers draws nothing (status={head.status}, {pictures.picture.await_count} drawn)",
            )
            guild.unavailable = True
            away = await client.get("/dashboard/77/banner.png", cookies=cookies)
            guild.unavailable = False
            check(
                away.status == 503 and pictures.picture.await_count == 1,
                f"nor is one drawn for a server Discord has an outage in (status={away.status})",
            )
            statuses = [
                (await client.get("/dashboard/77/banner.png", cookies=cookies)).status
                for _ in range(web_banner.PREVIEWS.limit + 1)
            ]
            page = await client.get("/dashboard/77/banner", cookies=cookies)
            check(
                statuses[0] == 200 and statuses[-1] == 429 and page.status == 200,
                f"one person can ask for only so many previews in a short time, and the page itself still opens ({statuses}, {page.status})",
            )
            web_banner.PREVIEWS.hits.clear()
            drawn, wrote = pictures.picture.await_count, db.save_banner_settings.await_count
            visitor, everyone = guild.members[0], list(guild.members)
            nobody = discord.NotFound(types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")
            guild.fetch_member = mock.AsyncMock(side_effect=nobody)
            plain, refused = dict(vars(visitor), roles=[]), {}
            for label, change in {
                "a member without Manage Server": {"guild_permissions": discord.Permissions.none()},
                "a manager in timeout": {"is_timed_out": lambda: True, "guild_permissions": discord.Permissions.none()},
                "someone who isn't in the server": None,
                "a manager of a banned server": {},
            }.items():
                vars(visitor).update(change or {}, roles=[])
                guild.members[:] = everyone if change is not None else everyone[1:]
                bot.blacklisted = {77} if label.endswith("banned server") else set()
                refused[label] = [
                    (await client.get("/dashboard/77/banner", cookies=cookies)).status,
                    (await client.get("/dashboard/77/banner.png", cookies=cookies)).status,
                    (await client.head("/dashboard/77/banner.png", cookies=cookies)).status,
                    (
                        await client.post("/dashboard/77/banner", data=form, cookies=cookies, allow_redirects=False)
                    ).status,
                ]
                vars(visitor).update(plain)
            guild.members[:], bot.blacklisted = everyone, set()
            check(
                list(refused.values()) == [[403] * 4, [403] * 4, [404] * 4, [403] * 4]
                and (pictures.picture.await_count, db.save_banner_settings.await_count) == (drawn, wrote),
                f"only a manager can open the banner's page, see its preview or save it ({refused})",
            )
            bot.get_cog = lambda name: None

    if FAILS:
        print(f"\nFAILED: {len(FAILS)} checks")
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
