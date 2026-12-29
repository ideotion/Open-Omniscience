"""
Read one page out of a downloaded MULTISTREAM dump — locally, zero network.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The gap this closes (field report #4, elevated): downloaded dumps were files
the app could not open. Wikimedia's ``pages-articles-multistream`` dump is a
CONCATENATION of small bz2 streams (≤100 pages each), and its companion index
lists ``offset:pageid:title`` per page — so finding a page is: scan the index
for the title, ``seek()`` to the stream's byte offset, decompress ONE small
block, parse the ≤100 pages it holds. No database, no network, no rebuild.

Honesty notes carried in every result:
  * the text returned is RAW WIKITEXT (unrendered) from the dump as
    downloaded — a snapshot, not the live article;
  * the index scan is linear (the method states lines scanned); an exact
    title match wins, otherwise a case-insensitive match is used and SAID;
  * legacy single-stream ``pages-articles`` files cannot be random-accessed —
    that is reported honestly with the re-download hint, never guessed at.
"""

from __future__ import annotations

import bz2
import logging
import time
import xml.etree.ElementTree as ET  # noqa: S405 - ET.ParseError type only; parsing is defused
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from defusedxml.common import DefusedXmlException

from src.monitoring.secret_scrub import exception_text, log_failure
from src.utils.log_typed_text import text_said
from src.wiki.dumps import dump_filename, validate_wiki_code

# A downloaded dump arrives over the network: parse it as UNTRUSTED XML, through the
# app's one limited reader over defusedxml.
from src.xml_read import safe_iterparse

_LOG = logging.getLogger(__name__)

_READ_CHUNK = 1024 * 256
#: What one block may unpack to. A block is at most 100 pages, and MediaWiki keeps a page's text under 2 MiB (a little more once written as
#: XML), so 100 pages at that size side by side would be the first real block refused.
_MAX_BLOCK_BYTES = 256 * 1024 * 1024
#: And how many elements it may hold. A page has about twenty.
_MAX_BLOCK_ELEMENTS = 100_000
#: Characters of one index line read at once. A line is an offset, a page id and a title of at most 255 bytes.
_INDEX_LINE = 4096


def dump_paths(wiki: str, base_dir: Path | None = None) -> dict:
    """Where the multistream pair (and the legacy file) would live for ``wiki``."""
    # Validate first so an unsafe edition code can never reach a filesystem path
    # (path-traversal defense in depth; dump_filename re-checks).
    wiki = validate_wiki_code(wiki)
    if base_dir is None:
        from src.paths import data_dir

        base_dir = data_dir() / "wiki_dumps"
    base_dir = Path(base_dir)
    return {
        "data": base_dir / dump_filename(wiki, "pages-articles-multistream"),
        "index": base_dir / dump_filename(wiki, "pages-articles-multistream-index"),
        "legacy": base_dir / dump_filename(wiki, "pages-articles"),
    }


def _index_lines(index_path: Path) -> Iterator[str]:
    """The lines of a multistream index. One longer than :data:`_INDEX_LINE` comes in pieces, never whole."""
    with bz2.open(index_path, "rt", encoding="utf-8", errors="replace") as fh:
        while line := fh.readline(_INDEX_LINE):
            yield line


def _scan_index(index_path: Path, title: str) -> tuple[dict | None, int]:
    """Find ``title`` in the multistream index. Returns (hit, lines_scanned).

    One linear pass; an exact match returns immediately, the first
    case-insensitive match is remembered as a fallback (and labelled).
    """
    want = title.strip()
    want_cf = want.casefold()
    fallback: dict | None = None
    scanned = 0
    for line in _index_lines(index_path):
        scanned += 1
        parts = line.rstrip("\n").split(":", 2)
        if len(parts) != 3:
            continue
        offset_s, pageid_s, page_title = parts
        if page_title == want:
            return ({"offset": int(offset_s), "pageid": int(pageid_s),
                     "title": page_title, "match": "exact"}, scanned)
        if fallback is None and page_title.casefold() == want_cf:
            fallback = {"offset": int(offset_s), "pageid": int(pageid_s),
                        "title": page_title, "match": "case-insensitive"}
    return fallback, scanned


class _BlockStream:
    """ONE bz2 stream of the dump, starting at ``offset`` (≤100 bare page elements), unpacked as it is read and given a root element."""

    def __init__(self, dump: IO[bytes], offset: int) -> None:
        dump.seek(offset)
        self._dump, self._unpacker = dump, bz2.BZ2Decompressor()
        self._ready, self._ended = b"<root>", False

    def read(self, size: int, /) -> bytes:
        while not self._ready and not self._ended:
            packed = self._dump.read(_READ_CHUNK) if self._unpacker.needs_input else b""
            if self._unpacker.needs_input and not packed:
                self._ready, self._ended = b"</root>", True
                break
            self._ready = self._unpacker.decompress(packed, max_length=_READ_CHUNK)
            if self._unpacker.eof:
                self._ready, self._ended = self._ready + b"</root>", True
        piece, self._ready = self._ready[:size], self._ready[size:]
        return piece


