"""Row 550: every CI install of the project is constrained to requirements.lock, so CI tests what a release installs.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

On 2026-11-29 a test shard installed from pyproject's open range (``lxml>=5.2``) in the minutes between lxml 6.2.1's
source upload and its wheels, tried to build it from source and failed before a test ran; a release installs the
lock's ``lxml==6.1.1``. The lock itself cannot be a pip constraints file (it pins ``lxml[html-clean]``, and pip refuses
extras there), so ``scripts/lock_constraints.py`` derives one, and every ``pip install -e`` in ci.yml takes it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"
LOCK = ROOT / "requirements.lock"
_C = '-c "${{ runner.temp }}/lock-constraints.txt"'
_GEN = 'python scripts/lock_constraints.py "${{ runner.temp }}/lock-constraints.txt"'

#: Installs of the project that are deliberately NOT constrained, each with why. Exact: a new one fails, a gone one too.
_EXEMPT: dict[str, str] = {
    # The lock-file job installs the lock itself, hash-checked, then the project with no dependencies at all.
    "python -m pip install -e . --no-deps": "lockfile-install: the dependencies come from requirements.lock itself",
}

sys.path.insert(0, str(ROOT / "scripts"))
import lock_constraints as lc  # noqa: E402

#: A pip install of the project itself: editable (``-e``/``--editable``) or a plain ``.`` / ``".[extras]"`` target.
_PROJECT_INSTALL = re.compile(r"pip install\b.*(?:\s-e\s|\s--editable[\s=]|\s\.(?:\s|$)|\s\"?\.\[)")


def _project_installs(text: str) -> list[str]:
    return [re.sub(r"^run:\s*", "", ln.strip()) for ln in text.splitlines() if _PROJECT_INSTALL.search(ln + " ")]


def _problems(text: str) -> tuple[list[str], list[str]]:
    """(installs of the project that do not take the lock constraints and are not exempt, exemptions no longer present)."""
    lines = _project_installs(text)
    unconstrained = [ln for ln in lines if _C not in ln and not any(ln.startswith(e) for e in _EXEMPT)]
    gone = [e for e in _EXEMPT if not any(ln.startswith(e) for ln in lines)]
    return unconstrained, gone


def test_every_project_install_takes_the_lock_constraints():
    text = CI.read_text(encoding="utf-8")
    assert len(_project_installs(text)) >= 13, "the anchor moved: ci.yml should hold a dozen project installs"
    unconstrained, gone = _problems(text)
    assert not unconstrained, f"constrain these to the lock (row 550) or list them in _EXEMPT with why: {unconstrained}"
    assert not gone, f"listed as exempt but no longer in ci.yml -- take it off _EXEMPT: {gone}"


def test_a_new_install_line_without_the_constraints_is_caught():
    """Not only a constraint stripped from an existing line: a NEW install of the project, in any spelling, fails."""
    base = CI.read_text(encoding="utf-8")
    assert _problems(base) == ([], [])
    for added in (
        'python -m pip install -e ".[analysis,dev]"',
        "python -m pip install --editable .",
        "python -m pip install .",
        'pip install ".[geo]"',
    ):
        mutant = base + f"\n      - name: new leg\n        run: |\n          {added}\n"
        assert _problems(mutant)[0] == [added], added
    # and a constrained new line passes
    ok = base + f'\n      - name: new leg\n        run: |\n          {_GEN}\n          python -m pip install -e ".[dev]" {_C}\n'
    assert _problems(ok) == ([], [])


def test_each_constrained_install_writes_its_constraints_first_in_the_same_step():
    text = CI.read_text(encoding="utf-8").splitlines()
    for i, ln in enumerate(text):
        if _C in ln:
            # the generator runs in the same run block, on one of the lines just before the install
            before = "\n".join(text[max(0, i - 4) : i])
            assert _GEN in before, f"line {i + 1}: the constraints file is not written before this install"


def test_the_derived_file_pins_every_locked_package_without_extras_or_hashes():
    lock = LOCK.read_text(encoding="utf-8")
    out = lc.constraints(lock)
    names = re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==", lock, flags=re.M)
    assert len(out) == len(names) > 50
    assert all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==[^\s\[\]]+( .+)?", ln) for ln in out)
    assert not any("[" in ln or "--hash" in ln for ln in out)
    assert "lxml==6.1.1" in out or any(ln.startswith("lxml==") for ln in out)


def test_markers_are_kept_and_a_lock_with_nothing_pinned_is_refused(tmp_path, monkeypatch):
    assert lc.constraints('foo[x]==1.2 ; sys_platform == "win32" \\\n    --hash=sha256:ab\n') == [
        'foo==1.2 ; sys_platform == "win32"'
    ]
    empty = tmp_path / "requirements.lock"
    empty.write_text("# nothing\n", encoding="utf-8")
    monkeypatch.setattr(lc, "LOCK", empty)
    assert lc.main(["x", str(tmp_path / "c.txt")]) == 1 and not (tmp_path / "c.txt").exists()


def test_pip_accepts_the_derived_file_as_constraints(tmp_path):
    out = tmp_path / "c.txt"
    assert subprocess.run([sys.executable, str(ROOT / "scripts" / "lock_constraints.py"), str(out)], check=False).returncode == 0
    # pip parses the file without resolving anything when asked to install nothing but list the constraints' own syntax
    r = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--dry-run", "--no-index", "--no-deps", "-c", str(out), "pip"],
        capture_output=True, text=True, check=False,
    )
    assert "Constraints cannot" not in (r.stdout + r.stderr) and "Invalid requirement" not in (r.stdout + r.stderr)
