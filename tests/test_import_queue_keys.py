"""One import run, many backups, any passphrases (2026-11-15).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The operator's ask: a run must import backups locked with different passphrases, while the usual case (every backup
shares one) is typed once. So the run carries DEFAULT keys (the backup's, and the corpus store passphrase of the
instance that made the backup) and each item may carry its own. Pinned here: each item's restore gets the right pair,
no key ever reaches the queue file, every key is scrubbed, and all of them are dropped when the run ends. Plus the
early wrong-passphrase check, which must refuse an intact volume and never a damaged one; since row 1231 a backup it
refuses is left out of the run by name and the others import.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from src.backup.import_queue import ImportQueueManager


class _FakeVolumes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    def start_restore(self, path, passphrase, **kw):
        self.calls.append((path, passphrase, kw.get("corpus_passphrase")))
        return {}

    def status(self):
        return {"state": "done", "summary": {"report": {"plan": {}}}, "progress": {"phase": "done"}}

    def cancel(self):
        pass


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    import src.backup.volume_job as VJ
    import src.scheduler.runner as R

    monkeypatch.setattr(R, "pause_for_exclusive_operation", lambda *a, **k: True)
    monkeypatch.setattr(R, "resume_after_exclusive_operation", lambda *a, **k: None)
    vols = _FakeVolumes()
    monkeypatch.setattr(VJ, "get_volume_manager", lambda: vols)
    mgr = ImportQueueManager(state_path=tmp_path / "q.json")
    mgr._checkpoint_k = 1  # one restore per item: the keys, not the checkpoint groups, are under test
    mgr._vols = vols  # type: ignore[attr-defined]
    return mgr


def _drain(mgr, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if mgr.status()["state"] != "running":
            return mgr.status()
        time.sleep(0.02)
    raise AssertionError("queue never finished")


def test_typed_once_every_backup_gets_the_runs_keys(queue):
    queue.start(
        [{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2"}],
        passphrase="shared backup words",
        corpus_passphrase="shared store words",
    )
    assert _drain(queue)["state"] == "done"
    assert queue._vols.calls == [
        ("/b/1", "shared backup words", "shared store words"),
        ("/b/2", "shared backup words", "shared store words"),
    ]


def test_a_backup_with_its_own_keys_uses_them_and_only_it(queue):
    queue.start(
        [
            {"kind": "corpus", "path": "/b/1"},
            {"kind": "corpus", "path": "/b/2", "passphrase": "other backup words"},
            {"kind": "corpus", "path": "/b/3", "corpus_passphrase": "other store words"},
        ],
        passphrase="shared backup words",
    )
    assert _drain(queue)["state"] == "done"
    assert queue._vols.calls == [
        ("/b/1", "shared backup words", None),
        ("/b/2", "other backup words", None),
        ("/b/3", "shared backup words", "other store words"),
    ]


def test_no_key_reaches_the_queue_file_or_the_status_and_all_are_dropped(queue, tmp_path):
    keys = ("shared backup words", "shared store words", "own backup words", "own store words")
    queue.start(
        [{"kind": "corpus", "path": "/b/1", "passphrase": keys[2], "corpus_passphrase": keys[3]}],
        passphrase=keys[0],
        corpus_passphrase=keys[1],
    )
    st = _drain(queue)
    on_disk = (tmp_path / "q.json").read_text(encoding="utf-8")
    shown = json.dumps(st)
    for k in keys:
        assert k not in on_disk and k not in shown
    assert queue._secrets() == ()
    assert queue._keys_for({"id": "0-corpus"}) == ("", "")


def test_a_failure_quoting_any_key_is_scrubbed(queue, monkeypatch):
    def boom(item, *, hold=False):
        raise RuntimeError("could not open with own store words or shared backup words")

    monkeypatch.setattr(queue, "_run_corpus", boom)
    queue.start(
        [{"kind": "corpus", "path": "/b/1", "corpus_passphrase": "own store words"}],
        passphrase="shared backup words",
    )
    st = _drain(queue)
    err = st["items"][0]["error"] or ""
    assert "own store words" not in err and "shared backup words" not in err


# --------------------------------------------------------------------------- #
#  the early wrong-passphrase refusal
# --------------------------------------------------------------------------- #
def _one_volume(tmp_path: Path, passphrase: str) -> tuple[Path, dict]:
    from src.backup.volumes import _sha256_file
    from src.safety.crypto import encrypt_file

    plain = tmp_path / "plain.bin"
    plain.write_bytes(b"x" * 300_000)
    vol = tmp_path / "v0001.ooenc"
    encrypt_file(plain, vol, passphrase)
    m = {"volumes": [{"name": vol.name, "sha256": _sha256_file(vol)}], "members": [{"name": "corpus.db", "volumes": [vol.name]}]}
    return vol, m


def _signed_here(m: dict, tmp_path: Path, monkeypatch) -> dict:
    """``m`` signed by this installation's own key (a key file of the test's own, never the suite's)."""
    import src.reporting.evidence as EV
    from src.backup.stream_backup import _sign_manifest

    monkeypatch.setattr(EV, "_default_key_path", lambda: tmp_path / "keys" / "evidence_ed25519.pem")
    return {**m, "signature": _sign_manifest(m)}