def _block_pages(data_path: Path, offset: int) -> Iterator[Any]:
    """Every ``<page>`` element of the block at ``offset``, one held at a time: use it before asking for the next.

    Raises ``ValueError`` past a limit of :mod:`src.xml_read`, or past :data:`_MAX_BLOCK_BYTES` or :data:`_MAX_BLOCK_ELEMENTS`."""
    with open(data_path, "rb") as fh:
        block = _BlockStream(fh, offset)
        for event, el in safe_iterparse(block, record_level=1, max_bytes=_MAX_BLOCK_BYTES, max_elements=_MAX_BLOCK_ELEMENTS):
            if event == "end" and el.tag == "page":
                yield el


def _extract_page(data_path: Path, offset: int, pageid: int) -> dict | None:
    """Pull one ``<page>`` out of the block at ``offset``."""
    for page in _block_pages(data_path, offset):
        pid = page.findtext("id")
        if pid is None or int(pid) != pageid:
            continue
        rev = page.find("revision")
        return {
            "title": page.findtext("title") or "",
            "pageid": pageid,
            "ns": page.findtext("ns"),
            "revid": rev.findtext("id") if rev is not None else None,
            "rev_timestamp": rev.findtext("timestamp") if rev is not None else None,
            "wikitext": (rev.findtext("text") if rev is not None else None) or "",
        }
    return None


def _iter_block_pages(data_path: Path, offset: int, ns_filter: set[str] | None):
    """Yield EVERY ``<page>`` (namespace-filtered) from the block at ``offset``."""
    for page in _block_pages(data_path, offset):
        ns = page.findtext("ns")
        if ns_filter is not None and (ns or "0") not in ns_filter:
            continue
        pid = page.findtext("id")
        rev = page.find("revision")
        yield {
            "title": page.findtext("title") or "",
            "pageid": int(pid) if pid and pid.isdigit() else None,
            "ns": ns,
            "wikitext": (rev.findtext("text") if rev is not None else None) or "",
        }


def iter_pages(
    wiki: str,
    *,
    base_dir: Path | None = None,
    namespaces: tuple[int, ...] | None = (0,),
    limit: int | None = None,
):
    """Stream every page (raw wikitext) out of a downloaded multistream dump.

    ONE linear pass: the index groups pages into ≤100-page bz2 blocks (one per byte
    ``offset``), so we visit each DISTINCT offset once, ``seek()`` + decompress its
    block once, and yield all pages it holds — turning a per-title read (which rescans
    the whole index) into a single O(N) sweep suitable for building a search index.

    ``namespaces`` filters by the page ``<ns>`` (default ``(0,)`` = articles only;
    ``None`` = every namespace). ``limit`` caps the number of pages yielded. A block
    that fails to read/parse is skipped with a warning, never aborting the sweep.
    Yields ``{title, pageid, ns, wikitext}``; yields nothing if the dump is absent.
    """
    wiki = validate_wiki_code(wiki)
    paths = dump_paths(wiki, base_dir)
    if not (paths["data"].exists() and paths["index"].exists()):
        return
    ns_filter = None if namespaces is None else {str(int(n)) for n in namespaces}

    # Collect the DISTINCT block offsets in first-seen order. The index is one line
    # per page (``offset:pageid:title``); many pages share an offset (a block). A
    # set of offsets is small even for the largest edition (~pages/100 entries).
    offsets: list[int] = []
    seen: set[int] = set()
    for line in _index_lines(paths["index"]):
        parts = line.rstrip("\n").split(":", 2)
        if len(parts) != 3:
            continue
        try:
            off = int(parts[0])
        except ValueError:
            continue
        if off not in seen:
            seen.add(off)
            offsets.append(off)

    yielded = 0
    for off in offsets:
        try:
            for page in _iter_block_pages(paths["data"], off, ns_filter):
                yield page
                yielded += 1
                if limit is not None and yielded >= limit:
                    return
        except (OSError, ValueError, ET.ParseError, DefusedXmlException) as exc:
            log_failure(_LOG, f"dump block read failed for {wiki} at offset {off}", exc, level=logging.WARNING)
            continue


