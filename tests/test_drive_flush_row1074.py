"""Row 1074 (audit D4-13): on macOS ``fsync`` stops at the drive, whose own cache a power cut can lose. Every point that
claims a write, a rename or an overwrite is on disk now also asks the drive to flush (``F_FULLFSYNC``), through the one
helper ``src.utils.drive_flush.drive_flush``; the corpus's checkpoints do the same (``PRAGMA checkpoint_fullfsync``).

The ratchet below fails when a new ``os.fsync`` appears without the drive flush beside it, unless its file is listed with
a reason, so the choice is made each time and never by omission."""

from __future__ import annotations

import errno
import os
import re
import sys
import time
import types
import warnings
from pathlib import Path

import pytest

from src.utils import drive_flush as df

ROOT = Path(__file__).resolve().parents[1]

#: ``os.fsync`` calls that are NOT followed by the drive flush, per file, with the reason. A count, so a new one is a decision.
_WITHOUT_DRIVE_FLUSH = {
    # erase overwrites state their own limit (an SSD or a copy-on-write filesystem may keep the old blocks whatever is
    # flushed); a drive-cache flush there is a separate ruling, not a durability claim this row makes
    "src/safety/crypto_erase.py": 12,
    "src/safety/uninstall.py": 3,
    # logs, reports and caches: losing the last lines to a power cut loses nothing the app claims was kept
    "src/backup/runlog.py": 3,
    # the model cache's file lists: kept import-light on purpose (its module docstring); a lost list is rebuilt from the files
    "src/backup/hf_layout.py": 2,
    "src/api/diagnostics/bundle.py": 2,
    "src/monitoring/merge_diag.py": 1,
    "src/monitoring/diagnostics_runs.py": 1,
    "src/monitoring/collect_perf.py": 1,
    "src/backup/past_cache.py": 1,  # already F_FULLFSYNC on macOS, by hand (row 1031)
    "src/analytics/columnar.py": 1,
}


def _bare_fsyncs() -> dict[str, int]:
    out: dict[str, int] = {}
    for p in sorted((ROOT / "src").rglob("*.py")):
        lines = p.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^\s*os\.fsync\((.+)\)\s*$", line)
            if not m:
                continue
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if f"drive_flush({m.group(1)})" in nxt:
                continue
            rel = p.relative_to(ROOT).as_posix()
            out[rel] = out.get(rel, 0) + 1
    return out


def test_every_fsync_is_followed_by_the_drive_flush_or_listed_with_a_reason():
    assert _bare_fsyncs() == _WITHOUT_DRIVE_FLUSH


def test_the_commit_points_the_row_names_flush_the_drive():
    covered = {
        "src/safety/file_lock.py": 2,  # atomic_replace's file, flush_folder's folder
        "src/custody/keyfile.py": 2,
        "src/database/connect.py": 2,
        "src/database/repair.py": 3,
        "src/database/segment_open.py": 5,
        "src/backup/merge.py": 1,
        "src/backup/folder_backup.py": 3,  # the large-data backup's copies, its manifest and its folder
    }
    for rel, n in covered.items():
        assert (ROOT / rel).read_text(encoding="utf-8").count("drive_flush(") >= n, rel


def test_the_corpus_checkpoints_ask_for_a_full_flush_on_macos_only():
    for rel in ("src/database/session.py", "src/versioned/store.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        i = src.index('PRAGMA checkpoint_fullfsync=ON')
        assert 'if sys.platform == "darwin":' in src[i - 400 : i], rel
        assert "synchronous=NORMAL" in src, rel


class _Fcntl(types.SimpleNamespace):
    def __init__(self, fault: OSError | None = None):
        super().__init__(F_FULLFSYNC=51, calls=[])
        self._fault = fault

    def fcntl(self, fd, op):
        self.calls.append((fd, op))
        if self._fault is not None:
            raise self._fault
        return 0


def _as_darwin(monkeypatch, fake: _Fcntl) -> None:
    monkeypatch.setattr(df, "sys", types.SimpleNamespace(platform="darwin", stderr=sys.stderr))
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    monkeypatch.setattr(df, "_SKIPPED", {})


def test_on_macos_the_drive_is_asked(monkeypatch):
    fake = _Fcntl()
    _as_darwin(monkeypatch, fake)
    assert df.drive_flush(7) is True
    assert fake.calls == [(7, 51)]


def test_a_filesystem_that_cannot_is_named_once_and_counted(monkeypatch, capsys):
    fake = _Fcntl(OSError(errno.ENOTSUP, "Operation not supported"))
    _as_darwin(monkeypatch, fake)
    assert df.drive_flush(7) is False
    assert df.drive_flush(8) is False
    assert df.drive_flush_skips() == {errno.errorcode[errno.ENOTSUP]: 2}
    assert capsys.readouterr().err.count("drive flush:") == 1


def test_a_drive_that_failed_to_flush_is_raised(monkeypatch):
    _as_darwin(monkeypatch, _Fcntl(OSError(errno.EIO, "Input/output error")))
    with pytest.raises(OSError) as err:
        df.drive_flush(7)
    assert err.value.errno == errno.EIO


def test_elsewhere_it_asks_nothing(monkeypatch):
    fake = _Fcntl()
    monkeypatch.setattr(df, "sys", types.SimpleNamespace(platform="linux", stderr=sys.stderr))
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    assert df.drive_flush(7) is True
    assert fake.calls == []


@pytest.mark.skipif(sys.platform != "darwin", reason="F_FULLFSYNC is macOS only")
def test_on_a_real_mac_it_works_and_its_cost_is_measured(tmp_path):
    """Measured on macOS CI and stated in the 0.7 lines: the warning below carries the figures into the run's log."""
    path = tmp_path / "f.bin"
    block = os.urandom(4096)
    rounds = 40

    def run(full: bool) -> float:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            began = time.perf_counter()
            for _ in range(rounds):
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, block)
                os.fsync(fd)
                if full:
                    assert df.drive_flush(fd) is True
            return (time.perf_counter() - began) / rounds
        finally:
            os.close(fd)

    plain, full = run(False), run(True)
    warnings.warn(
        f"row 1074 cost on this runner: 4 KiB write+fsync {plain * 1000:.2f} ms, +F_FULLFSYNC {full * 1000:.2f} ms per commit point",
        UserWarning,
        stacklevel=1,
    )
    assert df.drive_flush_skips() == {}