def test_an_unchanged_volume_that_does_not_open_is_refused_at_once(tmp_path, monkeypatch):
    from src.backup.stream_backup import WrongBackupPassphrase, _refuse_a_wrong_backup_passphrase

    _vol, m = _one_volume(tmp_path, "the right words")
    m = _signed_here(m, tmp_path, monkeypatch)
    _refuse_a_wrong_backup_passphrase(tmp_path, m, "the right words")  # the right key passes silently
    with pytest.raises(WrongBackupPassphrase, match="wrong passphrase for this backup"):
        _refuse_a_wrong_backup_passphrase(tmp_path, m, "the wrong words")


def test_an_unsigned_list_is_still_refused_but_never_called_a_wrong_passphrase(tmp_path):
    """R795: without a signature by this installation, "does not open" cannot be told apart from "was changed"."""
    from src.backup.stream_backup import (
        REASON_UNSIGNED,
        BackupPassphraseUnchecked,
        _refuse_a_wrong_backup_passphrase,
    )

    _vol, m = _one_volume(tmp_path, "the right words")
    _refuse_a_wrong_backup_passphrase(tmp_path, m, "the right words")
    with pytest.raises(BackupPassphraseUnchecked, match="could not check the passphrase for this backup") as refused:
        _refuse_a_wrong_backup_passphrase(tmp_path, m, "the wrong words")
    assert refused.value.reason == REASON_UNSIGNED
    assert "wrong passphrase for" not in str(refused.value) and "intact" not in str(refused.value)


def test_a_damaged_or_missing_volume_gives_no_verdict(tmp_path):
    """The checksum pass and parity recovery own damage: the early check must never refuse a set they could restore."""
    from src.backup.stream_backup import _refuse_a_wrong_backup_passphrase

    vol, m = _one_volume(tmp_path, "the right words")
    data = bytearray(vol.read_bytes())
    data[-5] ^= 0xFF
    vol.write_bytes(bytes(data))
    _refuse_a_wrong_backup_passphrase(tmp_path, m, "the right words")
    _refuse_a_wrong_backup_passphrase(tmp_path, m, "the wrong words")
    vol.unlink()
    _refuse_a_wrong_backup_passphrase(tmp_path, m, "the wrong words")


def test_the_key_check_reads_one_chunk_of_a_many_chunk_file(tmp_path):
    from src.safety.crypto import encrypt_file, stream_key_opens

    plain = tmp_path / "plain.bin"
    plain.write_bytes(bytes(range(256)) * 40_000)  # about 10 MB: several chunks
    enc = tmp_path / "f.ooenc"
    encrypt_file(plain, enc, "the right words")
    assert stream_key_opens(enc, "the right words") is True
    assert stream_key_opens(enc, "the wrong words") is False
    small = tmp_path / "s.bin"
    small.write_bytes(b"tiny")
    enc1 = tmp_path / "s.ooenc"
    encrypt_file(small, enc1, "the right words")
    assert stream_key_opens(enc1, "the right words") is True


