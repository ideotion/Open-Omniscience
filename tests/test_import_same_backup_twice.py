"""The same backup listed twice in one import never costs the run its work (row 1822, found by the 0.8 set's readers).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Several backups share one working copy, and a backup is held in it only while a later one will bring it into the library. The look
ahead asked whether a later backup is in the group or in the library already, but not whether it is a copy of the very backup being
decided: that one was held, its copy was skipped, nothing brought the group in and every backup of it was thrown away. Real backups
and the real queue, each in a process of its own.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src.backup import import_queue as iq
from tests.test_import_checkpoint import _queue, _with_open_group

_REPO = Path(__file__).resolve().parents[1]
_PASS = "pw-twice"


def _child(data: Path, script: str, *args: str) -> dict:
    data.mkdir(exist_ok=True)
    env = dict(os.environ, OO_DATA_DIR=str(data), OO_DB_PLAINTEXT="1", PYTHONPATH=str(_REPO))
    env.pop("OO_IMPORT_CHECKPOINT_K", None)  # the shipped number
    got = subprocess.run([sys.executable, str(_REPO / "tests" / script), *args], capture_output=True, text=True, encoding="utf-8",
                         cwd=str(_REPO), env=env, timeout=300)
    assert got.returncode == 0, f"{got.stdout}\n{got.stderr[-3000:]}"
    return json.loads(got.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("twice")
    for tag in ("A", "B"):
        _child(root / f"lib{tag}", "torture_helper.py", "build", "B", "--tag", tag)
        assert _child(root / f"lib{tag}", "same_backup_twice_helper.py", "export", str(root / tag))["state"] == "done"
        shutil.copytree(root / tag, root / f"{tag}2")
    shutil.copytree(root / "B", root / "damaged")
    for f in (root / "damaged").iterdir():  # every volume and its parity, so that nothing can be mended
        if f.suffix != ".json":
            f.write_bytes(bytes(b ^ 0xFF for b in f.read_bytes()))
    _child(root / "libL", "torture_helper.py", "build", "B", "--tag", "L", "--artifact", str(root / "L.oobak"), "--passphrase", _PASS)
    _child(root / "live", "torture_helper.py", "build", "A", "--tag", "own")
    (root / "eml").mkdir()
    (root / "eml" / "1.eml").write_bytes(
        b"From: News <n@paper.example>\r\nTo: me@x.example\r\nSubject: Letter one\r\nMessage-ID: <1@paper.example>\r\n"
        b"Date: Mon, 7 Dec 2026 10:00:00 +0000\r\nContent-Type: text/plain\r\n\r\nA letter about the election in Lyon and its results.\r\n")
    return root


@pytest.mark.parametrize(("listed", "expected"), [
    (("A", "A2"), {"Only in A"}),
    (("A", "B", "B2"), {"Only in A", "Only in B"}),
    (("A", "A2", "eml"), {"Only in A", "Letter one"}),
    (("A", "A2", "L.oobak", "B"), {"Only in A", "Only in L", "Only in B"}),
], ids=lambda v: "-".join(v) if isinstance(v, tuple) else "")
def test_every_backup_of_the_list_reaches_the_library(made, tmp_path, listed, expected):
    kinds = {"eml": "newsletters", "L.oobak": "legacy"}
    data = tmp_path / "data"
    shutil.copytree(made / "live", data)
    got = _child(data, "same_backup_twice_helper.py", "run", *(f"{kinds.get(n, 'corpus')}={made / n}" for n in listed))
    assert [i[1] for i in got["items"]] == ["done"] * len(listed), got["items"]
    assert got["state"] == "done"
    assert expected | {"Only in own"} <= set(got["titles"]), got["titles"]
    assert not any(is_open for _kind, is_open in got["open_at"]), "no group is open while another kind of import runs"


@pytest.mark.parametrize("listed", [("A", "damaged"), ("A", "A2", "damaged"), ("A", "damaged", "B"), ("damaged", "B", "A")], ids="-".join)
def test_one_damaged_backup_never_costs_the_others(made, tmp_path, listed):
    """Row 1822 (R1279). A good copy of the damaged backup, later in the list, is imported too: a copy is not taken out beforehand."""
    data = tmp_path / "data"
    shutil.copytree(made / "live", data)
    got = _child(data, "same_backup_twice_helper.py", "run", *(f"corpus={made / n}" for n in listed))
    assert [i[1] for i in got["items"]] == ["error" if n == "damaged" else "done" for n in listed], got["items"]
    assert got["state"] == "error"
    assert ({"Only in A"} | ({"Only in B"} if "B" in listed else set())) <= set(got["titles"]), got["titles"]


def _digests(monkeypatch, *known: str) -> None:
    monkeypatch.setattr("src.backup.merge.artifact_source_digest", lambda p: str(p).split("#")[0] or None)
    monkeypatch.setattr("src.backup.merge.find_completed_import", lambda d: {"batch_id": 1} if d in known else None)


def test_a_copy_of_the_item_itself_does_not_count_and_another_backup_after_it_does(tmp_path, monkeypatch):
    _digests(monkeypatch)
    q = _queue(tmp_path, [{"kind": "corpus", "path": p} for p in ("a", "a#2", "b", "b#2")], k=3)
    assert q._decide_hold(0, q._items[0]) is True  # b will bring it in
    assert q._decide_hold(2, q._items[2]) is False
    assert q._is_final_activation(2, q._items[2], False) is True  # so its file check is the whole one


def _scripted(tmp_path, monkeypatch, kinds, fails=(), hold=(0,), stop_at=None, refused=(), after=None):
    """The real drive over items whose work is played: what ran, whether a group was open, and whether it was held."""
    q = _queue(tmp_path, [{"kind": k} for k in kinds], k=3)
    ran: list = []

    def run(item, *, hold=False):
        idx = q._items.index(item)
        ran.append((idx, hold, q._group is not None))
        if idx == stop_at:
            q._stop.set()
            raise RuntimeError("stopped")
        if idx in fails:
            raise RuntimeError("damaged")
        if idx in refused and q._group is not None:
            if after is not None:
                after(q)
            return {"report": {"refused": "a row points at nothing", "committed": False}}
        if hold:
            (q._group or q._open_group()).working.write_bytes(b"x")
            return {"held": True, "source_digest": f"d{idx}"}
        return {"report": {"committed": item["kind"] == "corpus"}}

    monkeypatch.setattr(iq, "import_checkpoint_k", lambda: 3)
    monkeypatch.setattr(q, "_decide_hold", lambda idx, item: idx in hold)
    monkeypatch.setattr(q, "_run_item", run)
    monkeypatch.setattr(q, "_wait_for_writers", lambda item: None)
    monkeypatch.setattr(q, "_group_landed", lambda: False)
    q._drive()
    return q, ran


def test_a_group_still_open_before_another_kind_of_import_comes_in_first(tmp_path, monkeypatch):
    """The decision does not leave one; should a later backup have changed its answer, the group's older copy may not be put over
    what the other import writes, and its backups come in before it."""
    q, ran = _scripted(tmp_path, monkeypatch, ["corpus", "legacy", "corpus"])
    assert ran == [(0, True, False), (0, False, False), (1, False, False), (2, False, False)]
    assert [i["state"] for i in q._items] == ["done"] * 3 and "discarded_reason" not in q._items[0]


def test_a_group_nothing_commits_comes_in_at_the_end(tmp_path, monkeypatch):
    q, ran = _scripted(tmp_path, monkeypatch, ["corpus", "corpus"], hold=(0, 1))
    assert ran == [(0, True, False), (1, True, True), (0, False, False), (1, False, False)]
    assert [i["state"] for i in q._items] == ["done"] * 2


def test_what_went_with_a_failed_backup_comes_again_once_and_not_after_a_stop(tmp_path, monkeypatch):
    q, ran = _scripted(tmp_path, monkeypatch, ["corpus"] * 3, fails=(1,))
    assert ran == [(0, True, False), (1, False, True), (0, False, False), (2, False, False)]
    assert [i["state"] for i in q._items] == ["done", "error", "done"]
    q, ran = _scripted(tmp_path, monkeypatch, ["corpus"] * 3, stop_at=1)
    assert [r[0] for r in ran] == [0, 1]
    assert [i["state"] for i in q._items] == ["discarded", "stopped", "cancelled"]


def test_a_backup_refused_with_others_in_the_copy_comes_again_too(tmp_path, monkeypatch):
    """The check of a checkpoint reads the whole copy, so the fault may be an earlier backup's."""
    q, ran = _scripted(tmp_path, monkeypatch, ["corpus"] * 3, refused=(1,))
    assert ran == [(0, True, False), (1, False, True), (0, False, False), (1, False, False), (2, False, False)]
    assert [(i["state"], i["error"]) for i in q._items] == [("done", None)] * 3
    assert all(i["ended_at"] >= i["started_at"] for i in q._items)


