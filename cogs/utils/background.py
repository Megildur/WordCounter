"""When a cog's loops begin, and stopping its loops and tasks at unload and waiting for them to end. Botzilla's Source/Utils/Background.py has the same `spread_loops`, `ends_within`, `time_left`, `log_failure`, `wait_ended`, `cancel_loop` and `Background`, which holds the tasks nobody waits for.

`spread_loops(cog)`, which `MyBot.add_cog` calls for every cog, gives each of its `tasks.Loop`s its own moment to begin, up to LOOP_SPREAD_SECONDS after it is started. A cog whose loop has to run straight away names it: `loops_at_once = ("minute",)`.

A cog's `cog_unload` saves what it holds only after the loops and tasks it cancels have ended, so a run cut off mid-write finishes its clean-up (a flush puts its counts back, a voice checkpoint settles its stretches) before the last save takes them and before the database closes:

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.checkpoint)
        await self.save_what_is_held()

That save is bounded too (`save_within`, or `hand_over` for counts the database already holds), so a database that stopped answering can't hold up the shutdown.
"""

import asyncio
import contextlib
import contextvars
import itertools
import logging
from collections.abc import Coroutine, Iterable, Iterator
from typing import Any

from discord.ext import commands
from discord.ext import tasks as discord_tasks

from cogs.utils import discord_shims

log = logging.getLogger(__name__)

# How long an unload waits for the tasks it cancelled to end. A cancelled task usually ends at once; one that doesn't (a step that ignores cancellation) is left behind and logged, so one stuck task can't hold up the whole shutdown, which has to end before the host kills the process.
STOP_SECONDS = 1.0
# How long an unload waits for the counts it put with the database's waiting ones to be written (`hand_over`). Short, because a write cut off here puts its counts back with the waiting ones. Only a commit that has begun can't be taken back: it gets a moment more to end (database.COMMIT_WAIT_SECONDS), and one that doesn't is logged there and its counts dropped, since they may have been saved.
HAND_OVER_SECONDS = 0.25
# How long a save that ran out of its time gets to put its counts back, or to let the commit it had sent end: a little more than database.COMMIT_WAIT_SECONDS.
CUT_OFF_SECONDS = 0.6
# When the waits of this file have to be over, by the event loop's clock (`ends_within`).
_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("unload_deadline", default=None)
# How long after its start a loop may have its first turn (`spread_loops`), and how many loops have been given a moment so far.
LOOP_SPREAD_SECONDS = 25.0
_spread = itertools.count()
# The share of the spread from one loop's moment to the next one's. Steps of the golden ratio, taken around and around, fill the spread evenly however many loops there are.
GOLDEN_STEP = (5**0.5 - 1) / 2
# The wait before a loop's first turn; the checks replace it.
pause = asyncio.sleep


def spread_loops(cog: commands.Cog) -> None:
    """Gives each `tasks.Loop` of a cog that isn't running yet its own wait before its first turn, never longer than the loop's period. The loops wait for the bot to be ready, so without it they would all ask for a database connection in the same moment, and again whenever their turns meet: discord.py counts the turns from the end of `before_loop`, which is why the wait goes there, after the loop's own."""
    names = {
        name
        for kind in type(cog).__mro__
        for name, value in vars(kind).items()
        if isinstance(value, discord_tasks.Loop)
    }
    for name in sorted(names.difference(getattr(cog, "loops_at_once", ()))):
        # Read through the cog, which makes its own copy of the loop.
        _begin_later(getattr(cog, name))


def _begin_later(loop: discord_tasks.Loop) -> None:
    period = (loop.hours or 0) * 3600 + (loop.minutes or 0) * 60 + (loop.seconds or 0)
    seconds = next(_spread) * GOLDEN_STEP % 1 * min(LOOP_SPREAD_SECONDS, period)
    own_wait = discord_shims.before_loop_of(loop)

    async def wait(*args: Any) -> None:
        if own_wait is not None:
            await own_wait(*args)
        await pause(seconds)

    loop.before_loop(wait)


@contextlib.contextmanager
def ends_within(seconds: float) -> Iterator[None]:
    """Gives every wait of this file inside the block, and in the tasks started in it, one deadline to share, `seconds` from now or the one already set when that is earlier."""
    deadline = asyncio.get_running_loop().time() + seconds
    outer = _deadline.get()
    token = _deadline.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _deadline.reset(token)


def time_left(timeout: float) -> float:
    """`timeout`, or what is left until the deadline of `ends_within` when that is less (never below 0, which still lets a cancelled task take its turn)."""
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    return max(0.0, min(timeout, deadline - asyncio.get_running_loop().time()))


