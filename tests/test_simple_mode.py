"""
Simple mode (CLAUDE.md invariant #34, ruling R682).

A second, task-first interface over the same page: one switch in the top bar, a flag read before
first paint, Preact + hooks + htm vendored under ``src/static/simple/vendor``. These tests pin the
parts R682 made conditions of the ruling:

* the vendored files are the pinned upstream bytes, with their licence texts shipped;
* nothing simple mode loads can reach outside the app's own origin (CI has no browser, so this is
  proved from the sources: every request simple mode makes is a same-origin path, and the vendored
  code holds no request API at all; the live measurement is in the PR);
* the surfaces that are never hidden in either mode are not hidden by its stylesheet;
* going online uses the full app's one consent path;
* every string ships in all 12 languages, placeholders intact;
* the ⓘ disclosure is a real button with aria-expanded/aria-controls, and the marks carry text.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from tests.js_source_helper import function_body

_ROOT = Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src" / "static"
_SIMPLE = _STATIC / "simple"
_VENDOR = _SIMPLE / "vendor"

#: The upstream bytes (npm tarballs preact@10.29.8, htm@3.1.1). A change here is an upgrade: follow
#: simple/vendor/README.md and configs/external_artifacts.yml in the same commit.
_PINS = {
    "preact.min.umd.js": "aa558e32247d4ccea18c5addbb0311bc1771bf39734185be01dc0c3c4cf3fd6d",
    "hooks.umd.js": "5c29238e5dc99df306d7f7fff038591a397cfcfabb59f81fbdef43d670aa0566",
    "htm.umd.js": "7a31776e04bd4afde0d4308177d26f377716fcf7e4bd70be590746d6aa594f08",
}
_LANGS = ("en", "fr", "de", "es", "pt", "ru", "zh", "ja", "ar", "hi", "bn", "id")


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _strip_js_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", src)


def test_vendored_files_match_their_pins_and_ship_licences():
    sums = {}
    for line in _read(_VENDOR / "SHA256SUMS").splitlines():
        digest, name = line.split()
        sums[name] = digest
    assert sums == _PINS, "SHA256SUMS and this test's pins must name the same files and digests"
    for name, digest in _PINS.items():
        assert hashlib.sha256((_VENDOR / name).read_bytes()).hexdigest() == digest, f"{name} is not the pinned upstream file"
    assert "MIT License" in _read(_VENDOR / "preact.LICENSE.txt")
    assert "Apache License" in _read(_VENDOR / "htm.LICENSE.txt")
    registry = _read(_ROOT / "configs" / "external_artifacts.yml")
    for name, digest in _PINS.items():
        assert digest in registry, f"{name} must have a pinned entry in configs/external_artifacts.yml"


def test_page_loads_simple_mode_from_this_origin_only():
    html = _read(_STATIC / "index.html")
    srcs = re.findall(r'<script src="([^"]+)"', html) + re.findall(r'<link rel="stylesheet" href="([^"]+)"', html)
    simple = [s for s in srcs if "/simple/" in s]
    assert sorted(simple) == sorted([
        "/static/simple/boot.js", "/static/simple/simple.css", "/static/simple/simple.js",
        "/static/simple/vendor/preact.min.umd.js", "/static/simple/vendor/hooks.umd.js", "/static/simple/vendor/htm.umd.js",
    ]), simple
    # The renderer loads before the mode, and the mode after app-boot.js (it wraps showTab).
    order = re.findall(r'<script src="([^"]+)"', html)
    assert order.index("/static/app-boot.js") < order.index("/static/simple/vendor/preact.min.umd.js")
    assert order.index("/static/simple/vendor/htm.umd.js") < order.index("/static/simple/simple.js")


def test_simple_mode_requests_only_same_origin_paths():
    for name in ("simple.js", "boot.js"):
        code = _strip_js_comments(_read(_SIMPLE / name))
        assert not re.search(r"https?://|wss?://|[\"'`]//[a-z0-9]", code, re.I), f"{name} names an absolute URL"
        assert "XMLHttpRequest" not in code and "WebSocket" not in code and "sendBeacon" not in code and "EventSource" not in code
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    # Every request goes through fetch() or the app's api() helper with a literal same-origin path.
    for m in re.finditer(r"\b(?:fetch|apiCall)\(\s*([^,)]+)", code):
        arg = m.group(1).strip()
        if arg in ("path",):  # apiCall's own definition forwards its argument
            continue
        assert re.match(r"""^["'`]/(static|api)/""", arg), f"a request in simple.js is not a same-origin literal path: {arg}"
    css = _read(_SIMPLE / "simple.css")
    assert "url(" not in css and "@import" not in css, "simple.css loads nothing"


