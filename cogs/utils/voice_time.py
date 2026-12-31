"""Voice time: who counts in a voice channel right now, the open stretches of time being counted, and how a stretch is split into the days and months it is saved under.

Pure, with no Discord objects and no database, so the voice cog (cogs/voice.py), the banner and the checks all apply the same rules. The cog describes each voice or stage channel as a `Room`, asks `counted` who counts there by the server's settings, and hands that to `Ledger.settle`, which closes the stretches of members who stopped counting (or moved) and opens stretches for those who started. A closed stretch becomes a `Credit`, and `pieces` cuts it at the server's midnights and at the start of each UTC month, so the seconds land in the same day and month tables as the message counts. Only durations and the channel are kept, never anything said or heard.
"""

from __future__ import annotations
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from collections.abc import Iterable

# How often the open stretches are saved, so the leaderboards stay close to live and a crash loses at most this much.
CHECKPOINT_SECONDS = 300
# The longest stretch one credit may hold. Every open stretch is saved each CHECKPOINT_SECONDS, so a longer one means the program stood still (a suspended machine), and nobody knows who was in a call meanwhile.
MAX_CREDIT_SECONDS = 3 * CHECKPOINT_SECONDS


@dataclass(frozen=True, slots=True)
class Listener:
    """A member in a voice channel, as far as the rules need: muted or deafened by themselves or by the server's staff."""

    user_id: int
    role_ids: frozenset[int] = frozenset()
    bot: bool = False
    muted: bool = False
    deafened: bool = False


@dataclass(frozen=True, slots=True)
class Room:
    """A voice or stage channel: `tracked` is whether the server's channel rules count there (and tracking is on), `afk` whether it is the server's AFK channel."""

    channel_id: int
    members: tuple[Listener, ...] = ()
    tracked: bool = True
    afk: bool = False


@dataclass(frozen=True, slots=True)
class Credit:
    """A finished stretch of counted time. `started` and `ended` are on the clock the ledger is given, a steady one (`time.monotonic`), so setting the host's clock never adds or loses voice time."""

    guild_id: int
    user_id: int
    channel_id: int
    started: float
    ended: float


def counted(settings: Any, room: Room, blocked: Iterable[int] = ()) -> set[int]:
    """The members whose time counts in this room now, by the server's settings (`rules.GuildRules`). Bots never count and are never company; the AFK channel and channels the server doesn't count never count; the roles and members the server doesn't count are left out, and so are banned users (`blocked`). Someone deafened counts only when `voice_count_deafened` is on, someone muted but still hearing only when `voice_count_muted` is on, and someone with no other person in the channel only when `voice_count_alone` is on."""
    if not settings.track_voice or not room.tracked or room.afk:
        return set()
    people = [member for member in room.members if not member.bot]
    if len(people) < 2 and not settings.voice_count_alone:
        return set()
    blocked = set(blocked)
    out: set[int] = set()
    for member in people:
        if member.user_id in blocked or member.user_id in settings.ignored_users:
            continue
        if member.role_ids & settings.ignored_roles:
            continue
        if member.deafened and not settings.voice_count_deafened:
            continue
        if member.muted and not member.deafened and not settings.voice_count_muted:
            continue
        out.add(member.user_id)
    return out


@dataclass(slots=True)
class _Stretch:
    channel_id: int
    started: float


