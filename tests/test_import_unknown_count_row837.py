"""Row 837: an import item whose outcome is unknown is counted under "Unknown", never under "Failed".

Rows 832 and 836 made such an item say that its save may or may not have landed (state ``interrupted`` with cause
``commit-not-recorded`` or ``app-stopped-before-commit-recorded``). The counts still filed it under "failed": the
status payload's stage rows (``stages[].failed``) and, on the page, the hero chip and the top-bar pill
(``tests/import_run_view_node_test.js``, ``tests/import_stages_node_test.js``). A backup that may be in the corpus is
not a failed one, so it has its own count, and the counts still add up.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from src.backup.import_queue import ImportQueueManager
from tests.js_source_helper import function_source

_ROOT = Path(__file__).resolve().parents[1]
#: Written out here, not imported: the tests below then fail on the counts, and the last one pins the code's own list.
CAUSES = ("app-stopped-before-commit-recorded", "commit-not-recorded")


def _rows(items, run_state="interrupted"):
    return {r["key"]: r for r in ImportQueueManager._stage_rows(items, None, False, run_state)}


def _item(state, **kw):
    return {"kind": "corpus", "state": state, **kw}


@pytest.mark.parametrize("cause", CAUSES)
def test_an_unknown_outcome_item_is_not_counted_as_failed(cause):
    rows = _rows([_item("done"), _item("interrupted", discarded_cause=cause)])
    for key in ("verify_stage", "merge_swap"):
        assert (rows[key]["done"], rows[key]["failed"], rows[key]["unknown"], rows[key]["total"]) == (1, 0, 1, 2), key


def test_the_other_endings_stay_failed_and_every_item_counts_once():
    items = [
        _item("done"),
        _item("skipped"),
        _item("error"),
        _item("cancelled"),
        _item("discarded", discarded_cause="group-discarded"),
        _item("interrupted"),  # a held item killed mid-merge: no cause, it cannot have changed the corpus
        _item("interrupted", discarded_cause="commit-not-recorded", stage_reached=2),
        _item("interrupted", discarded_cause="app-stopped-before-commit-recorded"),
    ]
    rows = _rows(items)
    for key in ("verify_stage", "merge_swap"):
        row = rows[key]
        assert (row["failed"], row["unknown"]) == (4, 2), key
        assert row["done"] + row["failed"] + row["unknown"] == row["total"] == 8, row


def test_a_run_with_no_unknown_item_reports_zero():
    rows = _rows([_item("done"), _item("error")], run_state="error")
    assert rows["merge_swap"]["unknown"] == 0 and rows["merge_swap"]["failed"] == 1


def test_a_cause_only_makes_an_interrupted_item_unknown():
    from src.backup.import_queue import outcome_unknown

    assert not outcome_unknown(_item("discarded", discarded_cause="commit-not-recorded"))
    assert not outcome_unknown(_item("interrupted"))
    assert not outcome_unknown(_item("interrupted", discarded_cause="group-discarded"))


@pytest.mark.parametrize("cause", [["commit-not-recorded"], {"commit-not-recorded": 1}, 1, None])
def test_a_damaged_cause_is_no_known_cause_and_never_raises(tmp_path, cause):
    """A hand-edited or damaged queue file: a list or a dict is unhashable, and the status must still be read."""
    rows = _rows([_item("interrupted", discarded_cause=cause)])
    assert (rows["merge_swap"]["failed"], rows["merge_swap"]["unknown"]) == (1, 0)
    item = {"id": "0-a", "path": "/b/1", "label": "one", "kind": "corpus", "state": "interrupted", "discarded_cause": cause,
            "started_at": 1.0, "ended_at": 2.0, "error": None, "summary": None}
    (tmp_path / "q.json").write_text(json.dumps({"state": "interrupted", "cursor": 0, "items": [item]}), encoding="utf-8")
    row = {r["key"]: r for r in ImportQueueManager(state_path=tmp_path / "q.json").status()["stages"]}["merge_swap"]
    assert (row["failed"], row["unknown"], row["total"]) == (1, 0, 1)


def test_a_restart_read_back_through_the_real_status_counts_unknown(tmp_path):
    """The whole path: a queue file left by a killed run, loaded, and read as the status route returns it."""
    base = {"path": "/b/1", "started_at": 1.0, "ended_at": None, "error": None, "summary": None}
    items = [
        {**base, "id": "0-a", "label": "one", "kind": "corpus", "state": "done", "ended_at": 2.0},
        {**base, "id": "1-b", "label": "two", "kind": "corpus", "state": "staged"},
        {**base, "id": "2-c", "label": "three", "kind": "corpus", "state": "running", "commits_itself": True},
        {**base, "id": "3-d", "label": "four", "kind": "corpus", "state": "error", "error": "refused"},
    ]
    (tmp_path / "q.json").write_text(json.dumps({"state": "running", "cursor": 2, "items": items}), encoding="utf-8")
    st = ImportQueueManager(state_path=tmp_path / "q.json").status()
    assert st["state"] == "interrupted"
    assert [it["state"] for it in st["items"]] == ["done", "interrupted", "interrupted", "error"]
    row = {r["key"]: r for r in st["stages"]}["merge_swap"]
    assert (row["done"], row["failed"], row["unknown"], row["total"]) == (1, 1, 2, 4)
    assert st["items_total"] == 4 and st["items_committed"] == 1


def test_the_page_and_the_server_name_the_same_causes():
    """Two readers of one fact: the page's tally and the server's stage rows must not drift apart."""
    from src.backup.import_queue import UNKNOWN_OUTCOME_CAUSES

    assert set(UNKNOWN_OUTCOME_CAUSES) == set(CAUSES)
    js = (_ROOT / "src" / "static" / "app-backup.js").read_text(encoding="utf-8")
    line = re.search(r"const _UX_IM_UNKNOWN_CAUSES = \{([^}]*)\};", js)
    assert line, "the page's list of unknown-outcome causes moved"
    assert set(re.findall(r'"([^"]+)"\s*:', line.group(1))) == set(UNKNOWN_OUTCOME_CAUSES)
    sentence = function_source(js, "_uxImLandingUnknownLine")
    for cause in UNKNOWN_OUTCOME_CAUSES:
        assert f'"{cause}"' in sentence, "the row-832 sentence and the Unknown count must cover the same items"