def test_vendored_code_holds_no_request_api():
    for name in _PINS:
        code = _read(_VENDOR / name)
        for api in ("fetch(", "XMLHttpRequest", "WebSocket", "sendBeacon", "EventSource", "importScripts", "eval(", "new Function"):
            assert api not in code, f"{name} contains {api}"
        # The only URLs are XML namespace names, which are identifiers, never fetched.
        urls = set(re.findall(r"https?://[^\"'\s)]+", code))
        assert urls <= {"http://www.w3.org/2000/svg", "http://www.w3.org/1999/xhtml", "http://www.w3.org/1998/Math/MathML",
                        "http://www.w3.org/1999/xlink"}, (name, urls)


def _css(name: str) -> str:
    return re.sub(r"/\*.*?\*/", "", _read(_SIMPLE / name), flags=re.S)


def _hidden_selectors(css: str) -> list[str]:
    out = []
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if re.search(r"display\s*:\s*none", body) or re.search(r"visibility\s*:\s*hidden", body):
            out += [s.strip() for s in sel.split(",")]
    return out


def test_never_hidden_surfaces_stay_visible_in_simple_mode():
    css = _css("simple.css")
    hidden = [s for s in _hidden_selectors(css) if s.startswith("html[data-mode")]
    allowed = {
        'html[data-mode="simple"] #navGroups', 'html[data-mode="simple"] .tab-page',
        'html[data-mode="simple"] .tab-page.active', 'html[data-mode="simple"] #subtab-strip',
        'html[data-mode="simple"] #rate-toggle', 'html[data-mode="simple"] #tm-open', 'html[data-mode="simple"] #llm',
        'html[data-mode="simple"] #health:has(.dot.ok)', 'html[data-mode="simple"] #nav-more',
        # Phones only: the top-bar search box, so the bar fits on one row. Simple mode has its own
        # Search view, and the palette's keyboard shortcut still opens every tab.
        'html[data-mode="simple"] .topbar .omni',
    }
    assert set(hidden) <= allowed, f"simple mode hides something new: {set(hidden) - allowed}"
    # R682: never hidden in either mode.
    never = ("#net-toggle", "#net-consent", "#ai-egress-consent", "#egress-window-bar", "#wiki-toggle", "#activity",
             "#lang-switch", "#app-shutdown", "dialog", "#toast", ".toast", "#net-coach", "#crash")
    for sel in hidden:
        for n in never:
            assert n not in sel, f"{sel} would hide a never-hidden surface ({n})"
    # The health pill hides only while it says healthy.
    assert 'html[data-mode="simple"] #health:has(.dot.ok)' in hidden
    assert 'html[data-mode="simple"] #health {' not in css.replace("  ", " ")
    # ...and keeps its slot while hidden (invariant #3: nothing on the right shifts).
    assert re.search(r'#health:has\(\.dot\.ok\)\s*\{\s*visibility\s*:\s*hidden', css)


def test_going_online_uses_the_one_consent_path():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    assert "window.toggleNetwork()" in code
    # Simple mode never writes the network state itself (#14). Its one write is adding a source,
    # a local row: nothing is fetched until the reader is online.
    writes = re.findall(r"""apiCall\(\s*["'`]([^"'`]+)["'`]\s*,\s*\{\s*method\s*:\s*["'](POST|PUT|PATCH|DELETE)""", code)
    assert writes == [("/api/sources/", "POST")], writes
    assert len(re.findall(r"method\s*:\s*[\"'][a-z]", code, re.I)) == 1, "every write must be the one listed above"
    # Outbound originals open the local preview first (invariant #6), never the site.
    assert "openLinkPreview" in code
    assert not re.search(r"href=\$\{a\.url\}", code), "an article's original URL is never a bare link"


def test_strings_ship_in_twelve_languages():
    code = _read(_SIMPLE / "simple.js")
    keys = set(re.findall(r'\bt\("((?:[^"\\]|\\.)*)"', code))
    for name, desc in re.findall(r'\["[a-z]+", "([^"]+)", "([^"]+)"\]', code):
        keys |= {name, desc}
    en = json.loads(_read(_SIMPLE / "locales" / "en.json"))["strings"]
    assert keys <= set(en), f"strings missing from en.json: {sorted(keys - set(en))}"
    for lang in _LANGS:
        data = json.loads(_read(_SIMPLE / "locales" / f"{lang}.json"))
        assert data["_meta"]["dir"] == ("rtl" if lang == "ar" else "ltr")
        strings = data["strings"]
        assert set(strings) == set(en), f"{lang}: keys differ from en.json"
        for k, v in strings.items():
            assert v.strip(), f"{lang}: empty translation for {k!r}"
            assert set(re.findall(r"\{\w+\}", k)) == set(re.findall(r"\{\w+\}", v)), f"{lang}: placeholders differ in {k!r}"