class Ledger:
    """The stretches being counted now, one per (server, member), in memory only. Every method is synchronous, so the cog changes the ledger between two awaits and two events can never interleave inside it; the credits it returns are saved afterwards, and since credits only add, their order doesn't matter."""

    def __init__(self) -> None:
        self._open: dict[tuple[int, int], _Stretch] = {}
        self._rooms: dict[tuple[int, int], set[int]] = {}

    def __len__(self) -> int:
        return len(self._open)

    def channel_of(self, guild_id: int, user_id: int) -> int | None:
        stretch = self._open.get((guild_id, user_id))
        return stretch.channel_id if stretch else None

    def open_in(self, guild_id: int) -> dict[int, int]:
        """{member: channel} for the stretches open in one server."""
        return {user: stretch.channel_id for (guild, user), stretch in self._open.items() if guild == guild_id}

    def guilds(self) -> set[int]:
        return {guild for guild, _ in self._open}

    def _close(self, guild_id: int, user_id: int, now: float) -> Credit | None:
        stretch = self._open.pop((guild_id, user_id), None)
        if stretch is None:
            return None
        room = self._rooms.get((guild_id, stretch.channel_id))
        if room is not None:
            room.discard(user_id)
            if not room:
                del self._rooms[(guild_id, stretch.channel_id)]
        return Credit(guild_id, user_id, stretch.channel_id, stretch.started, now)

    def _start(self, guild_id: int, user_id: int, channel_id: int, now: float) -> None:
        self._open[(guild_id, user_id)] = _Stretch(channel_id, now)
        self._rooms.setdefault((guild_id, channel_id), set()).add(user_id)

    def settle(self, guild_id: int, channel_id: int, counting: set[int], now: float) -> list[Credit]:
        """Makes one channel's open stretches match who counts there now: closes those of members who no longer count there (they left, moved, were deafened...) and opens one for each member who started counting there, closing the stretch they had in another channel first, so a move is never counted twice or dropped."""
        credits: list[Credit] = []
        for user_id in list(self._rooms.get((guild_id, channel_id), ())):
            if user_id not in counting:
                credit = self._close(guild_id, user_id, now)
                if credit is not None:
                    credits.append(credit)
        for user_id in counting:
            stretch = self._open.get((guild_id, user_id))
            if stretch is not None and stretch.channel_id == channel_id:
                continue
            if stretch is not None:
                credit = self._close(guild_id, user_id, now)
                if credit is not None:
                    credits.append(credit)
            self._start(guild_id, user_id, channel_id, now)
        return credits

    def settle_guild(self, guild_id: int, rooms: dict[int, set[int]], now: float) -> list[Credit]:
        """Makes a whole server's stretches match `rooms` ({channel: who counts there}): the stretches in a channel it doesn't list (an empty or deleted one) are closed too. Used after a reconnect, when events may have been missed, and at each checkpoint, so a change of settings or roles takes effect."""
        credits: list[Credit] = []
        for (guild, channel_id), users in list(self._rooms.items()):
            if guild == guild_id and channel_id not in rooms:
                for user_id in list(users):
                    credit = self._close(guild_id, user_id, now)
                    if credit is not None:
                        credits.append(credit)
        # Every channel is settled at the same `now`, so the order doesn't matter: a member who moved is closed in the old channel by whichever settle reaches them first.
        for channel_id, counting in rooms.items():
            credits += self.settle(guild_id, channel_id, counting, now)
        return credits

    def checkpoint(self, now: float, guild_id: int | None = None) -> list[Credit]:
        """Credits every open stretch (or one server's) up to `now` and keeps it open from `now`, so time is saved as it goes."""
        credits: list[Credit] = []
        for (guild, user_id), stretch in self._open.items():
            if guild_id is not None and guild != guild_id:
                continue
            if now > stretch.started:
                credits.append(Credit(guild, user_id, stretch.channel_id, stretch.started, now))
                stretch.started = now
        return credits

    def close_guild(self, guild_id: int, now: float) -> list[Credit]:
        """Closes and credits every stretch in one server (WordCounter left it, or an outage hides it)."""
        return [
            credit
            for guild, user_id in list(self._open)
            if guild == guild_id and (credit := self._close(guild, user_id, now)) is not None
        ]

    def close_all(self, now: float) -> list[Credit]:
        """Closes and credits every stretch, at shutdown."""
        return [
            credit for guild, user_id in list(self._open) if (credit := self._close(guild, user_id, now)) is not None
        ]

    def forget(self, target_id: int) -> int:
        """Drops, without crediting, every stretch of a user or of a server, for a data deletion or a reset. Returns how many it dropped."""
        gone = [key for key in self._open if target_id in key]
        for guild, user_id in gone:
            self._close(guild, user_id, 0.0)
        return len(gone)

    def forget_where(self, guild_id: int, user_id: int | None = None, channel_id: int | None = None) -> int:
        """Drops, without crediting, the stretches a reset of counts clears: one server's, or only one member's or one channel's or both. Returns how many it dropped."""
        gone = [
            (guild, user)
            for (guild, user), stretch in self._open.items()
            if guild == guild_id
            and (user_id is None or user == user_id)
            and (channel_id is None or stretch.channel_id == channel_id)
        ]
        for guild, user in gone:
            self._close(guild, user, 0.0)
        return len(gone)


