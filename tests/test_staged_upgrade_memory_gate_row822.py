"""Row 822: a restore's staged schema upgrade is refused BEFORE it runs when its largest index build cannot fit in
memory even with swap, and runs with a warning in the log when only swap makes it fit.

On a 1 to 3 GB machine the upgrade of a 22 GB July backup peaked at about 3.2 GB (index builds sorted in RAM: the
keyed staged copy keeps ``temp_store`` MEMORY on purpose). Two of three runs got through that peak in swap and failed
only at the merge's later check, so a refusal on RAM alone would have refused all three: the gate counts free swap.
``src/backup/upgrade_memory.py`` sizes the need from the staged file (rows x the sampled key bytes of each pending build;
the largest, never the sum); ``merge.check_memory_for_staged_upgrade`` compares max(upgrade, merge) with RAM + swap.

Estimate against measurement (keyed synthetic stores, RSS rise of the one build in a worker thread, RSS from /proc):
ix_mention_created_id on 3 M mentions 194 MiB measured; idx_article_title_nocase on 600 k articles 75 MiB;
idx_article_link_article_url on 2 M links 278 MiB; idx_article_link_dedup on 2 M links 301 MiB. The model's two
constants were fitted so each is at or under its estimate (over by 4 to 17 %); a whole July-to-head chain peaked at
its largest build's rise. Figures in ``upgrade_memory._RECORD_FACTOR``'s comment.

Synthetic stores only.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("alembic")

from src.backup import merge as merge_mod  # noqa: E402
from src.backup import upgrade_memory  # noqa: E402
from src.backup.merge import MergeError  # noqa: E402
from src.database import migrate  # noqa: E402

_REPO = Path(__file__).resolve().parents[1]
_MIB = 1024 * 1024
#: just before a7c3e5f19b20 (idx_article_link_article_url), the last heavy build of the chain
_PRE_LINK_INDEX = "b3d8f1a6c4e2"
_REFUSAL = "Not enough free memory to merge into an encrypted corpus"


def _fill(path: Path, *, articles: int, links: int) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("INSERT INTO sources (id, name, domain) VALUES (1, 'Wire', 'wire.example')")
        cols = {r[1]: r for r in con.execute("PRAGMA table_info(articles)").fetchall()}
        assert "hash" in cols
        con.executemany(
            "INSERT INTO articles (id, url, canonical_url, source_id, title, content, hash, language, created_at) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, 'en', '2026-07-01 00:00:00')",
            [(i, f"https://wire.example/{i}", f"https://wire.example/{i}", f"t{i}", "b", f"h{i:08d}") for i in range(1, articles + 1)],
        )
        link_cols = {r[1] for r in con.execute("PRAGMA table_info(article_links)").fetchall()}
        assert {"article_id", "url", "normalized_url"} <= link_cols
        con.executemany(
            "INSERT INTO article_links (article_id, url, normalized_url, position) VALUES (?, ?, ?, ?)",
            [((i % articles) + 1, f"https://cited.example/a/long/path/{i}", f"cited.example/a/long/path/{i}", i % 7)
             for i in range(links)],
        )
        con.commit()
    finally:
        con.close()


@pytest.fixture(scope="module")
def old_store(tmp_path_factory) -> Path:
    """A plaintext store stamped just before the link index migration, with 400 articles and 3,000 links."""
    path = tmp_path_factory.mktemp("r822") / "old.db"
    migrate.upgrade_database_file(path, target=_PRE_LINK_INDEX)
    try:
        _fill(path, articles=400, links=3000)
    except sqlite3.IntegrityError:
        pytest.skip("the synthetic fill no longer matches the schema at this revision")
    return path


def _copy(old_store: Path, tmp_path: Path, name: str = "staged.db") -> Path:
    dst = tmp_path / name
    shutil.copyfile(old_store, dst)
    return dst


# --------------------------------------------------------------------------- #
#  what is counted
# --------------------------------------------------------------------------- #
def test_pending_revisions_are_the_ones_after_the_files_own() -> None:
    head = migrate.schema_head()
    assert head is not None
    assert migrate.pending_revisions(head) == []
    pending = migrate.pending_revisions("d4e9c1a7b036")
    assert pending[0] == "7b1e4a93c26d" and pending[-1] == head
    assert "d4e9c1a7b036" not in pending
    assert migrate.pending_revisions(_PRE_LINK_INDEX)[0] == "a7c3e5f19b20"


def test_only_migrations_still_to_run_are_counted(old_store, tmp_path) -> None:
    staged = _copy(old_store, tmp_path)
    con = sqlite3.connect(staged)
    try:
        need = upgrade_memory.estimate(con, migrate.pending_revisions(_PRE_LINK_INDEX))
        assert need.index == "idx_article_link_article_url" and need.rows == 3000
        assert 3000 * 60 < need.bytes < 3000 * 200, need
        # stamped one revision later: that build has run, nothing later in the chain sorts a corpus-sized table here
        later = upgrade_memory.estimate(con, migrate.pending_revisions("a7c3e5f19b20"))
        assert later.index != "idx_article_link_article_url"
        # the dedup build (d4e9c1a7b036) is earlier than this file's revision: not counted though its table is the largest
        assert "idx_article_link_dedup" not in {need.index, later.index}
    finally:
        con.close()


def test_an_index_the_file_already_carries_costs_nothing(old_store, tmp_path) -> None:
    staged = _copy(old_store, tmp_path)
    con = sqlite3.connect(staged)
    try:
        con.execute("CREATE INDEX idx_article_link_article_url ON article_links (article_id, normalized_url)")
        need = upgrade_memory.estimate(con, migrate.pending_revisions(_PRE_LINK_INDEX))
        assert need.index != "idx_article_link_article_url"
    finally:
        con.close()


def test_the_largest_build_is_the_need_never_the_sum(old_store, tmp_path) -> None:
    staged = _copy(old_store, tmp_path)
    con = sqlite3.connect(staged)
    try:
        con.execute("DROP INDEX IF EXISTS idx_article_link_dedup")
        both = upgrade_memory.estimate(con, ["d4e9c1a7b036", "a7c3e5f19b20"])
        dedup = upgrade_memory.estimate(con, ["d4e9c1a7b036"])
        url = upgrade_memory.estimate(con, ["a7c3e5f19b20"])
        assert both.bytes == max(dedup.bytes, url.bytes) > 0
    finally:
        con.close()


def test_a_partial_index_on_a_column_its_migration_adds_holds_nothing() -> None:
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE merged_rows (id INTEGER PRIMARY KEY, table_name TEXT, row_id INTEGER)")
        con.executemany("INSERT INTO merged_rows (table_name, row_id) VALUES ('articles', ?)", [(i,) for i in range(50)])
        assert upgrade_memory.estimate(con, ["a7c9e1b3d5f7"]).bytes == 0
    finally:
        con.close()


def test_every_index_a_migration_builds_on_a_corpus_sized_table_is_counted(tmp_path) -> None:
    """The guard: a migration that builds an index on an existing corpus-sized table must be in HEAVY_INDEX_BUILDS
    with the head schema's own key columns (an index on a table its own migration creates is empty and is not)."""
    head = tmp_path / "head.db"
    migrate.upgrade_database_file(head)
    con = sqlite3.connect(head)
    try:
        indexes = con.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
        ).fetchall()
        key_of = {
            name: tuple(str(r[2]) if r[2] is not None else "<expr>" for r in con.execute(f'PRAGMA index_info("{name}")'))
            for name, _t in indexes
        }
    finally:
        con.close()
    registered = {idx: (rev, table, key) for rev, builds in upgrade_memory.HEAVY_INDEX_BUILDS.items()
                  for idx, table, key, _nn in builds}
    sources = {p.name: p.read_text(encoding="utf-8") for p in (_REPO / "migrations" / "versions").glob("*.py")}
    missing = []
    for name, table in indexes:
        if table not in upgrade_memory.CORPUS_SIZED_TABLES:
            continue
        for fname, text in sources.items():
            if not _builds(text, name):
                continue
            rev = re.search(r'^revision(?:: str)? = [\'"]([0-9a-f]+)[\'"]', text, re.M)
            assert rev, fname
            creates_table = re.search(rf"create_table\(\s*['\"]{re.escape(table)}['\"]", text) or (
                re.search(r"create_table\(\s*_TABLE", text) and re.search(rf"_TABLE = ['\"]{re.escape(table)}['\"]", text)
            )
            if creates_table or rev.group(1) == "6ae5766d3136":
                continue  # built on a table created empty in the same migration (or the baseline)
            if name not in registered:
                missing.append((name, table, rev.group(1)))
                continue
            r_rev, r_table, r_key = registered[name]
            assert (r_rev, r_table) == (rev.group(1), table), name
            if "<expr>" not in key_of[name]:
                assert r_key == key_of[name], (name, r_key, key_of[name])
    assert not missing, f"index builds on corpus-sized tables missing from HEAVY_INDEX_BUILDS: {missing}"
    dropped = {n for n in set(registered) - set(key_of)
               if any(re.search(rf"(?:drop_index\(\s*(?:\w+|['\"]{re.escape(n)}['\"])|DROP INDEX (?:IF EXISTS )?{re.escape(n)}\b)", t)
                      and n in t for t in sources.values())}
    assert set(registered) - set(key_of) == dropped, "a registered index neither in the head schema nor dropped later"


