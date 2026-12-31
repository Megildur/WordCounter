"""/swearjar settings, its forms and /swearjar top, pressed as people press them: the real panels, cog and database methods on SQLite (tests/helpers/wc_sqlite_db.py), in a server that discord.py read itself (tests/helpers/hidden_channels.py), with the presses sent through discord.py's own view store (tests/helpers/live_message.py).

Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_swear_jar_ui_check.py
"""

import asyncio
import contextlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers"))
import discord  # noqa: E402
import hidden_channels as HC  # noqa: E402
from cogs import swear_jar as SJ  # noqa: E402
from cogs.utils import jar, mysql  # noqa: E402
from cogs.utils.components import TEXT_BUDGET  # noqa: E402
from cogs.utils.swear_filter import matcher_for  # noqa: E402
from live_message import Message, controls, words  # noqa: E402
from wc_sqlite_db import SqliteSession, make_db  # noqa: E402

FAILS = []
G, ADMIN, ALICE, BOB, ROBOT = HC.GUILD, 42, 20, 21, 22
GENERAL, NEWS, LOUNGE = 31, 32, 33
POTTY, CLEAN, HIGH = 401, 402, 403
EVERYTHING = discord.Permissions.all().value


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Room:
    """A server with WordCounter in it, the swear jar cog and an empty database. `open` puts the settings up on a message, as the person who runs them."""

    def __init__(self, *, permissions=EVERYTHING, channels=(), roles=(), members=()):
        self.client, self.state, self.guild = HC.server(
            [
                HC.channel_payload("text", GENERAL, name="general"),
                HC.channel_payload("text", NEWS, name="news"),
                HC.channel_payload("category", LOUNGE, name="Lounge"),
                *channels,
            ],
            permissions,
            roles=[
                HC.role_payload(POTTY, 1, name="Potty"),
                HC.role_payload(CLEAN, 1, name="Clean"),
                HC.role_payload(HIGH, 90, EVERYTHING, name="High"),
                *roles,
            ],
            members=[
                HC.member_payload(ADMIN, HIGH, name="Admin"),
                HC.member_payload(ALICE, name="Alice"),
                HC.member_payload(BOB, name="Bob"),
                HC.member_payload(ROBOT, name="Robot", bot=True),
                *members,
            ],
        )
        self.guild.get_role(HC.ADMIN_ROLE).position = 50
        self.db, self.conn = make_db()
        self.cogs = {}
        self.bot = SimpleNamespace(
            db=self.db,
            tree=MagicMock(),
            cogs=self.cogs,
            get_cog=self.cogs.get,
            get_guild={G: self.guild}.get,
            guilds=[self.guild],
            blacklisted=set(),
            get_user=lambda user_id: None,
        )
        self.jar = self.cogs["SwearJar"] = SJ.SwearJar(self.bot)
        self.admin = self.guild.get_member(ADMIN)
        self.menu = None

    async def open(self, tab="overview", **kept):
        self.menu = SJ.JarSettingsView(self.jar, self.guild, ADMIN, viewer=self.admin)
        await self.menu.load_state()
        self.menu.active_tab = tab
        for name, value in kept.items():
            setattr(self.menu, name, value)
        self.menu.build_ui()
        message = Message(self.state, self.menu, user=self.admin, client=self.client)
        message.channel = self.guild.get_channel(GENERAL)
        self.menu.message = SimpleNamespace(id=message.id, edit=lambda *, view, **kwargs: message.edit(view, kwargs))
        return message

    @property
    def shown(self):
        """The panel the message shows now."""
        return self.menu.current

    @property
    def said(self):
        """The notice on the panel the message shows, and whether it has the colour of a change that was made."""
        text, color = self.shown.status_banner or ("", None)
        return text, color == SJ.SUCCESS_COLOR

    async def settings(self):
        return await self.db.jar_settings(G)

    async def overrides(self):
        return {key: (tier, gone) for key, tier, gone in (await self.db.jar_bundle(G))["overrides"]}

    def put(self, sql, *args):
        self.conn.execute(sql, args)
        self.conn.commit()

    def rows(self, sql, *args):
        return self.conn.execute(sql, args).fetchall()


def picker(message, placeholder):
    """The select on the screen with this placeholder, or None."""
    return next((c for c in controls(message.on_screen) if getattr(c, "placeholder", None) == placeholder), None)


def button(message, label):
    return next((c for c in controls(message.on_screen) if getattr(c, "label", None) == label), None)


async def pick(message, placeholder, *values, resolved=None):
    """Picks `values` in a select, as (kind of select, ids) reach the bot, and waits for what it does."""
    item = picker(message, placeholder)
    press = message.press(custom_id=item.custom_id, values=tuple(str(value) for value in values))
    if resolved is not None:
        press.data["resolved"] = resolved
    await press.done()
    return press


async def click(message, label):
    press = message.press(label)
    await press.done()
    return press


async def fill(message, label, *answers):
    """Opens the form behind a button, types `answers` in its fields and sends it."""
    opened = await click(message, label)
    for field, answer in zip(opened.response.modal.inputs, answers, strict=True):
        field._value = answer
    sent = message.submit(opened)
    await sent.done()
    return sent


def lost_commit():
    return mysql.LostCommit(2013, "Lost connection to MySQL server during query")


# Every question the panel asks, by section.
QUESTIONS = {
    "overview": ("turn_off",),
    "words": ("restore_words",),
    "channels": ("clear_exceptions",),
    "goal": ("end_goal", "replace_goal"),
    "reset": ("reset_member", "reset_all"),
}


async def questions_need_a_second_look():
    """A double click on a button that asks never answers the question, and one on a language's switch never reaches the other language."""
    room = Room()
    await room.db.jar_set_enabled(G, True, 1, 1)
    room.put("REPLACE INTO jar_members (guild_id, user_id, balance) VALUES (?, ?, -5)", G, ALICE)
    for tab, label, kept in (
        ("overview", "Turn off", {}),
        ("reset", "Reset the whole jar", {}),
        ("reset", "Reset this member", {"reset_user_id": ALICE}),
    ):
        message = await room.open(tab, **kept)
        asks = message.id_of(label)
        await message.press(custom_id=asks).done()
        await message.press(custom_id=asks).done()
        check(room.shown.pending_confirmation is not None, f"{label}: a double click leaves the question open")
    check((await room.settings())["enabled"] == 1, "and the jar on")
    check(len(room.rows("SELECT 1 FROM jar_members")) == 1, "and the member's jar as it was")

    message = await room.open("words")
    english, polish = (c.custom_id for c in controls(message.on_screen) if c.custom_id.find("language_") > 0)
    await message.press(custom_id=polish).done()
    after = [c.custom_id for c in controls(message.on_screen) if c.custom_id.find("language_") > 0]
    check(after[0] == english and polish not in after, "a pressed switch gets a new ID, and no other takes its old one")


