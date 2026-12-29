"""Row 1242 (R1113): the pip-audit ignore table is well formed, every ignore expires, and both pip-audit steps use it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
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


def _other_uses_of_bleach(source: str) -> list[str]:
    """Everything in ``source`` that reaches bleach other than ``import bleach`` and ``bleach.clean``."""
    tree = ast.parse(source)
    cleaned = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "clean"}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"line {node.lineno}: import {a.name}" for a in node.names if a.name.split(".")[0] == "bleach" and (a.name != "bleach" or a.asname)]
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == "bleach":
            found.append(f"line {node.lineno}: from {node.module} import")
        elif isinstance(node, ast.ImportFrom) and any(a.name == "bleach" for a in node.names):
            found.append(f"line {node.lineno}: bleach taken from another module")
        elif isinstance(node, ast.Attribute) and node.attr == "bleach":
            found.append(f"line {node.lineno}: bleach reached through another module")
        elif isinstance(node, ast.Name) and node.id == "bleach" and id(node) not in cleaned:
            found.append(f"line {node.lineno}: bleach used other than as bleach.clean")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.split(".")[0] == "bleach":
            found.append(f"line {node.lineno}: the module name {node.value!r}")  # importlib, sys.modules
    return found


def test_the_app_uses_nothing_of_bleach_but_clean():
    """Row 1852 (R1286): the ignore for GHSA-g75f-g53v-794x holds only while ``bleach.linkify`` cannot be reached from the app."""
    uses = {}
    for path in (ROOT / "src").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "bleach" in text:
            uses[path.relative_to(ROOT).as_posix()] = _other_uses_of_bleach(text)
    assert "src/utils/security.py" in uses, "the one place that cleans HTML with bleach is gone: look at row 1853 again"
    assert not {p: u for p, u in uses.items() if u}


@pytest.mark.parametrize(
    "source",
    [
        "import bleach\nbleach.linkify(t, parse_email=True)",
        "from bleach import linkify",
        "from bleach.linkifier import Linker",
        "import bleach.linkifier",
        "from src.utils.security import bleach as b\nb.linkify(t)",
        "from src.utils import security\nsecurity.bleach.linkify(t)",
        "import bleach as b\nb.linkify(t)",
        "import bleach\nb = bleach\nb.linkify(t)",
        "import bleach\ngetattr(bleach, 'linkify')(t)",
        "import importlib\nimportlib.import_module('bleach.linkifier')",
    ],
)
def test_every_way_to_the_linkifier_is_seen(source):
    assert _other_uses_of_bleach(source)
    assert not _other_uses_of_bleach("import bleach\nbleach.clean(t, strip=True)")