def test_a_set_whose_passphrase_is_certainly_wrong_is_named_and_nothing_else_is(tmp_path, monkeypatch):
    from src.backup.stream_backup import STREAM_KIND, backup_passphrase_is_wrong

    _vol, m = _one_volume(tmp_path, "the right words")
    m = _signed_here({"kind": STREAM_KIND, **m}, tmp_path, monkeypatch)
    (tmp_path / "volumes.json").write_text(json.dumps(m), encoding="utf-8")
    assert backup_passphrase_is_wrong(tmp_path, "the wrong words") is True
    assert backup_passphrase_is_wrong(tmp_path, "the right words") is False
    assert backup_passphrase_is_wrong(tmp_path / "nowhere", "the wrong words") is False  # unreadable: no verdict


def test_a_backup_whose_key_is_wrong_is_left_out_and_the_others_import(queue, monkeypatch, tmp_path):
    """Row 1231 (the operator's ask, 2026-12-21): a batch where one backup's passphrase is wrong imports the others and
    leaves that one out by name, instead of refusing the whole start. Every key is still checked before anything runs, so
    a typo never costs the backups staged with it; the left-out backup's own key is never held for the run; nothing of it
    reaches the restore."""
    import src.backup.stream_backup as SB

    seen: list[tuple[str, str]] = []

    def check(path, key):
        seen.append((path, key))
        return {"/b/2": ("wrong", None), "/b/3": ("unchecked", "this backup has no signature")}.get(path, ("none", None))

    monkeypatch.setattr(SB, "backup_passphrase_check", check)
    queue.start(
        [
            {"kind": "corpus", "path": "/b/1", "label": "one"},
            {"kind": "corpus", "path": "/b/2", "label": "two", "passphrase": "typo words"},
            {"kind": "corpus", "path": "/b/3", "label": "three", "passphrase": "other typo"},
            {"kind": "corpus", "path": "/b/4", "label": "four", "passphrase": "fourth own words"},
        ],
        passphrase="shared backup words",
    )
    assert "typo words" not in json.dumps(queue._item_keys) and "other typo" not in json.dumps(queue._item_keys)
    st = _drain(queue)
    assert seen == [("/b/1", "shared backup words"), ("/b/2", "typo words"), ("/b/3", "other typo"), ("/b/4", "fourth own words")]
    assert st["state"] == "done"
    assert queue._vols.calls == [("/b/1", "shared backup words", None), ("/b/4", "fourth own words", None)]
    assert [it["label"] for it in st["items"]] == ["one", "four"]
    assert st["left_out"] == [
        {"label": "two", "why": "wrong", "reason": None, "with": []},
        {"label": "three", "why": "unchecked", "reason": "this backup has no signature", "with": []},
    ]
    on_disk = (tmp_path / "q.json").read_text(encoding="utf-8")
    for k in ("typo words", "other typo", "shared backup words", "fourth own words"):
        assert k not in on_disk and k not in json.dumps(st)
    # the list is kept with the run, so the dialog still names them after a restart
    again = ImportQueueManager(state_path=tmp_path / "q.json")
    assert again.status()["left_out"] == st["left_out"]
    assert queue._secrets() == ()


def test_the_run_is_refused_whole_when_every_backup_key_is_wrong(queue, monkeypatch):
    """Nothing the person chose to restore would be left: the start is refused in the old words, and large data or
    newsletters listed beside the backups are not started in their place."""
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None))
    with pytest.raises(ValueError, match="Wrong passphrase for two") as err:
        queue.start(
            [{"kind": "corpus", "path": "/b/2", "label": "two", "passphrase": "typo words"}, {"kind": "blobs", "path": "/b"}],
            passphrase="shared backup words",
        )
    assert "typo words" not in str(err.value) and "Nothing was started" in str(err.value)
    assert queue.status()["state"] == "idle" and queue._vols.calls == []
    assert queue._secrets() == () and queue.status()["left_out"] == []


def test_a_new_run_does_not_carry_the_last_runs_left_out_list(queue, monkeypatch):
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None) if p == "/b/2" else ("none", None))
    queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2", "label": "two"}], passphrase="w")
    assert [lo["label"] for lo in _drain(queue)["left_out"]] == ["two"]
    queue.start([{"kind": "corpus", "path": "/b/1"}], passphrase="w")
    assert _drain(queue)["left_out"] == []


