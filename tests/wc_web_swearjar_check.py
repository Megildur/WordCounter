r"""Checks for WordCounter Swear Jar dashboard hardening (WC 4.2.1, 4.2.2, 4.2.4, 4.2.5):
- Unassignable roles displayed and preserved on save (not silently wiped)
- Goal announcement edits (`goal_update`) preserve progress, check channel-level mention_everyone, and reject unpostable channels
- Replacing an active goal with progress (`goal_set`) requires confirmation
- Analysis-busy parity on `/swearjar` and `/members/{id}` (running or saved)
- Unknown `action` redirects with `msg=bad_action` and skips `refresh_jar()`
- `?lang=` tab preservation across non-word forms

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_swearjar_check.py
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import types
from unittest import mock

import discord
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")
os.environ.setdefault("SESSION_SECRET", "test-secret-" + "x" * 32)

import web as wc_web  # noqa: E402
from cogs.utils.database import AnalysisBusy  # noqa: E402
from cogs.utils.server_settings import AnalysisState  # noqa: E402
from web import auth, dashboard, swearjar  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeRole:
    def __init__(
        self, rid: int, name: str, position: int, managed: bool = False, default: bool = False, members=None, perms=None
    ):
        self.id = rid
        self.name = name
        self.position = position
        self.managed = managed
        self._default = default
        self.members = list(members or [])
        self.permissions = perms or discord.Permissions.none()
        self.guild = types.SimpleNamespace(default_role=None)
        self.mention = f"<@&{rid}>"

    def is_default(self) -> bool:
        return self._default

    def __ge__(self, other) -> bool:
        return self.position >= other.position

    def __lt__(self, other) -> bool:
        return self.position < other.position


class FakeTextChannel(discord.TextChannel):
    """Minimal discord.TextChannel subclass so isinstance(..., discord.TextChannel) is True."""

    category = None

    def __init__(self, cid: int, name: str, perms_map: dict):
        self.id = cid
        self.name = name
        self.position = cid
        self._type = 0
        self._perms_map = perms_map

    def permissions_for(self, member):
        return self._perms_map.get(member.id, discord.Permissions(view_channel=True))


def make_member(uid: int, name: str, top_role: FakeRole, guild_perms: discord.Permissions, owner: bool = False):
    return types.SimpleNamespace(
        id=uid,
        display_name=name,
        name=name,
        bot=False,
        top_role=top_role,
        roles=[top_role],
        guild_permissions=guild_perms,
        display_avatar=types.SimpleNamespace(
            with_size=lambda _s: types.SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png")
        ),
        is_timed_out=lambda: False,
    )


class FakeGuild:
    def __init__(self, gid: int, name: str, owner_id: int, me, mgr, roles, channels):
        self.id = gid
        self.name = name
        self.owner_id = owner_id
        self.me = me
        self.roles = roles
        self.text_channels = channels
        self.categories = []
        self.icon = None
        self.chunked = True
        self._members = {me.id: me, mgr.id: mgr}
        self._roles = {r.id: r for r in roles}
        self._channels = {c.id: c for c in channels}
        self.members = list(self._members.values())
        for item in (*channels, *self.members):
            item.guild = self

    def get_member(self, uid: int):
        return self._members.get(uid)

    def get_role(self, rid: int):
        return self._roles.get(rid)

    def get_channel(self, cid: int):
        return self._channels.get(cid)

    def by_category(self):
        return [(None, self.text_channels)]


async def main() -> None:
    everyone = FakeRole(1, "@everyone", 0, default=True)
    clean_role = FakeRole(10, "Clean", 2)
    bot_top = FakeRole(20, "BotRole", 5)
    high_role = FakeRole(30, "HighPotty", 8)
    mgr_top = FakeRole(40, "AdminRole", 10)

    bot_perms = discord.Permissions(manage_roles=True, manage_messages=True, mention_everyone=True)
    mgr_perms = discord.Permissions(manage_guild=True, manage_roles=True)

    me = make_member(999, "WordCounter", bot_top, bot_perms)
    mgr = make_member(42, "Manager", mgr_top, mgr_perms)

    ch_ok = FakeTextChannel(
        101,
        "general",
        {999: discord.Permissions(view_channel=True, send_messages=True, mention_everyone=True)},
    )
    ch_no_ping = FakeTextChannel(
        102,
        "quiet",
        {999: discord.Permissions(view_channel=True, send_messages=True, mention_everyone=False)},
    )
    ch_no_post = FakeTextChannel(
        103,
        "locked",
        {999: discord.Permissions(view_channel=True, send_messages=False, mention_everyone=True)},
    )

    guild = FakeGuild(
        1,
        "TestGuild",
        owner_id=42,
        me=me,
        mgr=mgr,
        roles=[everyone, clean_role, bot_top, high_role, mgr_top],
        channels=[ch_ok, ch_no_ping, ch_no_post],
    )

    state = {
        "analysis": AnalysisState(running=False),
        "settings": {
            "enabled": 1,
            "delete_mode": 0,
            "currency": "money",
            "unit_cents": 25,
            "token_name": "Token",
            "token_plural": "Tokens",
            "tokens_per_unit": 1,
            "tier1": 1,
            "tier2": 2,
            "tier3": 4,
            "english": 1,
            "polish": 0,
            "skip_age_restricted": 1,
            "potty_role_id": high_role.id,
            "clean_role_id": None,
        },
        "goal": {
            "label": "Movie night",
            "target": 100,
            "progress": 20,
            "channel_id": ch_ok.id,
            "ping": 0,
            "started_at": 1700000000,
            "completed_at": None,
        },
    }

    sessions = {}
    jar_set_roles = mock.AsyncMock()
    jar_update_goal = mock.AsyncMock()
    jar_set_goal = mock.AsyncMock()

    async def fake_reset(*_args, before):
        before()

    async def fake_counts_reset(*_args, before):
        if state["analysis"].refuses_counts:
            raise AnalysisBusy("a run is saved")
        before()

    # As the database's own do: a saved run (of the whole server here) refuses a counts reset and not a jar's, and `before` is called once the reset is sure to go ahead.
    jar_reset_members = mock.AsyncMock(side_effect=fake_reset)
    reset_counts = mock.AsyncMock(side_effect=fake_counts_reset)

    db = types.SimpleNamespace(
        web_session_user=mock.AsyncMock(side_effect=lambda sh: sessions.get(sh)),
        web_servers=lambda uid: [],
        jar_settings=mock.AsyncMock(side_effect=lambda gid: dict(state["settings"])),
        jar_bundle=mock.AsyncMock(
            side_effect=lambda gid, **parts: {
                "settings": dict(state["settings"]),
                "overrides": [],
                "rules": {},
                "goal": dict(state["goal"]) if state["goal"] else None,
                "analysis": state["analysis"].saved,
                "watched": {1},
                "ignored": set(),
            }
        ),
        jar_goal=mock.AsyncMock(side_effect=lambda gid: dict(state["goal"]) if state["goal"] else None),
        jar_lookup=mock.AsyncMock(
            side_effect=lambda gid, goal: {"settings": dict(state["settings"]), "goal": dict(state["goal"])}
        ),
        jar_set_roles=jar_set_roles,
        jar_update_goal=jar_update_goal,
        jar_set_goal=jar_set_goal,
        jar_reset_members=jar_reset_members,
        dashboard_member_bundle=mock.AsyncMock(
            side_effect=lambda gid, uid, week, **parts: {
                "full_stats": (10, 2, 0, 0, []),
                "months": [],
                "voice": (0, {}),
                "keywords": [],
                "jar_settings": dict(state["settings"]),
                "jar_member": {
                    "swears": 3,
                    "fines": 4,
                    "balance": -4,
                    "streak": 1,
                    "best_streak": 2,
                    "week_fines": 2,
                    "spam_until": 0,
                },
                "tracking": True,
                "analyzed": True,
                "analysis": state["analysis"].saved,
                "recorded": True,
            }
        ),
        get_guild_tracking_config=mock.AsyncMock(return_value=({1}, set())),
        reset_counts=reset_counts,
    )

    jar_cog = types.SimpleNamespace(
        invalidate=mock.MagicMock(),
        forget=mock.MagicMock(),
        forget_member=mock.MagicMock(),
        take_clean_role=mock.AsyncMock(),
    )

    def analyze_cog():
        return types.SimpleNamespace(running_guilds={guild.id: set()} if state["analysis"].running else {})

    bot = types.SimpleNamespace(
        application_id=123456,
        user=types.SimpleNamespace(id=999),
        guilds=[guild],
        blacklisted=set(),
        db=db,
        get_guild=lambda gid: guild if gid == guild.id else None,
        get_cog=lambda name: {"SwearJar": jar_cog, "AnalyzeChat": analyze_cog()}.get(name),
    )

    app = wc_web.create_app(bot)

    async def fake_analysis_state(_bot, _gid):
        return state["analysis"]

    with mock.patch.object(dashboard, "analysis_state", side_effect=fake_analysis_state):
        async with TestClient(TestServer(app)) as client:
            base_user = {
                "id": "42",
                "username": "mgr",
                "name": "Manager",
                "avatar_url": "https://cdn.discordapp.com/embed/avatars/0.png",
            }
            sid = auth.new_session_id()
            sessions[auth.session_hash(sid)] = 42
            user = {**base_user, "sid": sid}
            token = auth.sign_session(base_user, sid)
            cookies = {auth.SESSION_COOKIE: token}
            csrf = auth.csrf_token(user)

            # 1. GET /swearjar shows unassignable potty role warning + Keep current option + split goal forms + tab inputs
            resp = await client.get("/dashboard/1/swearjar?lang=pl", cookies=cookies)
            html = await resp.text()
            check(resp.status == 200, f"GET /swearjar returns 200 (got {resp.status})")
            check(
                "Current Potty Mouth role: <strong><bdi>@HighPotty</bdi></strong>" in html,
                "Displays current unassignable Potty Mouth role",
            )
            check("Keep current (@HighPotty)" in html, "Offers Keep current option for unassignable role")
            check('value="keep" checked' in html, "Pre-selects Keep current option for unassignable role")
            check(
                'value="goal_update"' in html and 'value="goal_set"' in html,
                "Splits active goal into goal_update and goal_set forms",
            )
            check(
                'id="jar-goal-replace-confirm"' in html,
                "Renders progress-wipe confirmation checkbox for active goal with progress",
            )
            check("An analysis is running" not in html, "No Busy notice when no analysis is running")

            # Check every POST form on swearjar has a hidden tab input (preserving ?lang=pl except words_add -> yours)
            forms = re.findall(r'<form method="post"[^>]*>.*?</form>', html, flags=re.S)
            non_logout_forms = [f for f in forms if 'action="/logout"' not in f]
            all_have_tab = all('name="tab"' in f for f in non_logout_forms)
            check(
                len(non_logout_forms) >= 10 and all_have_tab,
                f"All {len(non_logout_forms)} swearjar forms carry hidden tab input",
            )

            # 2. POST roles with keep + clean_role_id preserves potty_role_id
            jar_set_roles.reset_mock()
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={
                    "csrf": csrf,
                    "action": "roles",
                    "tab": "pl",
                    "potty_role_id": "keep",
                    "clean_role_id": str(clean_role.id),
                },
                allow_redirects=False,
            )
            check(
                resp.status == 302 and resp.headers["Location"].endswith("?lang=pl&msg=roles_saved"),
                f"roles keep redirects with lang=pl&msg=roles_saved (got {resp.headers.get('Location')})",
            )
            check(
                jar_set_roles.await_count == 1 and jar_set_roles.await_args.kwargs == {"clean_role_id": clean_role.id},
                f"jar_set_roles preserves potty_role_id on keep (got {jar_set_roles.await_args})",
            )

            # 3. POST roles omitting potty_role_id also preserves it
            jar_set_roles.reset_mock()
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "roles", "clean_role_id": str(clean_role.id)},
                allow_redirects=False,
            )
            check(
                jar_set_roles.await_count == 1 and "potty_role_id" not in jar_set_roles.await_args.kwargs,
                "Missing potty_role_id preserves existing role",
            )

            # 4. POST roles with explicit empty string clears potty_role_id
            jar_set_roles.reset_mock()
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "roles", "potty_role_id": ""},
                allow_redirects=False,
            )
            check(
                jar_set_roles.await_count == 1 and jar_set_roles.await_args.kwargs == {"potty_role_id": None},
                "Explicit empty potty_role_id clears role",
            )

            # One role in both places is refused, and shown as the problem it is when it was saved before that.
            jar_set_roles.return_value = False
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "roles", "potty_role_id": str(clean_role.id)},
                allow_redirects=False,
            )
            jar_set_roles.return_value = True
            check(
                resp.status == 400 and "need two different roles" in await resp.text(),
                f"one role isn't taken twice ({resp.status})",
            )
            both = {"potty_role_id": clean_role.id, "clean_role_id": clean_role.id}
            for column in both:
                info = swearjar.current_role_info(guild, both, column)
                check(
                    info["assignable"] and "two different roles" in (info["problem"] or ""),
                    f"{column}: a role in both places is a problem, and can still be picked ({info})",
                )

            # 5. POST goal_update updates channel & ping without calling jar_set_goal
            jar_update_goal.reset_mock()
            jar_set_goal.reset_mock()
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "goal_update", "channel": str(ch_ok.id), "ping": "yes"},
                allow_redirects=False,
            )
            check(
                "msg=goal_updated" in resp.headers.get("Location", ""),
                f"goal_update redirects with goal_updated (got {resp.headers.get('Location')})",
            )
            check(
                jar_update_goal.await_count == 1 and jar_set_goal.await_count == 0,
                "goal_update calls jar_update_goal and NOT jar_set_goal",
            )

            # 6. POST goal_update checks channel-level mention_everyone even when guild_permissions has it
            jar_update_goal.reset_mock()
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "goal_update", "channel": str(ch_no_ping.id), "ping": "yes"},
                allow_redirects=False,
            )
            check(
                resp.status == 400 and "needs the Mention Everyone permission in #quiet" in await resp.text(),
                "goal_update enforces channel-level mention_everyone",
            )
            check(jar_update_goal.await_count == 0, "goal_update does not write when channel lacks mention_everyone")

            # 7. POST goal_update rejects unpostable channel
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "goal_update", "channel": str(ch_no_post.id)},
                allow_redirects=False,
            )
            check(
                resp.status == 400 and "channel can&#39;t be used" in await resp.text(),
                "goal_update rejects a channel WordCounter can't post in",
            )

            # 8. POST goal_set replacing active goal with progress requires confirm=yes
            jar_set_goal.reset_mock()
            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={"csrf": csrf, "action": "goal_set", "label": "Pizza", "amount": "50", "channel": str(ch_ok.id)},
                allow_redirects=False,
            )
            check(
                resp.status == 400 and "Tick this to go on: Movie night, " in await resp.text(),
                "goal_set replacing active goal with progress requires confirmation",
            )
            check(jar_set_goal.await_count == 0, "goal_set does not wipe progress without confirmation")

            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={
                    "csrf": csrf,
                    "action": "goal_set",
                    "label": "Pizza",
                    "amount": "50",
                    "channel": str(ch_no_post.id),
                    "started_at": str(state["goal"]["started_at"]),
                    "confirm": "yes",
                },
                allow_redirects=False,
            )
            check(
                resp.status == 400 and "channel can&#39;t be used" in await resp.text(),
                "goal_set rejects unpostable channel",
            )

            resp = await client.post(
                "/dashboard/1/swearjar",
                cookies=cookies,
                data={
                    "csrf": csrf,
                    "action": "goal_set",
                    "label": "Pizza",
                    "amount": "50",
                    "channel": str(ch_ok.id),
                    "started_at": str(state["goal"]["started_at"]),
                    "confirm": "yes",
                },
                allow_redirects=False,
            )
            check(
                "msg=goal_saved" in resp.headers.get("Location", "") and jar_set_goal.await_count == 1,
                "goal_set succeeds with confirm=yes",
            )

            # 9. A running analysis, and an interrupted one that is saved
            state["analysis"] = AnalysisState(running=True)
            resp = await client.get("/dashboard/1/swearjar", cookies=cookies)
            html_running = await resp.text()
            check(
                "An analysis is running in this server" in html_running,
                "GET /swearjar shows the Busy notice while an analysis runs",
            )
            check(
                'class="btn btn--danger-solid" disabled>Reset the whole jar</button>' in html_running,
                "GET /swearjar disables the jar reset while an analysis runs",
            )

            state["analysis"] = AnalysisState(running=False, saved="server")
            resp = await client.get("/dashboard/1/members/42", cookies=cookies)
            html_member = await resp.text()
            check(
                'class="btn btn--danger-solid" disabled>Reset counts</button>' in html_member,
                "GET /members disables the counts reset while an analysis is saved",
            )
            check(
                'class="btn btn--danger-solid" >Reset their swear jar</button>' in html_member
                or 'class="btn btn--danger-solid">Reset their swear jar</button>' in html_member,
                "GET /members keeps the swear jar reset open while the saved analysis is one of the whole server",
            )
            check(
                "Debt</dt>" in html_member and "$1.00" in html_member and "-$1.00" not in html_member,
                "GET /members shows a debt as the amount owed, without a minus",
            )

            jar_cog.forget_member.reset_mock()
            jar_reset_members.reset_mock()
            resp = await client.post(
                "/dashboard/1/members/42",
                cookies=cookies,
                data={"csrf": csrf, "action": "reset_jar", "confirm": "yes"},
                allow_redirects=False,
            )
            check(
                "msg=jar_reset" in resp.headers.get("Location", ""),
                "POST /members reset_jar goes through while an analysis of the whole server is saved",
            )
            check(
                jar_cog.forget_member.call_count == 2 and jar_reset_members.await_count == 1,
                "reset_jar forgets member before & after DB reset",
            )

            reset_counts.reset_mock()
            resp = await client.post(
                "/dashboard/1/members/42",
                cookies=cookies,
                data={"csrf": csrf, "action": "reset_member", "confirm": "yes"},
                allow_redirects=False,
            )
            check(
                "msg=analysis_saved" in resp.headers.get("Location", ""),
                "POST /members reset_member is refused while an analysis is saved",
            )

            # A channel picked for a member's reset that can't be used is refused: passed on as None it would reset the member in the whole server.
            state["analysis"] = AnalysisState(running=False)
            guild._channels[104] = types.SimpleNamespace(id=104, name="Rooms", type=discord.ChannelType.category)
            for label, picked in (
                ("deleted", "987654321"),
                ("malformed", "general"),
                ("category", "104"),
                ("blank", " "),
            ):
                for script in (False, True):
                    reset_counts.reset_mock()
                    resp = await client.post(
                        "/dashboard/1/members/42",
                        cookies=cookies,
                        headers={"Accept": "application/json"} if script else {},
                        data={"csrf": csrf, "action": "reset_member", "confirm": "yes", "channel": picked},
                        allow_redirects=False,
                    )
                    body = await resp.text()
                    told = (
                        resp.status == 422 and "Nothing was changed: what you picked" in body
                        if script
                        else resp.headers.get("Location") == "/dashboard/1/members/42?msg=channels_unusable"
                    )
                    check(
                        told and reset_counts.await_count == 0,
                        f"a {label} channel resets nothing and says so ({'script' if script else 'plain form'}, {resp.status}, {reset_counts.await_args_list})",
                    )
            for label, fields, expected in (
                ("the channel picked", {"channel": "101"}, mock.call(1, 42, 101, before=mock.ANY)),
                ("every channel when none is sent", {}, mock.call(1, 42, None, before=mock.ANY)),
                ("every channel when the field is empty", {"channel": ""}, mock.call(1, 42, None, before=mock.ANY)),
            ):
                reset_counts.reset_mock()
                resp = await client.post(
                    "/dashboard/1/members/42",
                    cookies=cookies,
                    data={"csrf": csrf, "action": "reset_member", "confirm": "yes", **fields},
                    allow_redirects=False,
                )
                check(
                    "msg=counts_reset" in resp.headers.get("Location", "")
                    and reset_counts.await_args_list == [expected],
                    f"POST /members reset_member resets {label} ({reset_counts.await_args_list})",
                )

            # 10. Unknown action returns bad_action and skips refresh_jar()
            for path in ("/dashboard/1/swearjar", "/dashboard/1/members/42", "/dashboard/1/settings"):
                jar_cog.invalidate.reset_mock()
                resp = await client.post(
                    path,
                    cookies=cookies,
                    data={"csrf": csrf, "action": "nonexistent_action"},
                    allow_redirects=False,
                )
                check(
                    "msg=bad_action" in resp.headers.get("Location", ""),
                    f"{path} unknown action redirects with msg=bad_action",
                )
                check(jar_cog.invalidate.call_count == 0, f"{path} unknown action skips refresh_jar()")

    if FAILS:
        print(f"\n{len(FAILS)} FAILED")
        sys.exit(1)
    print("\nALL PASS")


if __name__ == "__main__":
    asyncio.run(main())