async def cache():
    """The jar's cached state is dropped by a change, also one that failed or whose page couldn't be shown, and by nothing that only looks."""
    room = Room()
    await room.db.jar_set_enabled(G, True, 1, 1)
    await room.db.jar_set_channel_rule(G, [GENERAL], "exclude")
    dropped = []
    real = room.jar.invalidate

    def invalidate(guild_id):
        dropped.append(guild_id)
        real(guild_id)

    room.jar.invalidate = invalidate
    kept = await room.jar.state(G)
    message = await room.open()
    for section, _, _ in SJ.SECTIONS:
        await pick(message, "Go to a section", section)
    await pick(message, "Pick a member", ALICE)
    await click(message, "Reset this member")
    await click(message, "Cancel")
    await click(message, "Back to overview")
    await click(message, "Turn off")
    await click(message, "Cancel")
    check(room.shown.reset_user_id == ALICE, "the member that was picked is kept through it all")
    check(not dropped and room.jar.states.get(G) is kept, f"looking around keeps the state ({len(dropped)} drops)")

    async def drops(name, tab, act):
        await room.jar.state(G)
        dropped.clear()
        await act(await room.open(tab))
        check(len(dropped) == 1 and G not in room.jar.states, f"{name} drops the jar's state once ({len(dropped)})")

    await drops("a new mode", "overview", lambda m: click(m, "Switch to delete and fine"))
    await drops("another currency", "fines", lambda m: pick(m, "Show fines as", "tokens"))
    await drops("token names", "fines", lambda m: fill(m, "Set token names", "Pog", "Pogs", "3"))
    await drops("prices", "fines", lambda m: fill(m, "Set tier prices", "2", "3", "4"))
    await drops("a new word", "words", lambda m: fill(m, "Add words", "yeet", "2"))
    await drops("a language", "words", lambda m: click(m, "Turn on"))
    await drops("a channel exception", "channels", lambda m: pick(m, "Never listen here", NEWS))
    await drops("age-restricted channels", "channels", lambda m: click(m, "Check age-restricted channels"))
    await drops("a role", "roles", lambda m: pick(m, "Pick the Potty Mouth role", POTTY))
    await drops("a cleared role", "roles", lambda m: click(m, "Clear Potty Mouth role"))

    async def turned_off(message):
        await click(message, "Turn off")
        await click(message, "Turn off")

    async def restored(message):
        await click(message, "Restore defaults")
        await click(message, "Restore defaults")

    await drops("the default list", "words", restored)
    await drops("turning it off", "overview", turned_off)
    await drops("turning it on", "overview", lambda m: click(m, "Turn on"))

    # The write went through, and only its answer or its page was lost.
    jar_update = room.db.jar_update

    async def saved_but_lost(guild_id, **fields):
        await jar_update(guild_id, **fields)
        raise lost_commit()

    message = await room.open("channels")
    await room.jar.state(G)
    with (
        patch.object(room.db, "jar_update", saved_but_lost),
        patch.object(SJ.JarSettingsView, "on_error", quiet),
    ):
        await click(message, "Skip age-restricted channels")
    state = await room.jar.state(G)
    check(state.settings["skip_age_restricted"] == 1, "a change whose answer was lost reaches the listeners at once")

    message = await room.open("channels")
    await room.jar.state(G)
    with (
        patch.object(SJ.JarSettingsView, "load_state", broken),
        patch.object(SJ.JarSettingsView, "on_error", quiet),
    ):
        await click(message, "Check age-restricted channels")
    state = await room.jar.state(G)
    check(state.settings["skip_age_restricted"] == 0, "so does one whose page couldn't be read again")


@contextlib.asynccontextmanager
async def meanwhile(text, act):
    """Starts `act` as soon as the first statement with `text` in it has its answer, and gives it time to get as far as it can. Waits for it at the end."""
    real = SqliteSession.execute
    started = []

    async def execute(session, sql, args=()):
        answer = await real(session, sql, args)
        if text in sql and not started:
            started.append(asyncio.create_task(act()))
            for _ in range(20):
                await asyncio.sleep(0)
        return answer

    with patch.object(SqliteSession, "execute", execute):
        yield
        if not started:
            raise AssertionError(f"nothing sent {text!r}")
        await started[0]


async def word_edits():
    """What the word forms save is worked out from the list and the languages the server has at that moment, in one go, and the notice says what became of the words."""
    room = Room()
    await room.db.jar_set_enabled(G, True, 1, 1)

    for label, answers, text, good in (
        ("Add words", ("yeet, hell, YEET", "3"), "Added 1 word(s). Moved 1 word(s) to Slurs and custom words.", True),
        ("Add words", ("yeet", "3"), "Nothing changed, because the list says so already.", False),
        ("Add words", ("!!!", "3"), "Nothing changed. Skipped (not a word the jar can match): !!!", False),
        ("Change tier", ("yeet, nope", "1"), "Moved 1 word(s) to Mild. Skipped (not on the list): nope", True),
        ("Remove words", ("yeet, dupa, dupą, crap",), "Removed 3 word(s).", True),
        ("Remove words", ("yeet",), "Nothing changed. Skipped (not on the list): yeet", False),
        ("Add words", ("crap", "1"), "Added 1 word(s).", True),
    ):
        message = await room.open("words")
        await fill(message, label, *answers)
        check(room.said == (text, good), f"{label} {answers}: {room.said}")

    trips, saves = [], []
    run_many, commit = SqliteSession.run_many, SqliteSession.commit

    async def counted(session, statements):
        trips.append([sql for sql, _ in statements])
        return await run_many(session, statements)

    async def saved(session):
        saves.append(1)
        await commit(session)

    with patch.object(SqliteSession, "run_many", counted), patch.object(SqliteSession, "commit", saved):
        await room.menu._apply_words("add", ["yeet"], 2)
        check(
            len(trips) == 2 and len(saves) == 1,
            f"an edit reads in one trip and saves in one ({len(trips)}, {len(saves)})",
        )
        trips.clear()
        saves.clear()
        await room.menu._apply_words("add", ["yeet"], 2)
        check(len(trips) == 1 and not saves, f"one that changes nothing writes nothing ({len(trips)}, {len(saves)})")

    told = []

    async def second():
        told.append(await room.menu._apply_words("remove", ["yeet"], None))

    async with meanwhile("FROM jar_words", second):
        told.append(await room.menu._apply_words("remove", ["yeet"], None))
    texts = [str(done) for done in told]
    check(
        "Removed 1 word(s)." in texts[0] and "Nothing changed. Skipped" in texts[1],
        f"of two people who remove one word at once, one did it ({texts})",
    )

    room = Room()
    message = await room.open("words")
    await room.db.jar_set_language(G, "polish", True)
    await fill(message, "Add words", "dupa", "3")
    rows = await room.overrides()
    check(
        rows == {"dupa": (3, False)}, f"a language turned on since the panel was drawn has its own word moved ({rows})"
    )