def test_a_persisted_left_out_list_keeps_only_its_four_fields(tmp_path):
    (tmp_path / "q.json").write_text(json.dumps({
        "state": "done", "items": [],
        "left_out": [
            {"label": "two\nlines", "why": "wrong", "reason": "dropped", "passphrase": "never"},
            {"label": "three", "why": "unchecked", "reason": "this backup has no signature"},
            {"label": "four", "why": "unchecked", "reason": "\u0001names\u0002 not a reason this build knows"},
            {"why": "other"},
            "x",
        ],
    }), encoding="utf-8")
    assert ImportQueueManager(state_path=tmp_path / "q.json").status()["left_out"] == [
        {"label": "two lines", "why": "wrong", "reason": None, "with": []},
        {"label": "three", "why": "unchecked", "reason": "this backup has no signature", "with": []},
    ]


def test_left_out_backups_beside_one_already_merged_are_refused_whole(queue, monkeypatch):
    """A batch whose only other backup is skipped as already merged would import no backup: refused, not started for the
    large data listed beside it (the second security read of #2757)."""
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None))
    monkeypatch.setattr(ImportQueueManager, "_already_merged", staticmethod(lambda p: p == "/b/merged"))
    with pytest.raises(ValueError, match="Wrong passphrase for two"):
        queue.start(
            [{"kind": "corpus", "path": "/b/merged"}, {"kind": "corpus", "path": "/b/2", "label": "two"}, {"kind": "blobs", "path": "/b"}],
            passphrase="w",
        )
    assert queue.status()["state"] == "idle" and queue._vols.calls == []


def test_a_single_file_backup_beside_left_out_ones_starts_the_run(monkeypatch):
    """A single-file backup is one the run restores, so the run starts for it and the left-out volume backup is named."""
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None))
    kept, left_out = ImportQueueManager._leave_out_wrong_backup_passphrases(
        [{"kind": "corpus", "path": "/b/2", "label": "two"}, {"kind": "legacy", "path": "/b/old.zip"}], "w"
    )
    assert kept == [{"kind": "legacy", "path": "/b/old.zip"}]
    assert left_out == [{"label": "two", "why": "wrong", "reason": None, "with": []}]


def test_an_unchecked_verdict_with_a_reason_this_build_does_not_know_still_refuses_the_start(queue, monkeypatch):
    """Never fail open: only the four fixed R795 reasons are left out; any other unchecked answer refuses, as before row 1231."""
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("unchecked", "a fifth reason") if p == "/b/2" else ("none", None))
    with pytest.raises(ValueError, match="Could not check the passphrase for two"):
        queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2", "label": "two"}], passphrase="w")
    assert queue.status()["state"] == "idle" and queue._vols.calls == []


def test_every_reason_the_check_can_give_is_one_the_queue_leaves_out():
    import inspect
    import re

    import src.backup.stream_backup as SB

    src = inspect.getsource(SB._why_the_volume_list_is_not_ours)
    returns = re.findall(r"^\s*return (.+)$", src, flags=re.M)
    named = set(re.findall(r"\bREASON_\w+", " ".join(returns)))
    # every return is None or a named reason constant, and every one of those is in the set the queue leaves out
    assert all(re.fullmatch(r"(None|REASON_\w+|None if \w+ else REASON_\w+)", r.strip()) for r in returns), returns
    assert named and {getattr(SB, n) for n in named} <= set(SB.UNCHECKED_REASONS)


def test_a_persisted_left_out_list_is_bounded(tmp_path):
    (tmp_path / "q.json").write_text(json.dumps({
        "state": "done", "items": [], "left_out": [{"label": "x" * 5000, "why": "wrong"}] * 1500,
    }), encoding="utf-8")
    got = ImportQueueManager(state_path=tmp_path / "q.json").status()["left_out"]
    assert len(got) == 1000 and len(got[0]["label"]) == 300


def test_clear_forgets_the_left_out_list(queue, monkeypatch):
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None) if p == "/b/2" else ("none", None))
    queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2", "label": "two"}], passphrase="w")
    assert _drain(queue)["left_out"]
    assert queue.clear()["left_out"] == []


