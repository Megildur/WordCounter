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
    """Renders a responsive `<picture>` element at `width` CSS pixels wide (square unless `height` is set), serving AVIF/WebP with a PNG fallback. Stays static unless `animated=True` (used for hero portraits, never lists). Non-CDN or fixed-format URLs pass through unchanged.

    Browsers supporting AVIF commit to that source without falling back on error, so PNG-only assets like avatar decorations skip this helper.
    """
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
