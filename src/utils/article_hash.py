"""When ``articles.hash`` may be believed, and what a row is stored under when it may not (row 1313, R1149, R1151).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``articles.hash`` is UNIQUE and is read as "this text is already held". A backup's value used to be believed unchecked, so a
row holding one text under another text's hash kept the other text out of the library. A hash is GOOD only when it equals its
own row's text under one of the formulas this app has ever written it with (:data:`HASH_KINDS`). A row whose hash is not good
is kept under a NEUTRAL KEY (:func:`neutral_key`): it blocks no real text, and its form says it is not a hash of the text.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
from collections.abc import Callable
from typing import Any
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
#: How many rows of ONE text may each hold a neutral key (two rows can claim different hashes for the same text).
_KEY_TRIES = 16
_KEY_FORM = re.compile(r"unmatched:[0-9a-f]{52}\Z")

#: The start of ``content_multihash`` on a row with a neutral key: the value the row arrived with, escaped and capped.
CLAIMED_PREFIX = "claimed:"
CLAIMED_MAX = 64

#: Said beside a neutral key in files this app writes (the interface has its own translated sentence).
UNMATCHED_NOTE = (
    "this value is not a hash of the article's text: the row's recorded hash did not match its own text under any formula "
    "this app has used, so it is kept under a neutral key"
)
MISMATCH_NOTE = "this value is not a hash of the article's text under any formula this app has used"


def _bytes(value: Any) -> bytes:
    if value is None:
        return b""
    return bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else str(value).encode("utf-8", "surrogatepass")


def matching_kind(stored: Any, content: Any, url: Any = None) -> str | None:
    """The formula under which ``stored`` is the hash of ``content``, or ``None``. ``url+content`` is asked only of a hazard
    row: for any other row an address in front of the text would be a second way to claim someone else's hash."""
    if not isinstance(stored, str) or len(stored) != 64:
        return None
    raw = _bytes(content)
    if hashlib.sha256(raw).hexdigest() == stored:
        return "raw"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if generate_content_hash(text) == stored:
        return "normalised"
    address = _bytes(url).decode("utf-8", "replace")
    if address.lower().startswith("hazard://") and HASH_KINDS["url+content"](address, text) == stored:
        return "url+content"
    return None


def neutral_key(content: Any, n: int = 0) -> str:
    """The key of a row whose hash is not its text's. From the text alone, so it recomputes when it comes back in a backup."""
    tail = b"" if n == 0 else b"\n%d" % n
    return UNMATCHED_PREFIX + hashlib.sha256(b"oo-unmatched-hash\n" + _bytes(content) + tail).hexdigest()[:_KEY_HEX]


def is_unmatched(stored: Any) -> bool:
    """Whether ``stored`` has the form of a neutral key."""
    return isinstance(stored, str) and _KEY_FORM.match(stored) is not None


def is_own_neutral_key(stored: Any, content: Any) -> bool:
    """Whether ``stored`` is the neutral key OF THIS TEXT (a backup can carry any text of that form)."""
    return is_unmatched(stored) and any(stored == neutral_key(content, n) for n in range(_KEY_TRIES))


def keys_of_text(content: Any) -> list[str]:
    """Every value a row holding exactly this text may be stored under, hazards aside: its two hashes, then its neutral keys."""
    raw = _bytes(content)
    keys = [hashlib.sha256(raw).hexdigest()]
    with contextlib.suppress(UnicodeDecodeError):
        keys.append(generate_content_hash(raw.decode("utf-8")))
    return [k for k in dict.fromkeys(keys) if k] + [neutral_key(content, n) for n in range(_KEY_TRIES)]


def free_key(content: Any, taken: Callable[[str], bool]) -> str:
    """The first neutral key of ``content`` that is not ``taken``."""
    for n in range(_KEY_TRIES):
        key = neutral_key(content, n)
        if not taken(key):
            return key
    # The same text under sixteen neutral keys already: a seventeenth is told apart by the count, never refused.
    n = _KEY_TRIES
    while taken(key := neutral_key(content, n)):
        n += 1
    return key


def claimed_text(stored: Any, multihash: Any = None) -> str:
    """What ``content_multihash`` keeps of the value a row arrived with: escaped and capped, never a trusted hash. A row that
    already had a neutral key keeps the claim it carried (escaped again, so a crafted one gains nothing)."""
    value = "" if stored is None else _bytes(stored).decode("utf-8", "replace")
    if is_unmatched(value) and isinstance(multihash, str) and multihash.startswith(CLAIMED_PREFIX):
        value = multihash[len(CLAIMED_PREFIX):]
        return CLAIMED_PREFIX + quote(value, safe=" ():._-%", errors="replace")[:CLAIMED_MAX]
    return CLAIMED_PREFIX + quote(value, safe=" ():._-", errors="replace")[:CLAIMED_MAX]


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
    if re.fullmatch(re.escape(ARTICLE_HASH_PREFIX) + r"[0-9]{1,19}\)", stored) is None:
        return False
    return _bytes(content) in (b"", stored.encode())


def text_hash(content: Any) -> str:
    """The hash of a stored text, for a record that must name the text itself when the row's own hash does not."""
    return hashlib.sha256(_bytes(content)).hexdigest()


def hash_note(stored: Any, content: Any = None, compressed: Any = None, url: Any = None, reason: Any = None) -> str | None:
    """What a surface that shows ``stored`` must say when it is not the hash of the row's text; ``None`` when it is."""
    if is_unmatched(stored):
        return UNMATCHED_NOTE
    body = stored_text(content, compressed)
    if matching_kind(stored, body, url) is not None or is_stand_in(stored, body, reason):
        return None
    return MISMATCH_NOTE


def article_hash_note(article: Any) -> str | None:
    """:func:`hash_note` of an article row."""
    # A partial row (a bundle's, a test's) has fewer columns.
    return hash_note(getattr(article, "hash", None), getattr(article, "content", None), getattr(article, "compressed_content", None),
                     getattr(article, "url", None), getattr(article, "quarantine_reason", None))


def same_text(a: Any, b: Any) -> bool:
    """Whether two stored texts are the same bytes."""
    return _bytes(a) == _bytes(b)


def stored_text(content: Any, compressed: Any) -> Any:
    """The text a row holds: ``content``, or the compressed copy when ``content`` is empty."""
    if content or not compressed:
        return content
    try:
        from src.utils.compression import database_compressor

        return database_compressor.decompress_text_from_storage(compressed)
    except Exception:  # noqa: BLE001 - an unreadable copy is no text, and the hash is then judged against none
        return content


__all__ = [
    "CLAIMED_MAX", "CLAIMED_PREFIX", "HASH_KINDS", "MISMATCH_NOTE", "UNMATCHED_NOTE", "UNMATCHED_PREFIX",
    "article_hash_note", "claimed_text", "claimed_value",
    "free_key", "hash_note", "is_own_neutral_key", "is_stand_in", "is_unmatched", "keys_of_text", "matching_kind", "neutral_key", "same_text",
    "stored_text", "text_hash",
]