async def goals():
    """The Goal tab acts on the goal the server has at that moment, only while it runs, and announces it only where WordCounter can post and ping."""
    muted, no_pings = 34, 35
    allowed = discord.Permissions(view_channel=True, send_messages=True, mention_everyone=True)
    room = Room(
        permissions=allowed.value,
        channels=[
            HC.channel_payload("text", muted, overwrites=[HC.overwrite(HC.GUILD, deny=1 << 11)]),
            HC.channel_payload("text", no_pings, overwrites=[HC.overwrite(HC.GUILD, deny=1 << 17)]),
        ],
    )

    def goal(progress, channel_id, ping, *, label="Pizza", started=1.0, completed=None):
        room.put(
            "REPLACE INTO jar_goals (guild_id, label, target, channel_id, ping, progress, started_at, completed_at) VALUES (?, ?, 400, ?, ?, ?, ?, ?)",
            G,
            label,
            channel_id,
            int(ping),
            progress,
            started,
            completed,
        )

    async def saved():
        row = await room.db.jar_goal(G)
        return row and (row["label"], row["progress"], row["channel_id"], bool(row["ping"]))

    # What the tab says about the channel.
    for channel_id, ping, text in (
        (GENERAL, True, None),
        (None, True, None),
        (555, False, "was deleted"),
        (muted, False, "can't send messages"),
        (no_pings, True, "nobody will be pinged"),
        (no_pings, False, None),
    ):
        goal(8, channel_id, ping)
        message = await room.open("goal")
        shown = [
            part
            for part in ("was deleted", "can't send messages", "nobody will be pinged")
            if part in words(message.on_screen)
        ]
        check(shown == ([text] if text else []), f"a goal in {channel_id}, ping {ping}: the tab warns of {shown}")
        select = picker(message, "Channel to announce it in")
        picked = [value.id for value in select.default_values]
        here = channel_id is not None and channel_id != 555
        check(picked == ([channel_id] if here else []), f"and its select shows {picked}")
    check("Changing the goal starts it from zero" in words(message.on_screen), "it says what changing the goal does")

    # A channel where the ping the goal asks for doesn't work.
    goal(8, GENERAL, True)
    message = await room.open("goal")
    await pick(message, "Channel to announce it in", no_pings)
    check(
        await saved() == ("Pizza", 8, GENERAL, True), f"a goal that pings isn't moved where it can't ({await saved()})"
    )
    check(not room.said[1] and "Mention Everyone" in room.said[0], f"and the panel says why ({room.said})")
    await pick(message, "Channel to announce it in", NEWS)
    check(await saved() == ("Pizza", 8, NEWS, True) and room.said[1], f"it is where it can ({room.said})")

    # Moved to another channel after the panel was drawn.
    goal(8, GENERAL, False)
    message = await room.open("goal")
    goal(8, no_pings, False)
    await click(message, "Ping @everyone")
    check(
        await saved() == ("Pizza", 8, no_pings, False) and not room.said[1],
        f"a ping goes by the channel it has by now ({room.said})",
    )

    # Ended, or reached, after the panel was drawn.
    for name, gone in (("ended", True), ("reached", False)):
        for label, act in (
            ("the channel", lambda m: pick(m, "Channel to announce it in", NEWS)),
            ("the ping", lambda m: click(m, "Stop pinging @everyone")),
            ("the end", lambda m: click(m, "End goal")),
        ):
            goal(8, GENERAL, True)
            message = await room.open("goal", pending_confirmation="end_goal" if label == "the end" else None)
            if gone:
                room.put("DELETE FROM jar_goals")
            else:
                goal(400, GENERAL, True, completed=5.0)
            await act(message)
            check(
                room.said == ("Nothing changed, because no goal is running any more.", False),
                f"{label} of a goal that was {name} meanwhile: {room.said}",
            )
            check(await saved() == (None if gone else ("Pizza", 400, GENERAL, True)), "and nothing is changed")

    # Changing a goal whose channel can't be used any more.
    for channel_id, ping, where, kept, said in (
        (555, False, GENERAL, (GENERAL, False), "can't post in the channel it had"),
        (muted, True, no_pings, (no_pings, False), "won't ping @everyone"),
        (NEWS, True, GENERAL, (NEWS, True), "It's announced in <#32>."),
    ):
        goal(0, channel_id, ping)
        message = await room.open("goal")
        message.channel = room.guild.get_channel(where)
        await fill(message, "Change goal", "Cake", "50")
        check(await saved() == ("Cake", 0, *kept), f"a goal in {channel_id} changed from {where}: {await saved()}")
        check(said in room.said[0], f"and the panel says so ({room.said[0]})")

    # Another goal is set while the question about the last one is open.
    goal(8, GENERAL, False)
    message = await room.open("goal")
    await fill(message, "Change goal", "Cake", "50")
    goal(20, NEWS, False, label="Boat", started=2.0)
    await click(message, "Replace goal")
    check(await saved() == ("Boat", 20, NEWS, False), f"a yes about one goal doesn't replace another ({await saved()})")
    check(
        "Boat" in words(message.on_screen) and button(message, "Replace goal"), "the question is asked about that one"
    )
    await click(message, "Replace goal")
    check(await saved() == ("Cake", 0, NEWS, False), f"and a second yes replaces it ({await saved()})")


async def the_resets():
    """A reset runs once, for whoever is shown as picked, and leaves alone what the panel says it does."""
    room = Room()

    def fined():
        room.put(
            "REPLACE INTO jar_members (guild_id, user_id, balance) VALUES (?, ?, -5), (?, ?, -5)", G, ALICE, G, BOB
        )

    def owing():
        return {user_id for (user_id,) in room.rows("SELECT user_id FROM jar_members")}

    def shown():
        return [user.id for user in picker(message, "Pick a member").default_values]

    fined()
    message = await room.open("reset")
    check(shown() == [] and button(message, "Reset this member").disabled, "nobody is picked at first")
    await pick(message, "Pick a member", ALICE, resolved={"users": {str(ALICE): {"id": str(ALICE)}}})
    check(shown() == [ALICE], f"the select shows who was picked ({shown()})")
    await pick(message, "Pick a member")
    check(shown() == [] and room.shown.reset_user_id is None, "and the pick can be taken off")
    await pick(message, "Pick a member", ALICE)
    await pick(message, "Pick a member", ROBOT, resolved={"users": {str(ROBOT): {"id": str(ROBOT), "bot": True}}})
    check(room.shown.reset_user_id is None and "Bots" in room.said[0], f"a bot can't be picked ({room.said})")

    real, ran = room.db.jar_reset_members, []

    async def counted(*args, **kwargs):
        ran.append(args)
        await asyncio.sleep(0.02)
        await real(*args, **kwargs)

    with patch.object(room.db, "jar_reset_members", counted):
        for tab_label, yes, left in (
            ("Reset this member", "Reset member", {BOB}),
            ("Reset the whole jar", "Reset the whole jar", set()),
        ):
            fined()
            ran.clear()
            message = await room.open("reset", reset_user_id=ALICE)
            await click(message, tab_label)
            presses = [message.press(yes), message.press(yes)]
            for press in presses:
                await press.done()
            check(
                len(ran) == 1 and owing() == left,
                f"{tab_label}: two clicks on the yes reset once ({len(ran)}, {owing()})",
            )
            check(
                room.said[1] and room.shown.reset_user_id is None and shown() == [], "and nobody is picked afterwards"
            )

    fined()
    message = await room.open("reset", pending_confirmation="reset_member")
    await click(message, "Reset member")
    check(
        owing() == {ALICE, BOB} and room.said == ("Pick a member first.", False),
        f"a yes with nobody picked resets nobody ({room.said}, {owing()})",
    )

    # A reset that never got to the database leaves the counts that wait in memory.
    fined()
    room.jar.day_counts[(G, ALICE, 1)] = 7
    message = await room.open("reset", reset_user_id=ALICE)
    await click(message, "Reset this member")
    with (
        patch.object(room.db, "ensure_connected", broken),
        patch.object(SJ.JarSettingsView, "on_error", quiet),
    ):
        await click(message, "Reset member")
    check(room.jar.day_counts == {(G, ALICE, 1): 7} and owing() == {ALICE, BOB}, "a reset that failed drops no counts")
    check(room.shown.reset_user_id == ALICE, "and keeps the pick")

    for completed, progress in ((None, 0), (5.0, 400)):
        room.put(
            "REPLACE INTO jar_goals (guild_id, label, target, ping, progress, started_at, completed_at) VALUES (?, 'Pizza', 400, 1, ?, 1, ?)",
            G,
            progress or 90,
            completed,
        )
        for member_only in (True, False):
            message = await room.open("reset", reset_user_id=ALICE)
            await click(message, "Reset this member" if member_only else "Reset the whole jar")
            await click(message, "Reset member" if member_only else "Reset the whole jar")
            goal = await room.db.jar_goal(G)
            expected = 90 if member_only and completed is None else progress
            check(
                (goal["progress"], goal["completed_at"]) == (expected, completed),
                f"{'a member' if member_only else 'the whole jar'} reset, goal reached at {completed}: {goal['progress']}, {goal['completed_at']}",
            )
    intro = words(message.on_screen)
    check(
        all(
            text in intro
            for text in ("one member leaves the goal", "starts a running goal from zero", "Potty Mouth role stays")
        ),
        "the tab says what happens to the goal and the roles",
    )


