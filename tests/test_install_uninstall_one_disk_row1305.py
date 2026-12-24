"""Row 1305: ``install.sh --uninstall`` follows the row 1289 one-disk rule.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The script removed the virtualenv with ``rm -rf`` and, after two asks, the data
folder with ``rm -rf`` too: both go into a disk mounted inside them. Now an entry
on another device, a mount point, or one whose identity cannot be read is kept
with the folders holding it, a link is removed as a link and never followed,
the identity read when the operator was asked is compared again at removal, and
everything kept is named with its reason.

Every test runs offline in a temporary folder. Another device is simulated by a
``stat`` stand-in early on PATH that reports a different device for one name
(an unprivileged run cannot mount anything); a same-device mount point by a
mountinfo file the test reads with the script's own parser.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "install.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="install.sh is the Linux/macOS installer"
)

_FIRST = "# Bounded removal (row 1305"
_AFTER = "do_uninstall() {"


def _helpers(tmp: Path) -> Path:
    """The bounded-removal block of install.sh, alone, as a file a test shell sources."""
    lines = SCRIPT.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next(i for i, ln in enumerate(lines) if ln.startswith(_FIRST))
    end = next(i for i, ln in enumerate(lines) if i > start and ln.startswith(_AFTER))
    out = tmp / "helpers.sh"
    out.write_text("say() { printf '%s\\n' \"$*\"; }\n" + "".join(lines[start - 1 : end]), encoding="utf-8")
    return out


def _fake_stat(tmp: Path, marker: str) -> Path:
    """A ``stat`` that reports device 4242 for any argument naming ``marker``; the real one for everything else."""
    bindir = tmp / "fakebin"
    bindir.mkdir()
    f = bindir / "stat"
    f.write_text(
        "#!/usr/bin/env bash\n"
        'out="$(PATH="${PATH#*:}" stat "$@")" || exit $?\n'
        "for a in \"$@\"; do\n"
        f'  case "$a" in *{marker}*) printf \'%s\\n\' "4242:${{out#*:}}"; exit 0 ;; esac\n'
        "done\n"
        'printf \'%s\\n\' "$out"\n',
        encoding="utf-8",
    )
    f.chmod(0o755)
    return bindir


def _run(tmp: Path, body: str, *, path_first: Path | None = None):
    env = {"HOME": str(tmp), "PATH": (f"{path_first}:" if path_first else "") + os.environ["PATH"], "LC_ALL": "C"}
    script = f"set -euo pipefail\nsource '{_helpers(tmp)}'\nOO_KEPT_FILE=\"$(mktemp)\"\n{body}\n_oo_say_kept\n"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=tmp, timeout=60)


def _venv(tmp: Path) -> Path:
    v = tmp / "app" / ".venv"
    (v / "lib" / "a" / "b").mkdir(parents=True)
    (v / "lib" / "a" / "b" / "f.py").write_text("x", encoding="utf-8")
    (v / ".hidden").write_text("x", encoding="utf-8")
    (v / "with space").write_text("x", encoding="utf-8")
    (v / "-rf").write_text("x", encoding="utf-8")
    return v


def test_a_link_inside_goes_as_a_link_and_what_it_points_to_stays(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "yours.txt").write_text("keep", encoding="utf-8")
    (v / "lib" / "a" / "lnk").symlink_to(outside, target_is_directory=True)
    (v / "filelink").symlink_to(outside / "yours.txt")
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 \"$(_oo_devino '{v}')\" && echo GONE")
    assert r.returncode == 0, r.stderr
    assert "GONE" in r.stdout, r.stdout
    assert not os.path.lexists(v)
    assert (outside / "yours.txt").read_text(encoding="utf-8") == "keep"


def test_a_folder_on_another_disk_is_kept_with_the_folders_holding_it_and_named(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    mounted = v / "lib" / "a" / "MOUNTED"
    mounted.mkdir()
    (mounted / "theirs.db").write_text("keep", encoding="utf-8")
    (v / "lib" / "sibling.py").write_text("x", encoding="utf-8")
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 \"$(_oo_devino '{v}')\" || echo KEPT", path_first=_fake_stat(tmp_path, "MOUNTED"))
    assert r.returncode == 0, r.stderr
    assert "KEPT" in r.stdout
    assert (mounted / "theirs.db").read_text(encoding="utf-8") == "keep"
    assert (v / "lib" / "a").is_dir() and v.is_dir(), "the folders holding it stay"
    assert not (v / "lib" / "sibling.py").exists() and not (v / "lib" / "a" / "b").exists(), "the rest of the disk goes"
    assert not (v / ".hidden").exists() and not (v / "-rf").exists()
    assert f"{mounted}  (on another disk)" in r.stdout, r.stdout


@pytest.mark.parametrize("name", ["bind me", "disk 2", "tab\t7", "back\\1", "new\nline", "\\040 literal"])
def test_a_same_disk_mount_point_listed_by_the_system_is_kept(tmp_path: Path, name: str) -> None:
    v = _venv(tmp_path)
    bind = v / "lib" / name
    bind.mkdir()
    (bind / "theirs").write_text("keep", encoding="utf-8")
    # mountinfo writes space, tab, newline and backslash as three-digit octal escapes; "disk 2" is "disk\0402", which
    # printf %b alone would read as \0402 and lose the 2
    real = os.path.realpath(bind)
    esc = "".join(f"\\{ord(c):03o}" if c in " \t\n\\" else c for c in real)
    mi = tmp_path / "mountinfo"
    mi.write_text(f"36 35 98:0 / / rw - ext4 /dev/root rw\n37 36 98:0 /x {esc} rw - ext4 /dev/root rw\n", encoding="utf-8")
    r = _run(tmp_path, f"OO_MOUNTINFO='{mi}'\noo_rm_bounded '{v}' 0 \"$(_oo_devino '{v}')\" || echo KEPT")
    assert r.returncode == 0, r.stderr
    assert (bind / "theirs").read_text(encoding="utf-8") == "keep"
    assert not (v / "lib" / "a").exists()
    shown = real.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")
    assert f"{shown}  (a mount point)" in r.stdout, r.stdout


def test_cdpath_cannot_bend_the_resolved_path(tmp_path: Path) -> None:
    """With CDPATH set, bash's cd prints the folder it chose, and that would land in every path read with cd -P && pwd -P:
    the mount check would then never match. The script unsets it."""
    d = tmp_path / "dd"
    inner = d / "inner"
    inner.mkdir(parents=True)
    (inner / "theirs").write_text("keep", encoding="utf-8")
    mi = tmp_path / "mountinfo"
    mi.write_text(f"36 35 98:0 / / rw - ext4 /dev/root rw\n37 36 98:0 /x {os.path.realpath(inner)} rw - ext4 /dev/root rw\n",
                  encoding="utf-8")
    r = _run(tmp_path, f"export CDPATH=.:/nonexistent\nsource '{_helpers(tmp_path)}'\nOO_MOUNTINFO='{mi}'\n"
                       "oo_rm_bounded dd 1 \"$(_oo_devino dd)\" || echo KEPT")
    assert "KEPT" in r.stdout, r.stdout + r.stderr
    assert (inner / "theirs").read_text(encoding="utf-8") == "keep"


def test_a_folder_whose_name_ends_in_a_newline_keeps_its_mount_points(tmp_path: Path) -> None:
    d = tmp_path / "v2\n"
    inner = d / "inner"
    inner.mkdir(parents=True)
    (inner / "theirs").write_text("keep", encoding="utf-8")
    (d / "f").write_text("x", encoding="utf-8")
    mi = tmp_path / "mountinfo"
    esc = os.path.realpath(inner).replace("\n", "\\012")
    mi.write_text(f"36 35 98:0 / / rw - ext4 /dev/root rw\n37 36 98:0 /x {esc} rw - ext4 /dev/root rw\n", encoding="utf-8")
    r = _run(tmp_path, f"OO_MOUNTINFO='{mi}'\np=\"$(printf '%s\\n.' '{tmp_path}/v2')\"; p=\"${{p%.}}\"\n"
                       "oo_rm_bounded \"$p\" 1 \"$(_oo_devino \"$p\")\" || echo KEPT")
    assert "KEPT" in r.stdout, r.stdout + r.stderr
    assert (inner / "theirs").read_text(encoding="utf-8") == "keep"
    assert not (d / "f").exists()
    assert "v2\\n/inner  (a mount point)" in r.stdout, r.stdout


def test_a_venv_that_is_itself_on_another_disk_is_not_entered(tmp_path: Path) -> None:
    v = tmp_path / "app" / "MOUNTED_venv"
    v.mkdir(parents=True)
    (v / "theirs").write_text("keep", encoding="utf-8")
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 \"$(_oo_devino '{v}')\" || echo KEPT", path_first=_fake_stat(tmp_path, "MOUNTED"))
    assert "KEPT" in r.stdout
    assert (v / "theirs").exists()
    assert "(on another disk)" in r.stdout


def test_the_data_folder_the_operator_chose_is_emptied_and_removed(tmp_path: Path) -> None:
    d = tmp_path / "data"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "corpus.db").write_text("x", encoding="utf-8")
    (d / ".key").write_text("x", encoding="utf-8")
    r = _run(tmp_path, f"oo_rm_bounded '{d}' 1 \"$(_oo_devino '{d}')\" && echo GONE")
    assert "GONE" in r.stdout, r.stdout + r.stderr
    assert not d.exists()


def test_another_folder_under_the_name_than_when_asked_is_kept(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 '1:1' || echo KEPT")
    assert "KEPT" in r.stdout
    assert (v / "lib" / "a" / "b" / "f.py").exists()
    assert "(another folder is there now than when you were asked)" in r.stdout
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 absent || echo KEPT")
    assert "KEPT" in r.stdout and v.is_dir()
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 link || echo KEPT")
    assert "KEPT" in r.stdout and v.is_dir()
    r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 unreadable || echo KEPT")
    assert "KEPT" in r.stdout and v.is_dir()
    assert "(its identity could not be read)" in r.stdout


def test_a_venv_that_is_a_link_goes_as_a_link(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    (real / "bin").mkdir(parents=True)
    (tmp_path / "app").mkdir()
    link = tmp_path / "app" / ".venv"
    link.symlink_to(real, target_is_directory=True)
    r = _run(tmp_path, f"oo_rm_bounded '{link}' 0 link && echo GONE")
    assert "GONE" in r.stdout
    assert not os.path.lexists(link) and (real / "bin").is_dir()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any folder")
def test_a_folder_that_cannot_be_entered_is_kept_and_named(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    locked = v / "lib" / "locked"
    locked.mkdir()
    (locked / "f").write_text("x", encoding="utf-8")
    locked.chmod(0)
    try:
        r = _run(tmp_path, f"oo_rm_bounded '{v}' 0 \"$(_oo_devino '{v}')\" || echo KEPT")
    finally:
        locked.chmod(0o755)
    assert "KEPT" in r.stdout
    assert (locked / "f").exists()
    assert "(it could not be opened)" in r.stdout


def _app_copy(tmp: Path) -> Path:
    app = tmp / "app"
    (app / "assets").mkdir(parents=True)
    shutil.copy(SCRIPT, app / "install.sh")
    shutil.copy(REPO / "assets" / "logo.txt", app / "assets" / "logo.txt")
    return app


def test_the_uninstall_keeps_a_disk_mounted_in_the_venv_and_names_it(tmp_path: Path) -> None:
    app = _app_copy(tmp_path)
    v = app / ".venv"
    (v / "MOUNTED").mkdir(parents=True)
    (v / "MOUNTED" / "theirs").write_text("keep", encoding="utf-8")
    (v / "pyvenv.cfg").write_text("x", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{_fake_stat(tmp_path, 'MOUNTED')}:{os.environ['PATH']}",
        "OO_ASSUME_YES": "1",
    }
    r = subprocess.run(["bash", str(app / "install.sh"), "--uninstall"], input="", capture_output=True, text=True, env=env,
                       timeout=120)
    assert r.returncode == 0, r.stderr + r.stdout
    assert (v / "MOUNTED" / "theirs").read_text(encoding="utf-8") == "keep"
    assert not (v / "pyvenv.cfg").exists()
    assert "The virtualenv was not removed whole" in r.stdout
    assert f"{v / 'MOUNTED'}  (on another disk)" in r.stdout
    assert "rm -rf '" not in r.stdout, "the closing advice no longer offers a plain rm -rf of the app folder"
    assert "--one-file-system" in r.stdout


def test_the_shipped_script_reads_only_the_system_mount_table() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "\nOO_MOUNTINFO=/proc/self/mountinfo " in text, "set by the script, so the environment cannot replace it"
    assert "OO_TEST_MOUNTINFO" not in text


def test_the_mount_table_is_read_again_when_the_removal_starts(tmp_path: Path) -> None:
    """A mount made while the operator sat at a prompt is seen: the table is read at removal, not only at start."""
    v = _venv(tmp_path)
    bind = v / "lib" / "later"
    bind.mkdir()
    (bind / "theirs").write_text("keep", encoding="utf-8")
    mi = tmp_path / "mountinfo"
    mi.write_text("36 35 98:0 / / rw - ext4 /dev/root rw\n", encoding="utf-8")
    r = _run(tmp_path, f"OO_MOUNTINFO='{mi}'; _oo_read_mounts\nwant=\"$(_oo_devino '{v}')\"\n"
                       f"printf '37 36 98:0 /x %s rw - ext4 /dev/root rw\\n' '{os.path.realpath(bind)}' >> '{mi}'\n"
                       f"oo_rm_bounded '{v}' 0 \"$want\" || echo KEPT")
    assert "KEPT" in r.stdout, r.stdout + r.stderr
    assert (bind / "theirs").read_text(encoding="utf-8") == "keep"


def test_a_venv_link_replaced_by_a_folder_after_the_ask_is_kept() -> None:
    """The ask records "link"; oo_rm_bounded keeps a non-link under that name (the behaviour is tested above with want=link)."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'never what it points to):  $SRC_DIR/.venv"; venv_id="link"' in text, "the ask records that it was a link"


def test_no_rm_rf_is_left_in_the_uninstall() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index(_FIRST)
    body = text[start : text.index("\nmain() {", start)]
    assert "rm -rf" not in body.replace("${DIM}rm -rf${RST}", "").replace("${DIM}rm -rf --one-file-system${RST}", "")
