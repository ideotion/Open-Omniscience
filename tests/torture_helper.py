"""
Subprocess workhorse for the DB-reliability torture suite.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Each invocation runs in its OWN process with its OWN ``OO_DATA_DIR`` (set by the
test), because the app engine binds its database at import time -- and because
half of these scenarios end in deliberate SIGKILL. Output protocol: the LAST
stdout line is a JSON verdict (alembic logs precede it).

Commands:
    build A|B [--artifact PATH] [--passphrase PW] [--custody ok|tampered|none]
    merge ARTIFACT [--passphrase PW] [--commit] [--kill-at HANDLER|swap]
    dump                       content-signature per table (id-independent)
    fts-find TOKEN             FTS match count
    verify-custody             local chain + imported chains state
    make-old PATH REV          historical-schema corpus with minimal rows
"""

from __future__ import annotations

import argparse
import faulthandler
import hashlib
import json
import os
import signal
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path


def _emit(obj: dict) -> None:
    print(json.dumps(obj))


def _close_engine() -> None:
    """Close the pooled connections the way a clean stop does, so the last close folds the log.

    A process that simply ends leaves its connections to the garbage collector, and the -wal it
    wrote stays beside the main file. The next run's pre-swap checkpoint then folds that log into
    the main file, which is the product working as designed but makes a "byte-identical live DB"
    comparison taken before it compare an unsettled file against a settled one. A SIGKILLed run
    never gets here, which is the point of the kill scenarios.
    """
    mod = sys.modules.get("src.database.session")
    engine = getattr(mod, "engine", None)
    if engine is not None:
        engine.dispose()


def _wait_for_the_parts_start() -> None:
    """Let the library parts' start (its own thread, begun at the end of ``init_db``) end before this process does.

    The app's shutdown waits for it in ``dispose_engine``; a run here that does not dispose had nothing that did, and its
    interpreter could end under a thread still reading the store. Seen once on macOS: a ``dump`` that had printed its whole
    answer ended with SIGSEGV. The wait closes nothing and writes nothing, so the files are left as they were.
    """
    mod = sys.modules.get("src.database.segment_open")
    if mod is not None and not mod.wait_started(60):
        raise RuntimeError("the library parts' start was still running after 60 s")


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


SHARED_BODY = "Shared body: the two corpora both scraped this exact page."


