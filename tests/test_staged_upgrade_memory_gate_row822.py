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
_REAL_DEFINITE = merge_mod._swap_figure_is_definite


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
def test_pending_revisions_match_alembics_own_upgrade_plan_for_every_revision() -> None:
    """Including the sibling branch of the merge revision (a1b2c3d4e5f6 / f5a6b7c8d9e0): the target's ancestors minus
    the file's, in an order where every revision comes after its parents."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(migrate._alembic_config())
    for rev in migrate.known_revisions():
        plan = {step.revision.revision for step in script._upgrade_revs("head", rev)}
        got = migrate.pending_revisions(rev)
        assert set(got) == plan and len(got) == len(plan), rev
        pos = {r: i for i, r in enumerate(got)}
        for r in got:
            for parent in script.get_revision(r)._all_down_revisions:
                assert parent not in pos or pos[parent] < pos[r], (rev, r, parent)
    assert "f5a6b7c8d9e0" in migrate.pending_revisions("a1b2c3d4e5f6")
    assert "a1b2c3d4e5f6" in migrate.pending_revisions("f5a6b7c8d9e0")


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


def _upgrade_body(text: str) -> str:
    """The migration's ``upgrade()`` only: a downgrade that recreates a dropped index builds nothing on the way up."""
    m = re.search(r"^def upgrade\(.*?(?=^def downgrade\(|\Z)", text, re.S | re.M)
    return m.group(0) if m else ""


def _builds(text: str, name: str) -> bool:
    """Does this migration's upgrade build ``name`` (SQL in any case, ``op.f``/``batch_op.f``, a module constant)?"""
    n = re.escape(name)
    body = _upgrade_body(text)
    # SQL may sit in a module constant the upgrade executes: search everything but the downgrade
    up_text = re.sub(r"^def downgrade\(.*?(?=^def |\Z)", "", text, flags=re.S | re.M)
    if re.search(rf"create\s+(?:unique\s+)?index\s+(?:if\s+not\s+exists\s+)?[\"'`]?{n}\b", up_text, re.I):
        return True
    if re.search(rf"create_index\(\s*(?:(?:batch_)?op\.f\(\s*)?['\"]{n}['\"]", body):
        return True
    return any(re.search(rf"create_index\(\s*{const}\b", body)
               for const in re.findall(rf"^(\w+)(?:\s*:\s*\w+)?\s*=\s*['\"]{n}['\"]", text, re.M))


def _creates_table(text: str, table: str) -> bool:
    body = _upgrade_body(text)
    t = re.escape(table)
    if re.search(rf"create_table\(\s*['\"]{t}['\"]|CREATE TABLE (?:IF NOT EXISTS )?[\"']?{t}\b", body, re.I):
        return True
    return any(re.search(rf"create_table\(\s*{const}\b", body)
               for const in re.findall(rf"^(\w+)(?:\s*:\s*\w+)?\s*=\s*['\"]{t}['\"]", text, re.M))


def _revision(text: str) -> str:
    m = re.search(r"^revision(?:\s*:\s*str)?\s*=\s*['\"]([0-9a-f]+)['\"]", text, re.M)
    assert m
    return m.group(1)


def test_every_index_a_migration_builds_on_a_counted_table_is_registered(tmp_path) -> None:
    """The guard, failing CLOSED: every index the head schema carries on a table NOT listed as small must be found
    in some migration's upgrade (by name, in any SQL case, through ``op.f``, or as the ``ix_<table>_<column>`` that a
    ``create_table`` makes); when that migration builds it on a table it did not create, it must be in
    HEAVY_INDEX_BUILDS with the head schema's own key columns."""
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
    unmatched, missing = [], []
    for name, table in indexes:
        if table in upgrade_memory.KNOWN_SMALL_TABLES:
            continue
        builders = [text for text in sources.values() if _builds(text, name)]
        if not builders:
            auto = re.fullmatch(rf"ix_{re.escape(table)}_\w+", name)
            if not (auto and any(_creates_table(t, table) for t in sources.values())):
                unmatched.append((name, table))
            continue
        for text in builders:
            rev = _revision(text)
            if _creates_table(text, table) or rev == "6ae5766d3136":
                continue  # built on a table created empty in the same migration (or the baseline)
            if name not in registered:
                missing.append((name, table, rev))
                continue
            r_rev, r_table, r_key = registered[name]
            assert (r_rev, r_table) == (rev, table), name
            if "<expr>" not in key_of[name]:
                assert r_key == key_of[name], (name, r_key, key_of[name])
    assert not unmatched, f"indexes on counted tables no migration was found to build: {unmatched}"
    assert not missing, f"index builds on counted tables missing from HEAVY_INDEX_BUILDS: {missing}"
    dropped = {n for n in set(registered) - set(key_of)
               if any(re.search(r"(?:drop_index\(|DROP INDEX)", t) and n in t for t in sources.values())}
    assert set(registered) - set(key_of) == dropped, "a registered index neither in the head schema nor dropped later"
    assert not {t for _r, t, _k in registered.values()} & upgrade_memory.KNOWN_SMALL_TABLES