async def roles():
    """One role is never both the Potty Mouth and the clean streak role, wherever it is set, and the panel says who keeps a role that the jar doesn't hand out any more."""
    other = 407
    room = Room(roles=[HC.role_payload(other, 1, name="Other")])
    potty, clean = "Pick the Potty Mouth role", "Pick the clean streak role"

    async def saved():
        settings = await room.settings()
        return settings["potty_role_id"], settings["clean_role_id"]

    message = await room.open("roles")
    await pick(message, potty, POTTY)
    check(room.said == (f"<@&{POTTY}> saved.", True), f"a first role is saved ({room.said})")
    await pick(message, clean, POTTY)
    check(await saved() == (POTTY, None), f"the same role isn't taken for both ({await saved()})")
    check(room.said == ("Potty Mouth and the clean streak need two different roles.", False), f"and why ({room.said})")
    await pick(message, clean, CLEAN)
    # Two people pick at once, from panels that show no such clash.
    room.put("UPDATE jar_settings SET potty_role_id = NULL, clean_role_id = NULL")
    first, second = (
        await room.db.jar_set_roles(G, potty_role_id=CLEAN),
        await room.db.jar_set_roles(G, clean_role_id=CLEAN),
    )
    check(
        first == {"potty_role_id": None, "clean_role_id": None} and second is None and await saved() == (CLEAN, None),
        f"the database refuses the second one, and names the roles there were before the first ({first}, {second})",
    )
    check(
        await room.db.jar_set_roles(G, potty_role_id=POTTY, clean_role_id=CLEAN) and await saved() == (POTTY, CLEAN),
        "two roles that change places with one save are saved",
    )

    message = await room.open("roles")
    await pick(message, potty, CLEAN)
    check(await saved() == (POTTY, CLEAN), "a role of the other place is refused")
    for name, act in (
        ("cleared", lambda: click(message, "Clear Potty Mouth role")),
        ("taken off", lambda: pick(message, potty)),
        ("replaced", lambda: pick(message, potty, other)),
    ):
        room.put("UPDATE jar_settings SET potty_role_id = ?", POTTY)
        message = await room.open("roles")
        await act()
        check(
            f"Members who have <@&{POTTY}> keep it until" in room.said[0] and room.said[1],
            f"a role that is {name}: the panel says who keeps it ({room.said[0]})",
        )


async def role_health():
    """The Roles tab says what keeps a saved role from being handed out."""
    crowded, mod, above = 404, 405, 406
    room = Room(
        roles=[
            HC.role_payload(crowded, 1, name="Crowded"),
            HC.role_payload(mod, 1, discord.Permissions(ban_members=True).value, name="Mod"),
            HC.role_payload(above, 60, name="Above"),
        ],
        members=[HC.member_payload(1000 + n, crowded) for n in range(11)],
    )

    async def tab(potty_id, clean_id, where=room):
        where.put(
            "REPLACE INTO jar_settings (guild_id, potty_role_id, clean_role_id) VALUES (?, ?, ?)", G, potty_id, clean_id
        )
        return words((await where.open("roles")).on_screen)

    for name, ids, texts in (
        ("fine roles", (POTTY, CLEAN), []),
        ("a deleted role", (999, CLEAN), ["no longer exists"]),
        ("a role above WordCounter's", (POTTY, above), ["Move WordCounter's role above"]),
        ("a moderators' role", (POTTY, mod), ["has moderator permissions"]),
        ("a role many have", (crowded, CLEAN), ["held by too many members"]),
        ("many having the clean streak role", (POTTY, crowded), []),
        ("one role in both places", (POTTY, POTTY), ["need two different roles"]),
    ):
        shown = await tab(*ids)
        every = (
            "no longer exists",
            "Move WordCounter's role above",
            "has moderator permissions",
            "held by too many members",
            "need two different roles",
        )
        found = [text for text in every if text in shown]
        check(found == texts, f"{name}: the tab says {found}")

    powerless = Room(permissions=0)
    missing = "WordCounter doesn't have the Manage Roles permission"
    check(missing in await tab(None, None, powerless), "a missing permission is named before any role is picked")
    shown = await tab(POTTY, None, powerless)
    check(missing not in shown and shown.count("Manage Roles permission") == 1, "and once when a role is picked")
    check(missing not in await tab(None, None), "and not when WordCounter has it")


async def long_lists():
    """What people typed shows as typed, and a list too long for its tab ends in how many more there are, with every line under it still there."""
    room = Room()
    for typed, wrong in (
        ("@everyone", "@everyone"),
        ("[**bold**](https://phish.example)", "**bold**"),
        ("[**bold**](https://phish.example)", "](https://"),
        ("<@&401>", " <@&401>"),
    ):
        message = await room.open("words")
        await fill(message, "Remove words", typed)
        check(wrong not in room.said[0], f"skipped {typed!r} doesn't format the notice ({room.said[0]!r})")

    for number in range(40):
        key = f"{'pogyeetzing' * 3}{chr(97 + number // 26)}{chr(97 + number % 26)}"
        room.put("INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, 3, 0)", G, key)
    for number, (key, tier) in enumerate(sorted(jar.DEFAULT_TIERS.items())):
        room.put(
            "INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, ?, ?)",
            G,
            key,
            tier % 3 + 1,
            number % 2,
        )
    message = await room.open("words")
    await fill(message, "Remove words", ", ".join(["*" * 990, *("(~_~)" * 20 + str(n) for n in range(9))]))
    shown = words(message.on_screen)
    check(len(room.said[0]) <= 500, f"the notice about long skipped words has {len(room.said[0])} characters")
    lines = [line for line in shown.splitlines() if line.startswith(("**Your words", "**Removed from", "**Moved to"))]
    check(len(lines) == 3, f"the Words tab keeps its three lists ({len(lines)})")
    check(all(line.endswith(" more") for line in lines), f"and each says how many more there are ({lines})")

    long_names = [
        HC.channel_payload("category", 5000 + number, name=f"{number:02d}{'_*' * 48}"[:97]) for number in range(80)
    ]
    room = Room(channels=long_names)
    await room.db.jar_set_channel_rule(G, list(range(5000, 5040)), "include")
    await room.db.jar_set_channel_rule(G, list(range(5040, 5080)), "exclude")
    message = await room.open("channels")
    await pick(message, "Never listen here", *range(5040, 5050))
    shown = words(message.on_screen)
    check(
        room.said[1] and len(room.said[0]) <= 700, f"the notice about ten categories has {len(room.said[0])} characters"
    )
    for text in ("Also listens in (40)", "Never listens in (40)", "Age-restricted channels:"):
        check(text in shown, f"the Channels tab with 80 long names still says {text!r}")
    check(shown.count(" more\n") == 2, "and how many more each list has")


