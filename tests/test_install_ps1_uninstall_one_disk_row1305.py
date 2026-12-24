"""Row 1305: ``install.ps1 -Uninstall`` follows the row 1289 one-disk rule.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

It removed ``.venv``, the bundled interpreter and (after a yes) the data folder
with ``Remove-Item -Recurse -Force``, which goes through a junction or a volume
mounted in a folder. Now a junction, a mount point or any other name-surrogate
reparse point, an entry on another volume, and one whose tag or identity cannot
be read is kept with the folders holding it and named; a symbolic link is
removed as a link; the identity read when the removal was offered is compared
again just before it.

The behavioural tests run the script's own removal block in PowerShell, offline,
in a temporary folder: the symbolic-link ones wherever pwsh or powershell runs
(Linux CI included), the junction ones on Windows, where a junction needs no
administrator.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.js_source_helper import strip_ps_comments

REPO = Path(__file__).resolve().parents[1]
PS1 = REPO / "install.ps1"


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


_DRIVER = r"""
$ErrorActionPreference = 'Stop'
$all = (Get-Content -Raw $env:OO_INSTALL_PS1) -replace "`r`n", "`n"
$s = $all.IndexOf('# Bounded removal (row 1305')
$e = $all.IndexOf("# Preflight`n")
if ($s -lt 0 -or $e -le $s) { throw 'could not find the bounded-removal block' }
function Write-Caution { param([string] $Message) Write-Output "CAUTION $Message" }
Invoke-Expression $all.Substring($s, $e - $s)
Initialize-OoFs
$root = $env:OO_SANDBOX
"""


def _ps(tmp: Path, body: str) -> subprocess.CompletedProcess[str]:
    exe = _powershell()
    assert exe is not None
    env = dict(os.environ, OO_INSTALL_PS1=str(PS1), OO_SANDBOX=str(tmp))
    return subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", _DRIVER + body],
                          capture_output=True, text=True, env=env, timeout=180)


def _venv(tmp: Path) -> Path:
    v = tmp / "app" / ".venv"
    (v / "Lib" / "a" / "b").mkdir(parents=True)
    (v / "Lib" / "a" / "b" / "f.py").write_text("x", encoding="utf-8")
    (v / "Lib" / "sibling.py").write_text("x", encoding="utf-8")
    (v / ".hidden").write_text("x", encoding="utf-8")
    return v


def _symlinks_allowed(tmp: Path) -> bool:
    try:
        (tmp / "probe-target").mkdir()
        (tmp / "probe-link").symlink_to(tmp / "probe-target", target_is_directory=True)
    except OSError:
        return False
    (tmp / "probe-link").unlink() if sys.platform != "win32" else os.rmdir(tmp / "probe-link")
    (tmp / "probe-target").rmdir()
    return True


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
def test_a_symbolic_link_inside_goes_as_a_link_and_what_it_points_to_stays(tmp_path: Path) -> None:
    if not _symlinks_allowed(tmp_path):
        pytest.skip("this account may not create symbolic links")
    v = _venv(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "yours.txt").write_text("keep", encoding="utf-8")
    (v / "Lib" / "a" / "lnk").symlink_to(outside, target_is_directory=True)
    (v / "filelink").symlink_to(outside / "yours.txt")
    r = _ps(tmp_path, f"$w = Get-OoAskId '{v}'; Write-Output \"GONE=$(Remove-OoBounded -Path '{v}' -Want $w)\"; Write-OoKept")
    assert r.returncode == 0, r.stderr + r.stdout
    assert "GONE=True" in r.stdout, r.stdout + r.stderr
    assert not os.path.lexists(v)
    assert (outside / "yours.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
def test_another_entry_under_the_name_than_when_asked_is_kept(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    for want in ("absent", "link", "unreadable"):
        r = _ps(tmp_path, f"Write-Output \"GONE=$(Remove-OoBounded -Path '{v}' -Want '{want}')\"; Write-OoKept")
        assert r.returncode == 0, r.stderr + r.stdout
        assert "GONE=False" in r.stdout, (want, r.stdout)
        assert (v / "Lib" / "a" / "b" / "f.py").exists(), want
    assert "another entry is there now than when you were asked" in _ps(
        tmp_path, f"[void](Remove-OoBounded -Path '{v}' -Want 'absent'); Write-OoKept").stdout


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
def test_a_plain_folder_is_removed_whole(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    (v / "ro.txt").write_text("x", encoding="utf-8")
    (v / "ro.txt").chmod(0o444)
    r = _ps(tmp_path, f"$w = Get-OoAskId '{v}'; Write-Output \"GONE=$(Remove-OoBounded -Path '{v}' -Want $w)\"")
    assert "GONE=True" in r.stdout, r.stdout + r.stderr
    assert not v.exists()


@pytest.mark.skipif(_powershell() is None or sys.platform == "win32" or os.geteuid() == 0,
                    reason="needs pwsh, and a non-root POSIX account for a folder that cannot be listed")
def test_a_folder_that_cannot_be_listed_is_kept_and_named(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    locked = v / "Lib" / "locked"
    locked.mkdir()
    (locked / "f").write_text("x", encoding="utf-8")
    locked.chmod(0)
    try:
        r = _ps(tmp_path, f"$w = Get-OoAskId '{v}'; Write-Output \"GONE=$(Remove-OoBounded -Path '{v}' -Want $w)\"; Write-OoKept")
    finally:
        locked.chmod(0o755)
    assert "GONE=False" in r.stdout, r.stdout + r.stderr
    assert (locked / "f").exists()
    assert f"{locked}  (it could not be opened)" in r.stdout, r.stdout


@pytest.mark.skipif(sys.platform != "win32" or _powershell() is None, reason="a junction is a Windows folder kind")
def test_a_junction_inside_is_kept_with_the_folders_holding_it_and_named(tmp_path: Path) -> None:
    v = _venv(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.db").write_text("keep", encoding="utf-8")
    junction = v / "Lib" / "a" / "j"
    r = _ps(tmp_path, f"New-Item -ItemType Junction -Path '{junction}' -Target '{outside}' | Out-Null; "
                      f"$w = Get-OoAskId '{v}'; Write-Output \"GONE=$(Remove-OoBounded -Path '{v}' -Want $w)\"; Write-OoKept")
    assert r.returncode == 0, r.stderr + r.stdout
    assert "GONE=False" in r.stdout, r.stdout
    assert (outside / "theirs.db").read_text(encoding="utf-8") == "keep"
    assert os.path.lexists(junction) and (v / "Lib" / "a").is_dir(), "the junction and the folders holding it stay"
    assert not (v / "Lib" / "sibling.py").exists() and not (v / "Lib" / "a" / "b").exists() and not (v / ".hidden").exists()
    assert f"{junction}  (a junction, mount point or other link: never entered)" in r.stdout, r.stdout


@pytest.mark.skipif(sys.platform != "win32" or _powershell() is None, reason="a junction is a Windows folder kind")
def test_a_venv_or_data_folder_that_is_a_junction_is_never_entered(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs").write_text("keep", encoding="utf-8")
    j = tmp_path / "app" / "data"
    j.parent.mkdir()
    r = _ps(tmp_path, f"New-Item -ItemType Junction -Path '{j}' -Target '{outside}' | Out-Null; "
                      f"$w = Get-OoAskId '{j}'; Write-Output \"WANT=$w\"; "
                      f"Write-Output \"GONE=$(Remove-OoBounded -Path '{j}' -OwnTop -Want $w)\"")
    assert "WANT=reparse" in r.stdout, r.stdout + r.stderr
    assert "GONE=False" in r.stdout
    assert (outside / "theirs").exists() and os.path.lexists(j)


@pytest.mark.skipif(_powershell() is None, reason="needs pwsh/powershell")
def test_the_kernel32_structs_have_the_native_layout(tmp_path: Path) -> None:
    """WIN32_FIND_DATAW: 592 bytes, dwReserved0 (the reparse tag) at 36; BY_HANDLE_FILE_INFORMATION: 52 bytes, the volume
    serial at 28, nFileIndexLow at 48. A FILETIME declared as a long under the default packing shifts every later field by
    4 bytes: the tag read was dwReserved1 (0) and every junction looked like an ordinary folder. Compiled wherever PowerShell
    runs: the layout is the marshaller's, the same on every system."""
    r = _ps(tmp_path, "Add-Type -TypeDefinition $script:OoFsSource; Write-Output \"LAYOUT=$([OoFs]::Layout())\"")
    assert "LAYOUT=592,36,52,28,48" in r.stdout, r.stdout + r.stderr


