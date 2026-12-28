"""
World-law documents enter THE corpus — same aggregation as any other article.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The versioned-sources ruling (2026-07-10, made concrete for the law vertical):
"a versioned source is an Article + a linked revision/audit trail." A tracked
legal document is therefore an ARTICLE like any other — it joins full-text
search, the keyword aggregator and the When×Where×Who anchoring — with ONE
structural difference: it has versions. The text ingested here is always the
NEWEST text the tracker holds (``latest_text``, falling back to the baseline
when no change has landed yet); re-syncing after a change re-indexes
idempotently, so the analytics always describe the version the user is shown.
Its linked :class:`LawRevision` audit trail is the version layer, exactly as
:class:`WikiRevision` is for a wiki page.

This mirrors ``src/wiki/corpus.py`` deliberately (the same one-``index_article``
hook, the same idempotent-on-content-hash upsert) so laws flow through the
single indexing chokepoint like any scraped or wiki article.

Honesty notes:
  * the corpus row's content is the document's normalised VISIBLE text (the same
    ``page_text`` / PDF extraction the tracker stores) — a research mirror, never
    the authoritative gazette (``official_url`` links back);
  * provenance: each JURISDICTION gets ONE catalog source ("Law (UK)", a
    synthetic ``law.uk.local`` domain, ``source_type="legal"``) so law-derived
    rows are a filterable provenance class forever — like the per-edition wiki
    sources, and following the app's ``*.local`` non-web-provenance convention
    (cf. ``mailbox.import.local``) so it never collides with a scraped source;
  * language is set from the document's OWN catalog-asserted ``language`` when
    stated (S4b, the Cambodia fix — a French-language Cambodian code needs the
    French stoplist) — NEVER guessed from the jurisdiction alone (uk/us are
    English, eu is multilingual, many jurisdictions are ambiguous). A document
    the catalog states no language for stays honestly NULL; the deduced-language
    pass still fills ``detected_language`` at index time as the fallback.
"""

from __future__ import annotations

import hashlib
import logging

from sqlalchemy import or_
from sqlalchemy.orm import Session, defer, object_session

from src.database.models import Article, LawDocument, LawFormatChange, LawRevision, Source
from src.database.source_lookup import source_for_domain
from src.database.write import is_integrity_error
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)


def _law_domain(jurisdiction: str) -> str:
    """A stable, synthetic per-jurisdiction domain (never a real web host)."""
    j = (jurisdiction or "xx").strip().lower() or "xx"
    return f"law.{j}.local"


def law_canonical_url(doc: LawDocument) -> str:
    """The key of a law's one library copy: its official address, or the address the app reads when two tracked laws state the
    same official one.

    Row 1373: "official" is often a portal's front page or a collection's (France's rows state ``https://www.legifrance.gouv.fr``),
    so a second law added the same way took over the first one's article, title and text. The outbound link stays the official one."""
    official = (doc.official_url or "").strip()
    if not official or official == doc.url:
        return doc.url
    session = object_session(doc)
    if session is None:
        return official
    shared = (
        session.query(LawDocument.id)
        .filter(or_(LawDocument.official_url == doc.official_url, LawDocument.url == official), LawDocument.url != doc.url)
        .first()
    )
    return doc.url if shared is not None else official


def _own_hashes(session: Session, doc: LawDocument) -> set[str]:
    """The hashes of every text this law was ever read with: how an article is known to be this law's."""
    seen = {h for (h,) in session.query(LawRevision.content_hash).filter(LawRevision.document_id == doc.id)}
    for pair in session.query(LawFormatChange.from_hash, LawFormatChange.to_hash).filter(LawFormatChange.document_id == doc.id):
        seen.update(pair)
    return {h for h in seen | {doc.baseline_hash, doc.last_hash} if h}