async def late_presses():
    """A press or a form that reaches the bot after Discord's 3 seconds still saves, on every tab, and one that was to open a form asks for another."""
    room = Room()

    async def reset():
        room.conn.execute("DELETE FROM jar_settings")
        room.conn.execute("DELETE FROM jar_words")
        room.conn.execute("DELETE FROM jar_channels")
        room.put(
            "REPLACE INTO jar_goals (guild_id, label, target, channel_id, ping, progress, started_at) VALUES (?, 'Pizza', 400, ?, 0, 0, 1)",
            G,
            GENERAL,
        )
        await room.db.jar_set_enabled(G, True, 1, 1)

    failed = []

    async def reported(self, interaction, error, item):
        failed.append(error)

    presses = (
        ("overview", "Switch to delete and fine", None),
        ("fines", "Show fines as", ("tokens",)),
        ("words", "Turn on", None),
        ("channels", "Never listen here", (NEWS,)),
        ("channels", "Check age-restricted channels", None),
        ("roles", "Pick the Potty Mouth role", (POTTY,)),
        ("goal", "Channel to announce it in", (NEWS,)),
        ("goal", "Ping @everyone", None),
    )
    questions = (
        ("overview", "turn_off", "Turn off"),
        ("words", "restore_words", "Restore defaults"),
        ("goal", "end_goal", "End goal"),
        ("reset", "reset_all", "Reset the whole jar"),
    )
    forms = (
        ("fines", "Set money value"),
        ("fines", "Set tier prices"),
        ("words", "Add words"),
        ("goal", "Change goal"),
    )
    with patch.object(SJ.JarSettingsView, "on_error", reported):
        for tab, name, values in presses:
            await reset()
            message = await room.open(tab)
            if values is None:
                press = message.press(name, too_late=True)
            else:
                item = picker(message, name)
                press = message.press(
                    custom_id=item.custom_id, values=tuple(str(value) for value in values), too_late=True
                )
            await press.done()
            check(room.said[1] and not failed, f"{name}, too late: {room.said} {failed}")
            failed.clear()
        for tab, question, answer in questions:
            await reset()
            message = await room.open(tab, pending_confirmation=question)
            await message.press(answer, too_late=True).done()
            shown = room.shown
            check(
                shown.pending_confirmation is None and shown.status_banner and not failed,
                f"{answer}, too late: {room.said} {failed}",
            )
            failed.clear()
        for tab, label in forms:
            message = await room.open(tab)
            await message.press(label, too_late=True).done()
            check(room.said[0].startswith("That press was too late") and not failed, f"{label}, too late: {room.said}")
            failed.clear()


async def forms():
    """A form fits Discord's limits whatever is saved, and is refused when the person can't change settings any more."""
    long_label = "L" * 60
    form = SJ.FormModal("T" * 60, [(long_label, "d" * 50, "p" * 150, 30), ("Plain", "", "", 1000)], None)
    first, second = form.inputs
    sizes = (len(form.title), len(first.label), len(first.placeholder), len(first.default))
    check(sizes == (45, 45, 100, 30), f"a form's texts are cut to what Discord takes ({sizes})")
    check(second.default is None and second.placeholder is None, "and empty ones are left out")
    check(form.timeout, "and it is forgotten after a while")

    room = Room()
    message = await room.open("fines")
    opened = await click(message, "Set tier prices")
    for field, answer in zip(opened.response.modal.inputs, ("2", "3", "4"), strict=True):
        field._value = answer
    before = await room.settings()
    with patch.object(SJ.JarSettingsView, "on_error", quiet):
        room.admin._roles.remove(HIGH)
        sent = message.submit(opened)
        await sent.done()
    check(any("Manage Server" in text for text in sent.told), f"a form of someone who lost the permission: {sent.told}")
    check(await room.settings() == before, "saves nothing")


async def trips():
    """A press that saves nothing and asks for nothing new doesn't read the settings from the database again."""
    room = Room(permissions=discord.Permissions(view_channel=True, send_messages=True).value)
    await room.db.jar_set_enabled(G, True, 1, 1)
    await room.db.jar_set_goal(G, "Pizza", 400, GENERAL, False)
    reads = []
    real = room.db.jar_bundle

    async def counted(*args, **kwargs):
        reads.append(args)
        return await real(*args, **kwargs)

    async def reads_of(name, tab, act, expected, **kept):
        message = await room.open(tab, **kept)
        reads.clear()
        await act(message)
        check(len(reads) == expected, f"{name} reads the settings {len(reads)} time(s)")

    with patch.object(room.db, "jar_bundle", counted):
        for name, tab, act in (
            ("asking to turn it off", "overview", lambda m: click(m, "Turn off")),
            ("asking to end the goal", "goal", lambda m: click(m, "End goal")),
            ("asking to reset the jar", "reset", lambda m: click(m, "Reset the whole jar")),
            ("picking a member", "reset", lambda m: pick(m, "Pick a member", ALICE)),
            ("a missing permission", "overview", lambda m: click(m, "Switch to delete and fine")),
            ("a role that can't be used", "roles", lambda m: pick(m, "Pick the Potty Mouth role", POTTY)),
            ("a wrong money value", "fines", lambda m: fill(m, "Set money value", "lots")),
            ("a wrong price", "fines", lambda m: fill(m, "Set tier prices", "0", "1", "1")),
            ("a wrong tier", "words", lambda m: fill(m, "Add words", "pog", "9")),
            ("a wrong amount", "goal", lambda m: fill(m, "Change goal", "Cake", "-1")),
            ("a deleted channel", "channels", lambda m: pick(m, "Never listen here", 777)),
        ):
            await reads_of(name, tab, act, 0)
        await reads_of("Cancel", "overview", lambda m: click(m, "Cancel"), 0, pending_confirmation="turn_off")
        await reads_of("another section", "overview", lambda m: pick(m, "Go to a section", "words"), 1)
        await reads_of("a saved price", "fines", lambda m: fill(m, "Set tier prices", "2", "3", "4"), 1)

        # What another person changed since is on the next page that is read.
        message = await room.open("overview")
        await room.db.jar_set_enabled(G, False, 1, 1)
        await click(message, "Turn off")
        await click(message, "Cancel")
        check(button(message, "Turn off") is not None, "a question and its Cancel leave the page as it was")
        await pick(message, "Go to a section", "overview")
        check(button(message, "Turn on") is not None, "and going to a section shows what changed meanwhile")


async def exceptions():
    """More exceptions than one select holds can be removed page by page, or all of them at once after a question."""
    room = Room()
    await room.db.jar_set_channel_rule(G, [NEWS, *range(9000, 9030)], "exclude")
    message = await room.open("channels")
    await click(message, "Next exceptions")
    await pick(message, "Remove exceptions", 9029)
    check(len(room.rows("SELECT 1 FROM jar_channels")) == 30, "one on the second page is removed")
    await click(message, "Clear all exceptions")
    check(len(room.rows("SELECT 1 FROM jar_channels")) == 30, "clearing them all asks first")
    room.put("INSERT INTO jar_channels (guild_id, channel_id, rule) VALUES (999, 1, 'include')")
    await room.jar.state(G)
    await click(message, "Clear all exceptions")
    check(room.rows("SELECT guild_id FROM jar_channels") == [(999,)], "a yes clears this server's, and no other's")
    check(room.said[1] and G not in room.jar.states, f"and the jar hears of it at once ({room.said})")
    check(button(message, "Clear all exceptions").disabled, "with none left there is nothing to clear")