def find_page(wiki: str, title: str, *, base_dir: Path | None = None) -> dict:
    """Look ``title`` up in the downloaded multistream dump for ``wiki``.

    Always returns a dict; ``found`` plus an honest ``reason``/``note`` tell
    the caller exactly what happened — including the legacy-file case where
    reading is impossible without a re-download.
    """
    paths = dump_paths(wiki, base_dir)
    have_data, have_index = paths["data"].exists(), paths["index"].exists()
    if not (have_data and have_index):
        reason = "no-multistream-dump" if not have_data else "no-index"
        return {
            "found": False,
            "reason": reason,
            "legacy_file_present": paths["legacy"].exists(),
            "wiki": wiki.lower(),
        }

    t0 = time.monotonic()
    hit, scanned = _scan_index(paths["index"], title)
    if hit is None:
        return {
            "found": False, "reason": "title-not-in-index", "wiki": wiki.lower(),
            "index_lines_scanned": scanned,
            "scan_seconds": round(time.monotonic() - t0, 3),
        }
    try:
        page = _extract_page(paths["data"], hit["offset"], hit["pageid"])
    except (OSError, ValueError, ET.ParseError, DefusedXmlException) as exc:
        log_failure(_LOG, f"dump block read failed for a page of {wiki} (title {text_said(title)})", exc, level=logging.WARNING, quotes_input=True)
        return {"found": False, "reason": "block-unreadable", "error": exception_text(exc, typed=False),
                "wiki": wiki.lower()}
    if page is None:
        return {"found": False, "reason": "page-missing-from-block",
                "wiki": wiki.lower()}
    page.update({
        "found": True,
        "wiki": wiki.lower(),
        "match": hit["match"],
        "index_lines_scanned": scanned,
        "scan_seconds": round(time.monotonic() - t0, 3),
        "method": (
            "multistream index scanned linearly for the title, then one bz2 "
            "stream decompressed at its byte offset — local files only, no network"
        ),
        "note": (
            "raw wikitext (unrendered) from your downloaded dump — a snapshot "
            "as of the dump date, not the live article"
        ),
    })
    return page


def search_titles(
    wiki: str,
    query: str,
    *,
    limit: int = 20,
    scan_cap: int = 4_000_000,
    base_dir: Path | None = None,
) -> dict:
    """Substring TITLE search over a downloaded edition's multistream index.

    HONEST SCOPE: this searches TITLES only. The index lists every page's
    ``offset:pageid:title`` so a title scan is cheap and bounded; full-text over
    page BODIES would mean decompressing every bz2 block (the whole dump) per query,
    which is out of scope here — stated in ``note``. Each hit carries enough to read
    the page via ``find_page`` (the local dump reader). Always returns a dict; the
    linear scan is capped at ``scan_cap`` lines (``scanned``/``capped`` reported)."""
    wiki = validate_wiki_code(wiki)
    paths = dump_paths(wiki, base_dir)
    if not paths["index"].exists():
        return {
            "wiki": wiki.lower(), "query": query, "items": [], "scanned": 0,
            "reason": "no-index", "legacy_file_present": paths["legacy"].exists(),
        }
    want = query.strip().casefold()
    items: list[dict] = []
    scanned = 0
    capped = False
    t0 = time.monotonic()
    if want:
        for line in _index_lines(paths["index"]):
            scanned += 1
            if scanned > scan_cap:
                capped = True
                break
            parts = line.rstrip("\n").split(":", 2)
            if len(parts) != 3:
                continue
            title = parts[2]
            if want in title.casefold():
                items.append({"title": title, "pageid": int(parts[1]), "wiki": wiki.lower()})
                if len(items) >= max(1, limit):
                    break
    return {
        "wiki": wiki.lower(),
        "query": query,
        "items": items,
        "scanned": scanned,
        "capped": capped,
        "scan_seconds": round(time.monotonic() - t0, 3),
        "method": (
            "multistream index scanned linearly for titles containing the query — "
            "local files only, no network"
        ),
        "note": (
            "TITLE matches in your downloaded dump (a snapshot as of the dump date); "
            "page bodies are not full-text-searched — open a title to read its wikitext"
        ),
    }


def readable_wikis(base_dir: Path | None = None) -> list[str]:
    """Editions whose multistream data+index pair is fully present on disk."""
    if base_dir is None:
        from src.paths import data_dir

        base_dir = data_dir() / "wiki_dumps"
    base_dir = Path(base_dir)
    out = []
    for f in sorted(base_dir.glob("*wiki-latest-pages-articles-multistream.xml.bz2")):
        wiki = f.name.split("wiki-latest-", 1)[0]
        if (base_dir / dump_filename(wiki, "pages-articles-multistream-index")).exists():
            out.append(wiki)
    return out