def test_a_table_added_later_is_counted_by_default() -> None:
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE brand_new_rows (id INTEGER PRIMARY KEY, label TEXT)")
        con.executemany("INSERT INTO brand_new_rows (label) VALUES (?)", [(f"label-{i}",) for i in range(100)])
        assert "brand_new_rows" not in upgrade_memory.KNOWN_SMALL_TABLES
        rows, per_row = upgrade_memory.build_need(con, "brand_new_rows", ("label",), None)
        assert rows == 100 and per_row > 0
    finally:
        con.close()


def test_each_table_is_counted_once_per_estimate(old_store, tmp_path, monkeypatch) -> None:
    staged = _copy(old_store, tmp_path)
    con = sqlite3.connect(staged)
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    try:
        con.execute("DROP INDEX IF EXISTS idx_article_link_dedup")
        upgrade_memory.estimate(con, ["d4e9c1a7b036", "a7c3e5f19b20"])  # two builds on article_links
    finally:
        con.close()
    counts = [q for q in seen if "COUNT(*)" in q.upper()]
    assert len(counts) == 1, counts


# --------------------------------------------------------------------------- #
#  the gate
# --------------------------------------------------------------------------- #
def _machine(monkeypatch, *, avail_mb, swap_mb, need_mb, floor_mb: float = 0.0, keyed: bool = True,
             base_mb: float = 0.0) -> list:
    """The gate's inputs set: available RAM, free swap, the estimate, the upgrade's base and the guard's floor."""
    import src.database.maintenance as maintenance
    from src.backup import staged_key
    from src.scheduler import memguard

    monkeypatch.setattr(maintenance, "_available_mb_now", lambda: avail_mb)
    monkeypatch.setattr(merge_mod, "_swap_free_mb", lambda: swap_mb)
    monkeypatch.setattr(staged_key, "is_keyed", lambda p: keyed)
    monkeypatch.setattr(memguard.memory_guard, "avail_floor_mb", floor_mb, raising=False)
    monkeypatch.setattr(upgrade_memory, "UPGRADE_BASE_BYTES", int(base_mb * _MIB))
    monkeypatch.setattr(merge_mod, "_swap_figure_is_definite", lambda: True)  # pinned: refusals are Linux-only
    asked: list = []

    def est(path, pending):
        asked.append(list(pending))
        return upgrade_memory.UpgradeNeed(int(need_mb * _MIB), "idx_x", "article_links", 1000, int(need_mb * _MIB) // 1000)

    monkeypatch.setattr(upgrade_memory, "estimate_file", est)
    return asked


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_refused_only_when_it_cannot_fit_even_with_swap(monkeypatch, tmp_path) -> None:
    # 1170 MiB estimated: 1000 MiB once its fitted margin is taken off, against 500 RAM + 400 swap
    asked = _machine(monkeypatch, avail_mb=500.0, swap_mb=400.0, need_mb=1170.0)
    with pytest.raises(MergeError, match=_REFUSAL) as err:  # app_rss_mb pinned: the old sentence (the app holds nothing)
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036", app_rss_mb=0.0)
    assert "needs about 1000.0 MB, only 900.0 MB available" in str(err.value), f"RAM plus swap: {err.value}"
    assert "Close other programs and import again" in str(err.value), err.value
    assert asked and asked[0] == migrate.pending_revisions("d4e9c1a7b036"), "only the pending migrations are asked about"


def test_the_readers_example_runs_on_swap_and_is_not_refused(monkeypatch, tmp_path, caplog) -> None:
    """A real 2,253 MiB peak, estimated with the fitted margin (x 1.17), the 64 MiB base and the guard's 256 MiB floor,
    on a machine with 2,648 MiB of RAM + free swap: the padded figure (2,956 MiB) would have refused a run that gets
    through; the refusal asks for 2,253 + 64 = 2,317 MiB and lets it run, with the warning."""
    _machine(monkeypatch, avail_mb=1624.0, swap_mb=1024.0, need_mb=2253.0 * 1.17, floor_mb=256.0, base_mb=64.0)
    with caplog.at_level(logging.INFO, logger="backup.merge"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
    warn = _warnings(caplog)
    assert len(warn) == 1 and "may need swap" in warn[0], warn
    assert re.fullmatch(r"[a-z :]+ 2956 MiB \(padded\) [a-z :]+ 1624 MiB, swap free 1024 MiB", warn[0]), warn[0]
    # the same build with 400 MiB less room: past even the unpadded need (2,317 > 2,248), refused
    _machine(monkeypatch, avail_mb=1224.0, swap_mb=1024.0, need_mb=2253.0 * 1.17, floor_mb=256.0, base_mb=64.0)
    # unreadable app figure (row 823): the old sentence, whatever this test process holds
    monkeypatch.setattr("src.scheduler.hygiene._rss_mb", lambda: None)
    with pytest.raises(MergeError, match=_REFUSAL + r".*Close other programs"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")


def test_the_app_holding_the_shortfall_gets_the_restart_sentence(monkeypatch, tmp_path) -> None:
    """Row 823 on the staged-upgrade path: the same refusal names what the app holds and says to restart it when the
    app's own memory is at least what is missing (100 MiB here), whatever this test process holds."""
    _machine(monkeypatch, avail_mb=500.0, swap_mb=400.0, need_mb=1170.0)
    with pytest.raises(MergeError, match=_REFUSAL) as err:
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036", app_rss_mb=100.0)
    assert str(err.value) == (
        "Not enough free memory to merge into an encrypted corpus: needs about 1000.0 MB, only 900.0 MB available, "
        "and Open Omniscience itself holds 100.0 MB of this computer's memory. Restart the app and import again. "
        "Nothing was written to your corpus."
    ), err.value
    with pytest.raises(MergeError, match=_REFUSAL + r".*Close other programs"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036", app_rss_mb=99.0)


def test_runs_silently_when_ram_holds_it(monkeypatch, tmp_path, caplog) -> None:
    _machine(monkeypatch, avail_mb=1500.0, swap_mb=0.0, need_mb=1000.0)
    with caplog.at_level(logging.INFO, logger="backup.merge"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
    assert not _warnings(caplog)


def test_the_merge_need_and_the_floor_only_warn_never_refuse(monkeypatch, tmp_path, caplog) -> None:
    """The warning asks for max(padded upgrade, merge), never their sum; neither the merge's need (refused on RAM by
    its own check) nor the guard's floor can make this gate refuse."""
    rows = {"article_links": 4_000_000}
    merge_need = merge_mod._encrypted_merge_need(rows, 256.0)[1] / _MIB
    _machine(monkeypatch, avail_mb=100.0, swap_mb=150.0, need_mb=100.0, floor_mb=256.0)
    with caplog.at_level(logging.INFO, logger="backup.merge"):
        merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036", rows)
    warn = _warnings(caplog)
    assert len(warn) == 1 and f" {int(merge_need)} MiB (padded)" in warn[0], (warn, merge_need)
    assert int(merge_need) < 100 + 256 + int(merge_need), "the larger, not the sum"


def test_off_linux_swap_alone_never_refuses(monkeypatch, tmp_path, caplog) -> None:
    """macOS and Windows grow swap on demand: the free swap they report understates it, so off Linux the gate warns."""
    for platform in ("darwin", "win32"):
        _machine(monkeypatch, avail_mb=500.0, swap_mb=0.0, need_mb=5000.0)
        monkeypatch.setattr(merge_mod.sys, "platform", platform)
        monkeypatch.setattr(merge_mod, "_swap_figure_is_definite", _REAL_DEFINITE)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="backup.merge"):
            merge_mod.check_memory_for_staged_upgrade(tmp_path / "s.db", "d4e9c1a7b036")
        assert len(_warnings(caplog)) == 1, platform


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
    monkeypatch.setattr(merge_mod, "_swap_figure_is_definite", lambda: True)  # the refusal is Linux-only: pinned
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
