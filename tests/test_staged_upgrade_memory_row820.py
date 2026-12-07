"""Row 820: the staged upgrade's freed memory goes back to the OS before the merge asks for its own.

On a 1 to 4 GB machine the schema upgrade of an import's staged copy left about 2.5 GB resident (the in-RAM sort of
the index-building migrations: the keyed copy keeps ``temp_store=MEMORY`` on purpose), and the merge's memory check a
few seconds later refused the import, three times out of three. ``prepare_staged_corpus`` now releases it
(``gc.collect`` + glibc ``malloc_trim``) right after the upgrade, also when the upgrade fails.

Synthetic stores only.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


def _quiet_prepare(monkeypatch, tmp_path, upgrade):
    from src.backup import merge as m

    monkeypatch.setattr("src.backup.sqlite_backup.validate_sqlite_file", lambda p, **k: 1, raising=False)
    monkeypatch.setattr(m, "_check_staged_schema_file", lambda p: None)
    monkeypatch.setattr(m, "check_memory_once_staged", lambda p: None)
    monkeypatch.setattr(m, "_report_import_scale", lambda p: None)
    monkeypatch.setattr("src.database.migrate.file_revision", lambda p: "abc123", raising=False)
    monkeypatch.setattr("src.database.migrate.known_revisions", lambda: {"abc123"}, raising=False)
    monkeypatch.setattr("src.database.migrate.upgrade_database_file", upgrade, raising=False)

    class _Staged:
        hash_failures: list = []
        kind = "oo-backup-2"
        signature_state = "verified"
        corpus_path = tmp_path / "corpus.db"

    return m, _Staged()


def test_the_memory_is_released_right_after_the_staged_upgrade(monkeypatch, tmp_path):
    order: list[str] = []
    m, staged = _quiet_prepare(monkeypatch, tmp_path, lambda p: order.append("upgrade"))
    monkeypatch.setattr("src.scheduler.hygiene._malloc_trim", lambda: order.append("trim") or True)

    assert m.prepare_staged_corpus(staged) == "abc123"
    assert order == ["upgrade", "trim"]


def test_a_failed_upgrade_releases_too_and_still_fails(monkeypatch, tmp_path):
    """The next import in the queue must not inherit the memory; the failure itself is not swallowed."""
    order: list[str] = []

    def boom(_p):
        order.append("upgrade")
        raise RuntimeError("migration failed")

    m, staged = _quiet_prepare(monkeypatch, tmp_path, boom)
    monkeypatch.setattr("src.scheduler.hygiene._malloc_trim", lambda: order.append("trim") or True)

    with pytest.raises(RuntimeError, match="migration failed"):
        m.prepare_staged_corpus(staged)
    assert order == ["upgrade", "trim"]


def test_a_release_that_fails_never_fails_the_import(monkeypatch, tmp_path):
    m, staged = _quiet_prepare(monkeypatch, tmp_path, lambda p: None)

    def broken():
        raise OSError("no libc here")

    monkeypatch.setattr("src.scheduler.hygiene._malloc_trim", broken)
    assert m.prepare_staged_corpus(staged) == "abc123"


# The premise, measured in a fresh interpreter: RSS is the instrument, and inside a test run that already holds
# hundreds of MB a freed sort is invisible (LESSONS: "a measurement whose instrument is process RSS is only valid in a
# process small enough to see it"). The migration chain from a July revision over a keyed staged copy.
_PROBE = textwrap.dedent(
    """
    import os, sqlite3, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[2])
    path = Path(sys.argv[1])
    n = int(sys.argv[3])
    mode = sys.argv[4]

    def rss():
        with open("/proc/self/status", encoding="utf-8") as fh:
            for ln in fh:
                if ln.startswith("VmRSS:"):
                    return int(ln.split()[1]) / 1024.0
        return -1.0

    from src.backup import merge, staged_key
    from src.database.migrate import upgrade_database_file

    def measure():
        staged_key.seal_plaintext(path)
        assert staged_key.is_keyed(path)
        merge._release_after_staged_upgrade()
        before = rss()
        upgrade_database_file(path)
        after = rss()
        held = 0
        for f in os.listdir("/proc/self/fd"):
            try:
                held += path.name in os.readlink(f"/proc/self/fd/{f}")
            except OSError:
                pass
        merge._release_after_staged_upgrade()
        print(before, after, rss(), held)

    if mode == "measure":
        measure()
        raise SystemExit(0)
    # A July-shaped backup: the revision of a store made at the end of July, its big tables filled, so the chain to head
    # runs the later migrations over them (index builds on article_links and keyword_mentions among them).
    upgrade_database_file(path, target="d4e9c1a7b036")
    con = sqlite3.connect(str(path))

    def fill(table, count, special):
        names, vals = [], []
        for _cid, name, typ, notnull, _d, pk in con.execute(f"PRAGMA table_info({table})").fetchall():
            if name in special:
                vals.append(special[name])
            elif pk:
                vals.append("v")
            elif not notnull:
                continue
            elif any(t in (typ or "").upper() for t in ("INT", "BOOL")):
                vals.append("0")
            elif any(t in (typ or "").upper() for t in ("FLOAT", "REAL", "NUMERIC")):
                vals.append("0.5")
            elif any(t in (typ or "").upper() for t in ("DATE", "TIME")):
                vals.append("'2026-07-01 00:00:00'")
            else:
                vals.append(f"printf('{name}-%d', v)")
            names.append(name)
        con.execute(
            "WITH RECURSIVE c(v) AS (SELECT 1 UNION ALL SELECT v + 1 FROM c WHERE v < ?) "
            f"INSERT INTO {table} ({', '.join(names)}) SELECT {', '.join(vals)} FROM c", (count,)
        )

    arts = max(n // 20, 100)
    fill("sources", 50, {"domain": "printf('site%d.example', v)"})
    fill("articles", arts, {
        "source_id": "(v % 50) + 1", "language": "'en'",
        "url": "printf('https://site%d.example/story-%d', v % 50, v)",
        "canonical_url": "printf('https://site%d.example/story-%d', v % 50, v)",
        "hash": "printf('%064d', v)", "content": "printf('Synthetic body %d.', v)",
        "published_at": "datetime('2026-01-01', printf('+%d minutes', v))",
    })
    fill("keywords", 5000, {"text": "printf('keyword%d', v)", "normalized": "printf('keyword%d', v)"})
    fill("article_links", n, {
        "article_id": f"((v * 7919) % {arts}) + 1",
        "url": "printf('https://cited%d.example/path/to/a/page/%d?ref=x', v % 997, v)",
        "normalized_url": "printf('cited%d.example/path/to/a/page/%d', v % 997, v)",
    })
    fill("keyword_mentions", n, {
        "keyword_id": "(v % 5000) + 1", "article_id": f"((v / 5000) % {arts}) + 1",
        "observed_on": "date('2026-01-01', printf('+%d days', v % 300))", "count": "1",
    })
    # The baseline is built from today's models, so a later migration's index may already be there: take it away, so
    # the migration really builds it, as on a backup made before it existed.
    con.execute("DROP INDEX IF EXISTS idx_article_link_article_url")
    con.commit()
    con.close()
    """
)


@pytest.mark.skipif(not Path("/proc/self/status").exists() or not sys.platform.startswith("linux"),
                    reason="the release is glibc malloc_trim, measured on Linux /proc; elsewhere it is unmeasured")
def test_the_staged_upgrade_memory_actually_goes_back(tmp_path):
    """Two interpreters, as in the field: the backup is made elsewhere, the import seals and upgrades its copy.

    Measured here (600,000 links and mentions, about 60 s): RSS 73 MiB before the upgrade, 135 MiB on return,
    97 MiB after the release (the rest is the migration modules, loaded once). Without the release nothing goes back."""
    db = str(tmp_path / "staged.db")
    for mode in ("build", "measure"):
        out = subprocess.run(
            [sys.executable, "-I", "-c", _PROBE, db, str(_REPO), "600000", mode],
            capture_output=True, text=True, timeout=900, check=True, cwd=str(tmp_path),
        )
    before, after, released, held = out.stdout.split()[-4:]
    before, after, released = float(before), float(after), float(released)
    assert after - before > 30.0, f"the upgrade never showed in RSS ({before:.1f} -> {after:.1f} MiB): nothing below means anything"
    assert int(held) == 0, "the upgrade must not keep a connection to the staged file open"
    assert after - released > 20.0, (
        f"the release must hand back what the upgrade left resident "
        f"(before {before:.1f}, after upgrade {after:.1f}, after release {released:.1f} MiB)"
    )
