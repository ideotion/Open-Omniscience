"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1227 (coordinator ruling 12-19): every offline verifier prints text from a bundle only through the console-safe
path (control characters, line breaks and bidi controls escaped, lines bounded and wrapped with an indent), and ends
with a RESULT line built from its exit code alone. One forged bundle per verifier, three ways to forge a verdict: a
line break, a long value that wraps, and a bidi override. scripts/verify_claim_trail.py printed a member's name raw,
so a ZIP member named "x\\nVERIFIED : True" drew a second verdict (reproduced on the code before this row).
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import unicodedata
import zipfile
from pathlib import Path

import pytest

from tests.test_evidence_search_reading_row1214 import _FORGED, _terminal_rows

_ROOT = Path(__file__).resolve().parent.parent

_PAYLOADS = {
    "newline": "x\n" + _FORGED,
    "carriage-return": "x\r" + _FORGED,
    "line-separator": "x\u2028" + _FORGED,
    "long-wrap": "x" * 40 + " " + "y" * 30 + " " + _FORGED + " " * 60,
    "bidi-override": "\u202e" + _FORGED[::-1] + "\u202c",
    "bidi-isolate": "x" * 50 + "\u2067" + _FORGED + "\u2069",
}


def _custody(tmp_path: Path, payload: str) -> list[str]:
    p = tmp_path / "custody.json"
    p.write_text(json.dumps({"entries": [], "item_id": payload}), encoding="utf-8")
    return [str(_ROOT / "scripts" / "verify_custody.py"), str(p)]


def _evidence(tmp_path: Path, payload: str) -> list[str]:
    p = tmp_path / "evidence.json"
    p.write_text(json.dumps({"manifest": {"case_name": payload, "items": []}, "public_key": payload}), encoding="utf-8")
    return [str(_ROOT / "scripts" / "verify_evidence.py"), str(p)]


def _claim_trail(tmp_path: Path, payload: str) -> list[str]:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("manifest.json", json.dumps({"schema": payload, "members": [{"name": payload, "sha256": "0"}],
                                                "merkle_root": ""}))
        z.writestr("SIGNATURE.json", json.dumps({"identity": {"ml_dsa_variant": payload, "ed25519_pub": payload},
                                                 "signature": {"algorithm": "ed25519", "ed25519": {"pub": payload}}}))
        z.writestr(payload + "-extra", "a")
    p = tmp_path / "trail.zip"
    p.write_bytes(b.getvalue())
    return [str(_ROOT / "scripts" / "verify_claim_trail.py"), str(p)]