def cmd_build(args) -> None:
    from src.database.session import init_db, session_scope

    init_db()
    from src.database.models import (
        Article,
        CommodityPrice,
        Keyword,
        KeywordMention,
        KeywordSuperGroup,
        KeywordSuperGroupMember,
        LawDocument,
        Source,
        WikiPage,
        WikiRevision,
    )
    from src.paths import data_dir

    mode = args.mode
    # The CONTENT identity, separate from the structural mode. Default = the mode,
    # so every existing caller's fixture is byte-identical; a caller that needs two
    # DISTINCT artifacts of the same shape (the checkpoint-group tests, which have
    # to prove that both merges of one group reach the corpus) passes its own tag.
    tag = args.tag or mode
    with session_scope() as s:
        src = Source(name="Shared Wire", domain="wire.example")
        s.add(src)
        s.flush()
        if mode == "B":  # filler shifts B's ids so remapping is actually exercised
            src_b = Source(name="B Local", domain="b-local.example")
            s.add(src_b)
            s.flush()
            s.add(
                Article(
                    url="https://b-local.example/filler",
                    canonical_url="https://b-local.example/filler",
                    source_id=src_b.id, title="B filler",
                    content="b filler body", hash=_h("b filler body"),
                )
            )
            s.flush()
        shared = Article(
            url="https://wire.example/shared", canonical_url="https://wire.example/shared",
            source_id=src.id, title="Shared story", content=SHARED_BODY,
            hash=_h(SHARED_BODY), language="en",
        )
        s.add(shared)
        s.flush()
        body = f"unique-to-{tag} body text"
        uniq = Article(
            url=f"https://wire.example/{tag}", canonical_url=f"https://wire.example/{tag}",
            source_id=src.id, title=f"Only in {tag}", content=body, hash=_h(body),
            language="en",
        )
        s.add(uniq)
        s.flush()
        kw_shared = Keyword(term="elections", normalized_term="elections", language="en", frequency=3)
        kw_uniq = Keyword(term=f"kw-{tag}", normalized_term=f"kw-{tag}", language="en", frequency=1)
        s.add_all([kw_shared, kw_uniq])
        s.flush()
        s.add(KeywordMention(keyword_id=kw_shared.id, article_id=shared.id, count=2,
                             observed_on=date(2026, 6, 1), country="fr", extractor="baseline"))
        s.add(KeywordMention(keyword_id=kw_uniq.id, article_id=uniq.id, count=1,
                             observed_on=date(2026, 6, 2), extractor="baseline"))
        sg = KeywordSuperGroup(name=f"group-{tag}", color="#123456")
        s.add(sg)
        s.flush()
        s.add(KeywordSuperGroupMember(supergroup_id=sg.id, normalized_term="elections"))
        wp = WikiPage(wiki="fr", title=f"Page_{tag}", baseline_revid=100, last_revid=101)
        s.add(wp)
        s.flush()
        s.add(WikiRevision(page_id=wp.id, revid=101,
                           timestamp=datetime(2026, 6, 1, tzinfo=UTC), editor="ed",
                           size=10, delta_bytes=5))
        s.add(LawDocument(jurisdiction="eu", title=f"Reg {tag}",
                          url=f"https://law.example/{tag}",
                          baseline_hash=_h(f"law{tag}"), last_hash=_h(f"law{tag}")))
        s.add(CommodityPrice(symbol="XAU", market="spot", observed_on=date(2026, 6, 1),
                             price=1000.0 if mode == "A" else 1234.5, currency="USD",
                             unit="ozt", source="feed:gold"))
        s.add(CommodityPrice(symbol=f"SYM{tag}", observed_on=date(2026, 6, 2), price=42.0,
                             currency="USD", unit="kg", source=f"feed:{tag}"))

    (data_dir() / "app_settings.json").write_text(
        json.dumps({"version": "oo-app-settings-1",
                    "theme": "dark" if mode == "B" else "light"}), "utf-8")
    # The first settings read of a process adopts this legacy file into the corpus (app_state), which is
    # a write. Make that read now, so the corpus a test hashes is the settled one and a merge run's own
    # first read (run_restore's trust_backup_fetch_history) has nothing left to adopt.
    from src.config.app_settings import load_settings

    load_settings()
    (data_dir() / "calendar_feed_imports.json").write_text(
        json.dumps({"holidays": {"name": "Holidays", "events": {
            "fp-shared": {"title": "New Year", "date": "2026-01-01",
                          "sources": [f"feed{mode}"], "uids": []},
            f"fp-{mode}": {"title": f"Only {mode} day", "date": "2026-07-01",
                           "sources": [f"feed{mode}"], "uids": []}}}}), "utf-8")

    if args.custody != "none":
        from src.custody.log import CustodyLog

        with CustodyLog() as log:
            log.record("article:shared", _h(SHARED_BODY), "ingest", actor="op")
            log.record("article:uniq", _h(f"unique-to-{tag} body text"), "ingest", actor="op")
        if args.custody == "tampered":
            from src.database.connect import connect as db_connect

            con = db_connect(data_dir() / "custody_log.db")
            con.execute("UPDATE custody_entries SET item_hash = ? WHERE seq = 1", ("f" * 64,))
            con.commit()
            con.close()

    out: dict = {"built": mode}
    if args.artifact:
        from src.backup.artifact import write_backup_v2

        pw = args.passphrase if args.passphrase != "-" else None
        env = write_backup_v2(Path(args.artifact), passphrase=pw)
        out["artifact"] = args.artifact
        out["members"] = len(env["manifest"]["members"])
    _emit(out)


def cmd_settle(args) -> None:
    """Open the corpus and end cleanly, so the main file alone holds everything a later hash compares."""
    from src.database.session import init_db

    init_db()
    _emit({"settled": True})


