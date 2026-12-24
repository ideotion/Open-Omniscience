#!/usr/bin/env python3
"""Cut one country's past out of the full-history planet into ``osm.db`` (S05-04 S4, Q814 = b).

Open Omniscience - Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The operator's half of 0.5 row D's history step: the gate records the full-history file's
measured size and the first country's history ingest time. This runs the same code the app
will, on files already on disk, and prints the recorded row as JSON.

It makes NO network request. Download the full-history planet first (Settings -> OpenStreetMap
-> Full history, under the online consent), and cut the country from its continent extract
first (``scripts/osm_ingest.py``): the history follows that cut's border and objects.

    python scripts/osm_history_ingest.py --history PATH --extract PATH --country FR

The planet-wide file needs the ``[geo]`` extra (pyosmium); the pure-Python reader refuses it
by name. An encrypted install needs ``OO_DB_PASSPHRASE`` set for the run (Q825), and the app
must be STOPPED: the lane is a single-writer database.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--history", required=True, type=Path, help="the full-history .osm.pbf on disk")
    ap.add_argument("--extract", required=True, type=Path, help="the continent extract the country was cut from")
    ap.add_argument("--country", required=True, help="ISO 3166-1 alpha-2 or alpha-3")
    ap.add_argument("--reader", choices=("pyosmium", "python"), default=None)
    args = ap.parse_args()

    from src.monitoring.secret_scrub import exception_text
    from src.osm.hand_run import HandRunRefused, refuse_a_wrong_passphrase, use_the_apps_folder

    try:
        print(f"data folder: {use_the_apps_folder()}", file=sys.stderr)  # stderr: stdout is the recorded row alone
        note = refuse_a_wrong_passphrase()
    except HandRunRefused as exc:
        print(f"refused: {exception_text(exc, typed=False)}")
        return 2
    if note:
        print(f"note: {note}", file=sys.stderr)

    # After the folder is settled: a module that reads it as it loads must read this one.
    from src.osm.history import HistoryError, ingest_history
    from src.osm.reader import GeoExtraMissing
    from src.versioned.store import lane_file_bytes

    before = lane_file_bytes("osm")
    try:
        report = ingest_history(args.history, args.extract, args.country, reader=args.reader)
    except (GeoExtraMissing, HistoryError) as exc:
        print(f"refused: {exception_text(exc, typed=False)}")
        return 2
    except Exception as exc:  # noqa: BLE001 - the operator reads the reason, the row records it
        print(f"failed: {exception_text(exc)}")
        return 1
    out = report.to_dict()
    out["history_bytes"] = args.history.stat().st_size
    out["osm_db_bytes_before"] = before
    out["osm_db_bytes"] = lane_file_bytes("osm")
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0


def main() -> int:
    # The WHOLE of the command is under one handler: the child holds the store's passphrase, and a default traceback
    # (from the key lookup, the file stats, the lane size read) would print the exception as it made its message.
    try:
        return _main()
    except Exception as exc:  # noqa: BLE001 - the operator reads the reason
        from src.monitoring.secret_scrub import exception_text

        print(f"failed: {exception_text(exc)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