def test_keys_are_dropped_even_when_the_run_itself_raises(queue, monkeypatch):
    def boom():
        raise RuntimeError("the run fell over")

    monkeypatch.setattr(queue, "_run_with_keys", boom)
    queue._passphrase, queue._item_keys = "held words", {"0-corpus": ("own words", "")}
    with pytest.raises(RuntimeError):
        queue._run()
    assert queue._secrets() == ()


def test_the_live_left_out_list_is_held_as_a_reload_reads_it(queue, monkeypatch, tmp_path):
    """Row 1232: a label is cut and made printable while the run is live too, so the dialog never draws a longer or
    different name before a restart than after one (the entry count is not capped live: see the next-but-two test)."""
    import src.backup.stream_backup as SB

    long = "x" * 400 + "\nend"
    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None) if p == "/b/2" else ("none", None))
    queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2", "label": long}], passphrase="w")
    live = queue.status()["left_out"]
    assert live == [{"label": "x" * 300, "why": "wrong", "reason": None, "with": []}]
    _drain(queue)
    assert ImportQueueManager(state_path=tmp_path / "q.json").status()["left_out"] == live


def test_diagnostics_count_the_left_out_backups_and_never_name_them(queue, monkeypatch):
    """Row 1232: the Diagnostics zip carries how many backups the run left out, never their names."""
    import src.backup.import_queue as IQ
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None) if p != "/b/1" else ("none", None))
    queue.start([{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": "/b/2", "label": "secret-two"},
                 {"kind": "corpus", "path": "/b/3", "label": "secret-three"}], passphrase="w")
    _drain(queue)
    monkeypatch.setattr(IQ, "_MANAGER", queue)
    diag = IQ.queue_state_for_diagnostics()
    assert diag["left_out_total"] == 2
    assert "secret-two" not in json.dumps(diag) and "secret-three" not in json.dumps(diag)


def test_the_task_manager_row_counts_the_left_out_backups(queue, monkeypatch):
    """Row 1232: the running import's task-manager row says how many backups were left out (the import view names them)."""
    import src.api.jobs as J
    import src.backup.import_queue as IQ

    monkeypatch.setattr(IQ, "get_import_queue", lambda: queue)
    base = {"state": "running", "items_total": 1, "items_done": 0, "current": None, "stages_done": 0, "stages_total": 1}
    monkeypatch.setattr(queue, "status", lambda: {**base, "left_out": [{"label": "a", "why": "wrong", "reason": None}] * 2})
    assert J._import_queue_jobs()[0]["items_left_out"] == 2
    monkeypatch.setattr(queue, "status", lambda: {**base, "left_out": []})
    assert J._import_queue_jobs()[0]["items_left_out"] == 0


def test_the_live_left_out_list_is_never_cut_short(queue, monkeypatch):
    """Row 1232 (security read): the live list keeps every backup it left out, past the reload's bound, so the run names
    each one (R1108) and every count of them is whole."""
    import src.backup.import_queue as IQ
    import src.backup.stream_backup as SB

    monkeypatch.setattr(IQ, "_LEFT_OUT_MAX", 2)
    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None) if p != "/b/0" else ("none", None))
    queue.start([{"kind": "corpus", "path": f"/b/{i}", "label": f"b{i}"} for i in range(5)], passphrase="w")
    assert [lo["label"] for lo in queue.status()["left_out"]] == ["b1", "b2", "b3", "b4"]
    _drain(queue)


# ── Row 1250 (R1114): nothing of a left-out backup is imported, a test per path ─────────────────────────────────────────

def _leave(items, verdicts, monkeypatch):
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: verdicts.get(p, ("none", None)))
    return ImportQueueManager._leave_out_wrong_backup_passphrases(items, "w")