def _article_at(session: Session, url: str) -> tuple[Article, bool] | None:
    """The article at this address, and whether it is filed under a law source."""
    found = session.query(Article, Source.domain).outerjoin(Source, Source.id == Article.source_id).filter(Article.canonical_url == url).first()
    if found is None:
        return None
    domain = found[1] or ""
    return found[0], domain.startswith("law.") and domain.endswith(".local")


def law_article_key(session: Session, doc: LawDocument) -> str:
    """Where this law's library copy is kept: :func:`law_canonical_url`, except that a copy already at the address the app reads stays
    there, and an ordinary article saved at the official address (a page the collector or the reader kept) is never written over."""
    key = law_canonical_url(doc)
    if key == doc.url:
        return key
    here = _article_at(session, doc.url)
    if here is not None and here[1]:
        return doc.url
    official = _article_at(session, key)
    if official is not None and not official[1] and official[0].hash not in _own_hashes(session, doc):
        return doc.url
    return key


def _earlier_keys(session: Session, doc: LawDocument) -> list[str]:
    """Where this law's copy may still lie when its key has moved: its official address, and the addresses it was read at before."""
    moved = session.query(LawFormatChange.from_url, LawFormatChange.to_url).filter(LawFormatChange.document_id == doc.id)
    return [u for u in ((doc.official_url or "").strip(), *(u for pair in moved for u in pair)) if u]


def library_copy_is_behind(session: Session, doc: LawDocument) -> bool:
    """Is the law's article missing, older than the text held, not indexed since its text changed, or filed under a web source? Reads no text. Not when the same text is
    another article's already: the library keeps one copy of a text (see :func:`upsert_law_corpus_article`)."""
    at_key = _article_at(session, law_article_key(session, doc))
    if at_key is not None and at_key[0].hash == doc.last_hash:
        return not at_key[1] or at_key[0].keyword_indexed_at is None
    same = session.query(Article.canonical_url).filter(Article.hash == doc.last_hash).first()
    return same is None or same[0] in _earlier_keys(session, doc)


def _library_copy(session: Session, doc: LawDocument, url: str) -> Article | None:
    """This law's own article, under its key; or, where the key moved (off a shared official address, or with the address the app
    reads), the article left at an earlier one if it holds this law's text, which then takes the new key. Nothing is indexed again for that: its words are the same."""
    found = _article_at(session, url)
    if found is not None and found[1] and url == doc.url and found[0].hash not in _own_hashes(session, doc):
        # The address this law is read at was another law's official one, and that law's article sits here: it moves to its own.
        others = session.query(LawDocument).options(defer(LawDocument.baseline_text), defer(LawDocument.latest_text))
        for other in others.filter(LawDocument.official_url == url, LawDocument.url != url):
            if found[0].hash in _own_hashes(session, other) and _article_at(session, other.url) is None:
                found[0].url = found[0].canonical_url = other.url
                session.commit()
                return None
    if found is not None:
        return found[0]
    for earlier in _earlier_keys(session, doc):
        left = _article_at(session, earlier) if earlier != url else None
        if left is not None and left[1] and left[0].hash in _own_hashes(session, doc):
            left[0].url = left[0].canonical_url = url
            session.commit()
            return left[0]
    return None


def ensure_law_source(session: Session, jurisdiction: str) -> Source:
    """ONE catalog source per jurisdiction — law-derived rows stay filterable.

    Synthetic ``law.<jurisdiction>.local`` domain (the app's established
    non-web-provenance convention, cf. ``mailbox.import.local``) so it can never
    collide with a scraped source, and the law channel stays a distinct,
    filterable provenance class (``source_type="legal"``, matching the seeded
    legal catalog sources).
    """
    j = (jurisdiction or "xx").strip().lower() or "xx"
    domain = _law_domain(j)
    src = source_for_domain(session, domain)
    if src is None:
        src = Source(
            name=f"Law ({j.upper()})",
            domain=domain,
            rss_url=None,
            source_type="legal",
            tags="law",  # channel-implied (provenance.CLASS_IMPLIED_TAGS); boot heal covers older rows
        )
        session.add(src)
        session.flush()
    return src