def _builds(text: str, name: str) -> bool:
    """Does this migration's code build ``name`` (not merely mention it in prose)?"""
    n = re.escape(name)
    if re.search(rf"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?{n}\b", text):
        return True
    if re.search(rf"create_index\(\s*(?:batch_op\.f\()?['\"]{n}['\"]", text):
        return True
    return any(re.search(rf"create_index\(\s*{const}\b", text)
               for const in re.findall(rf"^(\w+)(?:: str)? = ['\"]{n}['\"]", text, re.M))


# --------------------------------------------------------------------------- #
#  the gate
# --------------------------------------------------------------------------- #
def _machine(monkeypatch, *, avail_mb, swap_mb, need_mb, floor_mb: float = 0.0, keyed: bool = True) -> list:
    """The gate's inputs set: available RAM, free swap, the estimate (base excluded) and the guard's floor."""
    import src.database.maintenance as maintenance
    from src.backup import staged_key
    from src.scheduler import memguard

    monkeypatch.setattr(maintenance, "_available_mb_now", lambda: avail_mb)
    monkeypatch.setattr(merge_mod, "_swap_free_mb", lambda: swap_mb)
    monkeypatch.setattr(staged_key, "is_keyed", lambda p: keyed)
    monkeypatch.setattr(memguard.memory_guard, "avail_floor_mb", floor_mb, raising=False)
    monkeypatch.setattr(upgrade_memory, "UPGRADE_BASE_BYTES", 0)
    asked: list = []

    def est(path, pending):
        asked.append(list(pending))
        return upgrade_memory.UpgradeNeed(int(need_mb * _MIB), "idx_x", "article_links", 1000, int(need_mb * _MIB) // 1000)

    monkeypatch.setattr(upgrade_memory, "estimate_file", est)
    return asked


def test_refused_only_when_it_cannot_fit_even_with_swap(monkeypatch, tmp_path, caplog) -> None:
    asked = _machine(monkeypatch, avail_mb=500.0, swap_mb=400.0, need_mb=1000.0)
    with pytest.raises(MergeError, match=_REFUSAL) as err:
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
    assert "needs about 1000.0 MB, only 900.0 MB available" in str(err.value), f"RAM plus swap: {err.value}"
    assert asked and asked[0] == migrate.pending_revisions("d4e9c1a7b036"), "only the pending migrations are asked about"


def test_runs_with_a_warning_when_only_swap_makes_it_fit(monkeypatch, tmp_path, caplog) -> None:
    _machine(monkeypatch, avail_mb=500.0, swap_mb=600.0, need_mb=1000.0)
    with caplog.at_level(logging.INFO, logger="backup.merge"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
    warn = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn) == 1 and "fits only with swap" in warn[0].getMessage()
    assert re.fullmatch(r"[a-z :]+ 1000 MiB [a-z :]+ 500 MiB, swap free 600 MiB", warn[0].getMessage()), warn[0].getMessage()


def test_runs_silently_when_ram_holds_it(monkeypatch, tmp_path, caplog) -> None:
    _machine(monkeypatch, avail_mb=1500.0, swap_mb=0.0, need_mb=1000.0)
    with caplog.at_level(logging.INFO, logger="backup.merge"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_the_need_is_the_larger_of_upgrade_and_merge_never_the_sum(monkeypatch, tmp_path) -> None:
    rows = {"article_links": 4_000_000}  # the merge's own need: about 600 MB of groupings + 64 MB of maps
    merge_need = merge_mod._encrypted_merge_need(rows, 0.0)[1] / _MIB
    _machine(monkeypatch, avail_mb=100.0, swap_mb=max(merge_need, 700.0) + 50.0, need_mb=700.0)
    merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036", rows)  # fits the larger, not the sum
    _machine(monkeypatch, avail_mb=100.0, swap_mb=merge_need - 150.0, need_mb=10.0)
    with pytest.raises(MergeError, match=_REFUSAL):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036", rows)


def test_the_memory_guards_floor_is_part_of_the_upgrades_need(monkeypatch, tmp_path) -> None:
    _machine(monkeypatch, avail_mb=500.0, swap_mb=0.0, need_mb=400.0, floor_mb=256.0)
    with pytest.raises(MergeError, match=_REFUSAL):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")


@pytest.mark.parametrize("avail,swap", [(None, 0.0), (10.0, None)])
def test_an_unreadable_figure_is_never_a_refusal(monkeypatch, tmp_path, avail, swap) -> None:
    _machine(monkeypatch, avail_mb=avail, swap_mb=swap, need_mb=1000.0)
    merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")


def test_a_plain_staged_copy_or_one_at_head_is_never_gated(monkeypatch, tmp_path) -> None:
    asked = _machine(monkeypatch, avail_mb=1.0, swap_mb=0.0, need_mb=1000.0, keyed=False)
    merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
    asked = _machine(monkeypatch, avail_mb=1.0, swap_mb=0.0, need_mb=1000.0)
    merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", migrate.schema_head())
    assert asked == [], "nothing pending: nothing estimated"


def test_an_estimate_that_fails_never_refuses(monkeypatch, tmp_path) -> None:
    _machine(monkeypatch, avail_mb=1.0, swap_mb=0.0, need_mb=1000.0)

    def broken(path, pending):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(upgrade_memory, "estimate_file", broken)
    merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")


def test_the_real_estimate_reads_a_keyed_staged_file(old_store, tmp_path, monkeypatch) -> None:
    from src.backup import staged_key

    pytest.importorskip("sqlcipher3")
    staged = _copy(old_store, tmp_path)
    staged_key.seal_plaintext(staged)
    try:
        assert staged_key.is_keyed(staged)
        need = upgrade_memory.estimate_file(staged, migrate.pending_revisions(_PRE_LINK_INDEX))
        assert need.index == "idx_article_link_article_url" and need.rows == 3000
    finally:
        staged_key.forget(staged)


# --------------------------------------------------------------------------- #
#  a refusal through the real restore: before the upgrade, nothing merged, no staged copy left
# --------------------------------------------------------------------------- #
def test_a_refused_upgrade_merges_nothing_and_leaves_no_staged_copy(old_store, tmp_path, monkeypatch) -> None:
    """Through the volume job, as an import runs: the real ``run_restore`` and ``prepare_staged_corpus`` on a keyed
    staged copy several revisions behind; the gate refuses (RAM + swap short of the link index build); the upgrade
    never ran, the live corpus is byte-identical, no working copy was made, and the job's own cleanup removed the
    staging folder and forgot its key."""
    import time

    import src.backup.artifact as artifact_mod
    import src.backup.sqlite_backup as sqlite_backup
    import src.database.maintenance as maintenance
    import src.scheduler.runner as sched_mod
    from src.backup import staged_key
    from src.backup.volume_job import VolumeBackupManager
    from tests.backup_helper import staged_artifact

    pytest.importorskip("sqlcipher3")
    live = _copy(old_store, tmp_path, "live.db")
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: live)  # a plain live store: only the new gate can refuse
    live_before = live.read_bytes()
    staging = tmp_path / ".restore-r822"
    staging.mkdir()
    corpus = _copy(old_store, staging, "corpus.db")
    staged_key.seal_plaintext(corpus)
    assert staged_key.is_keyed(corpus)

    monkeypatch.setattr(maintenance, "_available_mb_now", lambda: 1.0)
    monkeypatch.setattr(merge_mod, "_swap_free_mb", lambda: 1.0)
    upgraded: list = []
    monkeypatch.setattr(migrate, "upgrade_database_file", lambda *a, **k: upgraded.append(a))
    monkeypatch.setattr(sched_mod, "pause_for_exclusive_operation", lambda timeout=10.0, **_kw: True)
    monkeypatch.setattr(sched_mod, "resume_after_exclusive_operation", lambda was_paused, **_kw: None)
    monkeypatch.setattr(artifact_mod, "read_volume_backup", lambda *a, **k: staged_artifact(staging, corpus_path=corpus))
    real_restore = merge_mod.run_restore
    monkeypatch.setattr(merge_mod, "run_restore", lambda staged, **kw: real_restore(
        staged, commit=False, allow_unverified=True, reindex_imported=False))

    src = tmp_path / "src"
    src.mkdir()
    mgr = VolumeBackupManager()
    mgr.start_restore(str(src), "pw")
    t0 = time.time()
    while mgr.status()["running"] and time.time() - t0 < 60:
        time.sleep(0.02)
    st = mgr.status()
    assert st["state"] == "error" and _REFUSAL in st["error"], st
    assert upgraded == [], "refused BEFORE the upgrade"
    assert not staging.exists(), "the staged copy is removed"
    assert not staged_key.is_keyed(corpus), "its key is forgotten"
    assert live.read_bytes() == live_before, "nothing merged"
