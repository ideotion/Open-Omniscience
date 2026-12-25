"""When ``articles.hash`` may be believed, and what a row is stored under when it may not (row 1313, R1149, R1151).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``articles.hash`` is UNIQUE and is read as "this text is already held". A backup's value used to be believed unchecked, so a
row holding one text under another text's hash kept the other text out of the library. A hash is GOOD only when it equals its
own row's text under one of the formulas this app has ever written it with (:data:`HASH_KINDS`). A row whose hash is not good
is kept under a NEUTRAL KEY (:func:`neutral_key`): it blocks no real text, and its form says it is not a hash of the text.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable
from typing import Any, NamedTuple
from urllib.parse import quote

from src.utils.url_utils import generate_content_hash

#: Every formula the article writers use or have used (read in v0.2.0, v0.3.0, v0.4.0, v0.5.0 and main; hazards since v0.3.0).
#: ``normalised``: the scraper and e-mail; ``raw``: law, Wikipedia, statistics, PDF, IPCC; ``url+content``: hazards.
HASH_KINDS: dict[str, Callable[[str, str], str]] = {
    "normalised": lambda url, content: generate_content_hash(content),
    "raw": lambda url, content: hashlib.sha256(content.encode()).hexdigest(),
    "url+content": lambda url, content: hashlib.sha256(f"{url}\n{content}".encode()).hexdigest(),
}

#: The start of a neutral key. The colon keeps it out of the digests: no SHA-256 written in hex holds one. The whole key is 62
#: characters, within the column's 64 and never 64, the length by which a digest is recognised elsewhere.
UNMATCHED_PREFIX = "unmatched:"
_KEY_HEX = 52
#: How many further keys are tried when a text's first one is taken. Each is made from the row's own claim, so two are needed only
#: when two rows hold the same text AND the same claim, or when a crafted row sits on another row's key.
_KEY_TRIES = 15
_KEY_FORM = re.compile(r"unmatched:[0-9a-f]{52}\Z")

#: The start of ``content_multihash`` on a row with a neutral key: the value the row arrived with, escaped and capped.
CLAIMED_PREFIX = "claimed:"
CLAIMED_MAX = 64

#: Said beside a neutral key in files this app writes (the interface has its own translated sentence).
UNMATCHED_NOTE = (
    "this value is not a hash of the article's text: the row's recorded hash did not match its own text under any formula "
    "this app has used, could not be checked against it, or is also that of a hazard event, so it is kept under a neutral key"
)
MISMATCH_NOTE = "this value is not a hash of the article's text under any formula this app has used"
TWO_TEXTS_NOTE = ("this value is not vouched for: the article holds two different texts, one that search and exports read and one that "
                  "the app shows, or a second copy too large to check")
UNREADABLE_NOTE = ("this value could not be checked: the article's compressed text cannot be read on this "
                   "computer, or is too large to check")
#: In a list or a many-row file, for a row with a compressed copy: no released version writes one, and a crafted few kilobytes unpack to many
#: megabytes, so a list that unpacked its rows could be made to take minutes.
COPY_NOTE = ("this value was not checked here: the article also holds a compressed copy of its text, which this list or file does not show; "
             "the article's own page and a signed evidence file check it")


def _bytes(value: Any) -> bytes:
    if value is None:
        return b""
    return bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else str(value).encode("utf-8", "surrogatepass")


#: A longer text is never collapsed for the check: it is then judged by its raw digests only, and a compressed copy that says it
#: is longer is not unpacked (no article is near this size, and a decoded text can take four times its bytes).
_MAX_NORMALISED = 64 * 1024 * 1024
#: A copy that says it unpacks to more than this many times its own size (and past 64 KB) is not unpacked either: no article's text
#: packs so well, and a backup of a few megabytes could otherwise make an import unpack gigabytes. The work stays in proportion.
_MAX_RATIO = 100
_SLICE = 1 << 20
_SPACE = re.compile(r"\s")
_HAZARD_LINE = re.compile(rb"hazard://[^\n]*\n", re.IGNORECASE)


def _normalised_digest(text: str) -> str:
    """``generate_content_hash(text)``, in slices cut at a space: splitting a whole text costs about twenty times its size, and
    a small compressed value in a backup can unpack to a very large one."""
    if len(text) <= _SLICE:
        return generate_content_hash(text)
    digest, at, joined = hashlib.sha256(), 0, False
    while at < len(text):
        cut = _SPACE.search(text, at + _SLICE)
        end = cut.start() if cut else len(text)
        words = " ".join(text[at:end].split())
        if words:
            digest.update((b" " if joined else b"") + words.encode("utf-8"))
            joined = True
        at = end
    return digest.hexdigest()


def matching_kind(stored: Any, content: Any, url: Any = None) -> str | None:
    """The formula under which ``stored`` is the hash of ``content``, or ``None``. ``url+content`` is asked only of a hazard
    row, and an address on one line: any other address in front of the text would be a second way to claim someone else's hash."""
    if not isinstance(stored, str) or len(stored) != 64:
        return None
    raw = _bytes(content)
    if hashlib.sha256(raw).hexdigest() == stored:
        return "raw"
    address = _bytes(url)
    if address[:9].lower() == b"hazard://" and b"\n" not in address:
        digest = hashlib.sha256(address + b"\n")  # in two steps: never a second copy of the text
        digest.update(raw)
        if digest.hexdigest() == stored:
            return "url+content"
    return "normalised" if normalised_hash(raw) == stored else None


