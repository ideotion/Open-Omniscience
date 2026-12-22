"""Row 1242 (R1113): the pip-audit ignore table is well formed, every ignore expires, and both pip-audit steps use it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pip_audit_ignores as pai  # noqa: E402

_HEAD = "\t".join(pai.COLUMNS)
_ROW = "GHSA-rr9w-vmjp-9cg9\tpillow\t2026-12-22\t2027-01-21\t1244\tno fix; unreachable"


def test_the_live_table_reads_and_every_row_has_a_docket_row_and_a_reason():
    rows = pai.read(pai.TABLE.read_text(encoding="utf-8"))
    for row in rows:
        assert len(row["reason"]) >= 40, f"{row['id']}: say why it cannot be reached and that no fix exists"
        assert row["package"] and row["remove_row"].isdigit()


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "header"),
        ("id\tpackage\n", "header"),
        (f"{_HEAD}\n{_ROW.replace('pillow', '')}", "required"),
        (f"{_HEAD}\n{_ROW.replace('GHSA-rr9w-vmjp-9cg9', 'pillow-bug')}", "not a GHSA"),
        (f"{_HEAD}\n{_ROW.replace('2027-01-21', '2027-01-22')}", "within 30 days"),
        (f"{_HEAD}\n{_ROW.replace('2027-01-21', '2026-12-22')}", "within 30 days"),
        (f"{_HEAD}\n{_ROW.replace('2027-01-21', 'soon')}", "YYYY-MM-DD"),
        (f"{_HEAD}\n{_ROW.replace(chr(9) + '1244' + chr(9), chr(9) + 'row 1244' + chr(9))}", "docket row"),
        (f"{_HEAD}\n{_ROW}\n{_ROW}", "twice"),
        (f"{_HEAD}\n{_ROW}\textra", "required"),
    ],
)
def test_a_malformed_table_is_refused(text, message):
    with pytest.raises(ValueError, match=message):
        pai.read(text)


def test_an_ignore_applies_through_its_review_date_and_not_a_day_after():
    rows = pai.read(f"{_HEAD}\n{_ROW}")
    assert pai.flags(rows, dt.date(2027, 1, 21)) == (["--ignore-vuln", "GHSA-rr9w-vmjp-9cg9"], [])
    assert pai.flags(rows, dt.date(2027, 1, 22)) == ([], ["GHSA-rr9w-vmjp-9cg9"])


def test_a_row_dated_ahead_is_refused_so_the_30_days_cannot_be_stretched():
    rows = pai.read(f"{_HEAD}\n{_ROW.replace('2026-12-22', '2030-01-01').replace('2027-01-21', '2030-01-30')}")
    with pytest.raises(ValueError, match="after today"):
        pai.flags(rows, dt.date(2026, 12, 22))


def test_a_unicode_digit_is_not_a_docket_row():
    with pytest.raises(ValueError, match="docket row"):
        pai.read(f"{_HEAD}\n{_ROW.replace(chr(9) + '1244' + chr(9), chr(9) + '12\u00b2' + chr(9))}")


def test_no_workflow_carries_an_inline_ignore():
    for wf in (ROOT / ".github" / "workflows").glob("*.y*ml"):
        assert "--ignore-vuln" not in wf.read_text(encoding="utf-8"), f"{wf.name}: an ignore belongs in configs/pip_audit_ignores.tsv"


def test_the_script_prints_flags_and_fails_closed_on_a_bad_table(tmp_path, monkeypatch):
    out = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "pip_audit_ignores.py")], capture_output=True, text=True, check=True)
    assert set(out.stdout.split()) <= {"--ignore-vuln"} | {r["id"] for r in pai.read(pai.TABLE.read_text(encoding="utf-8"))}
    bad = tmp_path / "t.tsv"
    bad.write_text("nonsense\n", encoding="utf-8")
    monkeypatch.setattr(pai, "TABLE", bad)
    assert pai.main() == 1


def test_both_pip_audit_steps_pass_the_table_and_nothing_else():
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    runs = [str(s.get("run") or "") for job in doc["jobs"].values() for s in job.get("steps") or [] if "pip-audit --" in str(s.get("run") or "")]
    assert len(runs) == 2, "the weekly audit and the static job each run pip-audit once"
    for run in runs:
        assert 'ignores="$(python scripts/pip_audit_ignores.py)"' in run
        assert "pip-audit --skip-editable $ignores" in run
        assert "--ignore-vuln" not in run, "an ignore lives in configs/pip_audit_ignores.tsv with its reason, never inline"
