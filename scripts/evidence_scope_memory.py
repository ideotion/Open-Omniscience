#!/usr/bin/env python3
"""Measure the memory an evidence scope costs at a large match count (row 1135, R1078).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Builds a throwaway, UNENCRYPTED synthetic library in a temporary folder (never the user's data folder): ``--articles``
articles, every one matching the word ``zebra``. Then it measures, with ``tracemalloc`` (Python allocations) and the
process's peak resident size:

* ``refuse``: selecting the whole library as a search scope. Past the bundle limit this must refuse with the exact
  count, and its memory must not grow with the number of matches (only the count is taken; no id is read).
* ``build``: a scope of exactly the limit, signed into a bundle from articles read in chunks.

Offline; makes no network call. It runs no server and touches no user data, so R893 does not apply.

    python scripts/evidence_scope_memory.py --articles 1050000
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import shutil
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1024 / 1024 if sys.platform == "darwin" else peak / 1024


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--articles", type=int, default=1_050_000)
    ap.add_argument("--skip-build", action="store_true", help="measure only the refusal")
    args = ap.parse_args(argv)

    tmp = tempfile.mkdtemp(prefix="oo-evscope-")
    # Only the temporary folder: a DATABASE_URL in the caller's shell would otherwise win over OO_DATA_DIR and point
    # the bench at a real library (src/database/session.py reads it first).
    for name in ("DATABASE_URL", "OO_DB_PASSPHRASE"):
        os.environ.pop(name, None)
    os.environ["OO_DATA_DIR"] = tmp
    os.environ["OO_DB_PLAINTEXT"] = "1"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from fastapi import HTTPException
    from sqlalchemy import text

    from src.database.session import SessionLocal, engine, init_db
    from src.reporting import evidence_scope
    from src.reporting.evidence import build_signed_bundle

    db_file = Path(engine.url.database or "").resolve()
    if not db_file.is_relative_to(Path(tmp).resolve()):
        raise SystemExit(f"refused: the bench database is not under its temporary folder ({tmp})")
    init_db()
    t0 = time.monotonic()
    with engine.begin() as con:
        con.execute(text("INSERT INTO sources (id, name, domain) VALUES (1, 'bench', 'bench.example')"))
        batch = 20_000
        for start in range(1, args.articles + 1, batch):
            rows = [
                {"id": i, "url": f"https://bench.example/a/{i}", "canonical_url": f"https://bench.example/a/{i}", "hash": f"{i:064x}", "title": f"zebra report {i}",
                 "content": f"zebra crossing number {i} in the synthetic bench", "source_id": 1}
                for i in range(start, min(start + batch, args.articles + 1))
            ]
            con.execute(text("INSERT INTO articles (id, url, canonical_url, hash, title, content, source_id) "
                             "VALUES (:id, :url, :canonical_url, :hash, :title, :content, :source_id)"), rows)
    seeded_s = time.monotonic() - t0
    report: dict = {"articles": args.articles, "seed_s": round(seeded_s, 1), "limit": evidence_scope.MAX_ARTICLES,
                    "data_dir": "temporary, removed at the end", "encrypted": False}

    db = SessionLocal()
    try:
        tracemalloc.start()
        t0 = time.monotonic()
        try:
            evidence_scope.query_scope_ids(db, "zebra")
            report["refuse"] = {"refused": False}
        except HTTPException as exc:
            report["refuse"] = {"refused": True, "status": exc.status_code, "matching": exc.detail["matching"]}
        _cur, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        report["refuse"].update({"seconds": round(time.monotonic() - t0, 2), "python_peak_mb": round(peak / 1e6, 2)})

        if not args.skip_build:
            limit = min(evidence_scope.MAX_ARTICLES, args.articles)
            tracemalloc.start()
            t0 = time.monotonic()
            ids = list(range(1, limit + 1))
            bundle = build_signed_bundle(evidence_scope.iter_articles(db, ids), Ed25519PrivateKey.generate(),
                                         case_name="bench", scope={"query": "zebra", "complete": True})
            body = json.dumps(bundle).encode()
            _cur, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            report["build"] = {"items": bundle["manifest"]["item_count"], "seconds": round(time.monotonic() - t0, 1),
                               "python_peak_mb": round(peak / 1e6, 1), "bundle_mb": round(len(body) / 1e6, 1)}
    finally:
        db.close()
        engine.dispose()
        shutil.rmtree(tmp, ignore_errors=True)
    report["process_peak_rss_mb"] = round(_peak_rss_mb(), 1)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