def normalised_hash(content: Any) -> str | None:
    """The whitespace-normalised hash of a stored text; ``None`` when it is not UTF-8, is empty or is past the size checked."""
    raw = _bytes(content)
    if len(raw) > _MAX_NORMALISED:
        return None
    try:
        return _normalised_digest(raw.decode("utf-8")) or None
    except UnicodeDecodeError:
        return None


class Body(NamedTuple):
    """The text of a row, read once (:func:`row_body`)."""

    #: What the app shows for the row (``Article.get_content``): the compressed copy when there is one, else ``content``. Only
    #: ``content`` when the copy is another text too large to be unpacked for this check (``whole`` is then False).
    text: Any
    #: The bytes that say WHICH text(s) the row holds: two rows are one article only when these are equal, and the neutral key
    #: is made from them. The text itself for every ordinary row.
    identity: bytes
    #: False when ``content`` and the compressed copy are two different texts: then no hash can be the hash of the row's text.
    whole: bool = True
    #: False when the only text is a compressed copy that is not unpacked here (damaged, too large, or a missing codec).
    readable: bool = True


def row_body(content: Any, compressed: Any) -> Body:
    """The text of a row from its two columns. The app shows the compressed copy and searches ``content``, so a row whose two
    copies differ would show one text under the other's hash."""
    raw = _bytes(content)
    if not compressed:
        return Body(content, raw)
    packed = _bytes(compressed)
    try:
        from src.utils.compression import MAX_DECOMPRESSED_BYTES, database_compressor, stated_size

        size = stated_size(packed)
        too_large = size > _MAX_NORMALISED or size > max(1 << 16, _MAX_RATIO * len(packed))
        if raw and too_large and size <= MAX_DECOMPRESSED_BYTES:  # past this check's size, but the app would still show it
            if size == len(raw) and database_compressor.compressor.decompress(packed) == raw:
                return Body(content, raw)
            return Body(content, raw + b"\0oo-second-text\n" + packed, whole=False)
        if too_large:
            raise ValueError("past the size this check unpacks")
        shown = database_compressor.decompress_text_from_storage(packed)
    except Exception:  # noqa: BLE001 - an unreadable copy is a state of the row, never an error of the caller
        if raw:  # the app then shows ``content`` too (Article.get_content), so that is the row's text
            return Body(content, raw)
        return Body(content, raw + b"\0oo-unreadable-copy\n" + packed, whole=False, readable=False)
    body = shown.encode("utf-8")
    if not raw or raw == body:
        return Body(shown, body)
    return Body(shown, raw + b"\0oo-second-text\n" + body, whole=False)


def reads_as_hazard(body: Body) -> bool:
    """Whether a text starts with a line holding a hazard address. Its raw hash is its own, and is also the hash of the event of that
    address whose text is the rest: the one way two different texts can both have a good hash that is the same."""
    return _HAZARD_LINE.match(_bytes(body.text)) is not None


def judge(stored: Any, body: Body, url: Any = None, reason: Any = None) -> str:
    """``good``: the row's hash is its own text's (or the row is the app's own place-holder). ``unreadable``: its text cannot
    be read here, so nothing can be said. ``bad``: it is not the hash of the row's text."""
    if not body.readable:
        return "unreadable"
    if body.whole and (matching_kind(stored, body.text, url) is not None or is_stand_in(stored, body.text, reason)):
        return "good"
    return "bad"


def neutral_keys(identity: bytes, claim: str = "") -> list[str]:
    """The keys a row whose hash is not its text's may be stored under, in the order they are tried. The first is made from the
    text alone. When another row holds it (the same text, with another claimed hash), the next are made from the text and the
    kept claim, so a row finds its own key again in constant time. All recompute from the row, in this store or in a backup."""
    first = hashlib.sha256(b"oo-unmatched-hash\n" + identity).hexdigest()[:_KEY_HEX]
    return [UNMATCHED_PREFIX + first] + [
        UNMATCHED_PREFIX + hashlib.sha256(f"oo-unmatched-claim\n{first}\n{claim}\n{n}".encode()).hexdigest()[:_KEY_HEX]
        for n in range(_KEY_TRIES)
    ]


def neutral_key(content: Any) -> str:
    """The first neutral key of a text."""
    return neutral_keys(_bytes(content))[0]


