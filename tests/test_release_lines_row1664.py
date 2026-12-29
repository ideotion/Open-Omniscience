"""Row 1664 (R1258): each pull request keeps its release lines in a file of its own, and one command reads them all."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import release_lines as rl  # noqa: E402


def test_every_own_file_has_the_shape_the_readme_gives():
    assert rl.problems() == []


def test_the_lines_of_a_version_come_from_both_places(tmp_path):
    d = tmp_path / "lines.d"
    d.mkdir()
    (tmp_path / "release-notes-1.2.3-lines.md").write_text("# head\n\n- shared\n", encoding="utf-8")
    (d / "README.md").write_text("- not a line\n", encoding="utf-8")
    (d / "1.2.3-b.md").write_text("- Row 2: b\n", encoding="utf-8")
    (d / "1.2.3-a.md").write_text("- Row 1: a\n", encoding="utf-8")
    (d / "1.2.30-c.md").write_text("- another version\n", encoding="utf-8")
    assert rl.release_lines("1.2.3", tmp_path) == ["- shared", "- Row 1: a", "- Row 2: b"]
    assert rl.problems(tmp_path) == []


def test_a_wrong_name_and_a_wrong_line_are_named(tmp_path):
    d = tmp_path / "lines.d"
    d.mkdir()
    (d / "row-1.md").write_text("- x\n", encoding="utf-8")
    (d / "1.2.3-x.md").write_text("no bullet\n", encoding="utf-8")
    (d / "1.2.3-y.md").write_text("\n", encoding="utf-8")
    assert [p.split(":")[0] for p in rl.problems(tmp_path)] == ["1.2.3-x.md", "1.2.3-y.md", "row-1.md"]
