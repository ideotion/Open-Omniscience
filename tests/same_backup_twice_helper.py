"""One import run of the real queue, in a process of its own (tests/test_import_same_backup_twice.py).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``export DEST`` writes this library's folder backup; ``run KIND=PATH ...`` imports the list and prints what it left.
"""

from __future__ import annotations

import json
import sys
import time

from sqlalchemy import text

from src.backup.import_queue import ImportQueueManager
from src.database.session import init_db, session_scope

PASSPHRASE = "pw-twice"


def _wait(status) -> dict:
    ends = time.monotonic() + 240
    while status()["state"] == "running":
        assert time.monotonic() < ends, "the job did not end"
        time.sleep(0.05)
    return status()


def main() -> None:
    init_db()
    if sys.argv[1] == "export":
        from src.backup.volume_job import VolumeBackupManager

        job = VolumeBackupManager()
        job.start_backup(sys.argv[2], PASSPHRASE, parity_fraction=0.0)
        print(json.dumps({"state": _wait(job.status)["state"]}))
        return
    open_at: list[tuple[str, bool]] = []

    class Queue(ImportQueueManager):
        def _run_item(self, item, *, hold=False):
            if item["kind"] != "corpus":
                open_at.append((item["kind"], self._group is not None))
            return super()._run_item(item, hold=hold)

    queue = Queue()
    items = [dict(zip(("kind", "path"), a.split("=", 1), strict=True)) for a in sys.argv[2:]]
    queue.start(items, passphrase=PASSPHRASE)
    st = _wait(queue.status)
    with session_scope() as s:
        titles = sorted(str(t) for (t,) in s.execute(text("SELECT title FROM articles")))
    print(json.dumps({
        "state": st["state"], "items": [(i["kind"], i["state"], i.get("error") or i.get("discarded_reason")) for i in st["items"]],
        "titles": titles, "open_at": open_at,
    }))


if __name__ == "__main__":
    main()