async def words_back():
    """Default words that were taken off can be put back from the Words tab, however many they are, and it says how many words are fined and which language each one is of."""
    room = Room()
    await room.db.jar_set_enabled(G, True, 1, 1)
    english = [key for key, language in jar.DEFAULT_LANGUAGE.items() if language == "en"]
    polish = next(key for key, language in jar.DEFAULT_LANGUAGE.items() if language == "pl")
    message = await room.open("words")
    check(picker(message, "Put default words back") is None, "with nothing taken off there is no menu for it")
    in_use = f"The jar fines **{len(english)}** words now."
    check(in_use in words(message.on_screen), "the tab says how many words are fined")
    for key in (*english[:30], polish):
        room.put(
            "INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, ?, 1)", G, key, jar.DEFAULT_TIERS[key]
        )
    room.put("INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, 'yeet', 2, 0)", G)

    message = await room.open("words")
    shown = words(message.on_screen)
    check(f"The jar fines **{len(english) - 29}** words now." in shown, "it counts what was removed and added")
    first = picker(message, "Put default words back")
    check(len(first.options) == 25, f"the menu has the first {len(first.options)}")
    await click(message, "Next words")
    second = picker(message, "Put default words back")
    options = {option.value: option for option in (*first.options, *second.options)}
    check(set(options) == {*english[:30], polish}, f"and the next page the rest ({len(second.options)})")
    check(options[polish].description.startswith("Polish"), f"each with its language ({options[polish].description})")
    back = second.options[0].value
    await room.jar.state(G)
    await pick(message, "Put default words back", back, english[40])
    left = await room.overrides()
    check(back not in left and len(left) == 31, f"the word that was picked is back at its own tier ({len(left)})")
    check(
        room.said[0].startswith("Put 1 word(s) back.") and jar.shown_word(english[40]) in room.said[0],
        f"and the notice says so, also of one that wasn't off ({room.said})",
    )
    check(room.said[1] and G not in room.jar.states, "and the jar fines it at once")

    room = Room()
    room.put("INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, 3, 1)", G, polish)
    shown = words((await room.open("words")).on_screen)
    check(
        f"{jar.shown_word(polish)} (Polish, off)" in shown.replace("\\", ""), "a word of a language that's off says so"
    )


async def where_it_listens():
    """Overview and Channels say where the jar listens by the tracking settings, also when that is nowhere, and Overview leads to the sections people come for."""
    room = Room()
    await room.db.jar_set_enabled(G, True, 1, 1)

    async def tabs():
        return [words((await room.open(tab)).on_screen) for tab in ("overview", "channels")]

    check(all("Tracking is off" in shown for shown in await tabs()), "with tracking off both tabs say so")
    await room.db.jar_set_channel_rule(G, [NEWS], "include")
    shown = await tabs()
    check(all("racking is off" in text and "nowhere" not in text for text in shown), "also with a channel of its own")
    room.put("DELETE FROM jar_channels")
    await room.db.add_watched_channels(G, [GENERAL, NEWS])
    check(all("2 channels and categories" in text for text in await tabs()), "with channels picked they say how many")
    check(all("racking is off" not in text for text in await tabs()), "and that tracking is off no more")
    await room.db.enable_whole_server(G)
    check(all("whole server" in text for text in await tabs()), "and with the whole server tracked, that")

    for label, section in (("Fines", "fines"), ("Words", "words"), ("Channels", "channels"), ("Goal", "goal")):
        message = await room.open()
        await click(message, label)
        check(room.shown.active_tab == section, f"Overview's {label} button goes to {room.shown.active_tab}")

    hint = "Manage Messages permission"
    check(hint not in (await tabs())[0], "no permission is asked for that WordCounter has")
    room = Room(permissions=discord.Permissions(view_channel=True, send_messages=True).value)
    check(hint in (await tabs())[0], "a missing Manage Messages is named before anyone picks to delete")
    await room.db.jar_update(G, delete_mode=1)
    check("can't delete" in (await tabs())[0], "and when the jar is set to delete")
    check(
        room.menu.denied_message == "Only the person who opened these settings can use them.",
        f"anyone else is told {room.menu.denied_message!r}",
    )


async def resets_during_an_analysis():
    """The Resets tab says when an analysis keeps resets off, and why, as the website does."""
    room = Room()
    running = set()
    room.cogs["AnalyzeChat"] = SimpleNamespace(running_guilds=running)
    buttons = ("Reset this member", "Reset the whole jar")
    for name, now, saved, text in (
        ("no analysis", False, None, None),
        ("a running one", True, None, "An analysis is running"),
        ("a saved one of past swears", False, "swears", "An interrupted analysis is saved"),
        ("a saved one of messages", False, "server", None),
    ):
        (running.add if now else running.discard)(G)
        room.put("DELETE FROM analysis_runs")
        if saved:
            room.put(
                "INSERT INTO analysis_runs (guild_id, kind, cutoff, started_at, totals) VALUES (?, ?, 1, 1, '{}')",
                G,
                saved,
            )
        message = await room.open("reset", reset_user_id=ALICE)
        shown = words(message.on_screen)
        check([button(message, label).disabled for label in buttons] == [text is not None] * 2, f"{name}: the buttons")
        found = [part for part in ("An analysis is running", "An interrupted analysis is saved") if part in shown]
        check(found == ([text] if text else []), f"{name}: the tab says {found}")


async def rankings():
    """/swearjar top marks the line of whoever ran it, and under a page that doesn't list them it says their place, in all four rankings."""
    room = Room()
    crowd = range(2000, 2014)
    for place, user_id in enumerate((*crowd, ALICE), start=1):
        room.put("INSERT INTO swears_users VALUES (?, ?, ?)", G, user_id, 100 - place)
    room.put("INSERT INTO jar_members (guild_id, user_id, balance, streak) VALUES (?, ?, 7, 3)", G, ALICE)
    room.put("INSERT INTO jar_members (guild_id, user_id, balance, streak) VALUES (?, ?, -7, 0)", G, BOB)

    async def shown(user_id, tab, page=0):
        board = SJ.JarTopPaginator(room.bot, room.guild, user_id, await room.settings())
        await board.load(tab)
        board.current_page = page
        box = await board.format_page(board.pages[page])
        return "\n".join(item.content for item in box.walk_children() if isinstance(item, discord.ui.TextDisplay))

    first, second = await shown(ALICE, "swears"), await shown(ALICE, "swears", 1)
    check(
        f"<@{ALICE}> is number 15." in first and "← you" not in first, f"their place is under page 1 ({first[-60:]!r})"
    )
    marked = [line for line in second.splitlines() if "← you" in line]
    check(len(marked) == 1 and "Alice" in marked[0], f"and their line marked on page 2 ({marked})")
    check("is number" not in second, "where it isn't said again")
    for tab, user_id, expected in (
        ("wallet", ALICE, True),
        ("streak", ALICE, True),
        ("debt", BOB, True),
        ("debt", ALICE, False),
    ):
        text = await shown(user_id, tab)
        check(("← you" in text) is expected and "is number" not in text, f"{tab}: marked for {user_id}: {expected}")