def _law_text(doc: LawDocument) -> str | None:
    """The newest visible text we hold for this document (honest fallback)."""
    return doc.latest_text or doc.baseline_text


def _index_corpus_article(session: Session, art: Article, extractor) -> dict:
    """Index one law article through THE hook (commits, with whatever the caller left pending)."""
    if extractor is None:
        from src.analytics.extract import BaselineExtractor

        extractor = BaselineExtractor()
    from src.analytics.law_slice import forget_window_counts
    from src.analytics.store import index_article

    try:
        return index_article(session, art, extractor=extractor)
    finally:
        forget_window_counts()


def reindex_healed_article(session: Session, art: Article, extractor=None, *, bump: bool = True) -> dict:
    """Re-index a law article whose stamped fields were just healed, then tell the disposable rollup (0.5.1 item 39).

    A language or publication date is STAMPED onto the article's mentions when it is indexed, so a heal that stopped at the
    article's column left every mention carrying the old value. ``index_article`` rewrites changed mention rows in place under their
    old ids (a heal MOVES them to another day), which the columnar rollup's id-watermark merge cannot see (``corpus_epoch``): the
    epoch is bumped after the re-index has committed, so a rebuild that starts before it cannot read the old stamps and then be
    trusted. ``bump=False`` leaves it to a caller that heals many articles and bumps once (best-effort by its own contract)."""
    tally = _index_corpus_article(session, art, extractor)
    if bump:
        from src.analytics.corpus_epoch import bump_corpus_epoch

        bump_corpus_epoch(session, reason="law_corpus_heal")
    return tally