def test_nothing_comes_again_once_a_shutdown_or_a_wipe_began(tmp_path, monkeypatch):
    q, ran = _scripted(tmp_path, monkeypatch, ["corpus"] * 2, refused=(1,),
                       after=lambda q: monkeypatch.setattr(q, "_stopped_all_since_run", lambda: True))
    assert [x[0] for x in ran] == [0, 1]
    assert [i["state"] for i in q._items] == ["discarded", "error"]


def test_a_second_time_that_fails_says_nothing_of_the_first(tmp_path, monkeypatch):
    q = _queue(tmp_path, [{"kind": "corpus"}] * 2, k=3)
    during: list = []

    def run(item, *, hold=False):
        during.append((item["ended_at"], item["summary"], item["error"]))
        if hold:
            q._open_group().working.write_bytes(b"x")
            return {"held": True, "source_digest": "d", "report": {"held": True}}
        raise RuntimeError("damaged")

    monkeypatch.setattr(q, "_decide_hold", lambda idx, item: idx == 0)
    monkeypatch.setattr(q, "_run_item", run)
    monkeypatch.setattr(q, "_wait_for_writers", lambda item: None)
    q._drive()
    assert during == [(None, None, None)] * 3
    assert [(i["state"], i["summary"]) for i in q._items] == [("error", None)] * 2