def cmd_merge(args) -> None:
    from src.backup import merge as merge_mod
    from src.backup.artifact import cleanup_staging, read_artifact
    from src.database.session import init_db

    init_db()

    if args.kill_at == "swap":
        real_replace = os.replace

        def _kill_replace(src_p, dst_p):  # SIGKILL exactly at the swap boundary
            if str(dst_p).endswith("open_omniscience.db"):
                os.kill(os.getpid(), signal.SIGKILL)
            return real_replace(src_p, dst_p)

        merge_mod.os.replace = _kill_replace  # type: ignore[attr-defined]
    elif args.kill_at:
        def _kill_handler(*_a, **_k):
            os.kill(os.getpid(), signal.SIGKILL)

        setattr(merge_mod, args.kill_at, _kill_handler)

    # Opt-in re-index crash injection (regression test for the "awaiting indexing"
    # count on a genuine whole-batch re-index failure): forces the post-swap
    # re-index step to raise, so the caller can assert run_restore's exception
    # handler reports the TRUE imported-article count as "failed", never 0.
    if args.crash_reindex:
        def _crash_reindex(*_a, **_k):
            raise RuntimeError("torture: forced re-index crash")

        merge_mod.reindex_imported_articles = _crash_reindex  # type: ignore[assignment]

    # The collector-exit wait (R360), driven through the REAL run_restore: ``--exclusive`` is the claim that the caller owns
    # the machine (what the import queue's window and the volume job make), which is what makes a restore wait for the
    # collector at all. ``--collector-busy`` stands in a collector that never leaves, with the wait's bound cut from ten
    # minutes to a fraction of a second so the answer ("a pass was still there") is reached in a test.
    if args.collector_busy:
        from src.backup import collector_exit as _ce

        _ce.collector_activity = lambda: (["a collection pass or maintenance run"], None)  # type: ignore[assignment]
        _ce.COLLECTOR_EXIT_WAIT_S = 0.3
        _ce.COLLECTOR_EXIT_POLL_S = 0.05

    pw = args.passphrase if args.passphrase != "-" else None
    try:
        staged = read_artifact(Path(args.artifact).read_bytes(), passphrase=pw)
    except Exception as exc:  # noqa: BLE001 - verdict protocol
        _emit({"error": type(exc).__name__, "message": str(exc)[:300]})
        return
    try:
        # The torture suite validates the MERGE ENGINE (commutativity, idempotency,
        # crash-safety, dedup). The post-swap re-index of imported articles (P0-4) is a
        # one-directional post-step with its own test (test_reindex_on_import) — it makes
        # the FULL restore direction-dependent in DERIVED data BY DESIGN, so disable it
        # here to keep the engine's symmetry/determinism assertions meaningful. ``--reindex``
        # opts a specific test into the real post-swap re-index step (default stays off).
        report = merge_mod.run_restore(
            staged, commit=args.commit, reindex_imported=args.reindex,
            # The CHECKPOINT seam, driven end to end rather than in-process: the
            # held path's whole claim is about what does NOT happen to the live
            # corpus, and only a real run_restore against a real corpus can show it.
            working_copy=Path(args.working_copy) if args.working_copy else None,
            hold_after_merge=bool(args.hold),
            exclusive=bool(args.exclusive),
        )
        _emit({"report": report})
    except Exception as exc:  # noqa: BLE001
        _emit({"error": type(exc).__name__, "message": str(exc)[:300]})
    finally:
        cleanup_staging(staged)


_DUMP_SIGNATURES = {
    # id-independent content signatures: natural keys + payload, never row ids.
    "sources": "SELECT domain || '|' || COALESCE(name,'') FROM sources",
    "articles": "SELECT hash || '|' || COALESCE(title,'') || '|' || content FROM articles",
    "keywords": "SELECT normalized_term || '|' || COALESCE(language,'') FROM keywords",
    "keyword_mentions": (
        "SELECT k.normalized_term || '|' || a.hash || '|' || km.count"
        " FROM keyword_mentions km JOIN keywords k ON k.id = km.keyword_id"
        " JOIN articles a ON a.id = km.article_id"
    ),
    "keyword_supergroups": "SELECT name FROM keyword_supergroups",
    "wiki_pages": "SELECT wiki || '|' || title FROM wiki_pages",
    "wiki_revisions": (
        "SELECT p.wiki || '|' || p.title || '|' || r.revid"
        " FROM wiki_revisions r JOIN wiki_pages p ON p.id = r.page_id"
    ),
    "law_documents": "SELECT jurisdiction || '|' || url FROM law_documents",
    "commodity_prices": (
        "SELECT symbol || '|' || COALESCE(market,'') || '|' || observed_on || '|' ||"
        " price || '|' || COALESCE(source,'') FROM commodity_prices"
    ),
}