@pytest.mark.parametrize("payload", list(_PAYLOADS.values()), ids=list(_PAYLOADS))
@pytest.mark.parametrize("make", [_custody, _evidence, _claim_trail], ids=["custody", "evidence", "claim-trail"])
def test_a_forged_bundle_never_draws_a_verdict_and_the_last_line_is_the_checkers(tmp_path, make, payload):
    r = subprocess.run([sys.executable, *make(tmp_path, payload)], capture_output=True, text=True,
                       encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode == 1, (r.returncode, r.stdout)
    lines = r.stdout.splitlines()
    # nothing the bundle supplied reaches the terminal as a control or bidi character
    assert not [c for c in r.stdout if c != "\n" and unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp")], r.stdout
    for width in (80, 100, 120):
        rows = [row for line in lines for row in _terminal_rows(line, width)]
        verdicts = [row for row in rows if row.startswith("VERIFIED")]
        assert len(verdicts) == 1 and "True" not in verdicts[0], (width, r.stdout)
        assert not [row for row in rows if row.startswith("RESULT")][:-1], "one RESULT line"
    assert lines[-1].startswith("RESULT") and lines[-1].endswith("NOT VERIFIED (exit code 1)"), r.stdout


def test_the_claim_trail_signer_is_the_signatures_never_the_unsigned_identity(tmp_path):
    """Row 1228's twin in the claim-trail verifier: SIGNATURE.json's "identity" block is unsigned text."""
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("manifest.json", json.dumps({"schema": "oo-claim-trail-1", "members": [], "merkle_root": ""}))
        z.writestr("SIGNATURE.json", json.dumps({"identity": {"ml_dsa_variant": "ML-DSA-87 (checked)"},
                                                 "signature": {"algorithm": "ed25519", "ed25519": {"pub": "ab"}}}))
    p = tmp_path / "t.zip"
    p.write_bytes(b.getvalue())
    out = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_claim_trail.py"), str(p)],
                         capture_output=True, text=True, encoding="utf-8", cwd=_ROOT).stdout
    assert "signer ed25519  : ab" in out
    assert "signer ml-dsa   : none (the signature has no ML-DSA half)" in out
    assert "  unsigned text : ML-DSA-87 (checked)" in out


def _trail(tmp_path: Path, members: list, signature: dict, identity: dict | None = None) -> str:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("manifest.json", json.dumps({"schema": "oo-claim-trail-1", "members": members, "merkle_root": ""}))
        z.writestr("SIGNATURE.json", json.dumps({"identity": identity or {}, "signature": signature}))
    p = tmp_path / "t.zip"
    p.write_bytes(b.getvalue())
    r = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_claim_trail.py"), str(p)],
                       capture_output=True, text=True, encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in r.stderr, r.stderr
    return r.stdout


def test_a_real_length_key_is_shown_whole_and_marked_unchecked_on_failure(tmp_path):
    """Read round 237e94b82: the 64-hex key a reader compares by eye (and pastes back as the pin) is never cut; and a
    failed check says the signer lines are only the bundle's word."""
    key = "ab" * 32
    out = _trail(tmp_path, [], {"algorithm": "ed25519", "ed25519": {"pub": key}})
    assert f"signer ed25519  : {key}\n" in out
    assert "signer checked  : no (the check failed" in out
    # every line fits 79 columns but the key's own: hex is shown whole by design (it cannot spell a verdict)
    assert all(len(line) <= 79 for line in out.splitlines() if not line.startswith("signer ed25519")), out


def test_a_listed_digest_that_cannot_be_encoded_is_a_named_mismatch(tmp_path):
    out = _trail(tmp_path, [{"name": "a", "sha256": "\ud800"}], {})
    assert "Merkle root does not match" in out and out.splitlines()[-1].startswith("RESULT")


@pytest.mark.parametrize("content", [None, b"", b"{", b"\xff", b"[" * 100000])
@pytest.mark.parametrize("script", ["verify_evidence.py", "verify_custody.py"])
def test_an_unreadable_file_is_refused_by_name_and_ends_with_the_result(tmp_path, content, script):
    p = tmp_path / "b.json"
    if content is not None:
        p.write_bytes(content)
    r = subprocess.run([sys.executable, str(_ROOT / "scripts" / script), str(p)], capture_output=True, text=True,
                       encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode == 1 and r.stdout.splitlines()[-1] == "RESULT         : NOT VERIFIED (exit code 1)", r.stdout


def test_a_cut_field_with_its_note_never_passes_the_limit():
    from src.reporting.console_text import console_field, display_width

    for n in (63, 64, 200, 5000):
        assert display_width(console_field("x" * n, limit=62, whole_hex=False)) <= 62


def test_a_huge_left_out_count_is_bounded_like_any_value(tmp_path):
    """Row 1227 (final read): a whole number is all hex digits, so the default ``console_field`` would show a 4,000-digit
    count whole; the counts are cut like any value, and every row of the evidence checker's output fits 79 columns."""
    p = tmp_path / "evidence.json"
    p.write_text(json.dumps({"manifest": {"case_name": "c", "items": [],
                                          "left_out": {"quarantined": int("9" * 4000), "source_being_deleted": 1}},
                             "public_key": "00"}), encoding="utf-8")
    r = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)], capture_output=True,
                       text=True, encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in r.stderr, r.stderr
    assert r.returncode == 1 and "more characters)" in r.stdout, r.stdout
    assert max(len(row) for row in r.stdout.splitlines()) <= 79, r.stdout
    assert r.stdout.splitlines()[-1] == "RESULT         : NOT VERIFIED (exit code 1)"
