"""The publishers whose own list of laws this app can read, and the readers of those lists (row 1367).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A collection needs two readers met by the publisher's GENUINE files: one for the list, one for a law (R1179 (1)). Germany has both
(``tests/fixtures/law/PROVENANCE.md`` says where each file came from, and that none was read from the live site). No other country
is listed until it has them.

Pure: this module reads bytes it is given and opens nothing.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

_BLANK = "\u115f\u1160\u2800\u3164\uffa0"


def _plain(text: str) -> str:
    """One line of text, at most 512 characters, without the control and direction characters a file could hide in a title. Empty when
    nothing in it shows (:data:`_BLANK` are letters that draw nothing)."""
    line = " ".join(text.split())[:2048]
    line = "".join(c for c in line if unicodedata.category(c) not in ("Cc", "Cf") and c not in _BLANK)[:512].strip()
    return line if any(c.isalnum() for c in line) else ""


class ListRefusal(ValueError):
    """The bytes are not the list this reader knows. The message says why, in plain words."""


@dataclass(frozen=True)
class ListedLaw:
    key: str
    title: str
    url: str
    kind: str


@dataclass(frozen=True)
class ParsedList:
    laws: tuple[ListedLaw, ...]
    #: Entries the list holds that carry no title or an address outside the publisher's own shape: counted, never followed.
    unreadable: int


@dataclass(frozen=True)
class Collection:
    key: str
    jurisdiction: str
    country: str
    language: str
    publisher: str
    host: str
    list_url: str
    #: The adapter (``src/law/adapters``) every law of it must be read by.
    act_format: str
    parse: Callable[[bytes], ParsedList]
    #: The publisher's own page for one law, from its key: what an outbound link opens.
    page_url: Callable[[str], str]
    #: The publisher's web page that carries one whole law, matched on the path: a law tracked there by hand is held, and is never
    #: given a second copy. A page of one section, or a table of contents, is not the law.
    whole_page: re.Pattern[str]
    #: The address of the publisher's data file of one law, from its key: the one a collection reads.
    law_url: Callable[[str], str]


#: How a German title says what it is: the FIRST of these words decides ("Verordnung zur Durchführung des ...gesetzes" is a
#: regulation). The list itself states no kind. Measured on the 6,155 titles of 2026-12: 14 carry none of these words.
_DE_KIND_RE = re.compile(
    # \b first: without it a title of one very long word costs the square of its length, and the whole app waits
    r"\b(?:(?P<regulation>\w*verordnung\w*|\w*anordnung\w*|\w*bekanntmachung\w*|\w*satzung\b|\w*richtlinien?\b|\w*erla(?:ß|ss)\b"
    r"|\w*entscheidung\w*|\w*beschlu(?:ß|ss)\b|\w*vorschrift\w*|\w*formel\w*"
    # an "-ordnung" is an act (Zivilprozessordnung, Insolvenzordnung) except for these, issued under one
    r"|\w*(?:wahl|approbations|gebühren|prüfungs|ausbildungs|geschäfts|haus|betriebs|signal|kosten|straßen-|verkehrs-|zulassungs-"
    r"|untersuchungs|lotsen|geheimschutz)ordnung\w*)"
    r"|(?P<act>\w*gesetz(?:e|es|buch|buches|bücher)?\b|\w*ordnung\b)"
    r"|(?P<treaty>\w*abkommen\w*|\w*vertrag\w*|\w*übereinkommen\w*|\w*vereinbarung\w*|\w*protokoll\w*|\w*konvention\w*))",
    re.IGNORECASE,
)

#: One act's archive on gesetze-im-internet.de: ``/<folder>/xml.zip``.
_GII_PATH_RE = re.compile(r"/([A-Za-z0-9_][A-Za-z0-9_.\-]{0,150})/xml\.zip")
_GII_HOST = "www.gesetze-im-internet.de"
#: More tags and attributes than any list of laws has (the German one names 6,155 laws with about 37,000 tags): each is an object in memory.
MAX_LIST_TAGS = 500_000


def german_kind(title: str) -> str:
    m = _DE_KIND_RE.search(title or "")
    return str(m.lastgroup) if m and m.lastgroup else "other"


def parse_gii_toc(data: bytes) -> ParsedList:
    """gesetze-im-internet.de's ``/gii-toc.xml``: ``<items><item><title>…</title><link>…/xml.zip</link></item>…``.

    Untrusted: parsed by ``defusedxml`` (no entity, no outside file), and an address is kept only when it is on the publisher's own
    host in the shape of an act's archive, so a changed list can never point a fetch elsewhere. The list writes ``http://``; the
    address kept is the same one over ``https://``.
    """
    from xml.etree.ElementTree import ParseError  # noqa: S405 - the exception only; parsing goes through defusedxml

    from defusedxml.common import DefusedXmlException

    from src.law.xml_read import safe_xml_root

    if data.count(b"<") + data.count(b"=") > MAX_LIST_TAGS:
        raise ListRefusal("the publisher's list has too many tags to be a list of laws")
    try:
        root = safe_xml_root(data)
    except (ParseError, DefusedXmlException, ValueError, LookupError):  # LookupError: an encoding nobody knows
        raise ListRefusal("the publisher's list could not be read as XML") from None
    if root.tag != "items":
        raise ListRefusal("the address did not answer with the publisher's list of laws")
    laws: dict[str, ListedLaw] = {}
    unreadable = 0
    for item in root:
        title = _plain(item.findtext("title") or "")
        try:
            parts = urlsplit((item.findtext("link") or "").strip())
        except ValueError:  # an address that is none, such as an unclosed bracket
            unreadable += 1
            continue
        m = _GII_PATH_RE.fullmatch(parts.path) if parts.scheme in ("http", "https") and parts.netloc == _GII_HOST else None
        if item.tag != "item" or not title or m is None or parts.query:
            unreadable += 1
            continue
        key = m.group(1)
        laws.setdefault(key, ListedLaw(key, title, f"https://{_GII_HOST}/{key}/xml.zip", german_kind(title)))
    if not laws:
        raise ListRefusal("the publisher's list names no law this app can read")
    return ParsedList(tuple(laws.values()), unreadable)


COLLECTIONS: dict[str, Collection] = {
    "de-gii": Collection(
        key="de-gii", jurisdiction="de", country="de", language="de", publisher="Gesetze im Internet", host=_GII_HOST,
        list_url=f"https://{_GII_HOST}/gii-toc.xml", act_format="gii", parse=parse_gii_toc,
        page_url=lambda key: f"https://{_GII_HOST}/{key}/", whole_page=re.compile(r"/[^/]+/BJNR\d+\.html"),
        law_url=lambda key: f"https://{_GII_HOST}/{key}/xml.zip",
    ),
}