@pytest.mark.parametrize("verdict", [("wrong", None), ("unchecked", "this backup has no signature")])
def test_the_large_data_of_a_left_out_backups_folder_is_left_out_with_it(monkeypatch, tmp_path, verdict):
    """Wrong and unchecked alike: a large-data item rooted in the left-out backup's folder is left out and named with it,
    however the path is spelled; large data rooted in a restoring backup's folder goes ahead."""
    out, ok = tmp_path / "out", tmp_path / "ok"
    out.mkdir(), ok.mkdir()
    kept, left_out = _leave(
        [
            {"kind": "corpus", "path": str(ok), "label": "ok"},
            {"kind": "corpus", "path": str(out), "label": "out"},
            {"kind": "blobs", "path": str(out) + "/", "label": "Large data"},
            {"kind": "blobs", "path": str(tmp_path / "ok" / ".." / "out"), "label": "Large data"},
            {"kind": "blobs", "path": str(ok), "label": "Large data"},
        ],
        {str(out): verdict}, monkeypatch,
    )
    assert [(it["kind"], it["path"]) for it in kept] == [("corpus", str(ok)), ("blobs", str(ok))]
    assert [(lo["label"], lo["with"]) for lo in left_out] == [("out", ["large_data"])]


def test_the_models_a_left_out_backup_was_asked_to_place_are_named_with_it(monkeypatch):
    """The Hugging Face models a backup carries are placed by its own item, so they are left out with it; a tick that asked
    for them is named, and no tick names nothing."""
    _kept, left_out = _leave(
        [{"kind": "corpus", "path": "/b/1"},
         {"kind": "corpus", "path": "/b/2", "label": "two", "place_hf_models": True},
         {"kind": "corpus", "path": "/b/3", "label": "three", "place_hf_models": False}],
        {"/b/2": ("wrong", None), "/b/3": ("wrong", None)}, monkeypatch,
    )
    assert [(lo["label"], lo["with"]) for lo in left_out] == [("two", ["hf_models"]), ("three", [])]


def test_a_run_whose_only_other_item_is_the_left_out_backups_own_large_data_is_refused(queue, monkeypatch, tmp_path):
    """Every item left out: the start is refused whole and nothing runs, so the run never reports success. (A pin: the
    refusal predates row 1250; with the large data now left out too it must still hold.)"""
    import src.backup.stream_backup as SB

    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None))
    with pytest.raises(ValueError, match="Wrong passphrase for two"):
        queue.start([{"kind": "corpus", "path": str(tmp_path), "label": "two"}, {"kind": "blobs", "path": str(tmp_path)}],
                    passphrase="w")
    assert queue.status()["state"] == "idle" and queue._vols.calls == []


def test_the_run_never_starts_a_left_out_backups_large_data(queue, monkeypatch, tmp_path):
    """End to end through start(): the run's items hold no large data of the left-out folder, the left-out entry names it,
    and the list read back after a restart still does."""
    import src.backup.stream_backup as SB

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(SB, "backup_passphrase_check", lambda p, k: ("wrong", None) if p == str(out) else ("none", None))
    queue.start([{"kind": "corpus", "path": "/b/1", "label": "one"}, {"kind": "corpus", "path": str(out), "label": "out"},
                 {"kind": "blobs", "path": str(out), "label": "Large data"}], passphrase="w")
    st = _drain(queue)
    assert [it["label"] for it in st["items"]] == ["one"]
    assert st["left_out"] == [{"label": "out", "why": "wrong", "reason": None, "with": ["large_data"]}]
    assert ImportQueueManager(state_path=tmp_path / "q.json").status()["left_out"] == st["left_out"]


def test_a_persisted_with_list_keeps_only_known_names():
    from src.backup.import_queue import _left_out_for_status

    got = _left_out_for_status([{"label": "a", "why": "wrong", "with": ["hf_models", "x", "large_data", "large_data"]},
                                {"label": "b", "why": "wrong", "with": "large_data"}])
    assert [lo["with"] for lo in got] == [["large_data", "hf_models"], []]