async def full_pages():
    """Every section and every question fits Discord's limits with everything it can hold, before anything has to be cut, with no ID used twice and no question answered by the button that asks it."""
    categories = range(5000, 5080)
    room = Room(
        permissions=discord.Permissions(view_channel=True, send_messages=True, manage_roles=True).value,
        channels=[HC.channel_payload("category", cid, name="*_" * 48 + str(cid)) for cid in categories],
    )
    room.cogs["AnalyzeChat"] = SimpleNamespace(running_guilds={G})
    await room.db.jar_set_enabled(G, True, 1, 1)
    await room.db.jar_update(
        G, currency="tokens", token_name="*" * 30, token_plural="_" * 30, tokens_per_unit=10_000, delete_mode=1
    )
    room.put("UPDATE jar_settings SET potty_role_id = ?, clean_role_id = ? WHERE guild_id = ?", HIGH, HIGH, G)
    await room.db.jar_set_channel_rule(G, categories[:40], "include")
    await room.db.jar_set_channel_rule(G, categories[40:], "exclude")
    await room.db.add_watched_channels(G, categories)
    defaults = list(jar.DEFAULT_TIERS.items())
    rows = [(key, tier, 1) for key, tier in defaults[::2]]
    rows += [(key, tier % 3 + 1, 0) for key, tier in defaults[1::2]]
    rows += [("_" * 36 + f"{number:04d}", 3, 0) for number in range(jar.OWN_WORDS_LIMIT)]
    for key, tier, gone in rows:
        room.put("INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, ?, ?)", G, key, tier, gone)
    await room.db.jar_set_goal(G, "*" * jar.GOAL_LABEL_LIMIT, 1_000_000_000, GENERAL, True)
    room.guild._channels.pop(GENERAL)

    message = await room.open("words")
    await fill(message, "Remove words", ", ".join(["_" * 80 + str(number) for number in range(12)]))
    banner = room.shown.status_banner
    check("Skipped" in banner[0], f"the longest notice is one of {len(banner[0])} characters")
    fullest, plain = {}, {}
    with patch("cogs.utils.menus.fit_container_text", lambda container: None):
        for section, _, _ in SJ.SECTIONS:
            for question in (None, *QUESTIONS.get(section, ())):
                for offset in (0, 25):
                    kept = {"removed_offset": offset, "exception_offset": offset, "reset_user_id": ALICE}
                    message = await room.open(
                        section,
                        pending_confirmation=question,
                        new_goal=("_" * jar.GOAL_LABEL_LIMIT, 1_000_000_000),
                        status_banner=banner,
                        **kept,
                    )
                    what = f"{section} {question or offset}"
                    box = room.menu.children[0]
                    items = [box, *box.walk_children()]
                    texts = [item.content for item in items if isinstance(item, discord.ui.TextDisplay)]
                    rows = [item for item in items if isinstance(item, discord.ui.ActionRow)]
                    ids = {item.custom_id: item for item in controls(message.on_screen)}
                    fullest[what] = (len(items), sum(map(len, texts)))
                    wrong = []
                    wrong += ["components"] if len(items) > 40 else []
                    wrong += ["text"] if sum(map(len, texts)) > TEXT_BUDGET else []
                    wrong += ["a row"] if any(len(row.children) > 5 for row in rows) else []
                    wrong += ["an ID twice"] if len(ids) != len(controls(message.on_screen)) else []
                    for item in ids.values():
                        options = getattr(item, "options", [])
                        long = [
                            o.label for o in options if max(map(len, (o.label, o.value, o.description or ""))) > 100
                        ]
                        wrong += ["a menu"] if len(options) > 25 or long else []
                        wrong += ["a label"] if len(getattr(item, "label", None) or "") > 80 else []
                    if question is None:
                        plain = ids
                    else:
                        labels = [getattr(item, "label", None) for item in ids.values()]
                        wrong += [] if "Cancel" in labels else ["the question isn't there"]
                        answers = [item for item in ids.values() if getattr(item, "label", None) not in (None, "Close")]
                        wrong += [
                            f"{item.label} was there before"
                            for item in answers
                            if item.custom_id in plain
                            and "language_" not in item.custom_id
                            and item.label != "Back to overview"
                        ]
                    check(not wrong, f"{what}: {fullest[what]} is within Discord's limits {wrong}")


async def picks():
    """Channels that are gone aren't saved as exceptions, an empty pick changes nothing, and what is said about the currency is so whichever one is shown."""
    room = Room()
    message = await room.open("channels")
    await pick(message, "Never listen here", 777)
    check(
        not room.rows("SELECT * FROM jar_channels") and not room.said[1], f"a deleted channel isn't saved ({room.said})"
    )
    await pick(message, "Never listen here", 777, NEWS)
    check(room.rows("SELECT channel_id, rule FROM jar_channels") == [(NEWS, "exclude")], "one that is there is")
    check(f"<#{NEWS}>" in room.said[0] and "777" not in room.said[0], f"and the notice names only that ({room.said})")
    check("1 channel" in room.said[0], "and says how many couldn't be used")
    room.put("INSERT INTO jar_channels (guild_id, channel_id, rule) VALUES (?, 777, 'include')", G)
    message = await room.open("channels")
    await pick(message, "Remove exceptions", 777)
    check(
        room.rows("SELECT channel_id FROM jar_channels") == [(NEWS,)], "an exception for a deleted one can be removed"
    )
    for placeholder in ("Never listen here", "Remove exceptions"):
        await pick(message, placeholder)
        check(" in ." not in room.said[0] and " for ." not in room.said[0], f"an empty pick says {room.said}")

    message = await room.open("fines")
    await pick(message, "Show fines as", "shells")
    check((await room.settings())["currency"] == "money", "a currency there isn't is not saved")
    opened = await room.open("fines")
    await pick(opened, "Show fines as", "tokens")
    form = await click(opened, "Set token names")
    await room.db.jar_update(G, currency="money")
    for field, answer in zip(form.response.modal.inputs, ("Coin", "Coins", "5"), strict=True):
        field._value = answer
    await opened.submit(form).done()
    check(
        room.said == ("Token names saved: Coin / Coins, 5 per unit.", True),
        f"token names saved while fines show as money: {room.said}",
    )
    await fill(opened, "Set money value", "0.3")
    check(room.said == ("Money value saved: $0.30 per unit.", True), f"a money value: {room.said}")


