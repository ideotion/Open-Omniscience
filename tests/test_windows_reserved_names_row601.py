"""Row 601: on Windows a restore refuses every member name segment Windows reads as something other than a plain file name.

Lane I's security read of #2540 found that the artifact's file-member placement checked for ":" only in a name's FIRST segment
(``_unsafe_placement_reason``), so ``a/b:stream`` passed and, on Windows, wrote the NTFS alternate data stream ``stream`` of file
``b``. The same reading of the other three restore validators found more Windows forms none of them refused: a ":" in any later
segment (``member_segment_is_safe`` refused only a drive; the zip extraction only ``..`` and absolute names), a reserved device name
(``NUL``, ``con.txt``, ``COM1 .log``), a trailing dot or space (Windows strips it, so the write lands on another member's name) and a
character no Windows name holds. Every one is now refused on Windows by ONE rule (``src/backup/windows_names.py``), and stays a
plain name elsewhere.

These run on every system: ``windows_names.on_windows`` is the one place that asks which system this is, and the tests patch it to
walk the real validators' Windows path here. The first three tests failed before the fix (the "red" tests the row asks for).
"""

from __future__ import annotations

import io
import os
import zipfile

import pytest

from src.backup import artifact, folder_backup, windows_names
from src.backup.stream_backup import _require_safe_member_name
from src.backup.volumes import VolumeError

#: Names a restore must refuse on Windows, each with the form it uses.
_WINDOWS_ONLY_BAD = [
    "a/b:stream",  # the reported case (a one-letter "b:" is also a drive spelling)
    "a/file:stream",  # an alternate data stream in a LATER segment, not a drive spelling
    "logs/x.log:$DATA",
    "a/NUL",
    "a/con.txt",
    "a/COM1 .log",
    "a/lpt¹",
    "a/CONIN$",
    "a/name.",
    "a/name ",
    "a/what?",
    "a/pipe|name",
    "a/tab\tname",
]

_PLAIN = ["a/b", "a/console", "a/nul_ish", "a/com10", "a/name.txt", "a/.hidden", "a/x.y.z"]


@pytest.fixture
def as_windows(monkeypatch):
    monkeypatch.setattr(windows_names, "on_windows", lambda: True)


# --- the red tests: each one failed before row 601 ------------------------------------------------------------------------


def test_a_placed_file_member_with_a_stream_in_a_later_segment_is_refused_and_nothing_is_written(tmp_path, as_windows):
    staging = tmp_path / "stage"
    staging.mkdir()
    (staging / "blob").write_bytes(b"bytes the backup carries")
    live = tmp_path / "live-models"
    out = folder_backup.place_artifact_file_members(
        staging,
        [{"category": "models", "rel": "a/b:stream", "name": "blob"}],
        targets={"models": live},
    )
    assert out["placed"] == 0
    assert out["refused"] == [{"category": "models", "rel": "a/b:stream", "why": "unsafe rel"}]
    assert not live.exists() or not any(live.rglob("*"))


def test_a_signed_member_name_with_a_stream_in_a_later_segment_has_no_path(tmp_path, as_windows):
    assert artifact.member_path(tmp_path, "logs/file:stream") is None
    with pytest.raises(VolumeError):
        _require_safe_member_name("logs/file:stream")


