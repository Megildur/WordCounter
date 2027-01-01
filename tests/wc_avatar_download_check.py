"""The avatars WordCounter downloads for its picture cards (cards.avatar over http.get_bytes): always the still PNG, never more than the limit in memory, and nothing but a picture.

The website asked is one on this machine. Run from the WordCounter repo root:
    .venv\\Scripts\\python.exe tests\\wc_avatar_download_check.py
"""

import asyncio
import io
import os
import sys
import types
from unittest import mock

sys.path.insert(0, os.getcwd())
import aiohttp  # noqa: E402
import discord  # noqa: E402
from aiohttp import web  # noqa: E402
from PIL import Image, features  # noqa: E402
from cogs.utils import cards, http  # noqa: E402

FAILS = []
MB = 1024 * 1024
# How long the slow answer takes.
SLOW_SECONDS = 5
CDN = "https://cdn.discordapp.com"


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def picture(kind="PNG"):
    out = io.BytesIO()
    Image.new("RGB", (32, 32), (200, 40, 40)).save(out, kind)
    return out.getvalue()


class Site:
    """A website on this machine whose answers are the faults a download has to survive. `sent` is how much of the endless answer went out."""

    def __init__(self):
        self.sent = 0

    async def __aenter__(self):
        site = web.Application()
        for name in ("picture", "page", "announced", "endless", "slow", "gone"):
            site.router.add_get(f"/{name}", getattr(self, name))
        self.runner = web.AppRunner(site)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        self.url = f"http://localhost:{self.runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()

    async def picture(self, request):
        return web.Response(body=picture(), content_type="image/png")

    async def page(self, request):
        return web.Response(text="<html>sign in</html>", content_type="text/html")

    async def announced(self, request):
        return web.Response(body=b"x" * (3 * MB), content_type="image/png")

    async def endless(self, request):
        answer = web.StreamResponse(headers={"Content-Type": "image/png"})
        await answer.prepare(request)
        try:
            for _ in range(64):
                await answer.write(b"x" * MB)
                self.sent += MB
        except ConnectionError:
            pass
        return answer

    async def slow(self, request):
        await asyncio.sleep(SLOW_SECONDS)
        return web.Response(body=picture(), content_type="image/png")

    async def gone(self, request):
        return web.Response(status=404, body=b"no", content_type="image/png")


class Avatar:
    """A picture at `address`, whatever format and size it is asked for in, that reads itself whole as discord.py's own does."""

    def __init__(self, address):
        self.address = address

    def __str__(self):
        return self.address

    def with_format(self, _):
        return self

    def with_size(self, _):
        return self

    async def read(self):
        async with http.get_session().get(self.address) as resp:
            return await resp.read()


def person(address):
    return types.SimpleNamespace(display_avatar=Avatar(address))


async def limits():
    async with Site() as site:
        # Long enough that a busy computer never runs out of it: these answers are refused for what they are, not for how long they take.
        with mock.patch.object(cards, "AVATAR_WAIT", 30):
            got = await cards.avatar(person(site.url + "/picture"))
            check(got == picture(), "a picture within the limit comes back whole")
            got = await cards.avatar(person(site.url + "/announced"))
            check(got is None, f"one that says it is over the limit is refused ({len(got or b'')} bytes)")
            got = await cards.avatar(person(site.url + "/endless"))
            check(got is None, f"and one that doesn't say is dropped as it grows past it ({len(got or b'')} bytes)")
            check(site.sent < 32 * MB, f"without reading it to its end ({site.sent // MB} of 64 MB sent)")
            got = await cards.avatar(person(site.url + "/page"))
            check(got is None, f"an answer that isn't a picture is refused ({got!r})")
            got = await cards.avatar(person(site.url + "/gone"))
            check(got is None, f"and so is a picture's error ({got!r})")
        with mock.patch.object(cards, "AVATAR_WAIT", 0.2):
            started = asyncio.get_running_loop().time()
            got = await cards.avatar(person(site.url + "/slow"))
            took = asyncio.get_running_loop().time() - started
            check(got is None and took < SLOW_SECONDS, f"an answer that is too slow isn't waited for ({took:.1f} s)")
        check(await cards.avatar(None) is None, "nobody has no avatar")
        await http.close_session()
        got = await cards.avatar(person("http://localhost:1/nobody-listens"))
        check(got is None, "a website that can't be reached is no picture, not an error")
    await http.close_session()


async def addresses():
    asked = []

    async def get_bytes(url, **limits):
        asked.append((url, limits))
        return 200, b"png"

    moving = discord.Asset._from_avatar(None, 7, "a_abc")
    still = discord.Asset._from_avatar(None, 7, "abc")
    own = discord.Asset._from_guild_avatar(None, 5, 7, "a_def")
    default = discord.Asset._from_default_avatar(None, 3)
    with mock.patch.object(http, "get_bytes", get_bytes, create=True):
        for asset in (moving, still, own, default):
            await cards.avatar(types.SimpleNamespace(display_avatar=asset), 256)
    check(
        [url for url, _ in asked]
        == [
            f"{CDN}/avatars/7/a_abc.png?size=256",
            f"{CDN}/avatars/7/abc.png?size=256",
            f"{CDN}/guilds/5/users/7/avatars/a_def.png?size=256",
            f"{CDN}/embed/avatars/3.png",
        ],
        f"a card asks for the still PNG in its own size, never the moving GIF ({[url for url, _ in asked]})",
    )
    check(
        all(limits.get("max_bytes") == 2 * MB and limits.get("timeout") == cards.AVATAR_WAIT for _, limits in asked),
        "with the limit and the wait a card has",
    )


def formats():
    check(features.check("avif"), f"Pillow reads AVIF here ({features.version('avif')})")
    face = cards.square_picture(picture("AVIF"), 16)
    red, green, blue, alpha = face.getpixel((8, 8))
    check(red > 180 and green < 70 and blue < 70 and alpha == 255, f"so a card can draw one ({face.getpixel((8, 8))})")


async def main():
    formats()
    for part in (limits, addresses):
        try:
            await part()
        except (Exception, aiohttp.ClientError) as error:
            check(False, f"{part.__name__} stopped: {error!r}")


asyncio.run(main())
print(f"\n{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
