r"""Reads the website's stylesheet beside its templates and script: the colours can be told apart, every variable and class is both defined and used, no selector is written twice in one place, the layers are in order, and what stays in view scrolls inside itself.

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_stylesheet_check.py
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
CSS = re.sub(r"/\*.*?\*/", "", (ROOT / "web/static/css/style.css").read_text("utf-8"), flags=re.S)
TEMPLATES = {path.name: path.read_text("utf-8") for path in (ROOT / "web/templates").glob("*.html")}
SCRIPT = (ROOT / "web/static/js/dashboard.js").read_text("utf-8")
PYTHON = "".join(path.read_text("utf-8") for path in (ROOT / "web").glob("*.py"))
FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def rules(css: str, where: str = "") -> list[tuple[str, str, str]]:
    """Each rule as (the @media it is in, its selector, what it sets), with the rules inside a @media listed on their own."""
    found, start, depth, head = [], 0, 0, ""
    for match in re.finditer(r"[{}]", css):
        if match[0] == "{":
            if depth == 0:
                head, start = " ".join(css[start : match.start()].split()), match.end()
            depth += 1
            continue
        depth -= 1
        if depth:
            continue
        body, start = css[start : match.start()], match.end()
        found += (
            rules(body, head) if head.startswith(("@media", "@container")) else [(where, head, " ".join(body.split()))]
        )
    return found


RULES = rules(CSS)
ROOT_RULE = next(body for where, selector, body in RULES if selector == ":root" and not where)
TOKENS = dict(re.findall(r"(--[\w-]+): ([^;]+);", ROOT_RULE))


def setting(selector: str, name: str, where: str = "") -> str:
    """What a selector sets a property to, in one place of the stylesheet, or ""."""
    for place, heads, body in RULES:
        if where in place and bool(where) == bool(place) and selector in [head.strip() for head in heads.split(",")]:
            if found := re.search(rf"(?:^|; ?){re.escape(name)}: ([^;]+)", body):
                return found[1].strip()
    return ""


def light(colour: str) -> float:
    parts = [int(colour[n : n + 2], 16) / 255 for n in (1, 3, 5)]
    red, green, blue = (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(one: str, two: str) -> float:
    if one not in TOKENS or two not in TOKENS:
        return 0
    high, low = sorted((light(TOKENS[one]), light(TOKENS[two])), reverse=True)
    return (high + 0.05) / (low + 0.05)


def colours() -> None:
    check(round(contrast("--mark", "--accent"), 2) == 2.0, "the contrast is worked out as WCAG does (yellow on orange)")
    for ink, ground, least in (
        *(("--line-control", ground, 3) for ground in ("--base", "--base-2")),
        *(("--mark", ground, 3) for ground in ("--base", "--base-0", "--base-2")),
        *(
            (ink, ground, 4.5)
            for ink in ("--text", "--text-2", "--text-3")
            for ground in ("--base", "--base-0", "--base-2")
        ),
        *(("--danger", "--base-2", 4.5), ("--accent", "--base-2", 4.5), ("--accent-ink", "--accent", 4.5)),
        *(("--base", "--accent", 3), ("--chart-1", "--base-2", 3), ("--chart-2", "--base-2", 3)),
    ):
        got = contrast(ink, ground)
        check(got >= least, f"{ink} on {ground} is at least {least}:1 ({got:.2f})")
    for control in (
        *(".input", ".dropdown__button", ".checklist", ".word-grid", ".choice", ".tier-pick label", ".segmented a"),
        *(".menu-btn", ".side-open", ".switch__track"),
    ):
        check("--line-control" in setting(control, "border"), f"{control} has an edge that can be seen")
    check("--line-control" in setting(".btn--ghost", "border-color"), "and so has a button with no colour of its own")
    check(
        setting(".cta-band :focus-visible", "outline-color") == "var(--base)", "the keyboard's ring is dark on orange"
    )


def names() -> None:
    used = set(re.findall(r"var\((--[\w-]+)", CSS))
    made = set(re.findall(r"[;{]\s*(--[\w-]+):", CSS))
    check(used == made, f"every variable is defined and used ({sorted(used ^ made)})")
    # The analytics charts and the rest of the pages write some classes from Python, and a name ending in - or _ gets its end from a value.
    markup = "\n".join((*TEMPLATES.values(), SCRIPT, PYTHON))
    styled = set(re.findall(r"\.([a-zA-Z][\w-]*)", "\n".join(selector for _, selector, _ in RULES)))
    written = set(re.findall(r"[a-zA-Z][\w-]*", markup))
    starts = tuple(word for word in written if word.endswith(("-", "__")) and len(word) > 4)
    dead = {name for name in styled - written if not name.startswith(starts)}
    check(not dead, f"every class in the stylesheet is on a page ({sorted(dead)})")
    given = set()
    for text in TEMPLATES.values():
        for value in re.findall(r'\bclass="([^"]*)"', text):
            given |= set(re.sub(r"\{\{.*?\}\}|\{%.*?%\}", "\0", value).split())
    bare = {name for name in given if "\0" not in name and name not in styled and f".{name}" not in SCRIPT}
    check(not bare, f"and every class on a page is in the stylesheet or the script ({sorted(bare)})")


def places() -> None:
    seen = [(where, selector) for where, selector, _ in RULES if not where and not selector.startswith("@")]
    twice = {selector for where, selector in seen if seen.count((where, selector)) > 1}
    check(not twice, f"no selector is written twice ({sorted(twice)})")
    layers = (".dropdown__menu", ".savebar", ".toasts", ".site-header", ".skip-link")
    got = [int(setting(name, "z-index") or 0) for name in layers]
    check(
        got == sorted(set(got)),
        f"menus open over the save bar and the messages ({dict(zip(layers, got, strict=True))})",
    )
    drawer = int(setting(".side-nav", "z-index", "max-width: 899px"))
    check(drawer > got[3], f"and a server's menu over the header ({drawer})")
    for part, where in ((".side-nav", "min-width: 900px"), (".legal__toc", "min-width: 1024px")):
        held = setting(part, "position", where), setting(part, "overflow-y", where)
        check(
            held == ("sticky", "auto") and setting(part, "max-height", where), f"{part} scrolls inside itself ({held})"
        )
    forced = "forced-colors: active"
    check(setting(".switch input", "opacity", forced) == "1", "a switch is a plain tick box in high contrast")
    check(setting(".jar-progress", "appearance", forced) == "auto", "and the jar's bar is the browser's own")


if __name__ == "__main__":
    for part in (colours, names, places):
        print(f"-- {part.__name__}")
        part()
    print(f"{len(FAILS)} failed" if FAILS else "All checks passed")
    sys.exit(1 if FAILS else 0)