def cmd_dump(_args) -> None:
    from src.backup.sqlite_backup import live_db_path
    from src.database.connect import connect as db_connect
    from src.database.session import init_db

    init_db()
    con = db_connect(live_db_path())  # factory: opens encrypted stores too
    out = {}
    for table, sql in _DUMP_SIGNATURES.items():
        rows = sorted(r[0] for r in con.execute(sql).fetchall())
        out[table] = hashlib.sha256("\n".join(rows).encode()).hexdigest()
        out[table + "_n"] = len(rows)
    con.close()
    _emit({"dump": out})


_SCOPED_EVENT = "fp-held-only"


def cmd_build_scoped(args) -> None:
    """Two sources, and articles on only ONE of them per role -- the shape that tells a
    post-swap stage scoped to every batch of a checkpoint's group from one scoped to the
    checkpoint item alone (2026-09-27). ``live``: two articles on each source, counters
    reconciled. ``one``: three new articles on one.example and a calendar event, the item a
    test HOLDS. ``two``: one new article on two.example and no calendar, the checkpoint item."""
    from src.database.session import init_db, session_scope

    init_db()
    from src.analytics.store import reconcile_source_counters
    from src.database.models import Article, Source
    from src.paths import data_dir

    bodies = {
        "live": [("one", f"live-one-{i}") for i in range(2)] + [("two", f"live-two-{i}") for i in range(2)],
        "one": [("one", f"held-one-{i}") for i in range(3)],
        "two": [("two", "checkpoint-two-0")],
    }[args.role]
    with session_scope() as s:
        src = {name: Source(name=name.title(), domain=f"{name}.example") for name in ("one", "two")}
        s.add_all(src.values())
        s.flush()
        for name, body in bodies:
            s.add(Article(
                url=f"https://{name}.example/{body}", canonical_url=f"https://{name}.example/{body}",
                source_id=src[name].id, title=body, content=f"{body} body text", hash=_h(body),
                language="en",
            ))
    with session_scope() as s:
        reconcile_source_counters(s)
    if args.role == "one":
        (data_dir() / "calendar_feed_imports.json").write_text(json.dumps({"held": {
            "name": "Held", "events": {_SCOPED_EVENT: {
                "title": "Only in the held item", "date": "2026-07-01",
                "sources": ["feedHeld"], "uids": []}}}}), "utf-8")

    out: dict = {"built": args.role}
    if args.artifact:
        from src.backup.artifact import write_backup_v2

        pw = args.passphrase if args.passphrase != "-" else None
        write_backup_v2(Path(args.artifact), passphrase=pw)
        out["artifact"] = args.artifact
    _emit(out)


def cmd_check_scoped(_args) -> None:
    """Every source's counter beside its live count, and whether the held item's calendar
    event reached the durable ``event_imports`` mirror."""
    from sqlalchemy import func, text

    from src.database.models import Article, Source
    from src.database.session import init_db, session_scope

    init_db()
    with session_scope() as s:
        sources = {
            src.domain: {
                "counter": src.article_count,
                "live": int(s.query(func.count(Article.id)).filter(Article.source_id == src.id).scalar()),
            }
            for src in s.query(Source).order_by(Source.domain)
        }
        mirrored = s.execute(
            text("SELECT COUNT(*) FROM event_imports WHERE fingerprint = :fp"), {"fp": _SCOPED_EVENT}
        ).scalar()
    _emit({"sources": sources, "held_event_mirrored": bool(mirrored)})


def cmd_fts_find(args) -> None:
    from src.backup.sqlite_backup import live_db_path
    from src.database.connect import connect as db_connect
    from src.database.session import init_db

    init_db()
    con = db_connect(live_db_path())
    n = con.execute(
        "SELECT COUNT(*) FROM article_fts WHERE article_fts MATCH ?", (args.token,)
    ).fetchone()[0]
    con.close()
    _emit({"matches": n})


