#!/usr/bin/env python3
"""Cut one country out of an OSM extract into ``osm.db`` and print what was measured (S05-04).

Open Omniscience - Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The operator's half of 0.5 row D: the gate closes when one country is ingested on the reference
VM with its measured sizes and ingest time recorded. This runs the same code the app will, on a
file already on disk, and prints the recorded row as JSON -- the numbers the gate row cites.

It makes NO network request. Download the continent extract first (Settings, the offline-map
downloads, under the online consent); its file sits in the data directory's ``osm_regions``.

    python scripts/osm_ingest.py --extract PATH --country FR [--reader pyosmium|python]

It uses the data folder the app uses (the one recorded in ``oo.env`` when the app was set up; ``OO_DATA_DIR`` wins) and prints it.

An encrypted install needs ``OO_DB_PASSPHRASE`` set for the run, because ``osm.db`` is encrypted
with the corpus passphrase (Q825); without it, or with one that does not open the library, the script refuses before writing
anything (row 1382). (It does not prompt: the app's one passphrase path is the environment or the unlock screen.) Run it with
the app STOPPED: the lane is a single-writer database. The app reads an extract itself, in Settings (row 1365).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--extract", required=True, type=Path, help="an .osm.pbf already on disk")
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
    from src.osm.ingest import ingest_country
    from src.osm.reader import GeoExtraMissing
    from src.versioned.store import lane_file_bytes

    try:
        report = ingest_country(args.extract, args.country, reader=args.reader)
    except GeoExtraMissing as exc:
        print(f"refused: {exception_text(exc, typed=False)}")
        return 2
    except Exception as exc:  # noqa: BLE001 - the operator reads the reason, the row records it
        print(f"failed: {exception_text(exc)}")
        return 1
    out = report.to_dict()
    out["extract_bytes"] = args.extract.stat().st_size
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