async def goal_questions():
    """A yes ends the goal the question was about, never one that took its place meanwhile."""
    room = Room()

    def goal(label, started):
        room.put(
            "REPLACE INTO jar_goals (guild_id, label, target, channel_id, ping, progress, started_at) VALUES (?, ?, 400, NULL, 0, 8, ?)",
            G,
            label,
            started,
        )

    async def saved():
        row = await room.db.jar_goal(G)
        return row and row["label"]

    goal("Pizza", 1.0)
    message = await room.open("goal")
    await click(message, "End goal")
    check("Pizza" in words(message.on_screen).split("End this goal?")[-1], "the question names the goal it ends")
    # As exact as the clock gives it.
    goal("Boat", 1767167999.1234567)
    await click(message, "End goal")
    check(await saved() == "Boat", f"a yes about one goal doesn't end another ({await saved()})")
    check("Boat" in words(message.on_screen).split("End this goal?")[-1], "the question is asked about that one")
    await click(message, "End goal")
    check(await saved() is None and room.said[0] == "Goal ended.", f"and a second yes ends it ({room.said})")

    # Somebody else's goal is set, and collects something, between the look at the goal and the write.
    message = await room.open("goal")
    real = room.db.jar_set_goal

    async def too_late(*args, **kwargs):
        goal("Canoe", 3.0)
        return await real(*args, **kwargs)

    with patch.object(room.db, "jar_set_goal", too_late):
        await fill(message, "Set a goal", "Cake", "50")
    check(await saved() == "Canoe", f"a goal nobody was asked about isn't replaced ({await saved()})")
    check("Canoe" in words(message.on_screen) and button(message, "Replace goal"), "the question is asked about it")
    await click(message, "Replace goal")
    check(await saved() == "Cake", f"and a yes replaces it ({await saved()})")


async def goal_amounts():
    """A goal is saved for the amount that was typed, or that its question named, in the currency the server has by then."""
    room = Room()

    async def saved():
        row = await room.db.jar_goal(G)
        return row and (row["label"], row["target"], row["progress"])

    # The form was opened for another currency than the server has when it is sent.
    message = await room.open("goal")
    opened = await click(message, "Set a goal")
    for field, answer in zip(opened.response.modal.inputs, ("Trip", "50"), strict=True):
        field._value = answer
    await room.db.jar_update(G, currency="tokens", token_name="Pog", token_plural="Pogs", tokens_per_unit=5)
    await message.submit(opened).done()
    check(await saved() is None, f"dollars typed aren't saved as tokens ({await saved()})")
    check("currency" in room.said[0] and not room.said[1], f"and the panel says why ({room.said})")
    await fill(message, "Set a goal", "Trip", "50")
    check(await saved() == ("Trip", 10, 0) and "50 Pogs" in room.said[0], f"typed again it is saved ({room.said})")

    # What a unit is worth changes while the form, or the question, is open.
    message = await room.open("goal")
    opened = await click(message, "Change goal")
    for field, answer in zip(opened.response.modal.inputs, ("Trip", "50"), strict=True):
        field._value = answer
    await room.db.jar_update(G, tokens_per_unit=10)
    await message.submit(opened).done()
    check(await saved() == ("Trip", 5, 0) and "50 Pogs" in room.said[0], f"50 typed stays 50 ({await saved()})")
    room.put("UPDATE jar_goals SET label = 'Pizza', target = 400, progress = 8")
    message = await room.open("goal")
    await fill(message, "Change goal", "Cake", "50")
    await room.db.jar_update(G, tokens_per_unit=20)
    await click(message, "Replace goal")
    check(await saved() == ("Pizza", 400, 8), f"a yes to 50 doesn't set a goal of 100 ({await saved()})")
    check("currency changed" in room.said[0] and not room.said[1], f"and the panel says why ({room.said})")


async def changed_elsewhere():
    """A panel that is out of date doesn't undo or misname what somebody else changed meanwhile, and an own copy of a default word follows the tier it is given."""
    other = 407
    room = Room(roles=[HC.role_payload(other, 1, name="Other")])
    await room.db.jar_set_roles(G, potty_role_id=POTTY)
    message = await room.open("roles")
    await room.db.jar_set_roles(G, potty_role_id=other)
    await click(message, "Clear Potty Mouth role")
    check(
        f"<@&{other}> keep it" in room.said[0] and f"<@&{POTTY}>" not in room.said[0],
        f"the notice names the role that was saved ({room.said[0]})",
    )

    message = await room.open("fines")
    opened = await click(message, "Set tier prices")
    await room.db.jar_update(G, tier3=77)
    for field, answer in zip(opened.response.modal.inputs, ("9", None, None), strict=True):
        field._value = field.default if answer is None else answer
    await message.submit(opened).done()
    settings = await room.settings()
    check((settings["tier1"], settings["tier3"]) == (9, 77), f"a price nobody touched in the form stays ({settings})")

    await room.db.jar_set_language(G, "polish", False)
    message = await room.open("words")
    await fill(message, "Add words", "dupa", "3")
    await room.db.jar_set_language(G, "polish", True)
    await fill(message, "Add words", "dupa", "1")
    bundle = await room.db.jar_bundle(G)
    matcher = matcher_for(tuple(bundle["overrides"]), jar.languages_for(bundle["settings"]))
    check(matcher.find("dupa") == [1], f"a word added again is in the tier it was given ({matcher.find('dupa')})")
    check(room.said == ("Moved 1 word(s) to Mild.", True), f"and the panel says so ({room.said})")
    before = await room.overrides()
    await fill(message, "Add words", " , ,", "1")
    check(
        room.said == ("Nothing changed, because no word was typed.", False) and await room.overrides() == before,
        f"a form with only commas in it: {room.said}",
    )

    # The channel the goal has already can be picked again, also when nothing can be posted in it.
    muted = 34
    room = Room(channels=[HC.channel_payload("text", muted, overwrites=[HC.overwrite(HC.GUILD, deny=1 << 11)])])
    room.guild.get_role(HC.ADMIN_ROLE)._permissions = discord.Permissions(view_channel=True, send_messages=True).value
    await room.db.jar_set_goal(G, "Pizza", 400, muted, False)
    message = await room.open("goal")
    await pick(message, "Channel to announce it in", muted)
    check(
        not room.said[1] and "can't send messages" in room.said[0],
        f"the notice says nothing will be posted: {room.said}",
    )


async def every_word_on_a_page():
    """The list of the server's own words shows each of them on some page, however long they are."""
    room = Room()
    keys = [f"{'_' * 36}{number:04d}" for number in range(130)]
    for key in keys:
        room.put("INSERT INTO jar_words (guild_id, word, tier, removed) VALUES (?, ?, 3, 0)", G, key)
    await room.open("words")
    with patch.object(SJ, "ButtonPaginator") as paginator:
        paginator.return_value.start = AsyncMock()
        await room.menu._view_list(SJ.YOURS)(SimpleNamespace(user=room.admin))
    pages = [words(page) for page in paginator.call_args.args[0]]
    missing = [key for key in keys if not any(key[-4:] in page for page in pages)]
    check(not missing, f"{len(missing)} of {len(keys)} words are on no page")
    check(max(map(len, pages)) <= TEXT_BUDGET, f"the longest page has {max(map(len, pages))} characters")


async def quiet(self, interaction, error, item):
    """Stands in for the error report."""


async def broken(self):
    raise ConnectionError("the database is gone")


PARTS = (
    questions_need_a_second_look,
    cache,
    word_edits,
    goals,
    the_resets,
    roles,
    role_health,
    long_lists,
    late_presses,
    forms,
    trips,
    picks,
    exceptions,
    words_back,
    where_it_listens,
    resets_during_an_analysis,
    rankings,
    full_pages,
    goal_questions,
    goal_amounts,
    changed_elsewhere,
    every_word_on_a_page,
)


async def main():
    for part in PARTS:
        try:
            async with asyncio.timeout(30):
                await part()
        except Exception as error:
            check(False, f"{part.__name__} ended early: {type(error).__name__}: {error}")


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{len(FAILS)} failure(s)" if FAILS else "\nALL PASS")
    sys.exit(1 if FAILS else 0)