def cmd_verify_custody(_args) -> None:
    from src.custody.log import CustodyLog
    from src.paths import data_dir

    with CustodyLog() as log:
        ok, problems = log.verify()
    imported = []
    db = data_dir() / "custody_log.db"
    from src.database.connect import connect as db_connect

    con = db_connect(db)
    try:
        has = con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='custody_imported_entries'"
        ).fetchone()
        if has:
            imported = [
                {"chain_id": r[0][:16], "entries": r[1], "verified": bool(r[2])}
                for r in con.execute(
                    "SELECT chain_id, COUNT(*), MIN(verified)"
                    " FROM custody_imported_entries GROUP BY chain_id"
                )
            ]
    finally:
        con.close()
    _emit({"local_ok": ok, "local_problems": problems[:3], "imported": imported})


def cmd_make_old(args) -> None:
    from src.database.migrate import upgrade_database_file

    path = Path(args.path)
    upgrade_database_file(path, target=args.rev)
    con = sqlite3.connect(str(path))
    con.execute(
        "INSERT INTO sources (name, domain, rate_limit_ms, enabled, priority,"
        " reliability_score, language, region, source_type) VALUES"
        " ('Old Wire', 'old.example', 2000, 1, 2, 5, 'en', 'global', 'news')"
    )
    sid = con.execute("SELECT id FROM sources WHERE domain='old.example'").fetchone()[0]
    body = "an article that lived in an old-schema corpus"
    con.execute(
        "INSERT INTO articles (url, canonical_url, source_id, title, content, hash)"
        " VALUES ('https://old.example/1', 'https://old.example/1', ?, 'Old story', ?, ?)",
        (sid, body, _h(body)),
    )
    con.commit()
    if args.strip_version:
        con.execute("DROP TABLE alembic_version")
        con.commit()
    if args.alien_version:
        con.execute("UPDATE alembic_version SET version_num = 'feedfacecafe'")
        con.commit()
    con.close()
    _emit({"made": str(path), "rev": args.rev})


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("mode", choices=["A", "B"])
    b.add_argument("--artifact", default=None)
    b.add_argument("--passphrase", default="-")
    b.add_argument("--custody", default="none", choices=["ok", "tampered", "none"])
    b.add_argument("--tag", default=None)
    m = sub.add_parser("merge")
    m.add_argument("artifact")
    m.add_argument("--passphrase", default="-")
    m.add_argument("--commit", action="store_true")
    m.add_argument("--kill-at", default=None)
    m.add_argument("--reindex", action="store_true")
    m.add_argument("--crash-reindex", action="store_true")
    m.add_argument("--working-copy", default=None)
    m.add_argument("--hold", action="store_true")
    m.add_argument("--exclusive", action="store_true")
    m.add_argument("--collector-busy", action="store_true")
    bs = sub.add_parser("build-scoped")
    bs.add_argument("--role", required=True, choices=["live", "one", "two"])
    bs.add_argument("--artifact", default=None)
    bs.add_argument("--passphrase", default="-")
    sub.add_parser("check-scoped")
    sub.add_parser("dump")
    sub.add_parser("settle")
    f = sub.add_parser("fts-find")
    f.add_argument("token")
    sub.add_parser("verify-custody")
    o = sub.add_parser("make-old")
    o.add_argument("path")
    o.add_argument("rev")
    o.add_argument("--strip-version", action="store_true")
    o.add_argument("--alien-version", action="store_true")
    args = p.parse_args()
    try:
        {
            "build": cmd_build,
            "build-scoped": cmd_build_scoped,
            "check-scoped": cmd_check_scoped,
            "merge": cmd_merge,
            "dump": cmd_dump,
            "settle": cmd_settle,
            "fts-find": cmd_fts_find,
            "verify-custody": cmd_verify_custody,
            "make-old": cmd_make_old,
        }[args.cmd](args)
    finally:
        # Only the runs that BUILD a corpus close it. A merge run must end the way a real one can:
        # the tests that hash the live file around it compare it with the settled file the build left.
        if args.cmd in ("build", "build-scoped", "make-old", "settle"):
            _close_engine()
        _wait_for_the_parts_start()


if __name__ == "__main__":
    faulthandler.enable()  # a native crash prints where it was, and the caller shows this process's stderr
    main()
