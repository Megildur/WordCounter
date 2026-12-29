"""Pictures from Discord's CDN on the website: one `<picture>` for all of them, so a page never builds an address itself."""

from urllib.parse import urlsplit

from markupsafe import Markup

from cogs.utils.discord_shims import cdn_asset_url


def _size_for(width: int) -> int:
    """The smallest size Discord serves (a power of two) that is sharp at `width` on a screen with two pixels to a CSS one."""
    return min(max(16, 1 << (2 * width - 1).bit_length()), 4096)


def cdn_picture(
    address: str,
    width: int,
    height: int | None = None,
    *,
    alt: str = "",
    animated: bool = False,
    lazy: bool = False,
    cls: str | None = None,
    id: str | None = None,
    title: str | None = None,
) -> Markup:
    """A picture shown `width` CSS pixels wide (square without a `height`), as AVIF or WebP where the browser reads them and PNG where it doesn't. It stands still unless `animated`, which is for a page's own picture and never for a list of them. An address Discord has in one format only, or that isn't Discord's, is shown as it is.

    A browser that reads AVIF takes that source and never falls back when it doesn't load, so an avatar decoration, which Discord documents as PNG only, doesn't go through here."""
    attributes = {
        "src": address,
        "alt": alt,
        "width": width,
        "height": width if height is None else height,
        "class": cls,
        "id": id,
        "title": title,
        "loading": "lazy" if lazy else None,
        "decoding": "async",
        "referrerpolicy": "no-referrer",
    }
    size = _size_for(width)
    avif = cdn_asset_url(address, fmt="avif", size=size, animated=animated)
    sources = Markup()
    if urlsplit(avif).path.endswith(".avif"):
        webp = cdn_asset_url(address, fmt="webp", size=size, animated=animated)
        attributes["src"] = cdn_asset_url(address, fmt="gif" if animated else "png", size=size)
        sources = Markup('<source type="image/avif" srcset="{}"><source type="image/webp" srcset="{}">').format(
            avif, webp
        )
    image = Markup("<img{}>").format(
        Markup().join(Markup(' {}="{}"').format(name, value) for name, value in attributes.items() if value is not None)
    )
    return Markup("<picture>{}{}</picture>").format(sources, image) if sources else image
