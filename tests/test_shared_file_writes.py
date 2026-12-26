"""Detector for unconverted writes to files several servers share (R176).

Before: a module could ``os.replace`` a fixed ``.tmp``, append to, or ``write_text`` a data-folder file with no cross-process lock, and nothing said so.
Now every such site outside ``src/safety/file_lock.py`` is listed here with the lane that will convert it and why it is waiting, and a NEW site fails this test and
names its line. An entry whose site no longer exists also fails (a stale allowlist hides the next regression). This is a position-based scan of the source: it finds
the call shapes, not what the path is (a call inside a ``with file_lock(...)`` block is held and passes), so it refuses on a site that writes a path outside the data folder too; such a site gets an entry with that reason.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OWNER = "src/safety/file_lock.py"
REASON = "awaiting owner conversion"

#: ``module path -> (number of unconverted sites, the lane that converts them;)``. Every entry's reason is REASON. A conversion lowers its count; a module at zero is removed.
_ALLOWED: dict[str, tuple[int, str]] = {
    "src/ai_layer/activity.py": (1, "rc2"),
    "src/ai_layer/bench_batch.py": (2, "rc2"),
    "src/ai_layer/model_bench.py": (3, "rc2"),
    "src/ai_layer/perception_job.py": (1, "rc2"),
    "src/ai_layer/qualification_assist.py": (1, "qual"),
    "src/ai_layer/triage.py": (1, "rc2"),
    "src/analytics/columnar.py": (1, "keyword"),
    "src/analytics/criteria_calibration.py": (2, "keyword"),
    "src/analytics/filters.py": (1, "keyword"),
    "src/analytics/gold_builder.py": (2, "keyword"),
    "src/analytics/keyword_fold.py": (2, "keyword"),
    "src/analytics/quarantine_job.py": (1, "keyword"),
    "src/analytics/reindex_job.py": (1, "keyword"),
    "src/analytics/ring_loader.py": (1, "keyword"),
    "src/analytics/rollup_hold.py": (2, "keyword"),
    "src/analytics/source_topics.py": (1, "keyword"),
    "src/analytics/stoplist_recompute.py": (1, "keyword"),
    "src/analytics/store.py": (1, "keyword"),
    "src/analytics/upload_parts.py": (1, "keyword"),
    "src/analytics/weather_signals.py": (1, "keyword"),
    "src/api/ai.py": (1, "rc2"),
    "src/api/diagnostics/bundle.py": (1, "rc2"),
    "src/api/diagnostics/keywords.py": (1, "keyword"),
    "src/api/diagnostics_volumes.py": (4, "export"),
    "src/api/markets.py": (1, "Plan J"),
    "src/backup/artifact.py": (2, "export"),
    "src/backup/country_migration.py": (2, "export"),
    "src/backup/export_folder.py": (1, "export"),
    # 2 for WAL; row 629: the restore's fallback placing where the drive has no hard links (own temporary file per copy,
    # exclusive create; placing without overwriting: it moves only after checking the name is free). A file that appears
    # at the name between that check and the move is overwritten (row 739). file_lock has no
    # primitive that never overwrites, and the live folder is the person's, outside the data folder
    "src/backup/folder_backup.py": (3, "WAL"),
    "src/backup/hf_layout.py": (2, "O"),  # row 612 record in the model cache, outside the data folder; a lock would leave a sidecar in the model folder (row 618: its rewrite after a download, the same record)
    "src/backup/import_queue.py": (2, "WAL"),
    "src/backup/import_reports.py": (4, "WAL"),
    "src/backup/merge.py": (3, "export"),
    "src/backup/newsletter_export.py": (1, "export"),
    "src/backup/parity.py": (2, "export"),
    "src/backup/runlog.py": (5, "export"),
    "src/backup/stream_backup.py": (3, "export"),
    "src/backup/regular_file.py": (1, "export"),
    # seal_plaintext's os.replace: the sealed copy over the plaintext one, both in the import's private 0700 staging
    # folder (R829), which no other server writes; nothing to lock against
    "src/backup/staged_key.py": (1, "U"),
    "src/backup/volumes.py": (1, "export"),
    "src/briefing/card_audit.py": (1, "keyword"),
    "src/bulletin/evidence.py": (1, "Plan J"),
    "src/bulletin/store.py": (6, "Plan J"),
    "src/catalog/build.py": (1, "qual"),
    "src/catalog/discover_job.py": (2, "qual"),
    "src/custody/keyfile.py": (1, "export"),
    "src/custody/pending.py": (3, "Q"),
    "src/database/article_indexes.py": (2, "WAL"),
    "src/database/damage.py": (2, "WAL"),
    "src/database/encrypt_tool.py": (2, "WAL"),  # row 1497: a copy whose encrypted form cannot be read back is put back under its name
    "src/database/fts_reindex.py": (2, "WAL"),
    "src/database/maintenance.py": (1, "WAL"),
    "src/database/rebuild.py": (1, "WAL"),  # row 256: a lane's switch moves the rebuilt copy over the lane file (the library's goes through merge.swap_in_corpus)
    "src/database/repair.py": (6, "WAL"),
    # lane S (R872): replace_segment's one-name swap of a corpus segment, run inside exclusive_files and write_section; the segment is one process's file
    "src/database/segment_open.py": (2, "S"),
    "src/entities/gazetteer_build.py": (1, "Plan J"),
    "src/events/feeds.py": (4, "Plan J"),  # the third and fourth: R397 (b) moves a damaged store to .damaged (where a drive has no hard links) and gives back a file that replaced it
    "src/geo/osm_downloads.py": (1, "OSM"),
    "src/hazards/store.py": (1, "Plan J"),
    "src/ingest/__init__.py": (3, "export"),  # the third: R621's load-time scrub of a credentialed key, the same two files and in-process locks as the two writers, so it converts with them
    "src/ingest/archive_backfill.py": (2, "export"),
    "src/ingest/import_job.py": (1, "export"),
    "src/jobs/progress_state.py": (2, "Q"),
    "src/legal/consent.py": (1, "Q"),
    "src/llm/installer.py": (1, "rc2"),
    # the one left: the preserved failed-start log copy; its name carries the second, the pid and the exit code, so no two servers share its temp
    "src/llm/vllm_lifecycle.py": (1, "rc2"),
    "src/monitoring/ai_check.py": (1, "rc2"),
    "src/monitoring/collect_perf.py": (2, "export"),
    "src/monitoring/feed_preflight.py": (1, "rc2"),
    "src/monitoring/field_test.py": (1, "rc2"),
    "src/monitoring/kpi.py": (4, "rc2"),
    "src/monitoring/p0_validation.py": (2, "rc2"),
    "src/monitoring/preflight.py": (1, "rc2"),
    "src/monitoring/release_run.py": (4, "rc2"),
    "src/monitoring/release_run_fresh_restore.py": (1, "rc2"),
    "src/monitoring/search_timing.py": (3, "rc2"),
    "src/monitoring/secret_scrub.py": (2, "rc2"),
    "src/monitoring/storage_events.py": (2, "WAL"),
    "src/osm/reference_run.py": (2, "OSM"),
    "src/safety/data_location.py": (1, "Q"),
    # row 1392: the mark in a temporary session's folder, which mkdtemp has just made for this process alone (0700); written once, before the server is started
    "src/safety/ephemeral.py": (2, "Q"),  # both write the mark of a private session folder: its launcher, or one process once that launcher is gone, and always as a new file put in place
    "src/safety/data_volume.py": (4, "Q"),
    "src/scheduler/runlog.py": (2, "rc2"),
    "src/utils/log_query_scrub.py": (1, "row 1237: the rewrite keeps the file's mode (atomic_replace would widen it to the umask) and runs under file_lock"),
    "src/wiki/dumps.py": (1, "export"),
}


def _append_mode(call: ast.Call) -> bool:
    """True for ``open(path, "a")``, ``path.open("a")`` and the ``mode="a..."`` keyword forms."""
    f = call.func
    if isinstance(f, ast.Name) and f.id == "open":
        pos = call.args[1] if len(call.args) > 1 else None
    elif isinstance(f, ast.Attribute) and f.attr == "open":
        pos = call.args[0] if call.args else None
    else:
        return False
    mode = {k.arg: k.value for k in call.keywords}.get("mode", pos)
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and mode.value.startswith("a")


def _under_file_lock(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """True when ``node`` sits inside a ``with file_lock(...)`` block, which is how a converted site that must also touch the file directly proves it holds the lock."""
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, ast.With):
            for item in cur.items:
                call = item.context_expr
                if isinstance(call, ast.Call):
                    name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
                    if name == "file_lock":
                        return True
        cur = parents.get(cur)
    return False


def _sites(tree: ast.AST) -> list[int]:
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    found = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        replaces = isinstance(f, ast.Attribute) and f.attr == "replace" and isinstance(f.value, ast.Name) and f.value.id == "os"
        writes = isinstance(f, ast.Attribute) and f.attr in {"write_text", "write_bytes"}
        if (replaces or writes or _append_mode(n)) and not _under_file_lock(n, parents):
            found.append(n.lineno)
    return found


def _scan() -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        if rel == OWNER:
            continue
        lines = _sites(ast.parse(p.read_text(encoding="utf-8")))
        if lines:
            out[rel] = sorted(set(lines))
    return out


def test_no_new_unlocked_write_site_and_no_stale_allowance():
    found = _scan()
    new = {m: ls for m, ls in found.items() if len(ls) > _ALLOWED.get(m, (0, ''))[0]}
    stale = {m: n for m, (n, _lane) in _ALLOWED.items() if len(found.get(m, [])) < n}
    assert not new, f"unconverted write sites ({REASON}) -- use src.safety.file_lock, or list the module here with its lane: {new}"
    assert not stale, f"allowed more sites than exist (lower the count): {stale}"