def with_voice_months(months: list[dict[str, Any]], voice_months: dict[tuple[int, int], int]) -> list[dict[str, Any]]:
    """A member's months (`get_user_monthly_breakdown`'s records) with each month's voice seconds as `voice`, and a record added for each month they spent time in voice but sent nothing counted, newest first, so voice time alone still has its month."""
    have = {(month["year"], month["month"]) for month in months}
    added = [
        {
            "year": year,
            "month": month,
            "words": 0,
            "messages": 0,
            "attachments": 0,
            "emojis": 0,
            "keywords": {},
            "channels": {},
        }
        for (year, month), seconds in voice_months.items()
        if seconds > 0 and (year, month) not in have
    ]
    return sorted(
        ({**month, "voice": voice_months.get((month["year"], month["month"]), 0)} for month in months + added),
        key=lambda month: (month["year"], month["month"]),
        reverse=True,
    )


def forget_voice(bot: Any, guild_id: int, user_id: int | None = None, channel_id: int | None = None) -> None:
    """Drops the open voice stretches a reset of counts clears (`VoiceTime.forget_where`), if the voice time cog is loaded. The resets (resets.py) call it before their delete and again after it, as they do the swear jar's `forget`, so time from before the reset is never saved after it; a member still in a call starts a new stretch at the next settle."""
    cog = bot.get_cog("VoiceTime")
    if cog is not None:
        cog.forget_where(guild_id, user_id, channel_id)


def on_calendar(credit: Credit, now: float, wall: float) -> tuple[int, int]:
    """When a credit's stretch began and ended in Unix seconds, for `pieces`, from the ledger's clock (`now`) and the host's (`wall`) at this moment. Its whole seconds are counted from the floor of both ends, so stretches that follow each other never lose or double one."""
    ended = int(wall - (now - credit.ended))
    return ended - (int(credit.ended) - int(credit.started)), ended


def pieces(started: float, ended: float, utc_offset: int = 0) -> list[tuple[int, int, int, int]]:
    """A stretch between two Unix times as [(year, month, day, seconds)]: cut at each midnight of the server's time zone (`utc_offset` minutes from UTC, the `day` as YYYYMMDD, like the daily message counts) and at the start of each UTC month (the month, like the monthly message counts). A stretch longer than MAX_CREDIT_SECONDS is cut to its last MAX_CREDIT_SECONDS."""
    end = int(ended)
    start = max(int(started), end - MAX_CREDIT_SECONDS)
    out: list[tuple[int, int, int, int]] = []
    shift = timedelta(minutes=utc_offset)
    moment = start
    while moment < end:
        utc = datetime.fromtimestamp(moment, UTC)
        local = utc + shift
        next_midnight = datetime(local.year, local.month, local.day, tzinfo=UTC) + timedelta(days=1) - shift
        next_month = datetime(utc.year + utc.month // 12, utc.month % 12 + 1, 1, tzinfo=UTC)
        cut = min(end, int(next_midnight.timestamp()), int(next_month.timestamp()))
        out.append((utc.year, utc.month, local.year * 10000 + local.month * 100 + local.day, cut - moment))
        moment = cut
    return out


def duration(seconds: int) -> str:
    """Voice time as people read it: "45s", "12m", "3h 05m", "1,204h 10m"."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours:,}h {minutes:02d}m"
