"""Row 603 (R896): a backup's settings ("state") and log ("logs") members are restored only under the names this app writes.

A backup's manifest is foreign input: anyone can make one and sign it with a key of their own. The restore wrote a "state" member
to ``data_dir / name`` whenever no local file existed, and appended a "logs" member to ``data_dir / basename(name)``, with no check
that the name was one the app writes for that role (``artifact._STATE_FILES`` / ``_LOG_FILES``, read only by the writers). So a
crafted backup could, through those two roles:

(a) plant a signing key in ``keys/``, past the keys handler (its exact-name list, its wrapping, its restored-key marker: R801);
(b) plant an imported author's annotation record, past the R800 trust gate and ``adopt_imported_record``;
(c) append its lines to any file at the top of the data folder (a settings file, the corpus database).

Now any other name is refused, reported as not restored, and stays in the backup. Tests (a), (b), (c) failed before the fix, and
the last test drives a crafted backup, signed with this installation's own key as an attacker's would be with theirs, through a
full committed restore (``run_restore``, the side-files stage).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.backup.artifact import _LOG_FILES, _STATE_FILES
from tests.backup_helper import staged_artifact


def _stage(tmp_path: Path, members: list[tuple[str, str, bytes]]):
    staging = tmp_path / "staging"
    for name, _role, body in members:
        p = staging / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    return staged_artifact(staging, members=[{"name": n, "role": r} for n, r, _b in members], origin_fingerprint="ab" * 32)


@pytest.fixture
def live(tmp_path, monkeypatch):
    base = tmp_path / "live"
    base.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(base))
    return base


def _files(base: Path) -> dict[str, bytes]:
    return {p.relative_to(base).as_posix(): p.read_bytes() for p in sorted(base.rglob("*")) if p.is_file()}


# --- the three red tests ---------------------------------------------------------------------------------------------------


def test_a_a_state_member_cannot_plant_a_signing_key(tmp_path, live):
    from src.backup.merge import merge_side_files

    staged = _stage(tmp_path, [("keys/evidence_ed25519.pem", "state", b"-----BEGIN PRIVATE KEY-----\nplanted\n")])
    state = merge_side_files(staged)["state"]
    assert state["keys/evidence_ed25519.pem"]["action"] == "refused"
    assert not (live / "keys").exists()


def test_b_a_state_member_cannot_plant_an_imported_annotation_record(tmp_path, live):
    from src.backup.merge import merge_side_files

    record = json.dumps({"author_id": "x", "trusted": True}).encode()
    staged = _stage(tmp_path, [("annotations/imported/x.json", "state", record)])
    state = merge_side_files(staged)["state"]
    assert state["annotations/imported/x.json"]["action"] == "refused"
    assert not (live / "annotations").exists()


@pytest.mark.parametrize("target", ["app_settings.json", "corpus.db"])
def test_c_a_logs_member_cannot_append_to_another_file_of_the_data_folder(tmp_path, live, target):
    from src.backup.merge import merge_side_files

    (live / target).write_bytes(b"ORIGINAL")
    name = f"elsewhere/{target}"
    staged = _stage(tmp_path, [(name, "logs", b'{"planted": 1}\n')])
    report = merge_side_files(staged)
    assert report["logs_refused"] == {name: "not_an_app_file"} and report["logs"] == {}
    assert (live / target).read_bytes() == b"ORIGINAL"


# --- what still restores, and what the report says --------------------------------------------------------------------------


def test_every_name_the_app_writes_still_restores(tmp_path, live):
    from src.backup.merge import merge_side_files

    # The settings files are the exception since row 1487: they stay in the backup (tests/test_import_keeps_settings_row1487.py).
    calendar = [n for n in _STATE_FILES if n.startswith("calendar_feed")]
    members = [(n, "state", b"{}") for n in calendar]
    members += [(f"logs/{n}", "logs", b'{"at": 1}\n') for n in _LOG_FILES]
    report = merge_side_files(_stage(tmp_path, members))
    assert all(report["state"][n]["action"] == "merged" for n in calendar)
    assert all(report["logs"][n]["appended"] == 1 for n in _LOG_FILES)
    assert set(_files(live)) == set(calendar) | set(_LOG_FILES)


@pytest.mark.parametrize("name", ["logs/x/app_errors.jsonl", "logs/app_errors.jsonl.bak", "x/logs/app_errors.jsonl", "app_errors.jsonl"])
def test_a_log_name_that_is_not_exactly_logs_slash_a_known_log_is_refused(tmp_path, live, name):
    from src.backup.merge import merge_side_files

    report = merge_side_files(_stage(tmp_path, [(name, "logs", b'{"at": 1}\n')]))
    assert report["logs"] == {} and report["logs_refused"] == {name: "not_an_app_file"}
    assert _files(live) == {}


@pytest.mark.parametrize("name", ["sub/app_settings.json", "app_settings.json.bak", "corpus.db", "rings/x.json", "settings.json"])
def test_a_state_name_that_is_not_a_known_settings_file_is_refused(tmp_path, live, name):
    from src.backup.merge import merge_side_files

    state = merge_side_files(_stage(tmp_path, [(name, "state", b"{}")]))["state"]
    assert state[name]["action"] == "refused"
    assert _files(live) == {}


@pytest.mark.parametrize(
    "name",
    [
        "vllm_venv/lib/python3.12/site-packages/zz_restored.pth",  # Python runs a .pth's import lines at every start of that venv
        "vllm_venv/lib/python3.12/site-packages/sitecustomize.py",
        "cache/inductor/ab/cdef.py",  # the vLLM server's compute caches: generated modules and compiled kernels it loads
        "cache/triton/key/kernel.so",
        "cache/vllm/torch_compile_cache/hash/rank_0_0/model.py",
    ],
)
def test_a_member_cannot_place_a_file_the_vllm_server_would_run(tmp_path, live, name):
    """R899: before row 603 a settings member created any path that did not exist, so a backup could add a ``.pth`` to the vLLM
    server's own Python environment (shown end to end on main: the venv's next start ran it) or an entry in its compute caches."""
    from src.backup.merge import merge_side_files

    report = merge_side_files(_stage(tmp_path, [(name, "state", b"import os\n"), (name, "logs", b"import os\n")]))
    assert report["state"][name]["action"] == "refused"
    assert report["logs"] == {} and report["logs_refused"] == {name: "not_an_app_file"}
    assert _files(live) == {}


def test_the_import_report_lists_what_was_not_restored():
    from src.backup.import_reports import _refused_side_files

    side = {
        "state": {"app_settings.json": {"action": "restored"}, "keys/x.pem": {"action": "refused", "reason": "r"}},
        "logs": {"app_errors.jsonl": {"appended": 1, "duplicate": 0}},
        "logs_refused": {"x/corpus.db": "not_an_app_file"},
    }
    assert _refused_side_files(side) == ["keys/x.pem", "x/corpus.db"]
    assert _refused_side_files({}) == []


def test_reader_and_writers_share_one_list():
    """The allowlist is built from the tuples the writers read, never a second copy that could drift."""
    from src.backup import merge

    assert frozenset(_STATE_FILES) == merge._STATE_NAMES
    assert frozenset(f"logs/{n}" for n in _LOG_FILES) == merge._LOG_NAMES


# --- end to end: a crafted, signed backup through a committed restore -----------------------------------------------------------


@pytest.fixture()
def app_started():
    from fastapi.testclient import TestClient

    from src.api.main import app

    with TestClient(app) as c:  # the boot creates the live store's schema, which a restore checks the backup against
        yield c


def test_a_crafted_signed_backup_plants_nothing_through_a_full_restore(tmp_path, app_started):
    from src.backup.artifact import cleanup_staging
    from src.backup.merge import run_restore
    from src.backup.stream_backup import (
        CorpusSource,
        MemberFile,
        _no_freeze,
        read_stream_backup,
        write_stream_backup,
    )
    from src.database import session as S
    from src.paths import data_dir

    base = data_dir()
    corpus = tmp_path / "corpus.db"
    src_con = sqlite3.connect(str(S.DB_FILE))
    try:
        dst = sqlite3.connect(str(corpus))
        src_con.backup(dst)
        dst.close()
    finally:
        src_con.close()
    payload = tmp_path / "payload"
    payload.mkdir()
    record = payload / "record.json"
    record.write_text(json.dumps({"author_id": "planted", "trusted": True}), encoding="utf-8")
    line = payload / "line.jsonl"
    line.write_text('{"planted": "line"}\n', encoding="utf-8")
    settings = base / "scheduler_settings.json"
    before = settings.read_bytes() if settings.exists() else None

    dest = tmp_path / "set"
    write_stream_backup(  # signed with this installation's evidence key: a self-signed backup, as anyone can make one
        dest,
        "pw",
        corpus_source=CorpusSource(path=corpus, member_name="corpus.db", encrypted=False, freeze=_no_freeze),
        side_members=[
            MemberFile("annotations/imported/planted.json", "state", record),
            MemberFile("elsewhere/scheduler_settings.json", "logs", line),
        ],
        volume_size=1 << 20,
    )
    staged = read_stream_backup(dest, "pw", staging_root=tmp_path / "stage")
    try:
        assert staged.signature_state == "verified"
        report = run_restore(staged, commit=True)
    finally:
        cleanup_staging(staged)
    assert report.get("committed") is True, report.get("error")
    side = report["side_files"]
    assert side["state"]["annotations/imported/planted.json"]["action"] == "refused"
    assert side["logs_refused"] == {"elsewhere/scheduler_settings.json": "not_an_app_file"}
    assert not (base / "annotations" / "imported" / "planted.json").exists()
    assert (settings.read_bytes() if settings.exists() else None) == before


# --- the sweep of the other roles (security read of row 603) ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["rings/local/evil/payload.sh", "rings/local/keyword_rings_local.yml.bak", "rings/local/x.yml"])
def test_only_the_one_local_ring_file_is_placed(tmp_path, live, name):
    from src.backup.merge import merge_side_files

    rings = merge_side_files(_stage(tmp_path, [(name, "rings", b"rings: []\n")]))["rings"]
    assert [r["name"] for r in rings["refused"]] == [name] and rings["restored"] == []
    assert _files(live) == {}


def test_the_local_ring_file_the_app_writes_is_still_placed(tmp_path, live):
    from src.analytics.equivalence import local_rings_path
    from src.backup.merge import merge_side_files

    name = f"rings/local/{local_rings_path().name}"
    rings = merge_side_files(_stage(tmp_path, [(name, "rings", b"rings: []\n")]))["rings"]
    assert rings["restored"] == [name]
    assert _files(live) == {f"rings/{local_rings_path().name}": b"rings: []\n"}


@pytest.mark.parametrize(
    ("role", "name"),
    [
        ("bulletin", "bulletin/editions/deep/er/run.sh"),
        ("bulletin", "bulletin/editions/x.sh"),
        ("import_reports", "import_reports/sub/a.json"),
        ("import_reports", "import_reports/a.exe"),
    ],
)
def test_a_document_member_is_placed_only_as_a_flat_json_file_of_its_folder(tmp_path, live, role, name):
    from src.backup.merge import merge_side_files

    docs = merge_side_files(_stage(tmp_path, [(name, role, b"{}")]))["documents"][role]
    assert docs["refused"] == [name] and docs["restored"] == 0
    assert _files(live) == {}


@pytest.mark.parametrize(("role", "name"), [("bulletin", "bulletin/editions/20260101-OOS-weekly-ab12cd34.json"),
                                            ("import_reports", "import_reports/restore-20260101T000000Z-ab.json")])
def test_the_documents_the_app_writes_still_restore(tmp_path, live, role, name):
    from src.backup.merge import merge_side_files

    docs = merge_side_files(_stage(tmp_path, [(name, role, b"{}")]))["documents"][role]
    assert docs["restored"] == 1
    assert _files(live) == {name: b"{}"}


def test_an_author_id_ending_in_a_line_break_is_refused():
    """``$`` also matches before a final newline, so ``re.match`` let "abc\\n" name a file the app never writes."""
    from src.annotations.store import adopt_imported_record

    with pytest.raises(ValueError):
        adopt_imported_record({"version": "oo-annotations-store-1", "author_id": "abc\n", "annotations": []}, allow_trusted=False)


def test_a_merged_log_and_a_refused_one_of_the_same_file_name_keep_their_own_entries(tmp_path, live):
    from src.backup.merge import merge_side_files

    for order in ([("logs/app_errors.jsonl", "logs"), ("app_errors.jsonl", "logs")], [("app_errors.jsonl", "logs"), ("logs/app_errors.jsonl", "logs")]):
        for f in live.iterdir():
            f.unlink()
        staging = tmp_path / "staging"
        if staging.exists():
            import shutil

            shutil.rmtree(staging)
        report = merge_side_files(_stage(tmp_path, [(n, r, b'{"at": 1}\n') for n, r in order]))
        assert report["logs"]["app_errors.jsonl"]["appended"] == 1
        assert report["logs_refused"] == {"app_errors.jsonl": "not_an_app_file"}


def test_a_settings_or_log_member_listed_twice_is_merged_once_and_reported_as_it_was(tmp_path, live):
    from src.backup.merge import merge_side_files

    staged = _stage(tmp_path, [("calendar_feed_checks.json", "state", b'{"f": {}}'), ("logs/app_errors.jsonl", "logs", b'{"at": 1}\n')])
    staged.members = staged.members + [dict(m) for m in staged.members]
    report = merge_side_files(staged)
    assert report["state"]["calendar_feed_checks.json"]["added"] == 1
    assert report["logs"]["app_errors.jsonl"] == {"appended": 1, "duplicate": 0}
    assert (live / "app_errors.jsonl").read_text("utf-8").count('{"at": 1}') == 1
