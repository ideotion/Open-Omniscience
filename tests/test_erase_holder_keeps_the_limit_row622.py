"""Row 622 (0.6 blocker): when another program had, or may have had, the store open (``other_holder`` not "none", which on Windows is
every erase, R805), the holder check ADDS its sentence to the erase's limit and never replaces it. It used to rebuild the limit from
the guarantee alone, so "key material may remain", the copies, segments, keys-left, sign-in-token, linked, shaped-left and
not-removed sentences were dropped from the result the user reads."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from src.safety import crypto_erase as ce

HOLDER_STATES = [ce.HOLDER_HELD, ce.HOLDER_UNKNOWN]


def _force_holder(monkeypatch, state: str) -> None:
    monkeypatch.setattr(ce, "shut_out_held", lambda generation: None)
    monkeypatch.setattr(ce, "settle_other_holders", lambda generation, **k: state)


def _holder_sentence(report: dict) -> str:
    return ce._LIMIT_NOTE_NOT_CLEAN if ce._guarantee_state(report) is True else ce._NOT_CLEAN_PLAIN_SENTENCE


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in text.split(". ") if s.strip()]


def _erase_under(monkeypatch, state: str, data: Path) -> tuple[dict, list[str]]:
    """A real erase whose own holder check (the erase runs it itself, after closing its pool) sees ``state``. Returns the report
    and the limit's own sentences as the erase built them, read just before the holder check."""
    _force_holder(monkeypatch, state)
    seen: list[str] = []
    real = ce.finish_holder_check

    def snap(report, generation):
        seen.extend(report.get("limit_detail") or [])
        return real(report, generation)

    monkeypatch.setattr(ce, "finish_holder_check", snap)
    return ce.quick_crypto_erase(confirm=True, data_dir=data), seen


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_record_left_keeps_key_material_may_remain(tmp_path, monkeypatch, state):
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / ce._MAIN_DB).write_bytes(os.urandom(8192))
    monkeypatch.setattr(ce, "_take_record", lambda folder, dfd=None: (None, "left"))
    report, _seen = _erase_under(monkeypatch, state, data)
    assert report["other_holder"] == state
    assert ce._RECORD_LEFT_SENTENCE in report["limit"], "the holder check dropped 'key material may remain'"
    assert _holder_sentence(report) in report["limit"]
    assert "nothing in the erased library can be read" not in report["limit"]


