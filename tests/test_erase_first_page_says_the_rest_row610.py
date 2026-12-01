"""Row 610: an erase result that says the main database "had its first page overwritten" always says the rest was not
overwritten, including the Windows first-page fallback (R817 (4)), which carries no stop reason. Before, the sentence came only
with a reason, so the normal Windows result left the rest unsaid."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

from src.safety import crypto_erase

ROOT = Path(__file__).resolve().parents[1]


def test_first_page_without_a_reason_says_the_rest_was_not_overwritten():
    rec = {"state": "first_page", "reason": None, "touched": True, "deleted": True, "other_names": 0, "form": "plaintext"}
    words = crypto_erase.plaintext_store_sentences({"plaintext_store": rec})
    assert words[:2] == [crypto_erase.PLAIN_STORE_STATE["first_page"], crypto_erase.PLAIN_STORE_REST], words
    rec["form"] = "unknown"
    words = crypto_erase.plaintext_store_sentences({"plaintext_store": rec})
    assert words[:2] == [crypto_erase.PLAIN_STORE_STATE_UNKNOWN["first_page"], crypto_erase.PLAIN_STORE_REST], words


def test_overwritten_in_full_never_says_it():
    rec = {"state": "overwritten", "reason": None, "touched": True, "deleted": True, "other_names": 0}
    assert crypto_erase.PLAIN_STORE_REST not in crypto_erase.plaintext_store_sentences({"plaintext_store": rec})


def test_the_panic_page_says_it_for_every_first_page_result():
    js = (ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    line = next(ln for ln in js.splitlines() if 't("The rest was not overwritten.")' in ln)
    assert re.search(r'ps\.state === "first_page" \?', line), line
    assert "psReason ?" not in line.split("[t(")[0], "the sentence is again tied to a stop reason"


# --- Row 610 (R902): the line said BEFORE the erase is confirmed, where the body rewrite is not supported -----------------------


def test_the_notice_only_where_the_body_is_not_rewritten(monkeypatch, tmp_path):
    db = tmp_path / "open_omniscience.db"
    db.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: True)
    assert crypto_erase.first_page_only_notice(db, check=True) is None
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: False)
    assert crypto_erase.first_page_only_notice(db, check=True) == crypto_erase.FIRST_PAGE_ONLY_NOTICE
    assert crypto_erase.first_page_only_notice(tmp_path / "absent.db", check=True) is None  # nothing there to speak of
    assert crypto_erase.first_page_only_notice() == crypto_erase.FIRST_PAGE_ONLY_NOTICE  # not knowing the store: said


def test_a_doubt_says_it(monkeypatch):
    def boom():
        raise OSError("no")

    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", boom)
    assert crypto_erase.first_page_only_notice() == crypto_erase.FIRST_PAGE_ONLY_NOTICE


def _asked(monkeypatch, capsys, answer: str):
    seen: list[str] = []

    def fake_input(prompt=""):
        seen.append(capsys.readouterr().out)  # what was printed before the question
        return answer

    monkeypatch.setattr("builtins.input", fake_input)
    return seen


def test_the_cli_says_it_before_the_question(monkeypatch, capsys, tmp_path):
    import src.paths as paths
    from src.api import main

    db = tmp_path / "open_omniscience.db"
    db.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr(paths, "data_dir_path", lambda: tmp_path)
    monkeypatch.setattr(crypto_erase, "_resolve", lambda _x: {"main_db": db})
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: False)
    seen = _asked(monkeypatch, capsys, "no")
    with contextlib.suppress(SystemExit):
        main._panic_cli(force=False)
    assert seen and crypto_erase.FIRST_PAGE_ONLY_NOTICE in seen[0], seen
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: True)
    seen = _asked(monkeypatch, capsys, "no")
    with contextlib.suppress(SystemExit):
        main._panic_cli(force=False)
    assert seen and crypto_erase.FIRST_PAGE_ONLY_NOTICE not in seen[0], seen
    assert db.exists()  # aborted: nothing erased


def test_the_off_drive_prompt_says_it_before_the_question(monkeypatch, capsys):
    from src.api import _panic_precheck

    monkeypatch.setattr(_panic_precheck, "drive_failure_for_panic", lambda _argv: "The data drive is not there.")
    monkeypatch.setattr(crypto_erase, "plaintext_body_rewrite_supported", lambda: False)
    seen = _asked(monkeypatch, capsys, "no")
    with contextlib.suppress(SystemExit):
        _panic_precheck.precheck(["panic"])
    assert seen and crypto_erase.FIRST_PAGE_ONLY_NOTICE in seen[0], seen


def test_the_panic_page_confirm_says_it_where_the_body_is_not_rewritten():
    js = (ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    body = js[js.index("async function panicWipe"):]
    body = body[:body.index("\n    }\n")]
    assert "firstPageOnly ?" in body
    # said when in doubt (security read A): no state, a missing field or an unreadable header ("absent") keeps the line
    assert "firstPageOnly = !atRest || (atRest.erase_rewrites_plaintext_body !== true" in body
    assert '["encrypted", "n/a"].includes(corpusState)' in body and "setTimeout(" in body
    i_confirm = body.index("if (!confirm(")
    i_notice = body.index('t("' + crypto_erase.FIRST_PAGE_ONLY_NOTICE + '")')
    assert i_confirm < i_notice < body.index("prompt(") < body.index("/api/safety/panic")  # inside the confirm, before the erase
