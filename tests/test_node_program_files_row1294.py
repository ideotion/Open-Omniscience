"""Row 1294: tests hand node their programs as files. ``node -e <program>`` puts the program on the command line,
which Windows caps at 32,767 characters; page-code harnesses outgrew it (WinError 206 on main's Windows shard 6)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.node_program import node_file

_TESTS = Path(__file__).resolve().parent
#: a one-line probe that must resolve a package from the working folder, as only ``-e`` does
_ALLOWED = {("test_topbar_layout_row1038.py", "require('playwright')")}


def test_no_test_passes_a_program_to_node_on_the_command_line():
    # any expression naming node (a name, shutil.which("node"), str(node), node_bin) before an inline-program flag
    pattern = re.compile(
        r"""(?i)node["')\w]*\)?\s*,\s*["'](?:-e|--eval|-p|--print)["']\s*,\s*([^,\]]*)"""
    )
    found = []
    for p in sorted(_TESTS.rglob("*.py")):
        if p.name == Path(__file__).name:
            continue
        for m in pattern.finditer(p.read_text(encoding="utf-8")):
            if not any(p.name == name and probe in m.group(1) for name, probe in _ALLOWED):
                found.append(f"{p.name}: {m.group(0)[:80]}")
    assert not found, "use tests.node_program.node_file(program) in place of '-e', program:\n" + "\n".join(found)


def test_a_program_past_the_windows_command_line_cap_runs_with_its_arguments_where_they_were():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    program = "/*" + "x" * 40_000 + "*/\nprocess.stdout.write(JSON.stringify(process.argv.slice(1)));\n"
    done = subprocess.run([node, node_file(program), "first", "second"], capture_output=True, text=True, timeout=60, check=True)
    assert done.stdout == '["first","second"]'
