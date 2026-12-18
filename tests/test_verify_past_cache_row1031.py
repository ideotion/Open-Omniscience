"""Row 1031 (R1025): the verify-after-write reads the drive, not the system's cache, or it does not say "Verified".

Right after an export writes its volumes, the system still holds them in its page cache, and a plain re-read is served from
there: it shows the bytes this computer sent, not the ones the drive stored, which is the one failure the pass exists for (the
audit reproduced it on a loop-mounted ext4: a corrupted backing byte still read ok until the cache was dropped). Now Linux
flushes each volume and drops its cached pages before reading it, macOS turns caching off for the read, Windows reads with
FILE_FLAG_NO_BUFFERING (tests/test_unbuffered_read_row1031.py), and where none can be done (a file system or volume that
refuses) a match reads "Written and re-read", never "Verified".
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import src.backup.past_cache as pc
import src.backup.volumes as vol
from src.backup.export_folder import allocate_export_folder
from src.backup.export_summary import verify_sentence
from tests.os_scope import scope_os, scope_os_path
from tests.test_export_folder import _export

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def exported(tmp_path):
    dest = allocate_export_folder(tmp_path / "drive")
    _export(tmp_path, dest)
    return dest


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the Linux path: fsync then posix_fadvise(DONTNEED)")
def test_on_linux_each_volume_is_flushed_and_its_cached_pages_dropped_before_it_is_read(monkeypatch, exported):
    dfd = os.open(exported, os.O_RDONLY)
    try:
        if pc._linux_type(dfd) not in pc._PAGE_CACHE_LINUX or pc._linux_backed_by_a_file(dfd):
            pytest.skip("this test folder is not on a checkable page-cache file system")
    finally:
        os.close(dfd)
    calls: list[tuple] = []
    real_fsync, real_fadvise = os.fsync, os.posix_fadvise
    scope_os(
        monkeypatch, pc,
        fsync=lambda fd: (calls.append(("fsync", fd)), real_fsync(fd))[1],
        posix_fadvise=lambda fd, o, n, a: (calls.append(("fadvise", a)), real_fadvise(fd, o, n, a))[1],
    )
    res = vol.verify_volume_set(exported, past_cache=True)
    assert res["ok"] is True and res["past_cache"] is True
    n = res["checked"]
    assert [c[0] for c in calls].count("fsync") == n
    assert [c for c in calls if c[0] == "fadvise"] == [("fadvise", os.POSIX_FADV_DONTNEED)] * n


def test_where_the_cache_cannot_be_passed_a_match_is_written_and_reread_not_verified(monkeypatch, exported):
    from src.backup.volume_job import VolumeBackupManager

    monkeypatch.setattr(vol, "_past_cache_digest", lambda path, f, m: None)
    verdict = VolumeBackupManager()._verify_after_write(exported, True)
    assert verdict["state"] == "reread" and verdict["past_cache"] is False
    assert "could not read past its own cache" in verdict["method"]
    text = verify_sentence(verdict)
    assert text.startswith("Written and re-read") and "Verified" not in text


def test_one_volume_read_through_the_cache_is_enough_to_withhold_verified(monkeypatch, exported):
    seen: list[int] = []
    real = vol._past_cache_digest

    def first_only(path, f, m):
        seen.append(1)
        return real(path, f, m) if len(seen) == 1 else None

    monkeypatch.setattr(vol, "_past_cache_digest", first_only)
    res = vol.verify_volume_set(exported, past_cache=True)
    if res["checked"] > 1:
        assert res["past_cache"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX calls; Windows refusals: tests/test_unbuffered_read_row1031.py")
def test_a_refusal_by_the_file_system_falls_back_to_a_plain_read_and_says_so(monkeypatch, exported):
    def refuse(*a, **k):
        raise OSError(22, "not supported here")

    scope_os(monkeypatch, pc, fsync=refuse)
    if sys.platform == "darwin":
        import fcntl

        monkeypatch.setattr(fcntl, "fcntl", refuse)
    res = vol.verify_volume_set(exported, past_cache=True)
    assert res["ok"] is True and res["past_cache"] is False


def test_a_mismatch_is_failed_whichever_way_it_was_read(monkeypatch, exported):
    from src.backup.volume_job import VolumeBackupManager

    victim = sorted(exported.glob("*.ooenc"))[0]
    data = bytearray(victim.read_bytes())
    data[len(data) // 2] ^= 1
    victim.write_bytes(bytes(data))
    real = vol._past_cache_digest
    for hook in (real, lambda path, f, m: None):
        monkeypatch.setattr(vol, "_past_cache_digest", hook)
        assert VolumeBackupManager()._verify_after_write(exported, True)["state"] == "failed"


def test_the_plain_verify_keeps_its_old_shape():
    """The other callers (a restore, the diagnostics check) do not ask for a read past the cache."""
    import inspect

    assert inspect.signature(vol.verify_volume_set).parameters["past_cache"].default is False


def test_the_panel_hover_and_manual_say_what_is_done():
    import json

    js = (_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    assert 'verify.state === "reread"' in js
    html = (_ROOT / "src/static/index.html").read_text(encoding="utf-8")
    assert "Where this system can read past its own cache, it catches" in html
    assert "No re-read reaches past the drive&#39;s own internal cache" in html or "No re-read reaches past the drive's own internal cache" in html
    assert "it is the only thing that catches a drive that accepted" not in html
    manual = (_ROOT / "docs/USER_MANUAL.md").read_text(encoding="utf-8")
    assert '**"Written and re-read"**, never "Verified"' in manual
    key = ("Written and re-read — all {total} volumes matched their checksums, but this system could not read past its own "
           "cache, so a drive that stored different bytes may not show here. Parity and the checksums a restore reads still "
           "check it.")
    for lang in ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"):
        data = json.loads((_ROOT / "src/static/locales" / f"{lang}.json").read_text(encoding="utf-8"))
        assert data.get(key), lang


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX evidence")
def test_a_file_system_that_keeps_its_own_cache_is_never_verified(monkeypatch, exported):
    """ZFS, tmpfs, overlay, a network or FUSE mount: dropping the page cache proves nothing there."""
    monkeypatch.setattr(pc, "_linux_type", lambda fd: "zfs")
    monkeypatch.setattr(pc, "_macos_type", lambda fd: "smbfs")
    res = vol.verify_volume_set(exported, past_cache=True)
    assert res["ok"] is True and res["past_cache"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX evidence")
def test_pages_still_in_memory_after_the_drop_are_not_verified(monkeypatch, exported):
    """The drop is a request the system may ignore (another program has the file mapped, macOS keeps what it cached)."""
    monkeypatch.setattr(pc, "_resident_pages", lambda libc, fd, size, invalidate: 3)
    res = vol.verify_volume_set(exported, past_cache=True)
    assert res["ok"] is True and res["past_cache"] is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="mincore on a real Linux file")
def test_mincore_sees_a_freshly_written_file_resident_then_gone(tmp_path):
    dfd = os.open(tmp_path, os.O_RDONLY)
    try:
        usable = pc._linux_type(dfd) in pc._PAGE_CACHE_LINUX and not pc._linux_backed_by_a_file(dfd)
    finally:
        os.close(dfd)
    if not usable:
        pytest.skip("this test folder is not on a page-cache file system")
    p = tmp_path / "v"
    p.write_bytes(os.urandom(1 << 20))
    fd = os.open(p, os.O_RDONLY)
    try:
        assert (pc._resident_pages(pc._libc(), fd, 1 << 20, invalidate=False) or 0) > 0
        assert pc.read_past_cache(fd) is True
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX evidence")
def test_a_volume_that_is_a_file_in_disguise_is_never_verified(monkeypatch, exported):
    """A loop device (a mounted .img, a LUKS or VeraCrypt file container) or a macOS disk image reads from the host's cache
    of its backing file, which no drop of the upper file reaches."""
    monkeypatch.setattr(pc, "_linux_backed_by_a_file", lambda fd: True)
    monkeypatch.setattr(pc, "_macos_on_a_disk_image", lambda fd: True)
    res = vol.verify_volume_set(exported, past_cache=True)
    assert res["ok"] is True and res["past_cache"] is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/sys/dev/block on Linux")
def test_the_loop_walk_refuses_a_buffered_loop_device(monkeypatch, tmp_path):
    sysdev = tmp_path / "sys"
    loop = sysdev / "loop7"
    (loop / "loop").mkdir(parents=True)
    (loop / "loop" / "dio").write_text("0\n", encoding="ascii")
    dm = sysdev / "dm-0"
    (dm / "slaves").mkdir(parents=True)
    (dm / "slaves" / "loop7").symlink_to(loop)
    real_realpath = os.path.realpath

    def fake_realpath(p, *a, **k):
        return str(dm) if str(p).startswith("/sys/dev/block/") else real_realpath(p, *a, **k)

    scope_os_path(monkeypatch, pc, realpath=fake_realpath)
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        assert pc._linux_backed_by_a_file(fd) is True
        (loop / "loop" / "dio").write_text("1\n", encoding="ascii")
        assert pc._linux_backed_by_a_file(fd) is False
    finally:
        os.close(fd)


def test_a_reread_verdict_is_kept_in_the_run_journal():
    from src.monitoring import storage_events

    assert "reread" in storage_events._RUN_VERIFY_STATES
