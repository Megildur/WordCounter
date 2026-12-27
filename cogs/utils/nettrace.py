"""Log lines that say which phase of a request to Discord was slow: looking up its address, opening the connection, or waiting for its answer.

A press answered a second or two late shows "This interaction failed" even though nothing in the bot was slow. `trace_config` is handed to discord.py as `http_trace`, and writes a line only for a phase that took too long, whether it ended well or the request failed in it, naming the host and the kind of request but never the IDs or tokens in its address.
"""

from __future__ import annotations
import logging
import time
from typing import Any
from urllib.parse import urlsplit
import aiohttp

log = logging.getLogger(__name__)

LOOKUP_SLOW = 1.0
CONNECT_SLOW = 1.0
REQUEST_SLOW = 2.0


# How many parts of an address after each of these names are left out whatever they look like: IDs, tokens, codes and file names.
_PRIVATE_AFTER = {"webhooks": 2, "interactions": 2, "invites": 1, "templates": 1, "attachments": 3}
# Discord's own names for kinds of request that are as long as a token can be.
_NAMES = {
    "active-threads",
    "activity-instances",
    "auto-moderation",
    "incident-actions",
    "member-counts",
    "member-verification",
    "role-connections",
    "scheduled-events",
    "send-soundboard-sound",
    "soundboard-default-sounds",
    "soundboard-sounds",
    "stage-instances",
    "sticker-packs",
    "subscriptions",
    "thread-members",
    "welcome-screen",
}


def route_of(url: Any) -> str:
    """The host and path of a request for the log, without the parts that can be an ID or a secret: what follows a webhook, an interaction or an invite, every number, and every long part that isn't one of Discord's own names."""
    parts = urlsplit(str(url))
    path = []
    private = 0
    for segment in parts.path.split("/"):
        number = segment.isascii() and segment.isdigit()
        path.append("…" if private or number or (len(segment) > 12 and segment not in _NAMES) else segment)
        private = private - 1 if private else _PRIVATE_AFTER.get(segment, 0)
    return f"{parts.hostname or ''}{'/'.join(path)}"


def _since(context: Any, name: str) -> float:
    return time.monotonic() - getattr(context, name, time.monotonic())


def _host(context: Any) -> str:
    return getattr(context, "host", None) or "an unknown host"


def trace_config() -> aiohttp.TraceConfig:
    trace = aiohttp.TraceConfig()

    async def lookup_start(session: Any, context: Any, params: Any) -> None:
        context.lookup_started = time.monotonic()
        context.looking_up = True

    async def lookup_end(session: Any, context: Any, params: Any) -> None:
        context.looking_up = False
        took = _since(context, "lookup_started")
        if took >= LOOKUP_SLOW:
            log.warning("Looking up the address of %s took %.1f s", params.host, took)

    async def connect_start(session: Any, context: Any, params: Any) -> None:
        context.connect_started = time.monotonic()
        context.connecting = True

    async def connect_end(session: Any, context: Any, params: Any) -> None:
        context.connecting = False
        took = _since(context, "connect_started")
        if took >= CONNECT_SLOW:
            log.warning("Opening a connection to %s took %.1f s", _host(context), took)

    async def request_start(session: Any, context: Any, params: Any) -> None:
        context.request_started = time.monotonic()
        context.host = params.url.host

    async def request_end(session: Any, context: Any, params: Any) -> None:
        took = _since(context, "request_started")
        if took >= REQUEST_SLOW:
            log.warning(
                "A %s request to %s took %.1f s to be answered (status %s)",
                params.method,
                route_of(params.url),
                took,
                params.response.status,
            )

    async def request_failed(session: Any, context: Any, params: Any) -> None:
        # aiohttp sends no end for the phase a request failed in, so the one still open is where it stopped. A lookup is part of opening the connection, so it is asked about first.
        if getattr(context, "looking_up", False):
            phase, stuck, slow = "looking up its address", _since(context, "lookup_started"), LOOKUP_SLOW
        elif getattr(context, "connecting", False):
            phase, stuck, slow = "opening a connection", _since(context, "connect_started"), CONNECT_SLOW
        else:
            phase, stuck, slow = "waiting for the answer", 0.0, REQUEST_SLOW
        took = _since(context, "request_started")
        if stuck >= slow or took >= REQUEST_SLOW:
            # Only the kind of error, because its text can hold the whole address.
            log.warning(
                "A %s request to %s failed after %.1f s, while %s (%s)",
                params.method,
                route_of(params.url),
                took,
                phase,
                type(params.exception).__name__,
            )

    trace.on_dns_resolvehost_start.append(lookup_start)
    trace.on_dns_resolvehost_end.append(lookup_end)
    trace.on_connection_create_start.append(connect_start)
    trace.on_connection_create_end.append(connect_end)
    trace.on_request_start.append(request_start)
    trace.on_request_end.append(request_end)
    trace.on_request_exception.append(request_failed)
    return trace