@pytest.mark.skipif(os.name != "posix", reason="a hard link to a database copy")
@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_refused_linked_copy_is_still_said(tmp_path, monkeypatch, state):
    main, snap = tmp_path / "open_omniscience.db", tmp_path / "open_omniscience.salvage-20261124T101010Z.db"
    for p in (main, snap):
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE t(x)")
        con.commit()
        con.close()
    other = tmp_path.parent / f"{tmp_path.name}-victim.db"
    os.link(snap, other)
    try:
        report, _seen = _erase_under(monkeypatch, state, tmp_path)
        assert report["other_holder"] == state
        assert ce._LINKED_REFUSED_SENTENCE.format(n=1) in report["limit"], "the holder check dropped the refused-copy sentence"
        assert _holder_sentence(report) in report["limit"]
    finally:
        other.unlink()


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_every_sentence_of_a_real_limit_survives_except_the_closing_guarantee(tmp_path, monkeypatch, state):
    """The property itself, on a real erase: every sentence the erase said before the holder check is still said after it, apart
    from the closing guarantee, which gives way to the not-clean one."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / ce._MAIN_DB).write_bytes(os.urandom(8192))
    monkeypatch.setattr(ce, "_take_record", lambda folder, dfd=None: (None, "left"))
    report, seen = _erase_under(monkeypatch, state, data)
    detail = "".join(seen)
    assert detail.strip(), "nothing to keep: this test no longer covers the case"
    for s in _sentences(detail):
        assert s in report["limit"], s
    assert "limit_detail" not in report


@pytest.mark.parametrize("state", [ce.HOLDER_NONE, *HOLDER_STATES])
def test_a_folder_not_removed_is_said_once(tmp_path, monkeypatch, state):
    """Security read B: the not-removed sentence sits inside the erase's own limit; settle_removed, which runs after the holder
    check, added it again in front whenever the limit did not start with it."""
    data = tmp_path / "OOS data"
    data.mkdir()
    (data / ce._MAIN_DB).write_bytes(os.urandom(8192))
    (data / "keys").mkdir()
    (data / "keys" / "operator-notes.txt").write_text("mine", encoding="utf-8")  # kept on purpose: the folder is kept
    (data / "stuck").mkdir()
    (data / "stuck" / "f").write_text("x", encoding="utf-8")
    monkeypatch.setattr(ce, "_take_record", lambda folder, dfd=None: (None, "left"))
    real_remove = ce._remove_app_folders
    monkeypatch.setattr(ce, "_remove_app_folders",
                        lambda roots, dfd=None, **k: real_remove([r for r in roots if r.name != "stuck"], dfd, **k))
    report, _seen = _erase_under(monkeypatch, state, data)
    assert report["limit"].count(ce._NOT_REMOVED_SENTENCE) == 1, report["limit"]
    assert ce._RECORD_LEFT_SENTENCE in report["limit"]


# One case per sentence the erase's limit can carry beside its closing note. Each is put in the report the way the erase puts it
# (in limit_detail, or as the counts _incomplete_sentences reads), then the holder check runs for each holder state.
_DETAIL_CASES = {
    "record left": ([ce._RECORD_LEFT_SENTENCE + " ", ""], {}),
    "copies short": ([ce._COPIES_SHORT_SENTENCE.format(n=2) + " ", ""], {}),
    "copies overwritten": ([ce._COPIES_OVERWRITTEN_SENTENCE.format(n=3) + " ", ""], {}),
    "segments short": ([ce._SEGMENTS_SHORT_SENTENCE.format(n=1) + " ", ""], {}),
    "segments overwritten": ([ce._SEGMENTS_OVERWRITTEN_SENTENCE.format(n=4) + " ", ""], {}),
    "keys left": (["", ce._KEYS_LEFT_SENTENCE + " "], {}),
    "sign-in token left": (["", ce._HF_TOKEN_LEFT_SENTENCE.format(folders="hf") + " "], {}),
    "linked refused": (["", ce._LINKED_REFUSED_SENTENCE.format(n=1) + " "], {}),
    "linked keys": (["", ce._LINKED_KEYS_SENTENCE.format(n=1) + " "], {}),
    "linked left": (["", ce._LINKED_LEFT_SENTENCE.format(n=1) + " "], {}),
    "linked written": (["", ce._LINKED_WRITTEN_SENTENCE.format(n=1) + " "], {}),
    "shaped left": (["", ce._SHAPED_LEFT_SENTENCE.format(folders="weather_context", n=1) + " "], {}),
    "not removed": (["", ce._NOT_REMOVED_SENTENCE + " "], {}),
    "partial": (["", ""], {"partially_overwritten": 1}),
    "failed": (["", ""], {"not_overwritten": 1}),
}


@pytest.mark.parametrize("state", HOLDER_STATES)
@pytest.mark.parametrize("encrypted", [True, False, None])
@pytest.mark.parametrize("case", sorted(_DETAIL_CASES))
def test_each_limit_sentence_is_kept_for_every_holder_state(monkeypatch, case, encrypted, state):
    detail, counts = _DETAIL_CASES[case]
    report = {"limit_detail": detail, "encrypted_corpus": encrypted, "limit": "before", **counts}
    expected = (detail[0] + detail[1]).strip() or ce._incomplete_sentences(counts).strip()
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    assert report["other_holder"] == state
    assert expected in report["limit"], f"{case}: dropped"
    assert _holder_sentence(report) in report["limit"], f"{case}: the holder sentence is missing"
    assert report["limit"].count(expected) == 1, f"{case}: said twice"
    assert ce._LIMIT_NOTE not in report["limit"], "the clean guarantee is never said beside a holder"


def test_the_erase_puts_its_limit_detail_on_the_report():
    src = (Path(__file__).resolve().parents[1] / "src" / "safety" / "crypto_erase.py").read_text(encoding="utf-8")
    assert '"limit_detail": limit_detail,' in src
    assert "limit_detail[0] + _incomplete_sentences(shorts) + limit_detail[1]" in src


@pytest.mark.parametrize("state", [ce.HOLDER_NONE, *HOLDER_STATES])
def test_the_detail_never_stays_on_the_report(monkeypatch, state):
    """Security read: a second copy of the limit's sentences on the API response would go stale once the limit is edited later."""
    report = {"limit_detail": [ce._RECORD_LEFT_SENTENCE + " ", ""], "encrypted_corpus": True, "limit": "x"}
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    assert "limit_detail" not in report


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_unlisted_folders_with_a_holder_keep_every_sentence(monkeypatch, state):
    report = {"limit_detail": [ce._RECORD_LEFT_SENTENCE + " ", ce._KEYS_LEFT_SENTENCE + " "], "encrypted_corpus": True,
              "limit": "x", "unlisted_folders": 2}
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    for s in (ce._RECORD_LEFT_SENTENCE, ce._KEYS_LEFT_SENTENCE, ce._UNLISTED_SENTENCE, ce._LIMIT_NOTE_NOT_CLEAN):
        assert report["limit"].count(s) == 1, s


@pytest.mark.parametrize("state", HOLDER_STATES)
def test_a_lost_drive_with_a_holder_keeps_its_own_limit_shape(monkeypatch, state):
    """The erase's own limit for a drive that went away is its sentence and the defence tail; the holder adds, never removes it."""
    report = {"limit_detail": [ce._RECORD_LEFT_SENTENCE + " ", ""], "encrypted_corpus": True, "limit": "x", "drive_lost": True}
    _force_holder(monkeypatch, state)
    ce.finish_holder_check(report, 0)
    assert report["limit"].startswith(ce._drive_failure_sentence(report))
    assert ce._LIMIT_NOTE_NOT_CLEAN in report["limit"]
