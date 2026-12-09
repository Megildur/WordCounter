"""Stand-ins the offline checks share for WordCounter's SessionPool and the locks WordCounterDatabase makes in __init__."""

import asyncio
import contextvars
import weakref


class StandIn:
    """Stands in for SessionPool over one fixed session: each block sets `owner.db` to it for the task that opened it, as the real pool does, and clears it at the end."""

    def __init__(self, owner, session):
        self.owner = owner
        self.session = session
        self.blocks = 0

    async def __aenter__(self):
        self.blocks += 1
        self.owner.db = self.session
        return self.session

    async def __aexit__(self, *exc):
        self.owner.db = None
        return False


def locks(target):
    """Gives an object built without WordCounterDatabase.__init__ (or a mixin's test store) the session variable and the locks the database layer reads."""
    target.session_var = contextvars.ContextVar("wc_db_session", default=None)
    target._connect_lock = asyncio.Lock()
    target._flush_lock = asyncio.Lock()
    target._guild_locks = weakref.WeakValueDictionary()
    return target