def test_details_and_marks_are_accessible():
    code = _read(_SIMPLE / "simple.js")
    details = function_body(code, "Details")
    assert 'type="button"' in details and "aria-expanded" in details and "aria-controls" in details
    assert "aria-label" in details and "Escape" in details
    mark = function_body(code, "Mark")
    assert 'class="s-sr"' in mark and "title=" in mark, "a mark carries words for screen readers and a hover"
    # The switch is a real switch.
    html = _read(_STATIC / "index.html")
    assert re.search(r'id="ui-simple-toggle" role="switch" aria-checked="false"', html)
    assert "aria-checked" in code


def test_full_mode_is_untouched_when_the_switch_is_off():
    boot = _read(_SIMPLE / "boot.js")
    assert 'localStorage.getItem("oo.ui.simple") === "1"' in boot, "simple mode is opt-in, remembered per device"
    css = _css("simple.css")
    # Every rule that changes the full interface is scoped to a simple-mode attribute or to simple mode's own ids.
    for sel, _body in re.findall(r"([^{}@]+)\{([^{}]*)\}", css):
        for s in sel.split(","):
            s = s.strip()
            if not s or s.startswith(("from", "to")):
                continue
            assert (
                s.startswith(("html[data-mode", "#simple-", "#ui-simple-toggle", "[dir=\"rtl\"] #ui-simple-toggle"))
            ), f"unscoped rule in simple.css: {s}"


def test_glance_names_the_set_the_way_the_corpus_endpoints_read_it():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    glance = function_body(code, "Glance")
    # /api/insights/corpus-* read "article_ids"; "ids" would silently describe the whole corpus.
    assert 'set("article_ids"' in glance and 'set("ids"' not in glance
    assert "article_ids" in _read(_ROOT / "src" / "api" / "insights.py")


def test_skin_check_reads_the_gallery_key():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    gallery = _read(_STATIC / "guis" / "boot.js")
    assert 'UI_KEY = "oo.ui"' in gallery and ".gui" in gallery
    has = function_body(code, "hasSkin")
    assert 'lsGet("oo.ui")' in has and ".gui" in has and "oo.ui.gui" not in has


def test_going_online_reads_the_live_state_first():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    fn = function_body(code, "goOnline")
    assert fn.index('"/api/system/network"') < fn.index("window.toggleNetwork()")


def test_only_named_deep_links_open_the_full_view():
    boot = _strip_js_comments(_read(_SIMPLE / "boot.js"))
    # The full app writes its own view parameters into the URL; only a real deep link peeks.
    assert re.search(r'DEEP = \["corpus", "analyze", "resume", "wikitc", "wikiwizard"\]', boot)
    assert "location.search.length" not in boot
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    for fn in ("enterSimple", "backToSimple"):
        body = function_body(code, fn)
        assert "clearDeepLink()" in body, fn


def test_the_hidden_ai_pill_is_not_a_consent_surface():
    # Simple mode hides #llm. That is safe only while the pill is a local status label and AI
    # egress keeps its own dialog, which simple mode never hides.
    html = _read(_STATIC / "index.html")
    pill = re.search(r'<span id="llm"[^>]*>[^<]*</span>', html)
    assert pill, "#llm changed shape: re-check whether simple mode may still hide it"
    assert "consent" not in pill.group(0).lower() and "egress" not in pill.group(0).lower()
    assert 'id="ai-egress-consent"' in html
    assert "#ai-egress-consent" not in " ".join(_hidden_selectors(_css("simple.css")))


def test_world_and_numbers_read_local_aggregates_only():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    world = function_body(code, "World")
    assert '"/api/insights/map-coverage"' in world and "countries: [c.country]" in world
    # Q302: the code is what shows; the country's name, in the page language (row 1045), rides in the hover and for
    # screen readers.
    assert "title=${cname}" in world and "countryName(c.country, c.name)" in world and '<b class="s-code">${c.country}</b>' in world
    # A country scope reaches both the list and the summary.
    assert 'p.set("countries"' in code and 'g.set("countries"' in code
    nums = function_body(code, "Markets") + function_body(code, "Climate")
    # Fetching a climate record or a price is an egress: Numbers only reads, and sends the
    # reader to the full view, where the consent gate lives (#14, #33).
    assert "fetch(" not in nums and "/fetch" not in nums and "ensureOnline" not in nums
    assert 'peekFull("climate")' in nums and 'peekFull("markets")' in nums