def log_failure(task: asyncio.Task, what: str) -> None:
    """Logs what an ended task raised, unless somebody has read it by now (the task's own done callback, say). asyncio keeps `_log_traceback` true until then, and would report the error itself, without saying whose it was, when the task's memory is freed."""
    if not task.cancelled() and getattr(task, "_log_traceback", True) and (error := task.exception()) is not None:
        log.error("%s failed", what, exc_info=error)


async def wait_ended(tasks: Iterable[asyncio.Task | None], what: str, timeout: float | None = None) -> None:
    """Waits up to `timeout` (STOP_SECONDS when None) for tasks that were cancelled to end, and logs what they raised instead of raising it. The current task is skipped, so a task may stop itself."""
    current = asyncio.current_task()
    pending = {task for task in tasks if task is not None and task is not current and not task.done()}
    if not pending:
        return
    timeout = time_left(STOP_SECONDS if timeout is None else timeout)
    ended, still = await asyncio.wait(pending, timeout=timeout)
    for task in ended:
        log_failure(task, f"One {what} task")
    if still:
        log.warning("%d %s task(s) were still running %.1f s after being stopped", len(still), what, timeout)


async def close_all(tasks: Iterable[asyncio.Task | None], what: str, timeout: float | None = None) -> None:
    """Cancels tasks and waits for them to end, as `wait_ended` does. The current task is left alone, so the one that asks for the close carries on."""
    current = asyncio.current_task()
    stopping = [task for task in tasks if task is not None and task is not current]
    for task in stopping:
        task.cancel()
    await wait_ended(stopping, what, timeout)


def log_spawned(task: asyncio.Task) -> None:
    """The done callback of a task nobody waits for: logs what it raised with the name of the function it ran."""
    log_failure(task, f"Background task {getattr(task.get_coro(), '__qualname__', task.get_name())}")


class Background:
    """Holds tasks that nobody waits for until they end, because asyncio itself keeps only weak references to them."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def __len__(self) -> int:
        return len(self._tasks)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Starts `coro` on a task and returns it. What it raises is logged."""
        # The task may outlive the unload or the last save that starts it, so it doesn't take over their deadline.
        context = contextvars.copy_context()
        context.run(_deadline.set, None)
        task = asyncio.get_running_loop().create_task(coro, context=context)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(log_spawned)
        return task

    async def let_finish(self, timeout: float) -> None:
        """Gives the running tasks up to `timeout` to end on their own, then stops the rest as close_all does."""
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=time_left(timeout))
        await self.close_all()

    async def close_all(self, timeout: float | None = None) -> None:
        """Cancels every task and waits up to `timeout` (STOP_SECONDS when None) for them to end."""
        await close_all(list(self._tasks), "background", timeout)


async def save_within(save: Coroutine[Any, Any, None], what: str, timeout: float) -> None:
    """Runs a save for up to `timeout` and raises what it raises, or TimeoutError when it was cut off. It runs on a task of its own, so with no time left it still takes its first step, up to where it first waits. One that was cut off gets CUT_OFF_SECONDS to end, and one still running after that is left behind and logged."""
    timeout = time_left(timeout)
    task = asyncio.create_task(save)
    try:
        await asyncio.wait({task}, timeout=timeout)
    finally:
        # Cut off, by the limit or because the caller was cancelled.
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=CUT_OFF_SECONDS)
            if not task.done():
                log.warning("Saving the last %s was still running %.1f s after it was cut off", what, CUT_OFF_SECONDS)
    if not task.done() or task.cancelled():
        raise TimeoutError
    task.result()


async def hand_over(save: Coroutine[Any, Any, None], what: str, timeout: float | None = None) -> None:
    """Waits up to `timeout` (HAND_OVER_SECONDS when None) for an unload's last write of counts that go with the database's waiting ones in its first step. One that fails or runs out of time is logged, not raised: what it didn't send stays with the waiting counts, for the next write or, at shutdown, the database's last one."""
    timeout = time_left(HAND_OVER_SECONDS if timeout is None else timeout)
    try:
        await save_within(save, what, timeout)
    except TimeoutError:
        # Not called a loss: a commit that had begun may still have got through, and everything else waits for the next write.
        log.info("The last %s took longer than %.2f s to write as its module unloaded", what, timeout)
    except Exception as error:
        log.warning("The last %s couldn't be written as its module unloaded (%s)", what, type(error).__name__)


async def cancel_loop(loop: Any, timeout: float | None = None) -> None:
    """Cancels a `tasks.Loop` and waits for the run it cut off to end."""
    task = loop.get_task()
    loop.cancel()
    await wait_ended([task], f"loop {getattr(loop.coro, '__qualname__', 'loop')}", timeout)