def test_a_zip_entry_with_a_stream_in_a_later_segment_is_refused_before_a_byte_is_written(tmp_path, as_windows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("logs/file:stream", b"hidden")
    staging = tmp_path / "stage"
    staging.mkdir()
    with zipfile.ZipFile(buf) as zf, pytest.raises(artifact.ArtifactError):
        artifact._safe_extract(zf, staging)
    assert not any(staging.rglob("*"))


# --- every form, through every validator --------------------------------------------------------------------------------


@pytest.mark.parametrize("name", _WINDOWS_ONLY_BAD)
def test_every_windows_form_is_refused_by_every_restore_validator_on_windows(tmp_path, as_windows, name):
    assert folder_backup._unsafe_placement_reason("blob", name) == "unsafe rel"
    assert folder_backup._unsafe_placement_reason(name, "a/b") == "unsafe name"
    assert folder_backup._plain_rel(name) is False
    assert artifact.member_path(tmp_path, name) is None
    with pytest.raises(VolumeError):
        _require_safe_member_name(name)
    assert artifact.member_segment_is_safe(name.rsplit("/", 1)[1]) is False


@pytest.mark.parametrize("name", [n for n in _WINDOWS_ONLY_BAD if n != "a/b:stream"])  # "b:" is a drive spelling, refused everywhere
def test_elsewhere_each_of_them_is_a_plain_name(tmp_path, monkeypatch, name):
    monkeypatch.setattr(windows_names, "on_windows", lambda: False)
    assert folder_backup._plain_rel(name) is True
    assert artifact.member_path(tmp_path, name) == tmp_path / name
    _require_safe_member_name(name)


@pytest.mark.parametrize("name", _PLAIN)
def test_plain_names_pass_on_windows_too(tmp_path, as_windows, name):
    assert folder_backup._unsafe_placement_reason("blob", name) is None
    assert folder_backup._plain_rel(name) is True
    assert artifact.member_path(tmp_path, name) == tmp_path / name
    _require_safe_member_name(name)


@pytest.mark.parametrize(
    "seg",
    ["CON", "con", "Prn", "AUX", "NUL", "nul.tar.gz", "NUL ", "nul .txt", "COM0", "com9", "LPT³", "CLOCK$", "conout$.x"],
)
def test_every_reserved_device_spelling_is_read_as_the_device(seg):
    assert windows_names.windows_reads_differently(seg) is True


@pytest.mark.parametrize("seg", ["", ".", "..", "CONSOLE", "nul-x", "com", "lpt10", "auxiliary.txt", "x.nul"])
def test_names_that_only_look_like_a_device_are_left_to_the_other_checks(seg):
    assert windows_names.windows_reads_differently(seg) is False


def test_the_running_system_is_asked_in_one_place_only():
    """A second ``os.name`` test beside the rule would be a second answer a test could not reach."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "backup"
    for name in ("artifact.py", "folder_backup.py", "windows_names.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert 'os.name == "nt" and ":"' not in text, name
    assert (root / "windows_names.py").read_text(encoding="utf-8").count("os.name") == 1


# --- the second security read's findings: volume names, a device in a middle segment, the folder restore's own walk -----------


@pytest.mark.parametrize("name", ["report.pdf.", "manifest.json ", "NUL", "con.ooenc", "COM1", "vol-01.ooenc:x"])
def test_a_volume_name_windows_reads_as_another_file_or_a_device_is_refused_on_windows(as_windows, name):
    """Parity recovery replaces a bad volume at ``folder / name``: on Windows ``report.pdf.`` IS ``report.pdf``, a file of the folder
    that is not in the set, which the replace would overwrite."""
    from src.backup import stream_backup, volumes

    with pytest.raises(VolumeError):
        stream_backup._require_safe_volume_name(name)
    assert volumes._plain_volume_name(name) is False


@pytest.mark.parametrize("name", ["vol-0001.ooenc", "manifest.json", "volumes.json", "a.b-c_d"])
def test_the_volume_names_the_app_writes_still_pass_on_windows(as_windows, name):
    from src.backup import stream_backup, volumes

    stream_backup._require_safe_volume_name(name)
    assert volumes._plain_volume_name(name) is True


@pytest.mark.parametrize("name", ["NUL/x", "a/con.d/x", "a/name./x"])
def test_a_device_or_trailing_dot_in_a_middle_segment_is_refused_too(tmp_path, as_windows, name):
    assert folder_backup._plain_rel(name) is False
    assert artifact.member_path(tmp_path, name) is None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, b"x")
    with zipfile.ZipFile(buf) as zf, pytest.raises(artifact.ArtifactError):
        artifact._safe_extract(zf, tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot hold the file this test lists: elsewhere it is made and listed as a drive written by another system would list it")
def test_the_folder_restore_does_not_place_a_listed_file_windows_reads_as_another_name(tmp_path, as_windows):
    """A drive written by another system (ntfs-3g, a network share) can list ``name.`` or ``a:b`` to Windows."""
    backup = tmp_path / "backup"
    dump = "enwiki-latest-pages-articles.xml.bz2"  # row 621: the wiki folder takes only a real dump name
    for rel in (dump, dump + ".", "x:stream"):
        (backup / "wiki_dumps" / rel).parent.mkdir(parents=True, exist_ok=True)
        (backup / "wiki_dumps" / rel).write_bytes(rel.encode())
    targets = {c: tmp_path / "live" / c for c in ("wiki_dumps", "osm_regions", "models", "hf_models")}
    res = folder_backup.restore_folder_backup(backup, targets=targets)
    live = targets["wiki_dumps"]
    assert sorted(p.name for p in live.iterdir()) == [dump]
    assert (live / dump).read_bytes() == dump.encode()
    assert res["restored"] == 1