def test_a_known_site_with_a_new_feed_is_still_added():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    add = function_body(code, "AddSource")
    # The server keeps a second feed of a known domain as a sibling source, so the duplicate check
    # must compare the feed too, never the domain alone.
    assert 'String(x.rss_url || "") === feed' in add
    # The server matches feeds more loosely and returns the existing row: a known id is not "Added".
    assert "x.id === r.id" in add
    # A stored country scope keeps only bare codes, so a reload cannot carry a hidden scope.
    assert "/^[a-z]{2,3}$/i.test(c)" in function_body(code, "loadState")
    # An article set (ids) outranks a country scope, which never narrows a lead's own articles.
    sp = function_body(code, "searchParams")
    assert '!(s.ids && s.ids.length)' in sp


def test_first_run_offers_both_views_with_nothing_preselected():
    html = _read(_STATIC / "index.html")
    # R710 = b: the guide shows both views side by side, NEITHER preselected, each with one line
    # on how it differs. Simple mode stays opt-in: no default path lands in it.
    assert 'name="gw-start" value="simple">' in html and 'name="gw-start" value="full">' in html
    start_inputs = [t for t in re.findall(r"<input\b[^>]*>", html) if 'name="gw-start"' in t]
    assert len(start_inputs) == 2
    assert not any(re.search(r"\bchecked\b", t) for t in start_inputs), "no starting view is preselected"
    assert 'class="depth-pick start-pick"' in html
    assert "Notes on method and limits sit behind \u24d8." in html
    assert "with the notes on method and limits in view." in html
    core = _strip_js_comments(_read(_STATIC / "app-core.js"))
    close = function_body(core, "closeGuide")
    # Applied after the dialog closes, whichever way it closes, so the view never swaps under a modal.
    assert close.index("dlg.close()") < close.index("_gwApplyStart()")
    apply = function_body(core, "_gwApplyStart")
    assert "s.enter()" in apply and "s.leave()" in apply
    # A guide closed with no pick changes nothing and saves nothing: a first run stays in full view.
    assert apply.index("if (!pick || !s) return;") < apply.index("st.start = pick.value")
    assert apply.index("if (!pick || !s) return;") < apply.index("s.enter()")
    # Set once per opening, so going Back keeps the reader's pick; a re-run starts from the view in use.
    assert "_gwRenderStart()" in function_body(core, "openGuide")
    assert "_gwRenderStart()" not in function_body(core, "_gwPaint")
    # The only preselection is the view already in use (a peek counts as simple mode) or, on a
    # re-run, a saved pick of the full view; a first run in full view checks nothing.
    render = function_body(core, "_gwRenderStart")
    assert 'mode() !== "full"' in render
    assert 'inSimple ? "simple" : (_guideState().start ? "full" : null)' in render
    assert "want !== null && i.value === want" in render
    assert 's.mode() !== "full"' in apply


def test_simple_mode_boots_only_when_the_reader_chose_it():
    # Existing installs and a first run with no pick stay in full view: simple mode boots only
    # from its own stored switch, which only enter() writes.
    boot = _strip_js_comments(_read(_SIMPLE / "boot.js"))
    assert 'simple = localStorage.getItem("oo.ui.simple") === "1"' in boot
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    assert code.count('lsSet(K_SIMPLE, "1")') == 1
    assert 'lsSet(K_SIMPLE, "1")' in function_body(code, "enterSimple")
    # Nothing else in the front end writes the switch directly.
    for f in _STATIC.rglob("*.js"):
        if "vendor" in f.parts:
            continue
        src = _read(f)
        assert not re.search(r"setItem\(\s*[\"']oo\.ui\.simple[\"']", src), f"{f} writes oo.ui.simple"


def test_search_pages_and_filters_by_language():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    results = function_body(code, "Results")
    assert 'p.set("offset", String(rows.length))' in results, "Search shows more than its first page"
    assert "x.key !== key" in results, "a late page never lands on a newer search"
    assert "if (r.loading) return" in results, "a new search never shows the previous one's rows"
    assert "!seen[a.id]" in results, "a row pushed across the page edge is not shown twice"
    # The full analysis reads the same set: country and language scopes travel as its filters.
    full = function_body(code, "openFullAnalysis")
    assert "adv.countries" in full and "adv.langs" in full
    sp = function_body(code, "searchParams")
    assert 'p.set("langs"' in sp and '!(s.ids && s.ids.length)' in sp
    assert "/^[a-z]{2,3}(-[a-z0-9]{2,8})?$/i.test(c)" in function_body(code, "loadState")
    assert '"/api/insights/corpus-source-language-facets"' in function_body(code, "Search")


def test_today_waits_for_leads_being_built():
    code = _strip_js_comments(_read(_SIMPLE / "simple.js"))
    leads = function_body(code, "Leads")
    # The server builds leads in the background and says "refreshing": Today asks again a bounded
    # number of times instead of reading "nothing stands out" on a first visit.
    assert "r.data.refreshing" in leads and "tries >= 6" in leads
    assert leads.index("Looking for leads in your corpus") < leads.index("Nothing stands out yet")
