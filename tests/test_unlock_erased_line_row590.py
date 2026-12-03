"""Row 590 (R889, the coordinator's wording ruling): beside every failed unlock the screen says "If this database was erased, no
passphrase will open it." The line carries no marker (R820/R823): (1) it is shown on every failed unlock, the same text in the same
place, and it reads nothing from the store, the folder, the response or an earlier session; (2) it is added beside the failure
message, never in its place; (3) nothing records that it was shown. The server half of (1): a wrong passphrase on a healthy store and
any passphrase on a store whose header the erase destroyed are answered alike, so nothing the page is sent can tell them apart.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from src.database.connect import have_driver
from tests.js_source_helper import function_source

_ROOT = Path(__file__).resolve().parent.parent
_LINE = "If this database was erased, no passphrase will open it."


def _catch_block() -> str:
    js = (_ROOT / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    return function_source(js, "go")  # the shared slicer (tests/test_source_slicing_discipline.py), brace-matched


def test_the_line_is_shown_beside_every_failed_unlock_and_reads_nothing():
    """MUTATION TARGET: the line made to depend on the failure (a status, a detail, a stored flag), which would make it a marker."""
    block = _catch_block()
    shown = block[block.index('if (btn.id === "btn-unlock") {'):]
    shown = shown[: shown.index("}") + 1]
    assert f't("{_LINE}")' in shown and 'classList.remove("hidden")' in shown
    assert not re.search(r"\be\b|status|detail|localStorage|sessionStorage|fetch|post\(", shown), shown
    assert block.index('box.textContent = e.message ? t(e.message) : t("Wrong passphrase — try again.")') < block.index(_LINE), (
        "added beside the failure message, never in its place")
    html = (_ROOT / "src" / "static" / "unlock.html").read_text(encoding="utf-8")
    assert f'<p class="tm hidden" id="msg-erased">{_LINE}</p>' in html
    assert html.index('id="msg"') < html.index('id="msg-erased"'), "one place, right under the failure message"


def test_the_line_ships_in_every_locale():
    for f in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        text = json.loads(f.read_text(encoding="utf-8")).get(_LINE)
        assert text and text.strip(), f.name


def test_nothing_on_the_server_records_the_line():
    for p in (_ROOT / "src").rglob("*.py"):
        assert "no passphrase will open it" not in p.read_text(encoding="utf-8", errors="replace"), p


@pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")
def test_a_wrong_passphrase_and_a_destroyed_header_are_answered_alike(tmp_path):
    from fastapi import HTTPException

    from src.api import unlock as unlock_mod
    from src.api.unlock import PassphraseBody
    from tests.test_erase_copies_r823 import _encrypted

    answers = []
    for name, destroy in (("healthy", False), ("erased", True)):
        store = tmp_path / name / "open_omniscience.db"
        _encrypted(store)
        if destroy:  # what the erase leaves when the name could not go: page 1 overwritten with random bytes
            with open(store, "r+b") as fh:
                fh.write(os.urandom(4096))
        with pytest.raises(HTTPException) as refused:
            unlock_mod._unlock_locked(PassphraseBody(passphrase="not-the-passphrase-Wm3#"), store)
        answers.append((refused.value.status_code, refused.value.detail))
    assert answers[0] == answers[1], answers