def upsert_law_corpus_article(
    session: Session, *, doc: LawDocument, extractor=None
) -> dict:
    """Upsert ONE law document's newest text as a corpus Article and index it.

    Keyed on :func:`law_article_key`; idempotent on the content hash
    (unchanged text is skipped — no duplicate Article, no re-index). Routes
    through the SINGLE ``index_article`` hook so laws get keywords +
    When×Where×Who exactly like any scraped article.
    """
    text = _law_text(doc)
    if not text:
        return {"document_id": doc.id, "status": "skipped-no-text"}
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    url = law_article_key(session, doc)

    art = _library_copy(session, doc, url)
    created = False
    if art is None:
        src = ensure_law_source(session, doc.jurisdiction)
        art = Article(
            url=url,
            canonical_url=url,
            source_id=src.id,
            title=doc.title,
            content=text,
            language=doc.language,  # the catalog's OWN asserted language — never a guess
            hash=content_hash,
            # published_at is DELIBERATELY unset. It used to be doc.last_checked_at,
            # which is when WE last polled the page -- so the reader showed
            # "Published 2026-07-31" for the Data Protection Act 2018 (maintainer field
            # report 2026-08-07). A tracking date is not a publication date, and
            # LawDocument holds no enactment date to put here instead. An honest gap,
            # never a plausible-looking wrong answer; downstream already falls back to
            # created_at where it needs a date at all.
        )
        session.add(art)
        created = True
    elif art.hash == content_hash:
        # S4b: heal an existing, unchanged-content article whose language was never
        # set (or predates the catalog stating one) — a legitimate correction, never
        # touched when the catalog states no language for this document.
        healed = False
        if doc.language and art.language != doc.language:
            art.language = doc.language
            healed = True
        law_source = ensure_law_source(session, doc.jurisdiction).id
        if art.source_id != law_source:
            art.source_id = law_source  # a saved page an earlier version filled with the law and left under its web source
            healed = True
        if art.published_at is not None:
            art.published_at = None  # clear a poll date previously stored as a pub date
            healed = True
        if not healed:
            if art.keyword_indexed_at is None:  # its words are still the older text's: the indexing failed, or the app was closed
                _index_corpus_article(session, art, extractor)
            return {"document_id": doc.id, "status": "unchanged", "article_id": art.id}
        # Both healed fields are STAMPED onto the article's mentions when it is indexed
        # (observed_on from `published_at or created_at`, the mention language from the
        # article's), so a heal that stopped at the column left every mention carrying the
        # poll date this branch exists to remove, and the article in one period by its
        # clock and in another by its mentions (0.5.1 item 39). The re-index and the heal
        # commit TOGETHER: committing the column first would make a failed re-index
        # unrepeatable, because the next call finds nothing left to heal. The status
        # stays "unchanged" (the text did); `healed` says the stamps were redone.
        tally = reindex_healed_article(session, art, extractor)
        return {
            "document_id": doc.id,
            "status": "unchanged",
            "article_id": art.id,
            "healed": True,
            "mentions": tally.get("mentions", 0),
        }
    else:
        art.content = text
        art.hash = content_hash
        art.keyword_indexed_at = None  # until the re-index below has run, so one that fails is seen and done again
        art.title = doc.title
        # A page the collector had saved at this address holds the law's text from now on, so it is a law text everywhere a
        # law text is told apart by its source (R1179 (4)); the re-index below rewrites the source its words carry.
        art.source_id = ensure_law_source(session, doc.jurisdiction).id
        if doc.language and art.language != doc.language:
            art.language = doc.language
        art.published_at = None  # see the create branch: a poll date is not a pub date
    try:
        session.commit()
    except Exception as exc:  # noqa: BLE001 - is_integrity_error is the precise discriminator
        # Audit finding 2026-07-17: `except IntegrityError` (sqlalchemy.exc) never
        # matched on the encrypted (sqlcipher3) store, whose driver raises its OWN
        # unwrapped exception class -- the same cross-driver divergence already
        # fixed for is_locked_error/classify_restore_error/src/law/track.py.
        if not is_integrity_error(exc):
            raise
        # Article.hash is GLOBALLY unique, so identical text already in the corpus
        # (model legislation copied across jurisdictions, or a law whose text matches
        # a wiki page) collides. Dedup honestly — never store the same text twice, and
        # never let the collision raise (it would be swallowed as a silent log-only
        # failure by the caller). Fold onto the existing same-content Article.
        session.rollback()
        existing = session.query(Article).filter(Article.hash == content_hash).first()
        return {
            "document_id": doc.id,
            "status": "duplicate-content",
            "article_id": existing.id if existing else None,
        }

    tally = _index_corpus_article(session, art, extractor)
    return {
        "document_id": doc.id,
        "status": "created" if created else "updated",
        "article_id": art.id,
        "mentions": tally.get("mentions", 0),
    }


def sync_law_to_corpus(session: Session, doc: LawDocument, *, extractor=None) -> dict:
    """Upsert the document's newest text as one corpus article and (re-)index it.

    The tracker's entry point (called after a baseline / change / revert),
    mirroring ``sync_page_to_corpus``. A skip is honest (no text yet); a failure
    must never block tracking (the caller wraps this — the text + revision are
    already committed before ingest runs).
    """
    if doc.id is None:
        return {"document_id": None, "status": "skipped-unsaved"}
    return upsert_law_corpus_article(session, doc=doc, extractor=extractor)


def sync_watched_laws(session: Session, *, extractor=None, limit: int = 500) -> dict:
    """Sync every watched law document that has text — the backfill for existing
    documents (new changes sync automatically from the tracker)."""
    docs = (
        session.query(LawDocument)
        .filter(LawDocument.watched.is_(True))
        .limit(limit)
        .all()
    )
    out = {"documents": 0, "created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    for doc in docs:
        try:
            res = sync_law_to_corpus(session, doc, extractor=extractor)
        except Exception as exc:  # noqa: BLE001 - one bad document must not abort the batch
            session.rollback()
            log_failure(_LOG, f"law corpus sync failed for doc {doc.id}", exc, level=logging.WARNING)
            out["skipped"] += 1
            continue
        out["documents"] += 1
        st = res.get("status", "")
        if st in ("created", "updated", "unchanged"):
            out[st] += 1
        else:
            out["skipped"] += 1
    return out