@pytest.mark.parametrize(("moved", "known", "library", "state"), [
    (True, ("a", "b"), True, "done"), (True, ("b",), True, "discarded"), (False, ("a", "b"), True, "discarded"),
    (True, ("a", "b"), False, "discarded"),  # wiped meanwhile: not asked, since asking would make a new file
])
def test_a_failure_after_the_switch_does_not_say_the_group_was_not_written(tmp_path, monkeypatch, moved, known, library, state):
    _digests(monkeypatch, *known)
    live = tmp_path / "library.db"
    if library:
        live.write_bytes(b"x")
    monkeypatch.setattr("src.backup.sqlite_backup.live_db_path", lambda: live)
    q, _gdir = _with_open_group(tmp_path)
    q._group.digests.update({"a", "b"})
    for i, it in enumerate(q._items):
        it["state"] = "staged" if i < 2 else "queued"
    items, q._items = q._items, q._items[2:]  # only the last one still runs

    monkeypatch.setattr(q, "_once_more", lambda ended: iter(()))  # what the group is said to be is asked here

    def run(item, *, hold=False):
        q._items = items
        if moved:
            q._group.working.unlink()
        raise RuntimeError("the library could not be opened again")

    monkeypatch.setattr(q, "_decide_hold", lambda idx, item: False)
    monkeypatch.setattr(q, "_run_item", run)
    monkeypatch.setattr(q, "_wait_for_writers", lambda item: None)
    monkeypatch.setattr(q, "_stopped_all_since_run", lambda: False)
    q._drive()
    assert [i["state"] for i in items] == [state, state, "error"]
