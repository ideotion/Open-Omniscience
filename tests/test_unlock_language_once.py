"""Why the seventeen unlock.js lines stay on the frozen-renderer list (row 367, Plan's ruling).

``configs/i18n_frozen_renderers.txt`` keeps ``unlock.js dlCheck``, ``dlContinue``, ``dlRestartRequired``, ``go``, ``tick``
and ``waitReadyThenEnter``, (row 1034) the lock-screen wipe's ``_lockWipeFailed``, ``lockPanic`` and ``lockUninstall``, and (row 1021) the encrypt-at-start
view's ``doAtStart``, ``_afterAtStartFailure``, ``_sayStartError``, ``_waitOutTheRun``, ``sayBeforeEntering`` and ``watch`` (rows 1021, 1604), and (row 1358) ``wipeKeep`` and ``wipePhase``:
they write translated words once, and nothing on the lock page could ask them to redraw.
That is safe only while the lock page's language is settled before any of those seventeen has drawn anything: ``OOI18N.init`` reads the saved
choice once when the page loads, and the first-launch language step may set it (its one ``setLang`` is inside ``pickLanguage``). There is no
switcher on the page and no listener for a change made in another tab. If any of these facts changes, those lines freeze in the wrong language and must be held through ooLive like the app's own.
"""

from __future__ import annotations

import pathlib
import re

_STATIC = pathlib.Path(__file__).resolve().parents[1] / "src" / "static"
_JS = (_STATIC / "unlock.js").read_text(encoding="utf-8")
_HTML = (_STATIC / "unlock.html").read_text(encoding="utf-8")


def _body(name: str) -> str:
    at = _JS.index("function " + name + "(")
    start = _JS.index("{", _JS.index(")", at))
    depth = 0
    for i in range(start, len(_JS)):
        depth += {"{": 1, "}": -1}.get(_JS[i], 0)
        if depth == 0:
            return _JS[start : i + 1]
    raise AssertionError(name + " has no end")


def test_the_lock_page_sets_its_language_only_in_the_first_launch_step():
    assert len(re.findall(r"\bsetLang\(", _JS)) == 1, (
        "unlock.js may set the language in one place only"
    )
    assert "setLang" in _body("pickLanguage"), "and that place is the first-launch language step"
    # ... reached only from the language step's own buttons, and that step only from the first-launch branch, before the
    # seventeen lines can draw.
    assert len(re.findall(r"\bpickLanguage\(", _JS)) == 2, (
        "pickLanguage is declared and called once"
    )
    assert "pickLanguage(" in _body("showLanguageStep"), "its one caller is the language step"
    calls = [
        line
        for line in _JS.splitlines()
        if re.search(r"\bshowLanguageStep\(\)", line) and "function " not in line
    ]
    assert len(calls) == 1 and '"fresh"' in calls[0], (
        "the language step opens only on a first launch"
    )
    # ... and nothing the page loads sets it again, or follows another tab
    for name in ("data-volume.js", "i18n.js"):
        js = (_STATIC / name).read_text(encoding="utf-8")
        assert '"storage"' not in js, name + " follows a language changed in another tab"
        assert name == "i18n.js" or "setLang" not in js, name + " sets the page's language"
    assert "oo:langchange" not in _JS, (
        "a lock page that listens for a switch must hold its lines through ooLive"
    )


def test_the_lock_page_has_no_language_switcher():
    for switcher in ("oo-lang-select", "lang-switch", "lang-menu"):
        assert f'id="{switcher}"' not in _HTML and switcher not in _JS, (
            switcher + " on the lock page would leave the seventeen unlock.js lines frozen"
        )


def test_the_listed_lines_are_still_the_ones_this_reason_covers():
    listed = (
        pathlib.Path(__file__).resolve().parents[1] / "configs" / "i18n_frozen_renderers.txt"
    ).read_text(encoding="utf-8")
    rows = sorted(line.split()[1] for line in listed.splitlines() if line.startswith("unlock.js "))
    assert rows == [
        "_afterAtStartFailure",  # row 1021: the at-start page after a failed answer, same page, same reason
        "_lockWipeFailed",  # row 1034: the lock-screen wipe lines, drawn on the same page under the same reason
        "_sayStartError",  # row 1021: the start-up error beside the unlock form after a failed open at start
        "_waitOutTheRun",  # row 1021: the phase line while the encryption at start runs
        "dlCheck",
        "dlContinue",
        "dlRestartRequired",
        "doAtStart",  # row 1021: the consent reminder on the encrypt-at-start view, same page, same reason
        "go",
        "lockPanic",
        "lockUninstall",
        "sayBeforeEntering",  # row 1604: what a start asked to encrypt ended with, until Continue
        "tick",
        "waitReadyThenEnter",
        "watch",  # row 1604: the phase line while "Start without encrypting" waits behind another window's encryption
        "wipeKeep",  # row 1358: "Keep it" on the unfinished wipe's question, same page, same reason
        "wipePhase",  # row 1358: what the page says of a wipe that still runs or has ended, drawn again every 2 s, same page, same reason
    ]
    assert "tests/test_unlock_language_once.py" in listed, (
        "the list names the test that pins why these lines stay"
    )
