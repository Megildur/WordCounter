"""Stopping a cog's loops and tasks at unload, and waiting for them to end. Botzilla's Source/Utils/Background.py has the same `wait_ended` and `cancel_loop`.

A cog's `cog_unload` saves what it holds only after the loops and tasks it cancels have ended, so a run cut off mid-write finishes its clean-up (a flush puts its counts back, a voice checkpoint settles its stretches) before the last save takes them and before the database closes:

    async def cog_unload(self) -> None:
        await background.cancel_loop(self.checkpoint)
        await self.save_what_is_held()
"""

import asyncio
import logging
from collections.abc import Iterable
from typing import Any

log = logging.getLogger(__name__)

# How long an unload waits for the tasks it cancelled to end. A cancelled task usually ends at once; one that doesn't (a step that ignores cancellation) is left behind and logged, so one stuck task can't hold up the whole shutdown, which has to end before the host kills the process.
STOP_SECONDS = 1.5


async def wait_ended(tasks: Iterable[asyncio.Task | None], what: str, timeout: float = STOP_SECONDS) -> None:
    """Waits up to `timeout` for tasks that were cancelled to end, without raising what they raised. The current task is skipped, so a task may stop itself."""
    current = asyncio.current_task()
    pending = {task for task in tasks if task is not None and task is not current and not task.done()}
    if not pending:
        return
    _, still = await asyncio.wait(pending, timeout=timeout)
    if still:
        log.warning("%d %s task(s) were still running %.1f s after being stopped", len(still), what, timeout)


async def cancel_loop(loop: Any, timeout: float = STOP_SECONDS) -> None:
    """Cancels a `tasks.Loop` and waits for the run it cut off to end."""
    task = loop.get_task()
    loop.cancel()
    await wait_ended([task], f"loop {getattr(loop.coro, '__qualname__', 'loop')}", timeout)
