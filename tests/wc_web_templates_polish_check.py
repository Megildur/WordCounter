r"""Checks for WordCounter template/CSS polish and zero-JS invariant (WC 4.2.3, 4.2.7):
- Global sticky-header scroll-margin-top and table last-row th+td border reset
- Unique mobile nav aria-label + external link sr-only hint
- Singular/plural day grammar in jar_panel macro
- Avatar initial fallback in member_cell and server_member.html
- botzilla.webp included in ICON_FILES and cache-busted with ?v=
- Zero inline <script> or on*= event handlers across all templates

Run from the WordCounter repo root:
    .venv\Scripts\python.exe tests\wc_web_templates_polish_check.py
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath("."))
os.environ.setdefault("API_TOKEN", "test-bot-token")

from cogs.utils.server_settings import AnalysisState  # noqa: E402
from web import core  # noqa: E402

FAILS = []


def check(cond: bool, msg: str) -> None:
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main() -> None:
    root = Path("web")
    css = (root / "static" / "css" / "style.css").read_text(encoding="utf-8")
    check(
        "[id] { scroll-margin-top: calc(var(--header-h) + var(--s-5)); }" in css,
        "style.css defines global [id] scroll-margin-top",
    )
    check(
        ".table tbody tr:last-child :is(th, td) { border-bottom: 0; }" in css,
        "style.css strips bottom border from both th and td in last tbody row",
    )
    check(
        ".account .server__initial { width: 3.5rem; height: 3.5rem; }" in css,
        "style.css sizes .account .server__initial to match 56px avatar",
    )

    check("botzilla.webp" in core.ICON_FILES, "botzilla.webp included in core.ICON_FILES")

    # No inline JavaScript in any template: no on*= handlers, and no script tag but server_base.html's one file of the site's own.
    tmpl_dir = root / "templates"
    js_hits = []
    for path in sorted(tmpl_dir.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        scripts = re.findall(r"<script\b[^>]*>.*?</script>", text, flags=re.I | re.S)
        if re.search(r"\bon[a-z]+\s*=", text, flags=re.I) or scripts != (
            ['<script src="/static/js/dashboard.js?v={{ script_version }}" defer></script>']
            if path.name == "server_base.html"
            else []
        ):
            js_hits.append(path.name)
    check(not js_hits, f"No template holds inline JavaScript (hits={js_hits})")

    # Render index.html via Jinja ENV
    core._ensure_assets()
    base_ctx = {
        "user": None,
        "csrf": "",
        "active_page": "home",
        "invite_url": "https://discord.com/oauth2/authorize?client_id=1",
        "current_url": "https://wordcounter.dev/",
        "alert": None,
        "stats": {"servers": 10, "users": 50, "messages": 100, "words": 1000},
        "developer": {
            "name": "Megildur",
            "username": "megildur",
            "avatar_url": "/static/img/wordcounter-96.webp",
            "banner_url": None,
            "decoration_url": None,
            "status": None,
            "status_label": "",
            "tag": "MEG",
            "custom_status": "Counting",
            "listening": None,
            "invite_url": "https://discord.gg/example",
        },
        "command_count": 20,
    }
    index_html = core.ENV.get_template("index.html").render(**base_ctx)
    check(
        f"/static/img/botzilla.webp?v={core.ENV.globals['icon_version']}" in index_html,
        "index.html cache-busts botzilla.webp with icon_version",
    )
    for what in ("/count", "Voice time", "Analytics page", "All 20 commands"):
        check(what in index_html, f"the home page names {what}")
    about = re.search(r'<meta name="description" content="([^"]+)">', index_html)[1]
    check(50 < len(about) <= 160, f"a search result shows the whole description ({len(about)} characters)")
    check(index_html.count('aria-label="Main"') == 1, "Only one nav landmark uses aria-label='Main'")
    check(
        index_html.count('<nav aria-label="Mobile menu">') == 1,
        "Mobile nav uses distinct aria-label='Mobile menu'",
    )
    check(
        'Support server<svg class="icon" aria-hidden="true"><use href="#i-out"/></svg><span class="sr-only"> (opens in a new tab)</span>'
        in index_html,
        "Mobile Support server link includes sr-only new-tab notice",
    )

    # Render macros for singular/plural day grammar and member_cell initial fallback
    macros = core.ENV.get_template("_macros.html").module
    jar_one = {
        "label": "Debt",
        "balance": "$0.25",
        "in_debt": True,
        "streak": 1,
        "best": 1,
        "swears": 1,
        "days_to_clear": "1",
        "spam_until": None,
        "spam_note": "",
        "week": "$0.25",
        "unit": "$0.25",
    }
    jar_two = {**jar_one, "streak": 2, "best": 5, "days_to_clear": "3"}
    html_one = str(macros.jar_panel(jar_one, "Alex's"))
    html_two = str(macros.jar_panel(jar_two, "Alex's"))
    check(
        "<dd>1 day</dd>" in html_one and "1 days" not in html_one,
        "jar_panel renders singular '1 day' for streak/best=1",
    )
    check(
        "<strong>1</strong> more clean active day pays this off." in html_one,
        "jar_panel renders singular '1 more clean active day pays this off.'",
    )
    check(
        "<dd>2 days</dd>" in html_two and "<dd>5 days</dd>" in html_two, "jar_panel renders plural '2 days' / '5 days'"
    )
    check(
        "<strong>3</strong> more clean active days pay this off." in html_two,
        "jar_panel renders plural '3 more clean active days pay this off.'",
    )

    cell_named = str(macros.member_cell(1, {"id": 42, "name": "Alice", "avatar_url": None}))
    cell_empty = str(macros.member_cell(1, {"id": 43, "name": "", "avatar_url": None}))
    check(
        '<span class="server__initial" aria-hidden="true">A</span>' in cell_named,
        "member_cell renders first character initial when avatar_url is missing",
    )
    check(
        '<span class="server__initial" aria-hidden="true">?</span>' in cell_empty,
        "member_cell falls back to '?' when name is empty",
    )

    check("<bdi>43</bdi></a>" in cell_empty, "and its link still has something to read out")
    check(">?</span>" in str(macros.server_icon({"name": "", "icon_url": None})), "so does a server without a name")

    for text, wanted in (
        ("Use `/settings` or `/count`.", "Use <code>/settings</code> or <code>/count</code>."),
        ("Use `/settings", "Use `/settings"),
        ("`<b>`", "<code>&lt;b&gt;</code>"),
        ("", ""),
    ):
        got = str(macros.ticks(text))
        check(got == wanted, f"ticks({text!r}) is {wanted!r} ({got!r})")

    options = [{"id": 1, "label": "One", "checked": True}, {"id": 2, "label": "Two"}]
    groups = [{"label": None, "options": options}]
    wrong = str(macros.picklist("channel", groups, "Channels", hint="Up to 25.", error="Pick again."))
    check("aria-invalid" not in wrong and "has-error" in wrong, "a list that is wrong is marked without aria-invalid")
    check(
        'aria-describedby="help-channel err-channel"' in wrong and 'id="help-channel">Up to 25.' in wrong,
        "and is described by its hint and its problem",
    )
    check(wrong.count(" checked") == 1, "only the option that is ticked is")
    one = str(macros.picklist("channel", groups[:0], "Channels", kind="radio", selected=2, id="goal-channel"))
    check('id="err-goal-channel"' in one and 'data-field="channel"' in one, "a second list of a name has its own ids")
    check("Nothing to pick yet." in one, "and a list of nothing says so")
    plain = [{"label": None, "options": [{"id": 1, "label": "One"}, {"id": 2, "label": "Two"}]}]
    for selected in (2, "2", [2]):
        radios = str(macros.picklist("channel", plain, "Channel", kind="radio", selected=selected))
        check('value="2" checked' in radios and radios.count(" checked") == 1, f"selected={selected!r} ticks that one")

    # Render server_member.html without avatar_url
    member_html = core.ENV.get_template("server_member.html").render(
        **{
            **base_ctx,
            "active_page": "dashboard",
            "guild": {"id": 1, "name": "Guild", "icon_url": None},
            "can_manage": True,
            "tab": "members",
            "person": {"id": 42, "name": "Brandon", "avatar_url": None},
            "stats": {
                "empty": True,
                "totals": {"words": 0, "messages": 0, "attachments": 0, "emojis": 0},
                "keywords": [],
                "months": [],
            },
            "analyzed": True,
            "jar": None,
            "analysis": AnalysisState(running=False),
            "reset_menu": {"current": "Every channel", "selected": None, "groups": []},
        }
    )
    check(
        '<span class="server__initial" aria-hidden="true">B</span>' in member_html,
        "server_member.html renders avatar initial fallback when avatar_url is missing",
    )

    if FAILS:
        print(f"\n{len(FAILS)} FAILED")
        sys.exit(1)
    print("\nALL PASS")


if __name__ == "__main__":
    main()