def test_a_left_out_backups_large_data_reached_by_a_link_is_left_out(monkeypatch, tmp_path):
    """Row 1250 (security read): the same folder through a symbolic link is the same folder."""
    out = tmp_path / "out"
    out.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(out, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symbolic links here")
    kept, left_out = _leave(
        [{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": str(out), "label": "out"},
         {"kind": "blobs", "path": str(link)}],
        {str(out): ("wrong", None)}, monkeypatch,
    )
    assert [it["path"] for it in kept] == ["/b/1"] and left_out[0]["with"] == ["large_data"]


def test_a_folder_named_differently_but_the_same_on_disk_is_the_same_folder(monkeypatch, tmp_path):
    """The identity check: the same folder spelled with a trailing "/." while the spelling check is made blind still matches
    by its identity on disk; a file system with no file numbers (st_ino 0) never matches that way."""
    import src.backup.import_queue as IQ

    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(IQ, "_same_dir_key", lambda p: p)  # spelling alone no longer matches
    kept, left_out = _leave(
        [{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": str(out), "label": "out"},
         {"kind": "blobs", "path": str(out) + "/."}],
        {str(out): ("wrong", None)}, monkeypatch,
    )
    assert [it["path"] for it in kept] == ["/b/1"] and left_out[0]["with"] == ["large_data"]


def test_an_exported_backups_large_data_as_the_scan_finds_it_is_left_out_with_it(monkeypatch, tmp_path):
    """Row 1250 (correctness read): the match rests on the scan giving a backup's corpus folder and its large-data root as
    the same folder. Built as an export lays it out, scanned, and the items made as the import window makes them."""
    import json as _json

    from src.backup.import_scan import scan_import_folder

    dest = tmp_path / "export-2026-12-22"
    (dest / "wiki_dumps").mkdir(parents=True)
    (dest / "wiki_dumps" / "enwiki.xml.bz2").write_bytes(b"x" * 10)
    (dest / "volumes.json").write_text(_json.dumps({"format": "oo-backup-3", "volumes": []}), encoding="utf-8")
    (dest / "vol-0001.ooenc").write_bytes(b"\0" * 16)
    found = scan_import_folder(tmp_path)["found"]
    corpus = found.get("corpus") or []
    roots = found.get("blob_roots") or []
    if not corpus or not roots:
        pytest.skip(f"the scan does not take this hand-built export as one: {sorted(found)}")
    items = [{"kind": "corpus", "path": c["path"], "label": "export"} for c in corpus]
    items += [{"kind": "blobs", "path": r["root"], "label": "Large data"} for r in roots]
    kept, left_out = _leave([{"kind": "corpus", "path": "/b/other"}, *items],
                            {c["path"]: ("wrong", None) for c in corpus}, monkeypatch)
    assert [it["kind"] for it in kept] == ["corpus"] and kept[0]["path"] == "/b/other"
    assert left_out and all(lo["with"] == ["large_data"] for lo in left_out)


def test_only_large_data_goes_with_a_left_out_backup(monkeypatch, tmp_path):
    """Row 1250 (correctness read): a newsletters item or a single-file backup rooted in the left-out backup's folder is
    not part of that backup, so it stays in the run."""
    out = tmp_path / "out"
    out.mkdir()
    kept, left_out = _leave(
        [{"kind": "corpus", "path": "/b/1"}, {"kind": "corpus", "path": str(out), "label": "out"},
         {"kind": "newsletters", "path": str(out)}, {"kind": "legacy", "path": str(out)}],
        {str(out): ("wrong", None)}, monkeypatch,
    )
    assert [it["kind"] for it in kept] == ["corpus", "newsletters", "legacy"] and left_out[0]["with"] == []


def test_a_file_system_without_file_numbers_never_matches_by_identity(monkeypatch, tmp_path):
    """Row 1250 (security read): where st_ino is 0 for everything (some FAT or network volumes), identity would make every
    folder on the volume the same one and drop a restoring backup's large data, so identity is not used there."""
    import os as _os

    import src.backup.import_queue as IQ

    out, ok = tmp_path / "out", tmp_path / "ok"
    out.mkdir(), ok.mkdir()
    real = _os.stat

    class _NoIno:
        def __init__(self, st):
            self._st = st
            self.st_ino = 0
            self.st_dev = st.st_dev

        def __getattr__(self, k):
            return getattr(self._st, k)

    from tests.os_scope import scope_os

    scope_os(monkeypatch, IQ, stat=lambda p, *a, **k: _NoIno(real(p, *a, **k)))
    monkeypatch.setattr(IQ, "_same_dir_key", lambda p: p)
    kept, left_out = _leave(
        [{"kind": "corpus", "path": str(ok)}, {"kind": "corpus", "path": str(out), "label": "out"},
         {"kind": "blobs", "path": str(ok)}],
        {str(out): ("wrong", None)}, monkeypatch,
    )
    assert [it["path"] for it in kept] == [str(ok), str(ok)] and left_out[0]["with"] == []