def spare_key() -> str:
    """The key of a row that must give its hash up when every key made for it is held. Rows of a crafted backup can take those in
    advance, never one drawn now. It recomputes from nothing, so it is only for a row that is already stored here."""
    return UNMATCHED_PREFIX + secrets.token_hex(_KEY_HEX // 2)


def is_unmatched(stored: Any) -> bool:
    """Whether ``stored`` has the form of a neutral key."""
    return isinstance(stored, str) and _KEY_FORM.match(stored) is not None


def is_own_neutral_key(stored: Any, body: Body, multihash: Any = None) -> bool:
    """Whether ``stored`` is a neutral key OF THIS ROW (a backup can carry any text of that form)."""
    return is_unmatched(stored) and stored in neutral_keys(body.identity, multihash if isinstance(multihash, str) else "")


def hashes_of(body: Body) -> list[str]:
    """The good hashes a row holding exactly this text may be stored under, hazards aside."""
    if not body.whole:
        return []
    return [k for k in dict.fromkeys((hashlib.sha256(body.identity).hexdigest(), normalised_hash(body.identity))) if k]


def claimed_text(stored: Any, multihash: Any = None) -> str:
    """What ``content_multihash`` keeps of the value a row arrived with: escaped and capped, never a trusted hash. A row that
    already had a neutral key keeps the claim it carried (escaped again, so a crafted one gains nothing)."""
    value, safe = "" if stored is None else _bytes(stored).decode("utf-8", "replace"), " ():._-"
    if is_unmatched(value) and isinstance(multihash, str) and multihash.startswith(CLAIMED_PREFIX):
        value, safe = multihash[len(CLAIMED_PREFIX):], safe + "%"
    shown = quote(value, safe=safe, errors="replace")
    if len(shown) > CLAIMED_MAX:  # the start, and a digest that still tells two long values apart
        shown = shown[:31] + "~" + hashlib.sha256(shown.encode()).hexdigest()[:32]
    return CLAIMED_PREFIX + shown


def claimed_value(multihash: Any) -> str | None:
    """The claim :func:`claimed_text` kept, or ``None``."""
    if isinstance(multihash, str) and multihash.startswith(CLAIMED_PREFIX):
        return multihash[len(CLAIMED_PREFIX):]
    return None


def is_stand_in(stored: Any, content: Any, reason: Any) -> bool:
    """Whether the row is the salvage copy's own place-holder (``src/database/stand_in.py``): its mark, its reason and no text.
    The mark alone is not enough, since a backup can carry it on a real text."""
    from src.database.stand_in import ARTICLE_HASH_PREFIX, ARTICLE_REASON

    if reason != ARTICLE_REASON or not isinstance(stored, str):
        return False
    if re.fullmatch(re.escape(ARTICLE_HASH_PREFIX) + r"-?[0-9]{1,19}\)", stored) is None:
        return False
    return _bytes(content) in (b"", stored.encode())


def text_hash(content: Any) -> str:
    """The hash of a stored text, for a record that must name the text itself when the row's own hash does not."""
    return hashlib.sha256(_bytes(content)).hexdigest()


def hash_note(stored: Any, content: Any = None, compressed: Any = None, url: Any = None, reason: Any = None) -> str | None:
    """What a surface that shows ``stored`` must say when it is not the hash of the row's text; ``None`` when it is."""
    if is_unmatched(stored):
        return UNMATCHED_NOTE
    body = row_body(content, compressed)
    if body.readable and not body.whole:
        return TWO_TEXTS_NOTE
    state = judge(stored, body, url, reason)
    return {"good": None, "unreadable": UNREADABLE_NOTE}.get(state, MISMATCH_NOTE)


def article_hash_note(article: Any) -> str | None:
    """:func:`hash_note` of an article row."""
    # A partial row (a bundle's, a test's) has fewer columns.
    return hash_note(getattr(article, "hash", None), getattr(article, "content", None), getattr(article, "compressed_content", None),
                     getattr(article, "url", None), getattr(article, "quarantine_reason", None))


def listed_hash_note(article: Any) -> str | None:
    """:func:`article_hash_note` for a row of a list or of a many-row file, which show ``content``: nothing is unpacked."""
    stored = getattr(article, "hash", None)
    if getattr(article, "compressed_content", None) and not is_unmatched(stored):
        return COPY_NOTE
    return article_hash_note(article)


__all__ = [
    "Body", "CLAIMED_MAX", "CLAIMED_PREFIX", "COPY_NOTE", "HASH_KINDS", "MISMATCH_NOTE", "TWO_TEXTS_NOTE", "UNMATCHED_NOTE", "UNMATCHED_PREFIX", "UNREADABLE_NOTE",
    "article_hash_note", "claimed_text", "claimed_value", "hash_note", "hashes_of", "is_own_neutral_key", "is_stand_in", "is_unmatched",
    "judge", "listed_hash_note", "matching_kind", "neutral_key", "neutral_keys", "normalised_hash", "reads_as_hazard", "row_body", "spare_key", "text_hash",
]