@pytest.mark.skipif(sys.platform != "win32" or _powershell() is None, reason="reads identities through kernel32")
def test_the_identity_helper_reads_the_volume_and_file_index_python_reads(tmp_path: Path) -> None:
    r = _ps(tmp_path, "Write-Output \"READY=$script:OoFsReady\"; Write-Output \"ID=$(Get-OoIdent $root)\"")
    assert "READY=True" in r.stdout, r.stdout + r.stderr
    ident = r.stdout.split("ID=", 1)[1].strip()
    vol, _, idx = ident.partition(":")
    st = os.stat(tmp_path)
    # kernel32's handle information gives the volume serial number's low 32 bits; Python 3.12 and later give all 64
    assert (int(vol), int(idx)) == (st.st_dev & 0xFFFFFFFF, st.st_ino), (ident, st.st_dev, st.st_ino)


def test_no_recursive_remove_item_is_left_in_the_uninstall() -> None:
    ps1 = strip_ps_comments(PS1.read_text(encoding="utf-8"))
    start = ps1.index("if ($Uninstall) {")
    block = ps1[start : ps1.index("if ($Check)", start)]
    assert "-Recurse" not in block, "every folder removal in -Uninstall goes through Remove-OoBounded"
    assert block.count("Remove-OoBounded") >= 3, "the .venv, the bundled interpreter and the data folder"
