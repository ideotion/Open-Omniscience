"""Row 1290 (coordinator 12-23): the first-launch legal step's Decline warning says only what the uninstall does.

The Secure uninstall it runs removes the app's own files and erases its data and keys; it keeps a folder that is not positively the
app's install (a pip install's packages folder, row 1288) and anything on another disk (row 1289), and a broad data folder keeps all
but the app's own files (R711). So the warning never says "all of its files and data", says what is kept and where it is listed, and
tells a pip install to remove the program with pip, in every language. UI strings only: the legal documents and the consent record
are unchanged, so nobody is asked to accept again."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.legal import consent
from src.legal.documents import LEGAL_UI_EN, LEGAL_UI_FR, UI_LANGS, load_ui_strings

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("lang", UI_LANGS)
def test_every_language_says_what_the_decline_uninstall_does(lang):
    ui = load_ui_strings(lang)
    if lang not in ("en", "fr"):   # its own translation, never the English fallback
        own = json.loads((ROOT / "docs" / "legal" / lang / "ui.json").read_text(encoding="utf-8"))
        assert own["decline_warn"] == ui["decline_warn"] != LEGAL_UI_EN["decline_warn"], lang
        assert own["decline_confirm_btn"] == ui["decline_confirm_btn"] != LEGAL_UI_EN["decline_confirm_btn"], lang
    assert "pip uninstall open-omniscience" in ui["decline_warn"], lang


def test_the_english_and_french_say_what_is_kept_never_everything():
    assert "all of its files" not in LEGAL_UI_EN["decline_warn"]
    assert "everything" not in LEGAL_UI_EN["decline_confirm_btn"].lower()
    assert "kept" not in LEGAL_UI_EN["decline_confirm_btn"]
    for text in (LEGAL_UI_EN["decline_warn"], LEGAL_UI_FR["decline_warn"]):
        assert "pip uninstall open-omniscience" in text
    assert "keeps" in LEGAL_UI_EN["decline_warn"] and "uninstall log" in LEGAL_UI_EN["decline_warn"]
    assert "tous ses fichiers" not in LEGAL_UI_FR["decline_warn"] and "tout supprimer" not in LEGAL_UI_FR["decline_confirm_btn"]


def test_no_other_language_still_says_everything():
    old = {"es": "borrar todo", "de": "alles löschen", "pt": "apagar tudo", "ru": "стереть всё", "zh": "删除全部", "ja": "すべて削除",
           "id": "hapus semuanya", "ar": "حذف كل شيء", "hi": "सब कुछ हटाएँ", "bn": "সব মুছে দিন"}
    for lang, phrase in old.items():
        assert phrase not in load_ui_strings(lang)["decline_confirm_btn"], lang


def test_the_wording_change_asks_nobody_to_accept_again():
    assert consent.CONSENT_DOC_VERSION == "1.0"


def test_the_page_fallback_matches_the_english_button():
    js = (ROOT / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    assert f'ui.decline_confirm_btn || "{LEGAL_UI_EN["decline_confirm_btn"]}"' in js
    assert "Uninstall and delete everything" not in js


def test_the_warning_never_says_the_data_on_another_disk_is_kept():
    """The data folder and store are wiped wherever they are (row 1289): only a disk found INSIDE a folder removed is kept, and the
    log records what was removed (a folder refused before the watcher starts is said on the page, not in the log)."""
    text = LEGAL_UI_EN["decline_warn"]
    assert "wherever they are" in text and "found inside a folder it removes" in text and "records what it removed" in text
    assert "or anything on another disk" not in text


def test_the_decline_page_says_what_is_kept_in_its_own_language():
    js = (ROOT / "src" / "static" / "unlock.js").read_text(encoding="utf-8")
    i = js.index('post("/api/legal/decline"')
    assert "r.note_parts.concat(" in js[i:i + 1000] and "overwrite_limit_parts" in js[i:i + 1000]
    assert ".map((p) => tfl(p.i18n, p.vars || {}))" in js[i:i + 1000]



def test_the_note_never_says_a_virtualenv_goes_when_none_does(monkeypatch, tmp_path):
    """A pip install (no virtualenv of the app's own, the packages folder refused, row 1288): the note the decline page shows
    names the launchers only."""
    import src.safety.uninstall as U

    plan = {"mode": "secure", "venv": None, "venv_kept": None, "venv_link": None, "venv_boundary": None, "venv_in_folder": None,
            "launchers": [str(tmp_path / "oo.desktop")], "app_folder": None, "app_folder_refused": {"path": str(tmp_path), "why":
            "python_packages"}, "wipe_data_dir": None, "data_erased_earlier": False, "removable": True,
            "audit_log": str(tmp_path / "log"), "kept_inside": [], "boundary_kept": [], "boundary_checked": True}
    monkeypatch.setattr(U, "plan_uninstall", lambda *a, **k: dict(plan))
    res = U.request_uninstall(confirm=True, remove_folder=True, wipe_data=True, _spawn=lambda p, pid: None,
                              _arm_shutdown=lambda: None)
    assert res["note_parts"][0]["i18n"] == U.NOTE_STOP_LAUNCHERS, res["note_parts"]
