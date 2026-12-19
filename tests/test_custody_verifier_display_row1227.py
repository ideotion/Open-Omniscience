"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Rows 1227 and 1228 (Plan 12-19, from the row 1214 security reads). scripts/verify_custody.py printed its ISSUES and
its notes with the bundle's own text quoted whole (an item id, a signature algorithm, a format, a key), so on a
terminal a crafted bundle could make a row begin with "VERIFIED : True" right under the real "False". Every such line
is now wrapped by the script with each continuation indented, so no row of bundle text begins at column 0. And an
ML-DSA variant with no ML-DSA key in the bundle is shown as the bundle's unsigned text, never as a checked signer.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from src.reporting.console_text import console_wrap, display_width
from tests.test_evidence_search_reading_row1214 import _FORGED, _terminal_rows

_ROOT = Path(__file__).resolve().parent.parent


def _run(tmp_path, bundle, *extra, env=None) -> str:
    p = tmp_path / "c.json"
    p.write_text(json.dumps(bundle), encoding="utf-8")
    return subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_custody.py"), str(p), *extra],
                          capture_output=True, text=True, encoding="utf-8", cwd=_ROOT, env=env).stdout


def _one_real_verdict(out: str, width: int) -> None:
    rows = [row for line in out.splitlines() for row in _terminal_rows(line, width)]
    verdicts = [r for r in rows if r.startswith("VERIFIED")]
    assert len(verdicts) == 1 and "True" not in verdicts[0], out


@pytest.mark.parametrize("pad", [26, 46, 66, 0, 5])
@pytest.mark.parametrize("unit", ["x", "中", "\u4dc0"])
def test_an_item_id_quoted_in_an_issue_never_begins_a_row(tmp_path, pad, unit):
    out = _run(tmp_path, {"entries": [], "item_id": unit * pad + _FORGED})
    for width in (80, 100, 120):
        _one_real_verdict(out, width)


def test_every_issue_line_fits_and_every_continuation_is_indented():
    lines = console_wrap("x" * 30 + _FORGED * 6, first="  - ", rest="    ")
    assert len(lines) > 1
    assert all(display_width(line) <= 79 for line in lines)
    assert all(line.startswith("    ") for line in lines[1:])
    assert "".join(line[4:] for line in lines) == "x" * 30 + _FORGED * 6, "nothing is cut"
    with pytest.raises(ValueError):
        console_wrap("x", first="a", rest="b")


def test_a_variant_with_no_ml_dsa_key_is_shown_as_unsigned_text(tmp_path):
    out = _run(tmp_path, {"entries": [], "signer": {"ed25519_pub": "00", "ml_dsa_variant": "ML-DSA-87, checked"}})
    assert "signer ml-dsa  : none (no ML-DSA key in this bundle, so nothing checked it)" in out
    assert "  unsigned text: ML-DSA-87, checked" in out


def test_with_a_key_the_signer_variant_is_the_head_signatures_never_the_bundles_text(tmp_path):
    """Reads 2 (sec1, sec2): with an ML-DSA key present, the signer block's variant is still unsigned text (the head
    does not include the signer block, and the check reads the signature's own variant): it is never shown as the
    signer's, and it is named unsigned when it differs."""
    sig = {"algorithm": "hybrid", "ml_dsa": {"variant": "ml_dsa_65", "pub": "ab"}}
    out = _run(tmp_path, {"entries": [], "head_signature": sig,
                          "signer": {"ed25519_pub": "00", "ml_dsa_pub": "ab", "ml_dsa_variant": "ML-DSA-87 (checked)"}})
    assert "signer ml-dsa  : ml_dsa_65" in out
    assert "  unsigned text: ML-DSA-87 (checked)" in out
    same = _run(tmp_path, {"entries": [], "head_signature": sig,
                           "signer": {"ed25519_pub": "00", "ml_dsa_pub": "ab", "ml_dsa_variant": "ml_dsa_65"}})
    assert "signer ml-dsa  : ml_dsa_65" in same and "unsigned text" not in same


@pytest.mark.parametrize("half", ["x", [1], 5, {"variant": 7}, None])
@pytest.mark.parametrize("algorithm", ["hybrid", "ed25519"])
def test_a_malformed_head_signature_is_refused_by_name_never_a_traceback(tmp_path, half, algorithm):
    """Delta reads (all four): the ML-DSA line reads the raw head signature whatever the verdict was."""
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"entries": [], "head": {}, "head_signature": {"algorithm": algorithm, "ml_dsa": half},
                             "signer": {"ed25519_pub": "00", "ml_dsa_pub": "ab", "ml_dsa_variant": "ML-DSA-65"}}),
                 encoding="utf-8")
    r = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_custody.py"), str(p)],
                       capture_output=True, text=True, encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode != 0 and "VERIFIED       : False" in r.stdout, r.stdout
    assert "signer ml-dsa  : none (the head signature has no ML-DSA half)" in r.stdout
    assert "  unsigned text: ML-DSA-65" in r.stdout


def test_a_wrapped_note_breaks_at_a_space_when_it_can_and_keeps_every_character():
    text = "the signed head commits to every entry hash, " * 4
    lines = console_wrap(text, first="format         : ", rest=" " * 17)
    assert len(lines) > 1 and all(display_width(line) <= 79 for line in lines)
    assert all(line.endswith(" ") for line in lines[:-1]), lines
    assert lines[0][17:] + "".join(line[17:] for line in lines[1:]) == text
    long = console_wrap("y" * 200, first="  - ", rest="    ")
    assert all(display_width(line) <= 79 for line in long) and "".join(line[4:] for line in long) == "y" * 200
