"""The one place a feed's text is handed to feedparser (rows 1328 and 1339).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

:func:`parse_feed_text` is the only call to ``feedparser.parse`` in the app, and it runs in the feed reader's own process
(``src/ingest/feed_child.py``, row 1341), never in the app's. It gives the parser a plain, bounded
input:

* the text goes in as an in-memory stream (row 1328);
* the part before the first element is rewritten (:func:`feed_bytes`): our own XML declaration, which also states the
  encoding the bytes really have (the fetcher already decoded the body, so the one the feed declared no longer holds),
  then the plain character entities the feed defined. Comments, processing instructions and the rest of a DOCTYPE carry
  nothing a caller reads;
* feedparser's HTML clean-up of descriptions is off. The callers read links, titles and dates. **A caller that ever shows
  an entry's HTML must clean it itself**;
* an author's name longer than :data:`MAX_AUTHOR_CHARS` is kept as it is, and one item keeps at most :data:`MAX_TAGS` tags.
"""

from __future__ import annotations

import io
import re
from typing import Any

import feedparser

_Parser = feedparser.mixin._FeedParserMixin

#: The most of a feed that is parsed. The fetcher's own body cap is 10 MB of decompressed bytes, so a body that came
#: through it is never cut here; this holds for any other caller. Characters, not bytes.
MAX_FEED_CHARS = 10 * 1024 * 1024

#: An author's name longer than this is kept as it is, not split into its parts.
MAX_AUTHOR_CHARS = 320

#: Tags kept per item, and for the feed itself.
MAX_TAGS = 50

#: Entity definitions kept from a feed's DOCTYPE. HTML's own named set, the usual reason a feed defines any, has 253.
MAX_ENTITIES = 1000

#: The longest text an entity may stand for: a character or a short name.
MAX_ENTITY_CHARS = 32

_DECLARATION = '<?xml version="1.0" encoding="utf-8"?>\n'

# What can matter before the first element: a comment, a processing instruction, or the element itself. An instruction ends
# at its first ``>``, so one written without its ``?`` never takes the feed with it.
_MARK = re.compile(r"<(?:(!--)|(\?[^<>]*>)|[A-Za-z_])")

# ``<!ENTITY name "text">``, where the text is one character reference or holds none: no entity may build on another.
# Neither quote nor angle bracket in the value, so a scan never runs past the next declaration.
_ENTITY = re.compile(
    rf"""<!ENTITY\s+(\w{{1,64}})\s+(?:"(&#\w{{1,8}};|[^&"<>]{{0,{MAX_ENTITY_CHARS}}})"|"""
    rf"""'(&#\w{{1,8}};|[^&'"<>]{{0,{MAX_ENTITY_CHARS}}})')\s*>""",
    re.ASCII,
)


def _split_prolog(text: str) -> tuple[str, int]:
    """``(the text before the first element without comments and processing instructions, where that element starts)``.

    ``-1`` when there is no element."""
    kept: list[str] = []
    pos = start = 0
    open_comment = False
    while (m := _MARK.search(text, pos)) is not None:
        if m.group(2):
            end = m.end()
        elif m.group(1):
            close = -1 if open_comment else text.find("-->", m.end())
            if close < 0:  # never closed: read past the mark itself
                open_comment = True
                pos = m.end()
                continue
            end = close + 3
        else:
            kept.append(text[start : m.start()])
            return "".join(kept), m.start()
        kept.append(text[start : m.start()])
        pos = start = end
    return "", -1


def feed_bytes(text: str) -> bytes:
    """``text`` as the UTF-8 document feedparser is given; empty when it holds no element at all."""
    text = text[:MAX_FEED_CHARS]
    prolog, root = _split_prolog(text)
    if root < 0:
        return b""
    entities = ""
    if "<!DOCTYPE" in prolog:
        found = [f'<!ENTITY {name} "{one or two}">\n' for name, one, two in _ENTITY.findall(prolog)[:MAX_ENTITIES]]
        if found:
            entities = "<!DOCTYPE feed [\n" + "".join(found) + "]>\n"
    return (_DECLARATION + entities + text[root:]).encode("utf-8", "replace")


_sync_author_detail = _Parser._sync_author_detail


def _bounded_sync_author_detail(self: Any, key: str = "author") -> None:
    if len(self._get_context().get(key) or "") <= MAX_AUTHOR_CHARS:
        _sync_author_detail(self, key)


_add_tag = _Parser._add_tag


def _bounded_add_tag(self: Any, term: Any, scheme: Any, label: Any) -> None:
    if len(self._get_context().get("tags") or ()) < MAX_TAGS:
        _add_tag(self, term, scheme, label)


# Set on the library's own class because its parser offers no setting for either; both keep the library's behaviour for
# every feed inside the bounds. ``tests/test_feed_text_row1339.py`` fails if a new version stops using them.
_Parser._sync_author_detail = _bounded_sync_author_detail  # type: ignore[method-assign]
_Parser._add_tag = _bounded_add_tag  # type: ignore[method-assign]


def parse_feed_text(text: str) -> Any:
    """feedparser's result for a feed body that was already decoded to text."""
    return feedparser.parse(io.BytesIO(feed_bytes(text)), sanitize_html=False, resolve_relative_uris=False)
