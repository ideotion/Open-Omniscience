"""Every test module collects with the names Windows lacks taken away (row 599).

One module that does not import on Windows takes its whole Windows shard down: shard 1 ran no test at all while
``test_restore_key_member_reads_row384.py`` named ``os.mkfifo`` in a parametrize list. ``tests/collect_without_posix.py``
collects the suite in a child with ``os.mkfifo``, ``os.pread`` and their siblings removed and ``fcntl``, ``pwd``, ``grp``,
``resource`` and ``termios`` refused to test code, so the Linux and macOS legs catch the next one before a Windows leg does.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="on Windows these names are really absent, so each Windows shard's own collection is this check",
)


def _collect(folder: Path, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tests.collect_without_posix", str(folder)],
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(_ROOT)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=900,
        check=False,
    )


def test_every_test_module_collects_without_the_names_windows_lacks():
    done = _collect(_ROOT / "tests", _ROOT)
    errors = [line for line in done.stdout.splitlines() if line.startswith("ERROR ") or line.startswith("E   ")]
    assert done.returncode == 0 and not errors, (
        "these test modules do not import where os.mkfifo/os.pread/fcntl/pwd/grp/resource/termios are absent, as on Windows, "
        "where each takes its whole shard down: name the POSIX-only call inside the test (a lambda in a parametrize list, an "
        f"import inside the function) and skip it there with the reason\n{chr(10).join(errors) or done.stdout[-3000:]}\n{done.stderr[-2000:]}"
    )
    assert " tests collected" in done.stdout or " test collected" in done.stdout, done.stdout[-2000:]


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ("import fcntl\n\n\ndef test_x():\n    pass\n", "No module named 'fcntl' (absent on Windows)"),
        ("from pwd import getpwuid\n\n\ndef test_x():\n    pass\n", "No module named 'pwd' (absent on Windows)"),
        (
            "import os\n\nimport pytest\n\n\n@pytest.mark.parametrize('f', [os.mkfifo])\ndef test_x(f):\n    pass\n",
            "module 'os' has no attribute 'mkfifo'",
        ),
        ("import os\n\nREAD = os.pread\n\n\ndef test_x():\n    pass\n", "module 'os' has no attribute 'pread'"),
    ],
    ids=["import-fcntl", "from-pwd", "mkfifo-in-parametrize", "pread-at-module-level"],
)
def test_the_child_refuses_each_shape_windows_would(tmp_path, body, said):
    folder = tmp_path / "tests"
    folder.mkdir()
    (folder / "test_planted.py").write_text(body, encoding="utf-8")
    done = _collect(folder, tmp_path)
    assert done.returncode != 0 and said in done.stdout, done.stdout[-2000:]


def test_the_child_leaves_guarded_and_deferred_uses_alone(tmp_path):
    """A name reached only inside a test, behind a lambda, or by importorskip collects: that is what Windows can collect."""
    folder = tmp_path / "tests"
    folder.mkdir()
    (folder / "test_planted.py").write_text(
        "import os\n\nimport pytest\n\n\n"
        "@pytest.mark.parametrize('make', [lambda p: os.mkfifo(p)])\n"
        "def test_x(make):\n    import fcntl  # noqa: F401\n\n\n"
        "def test_y():\n    pytest.importorskip('termios')\n",
        encoding="utf-8",
    )
    done = _collect(folder, tmp_path)
    assert done.returncode == 0 and "2 tests collected" in done.stdout, done.stdout[-2000:]
