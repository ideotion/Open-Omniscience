"""TEMPORARY diagnostic for row 776 (removed before the PR is ready): who holds the library's -wal on Windows when a committed
restore runs under the app's TestClient."""
from __future__ import annotations

import os

import pytest

from tests.test_restore_timing_instrumentation import _build_backup, client  # noqa: F401


def _holders(path: str) -> list[str]:
    import psutil

    want = os.path.normcase(os.path.abspath(path))
    out = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            files = proc.open_files()
        except Exception as exc:  # noqa: BLE001
            files = []
            if proc.pid == os.getpid():
                out.append(f"self open_files failed: {exc!r}")
        for f in files:
            if os.path.normcase(os.path.abspath(f.path)).startswith(want[:-4]):
                out.append(f"pid={proc.pid} self={proc.pid == os.getpid()} name={proc.info['name']} file={f.path}")
    return out


@pytest.mark.skipif(os.name != "nt", reason="diagnostic for Windows")
def test_diag_who_holds_the_wal(client, monkeypatch):  # noqa: F811
    import threading
    import traceback

    import src.backup.merge as merge_mod
    from src.backup.artifact import cleanup_staging, read_artifact

    monkeypatch.setattr(merge_mod, "_SWAP_HANDLE_WAIT_S", 8.0)
    seen: list[str] = []
    real = merge_mod._refuse_if_this_process_holds

    def spy(exc):
        name = getattr(exc, "filename2", None) or getattr(exc, "filename", None)
        seen.append(f"refused: {name}")
        seen.extend(_holders(str(name)))
        for t in threading.enumerate():
            seen.append(f"thread {t.name} daemon={t.daemon}")
        import sys
        for tid, frame in sys._current_frames().items():
            stack = "".join(traceback.format_stack(frame)[-6:])
            if "sqlite" in stack or "database" in stack or "session" in stack:
                seen.append(f"--- thread {tid}\n{stack}")
        from src.database import session
        seen.append(f"dispose: {session.dispose_engine()}")
        return real(exc)

    monkeypatch.setattr(merge_mod, "_refuse_if_this_process_holds", spy)
    blob = _build_backup()
    staged = read_artifact(blob, None, None)
    try:
        try:
            merge_mod.run_restore(staged, commit=True)
        except Exception as exc:  # noqa: BLE001
            seen.append(f"raised {exc!r}")
    finally:
        cleanup_staging(staged)
    print("\n".join(seen))
    assert not seen, "\n".join(seen)
