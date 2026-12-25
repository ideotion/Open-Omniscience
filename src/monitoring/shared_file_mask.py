"""What every diagnostics file made to be sent leaves out, applied where the file is written (rows 1370 and 1371).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A newsletter's sender and subject say what its reader follows, and a folder path can hold their computer's user name. Both reach a
diagnostics file by many ways (a source's domain in a log, a subject in a card, a path in an error), so they are taken out in ONE
place, as the file is written, and a member added later is covered without anyone remembering it. The app's own pages and the
files it keeps on this computer are not changed.

LEFT OUT: every e-mail address, with the name written before it; the publishers the newsletter import made a source for (a domain,
numbered per file so that two members can still be read together); an imported newsletter's subject, sender, message id, list id and
mail server; and a path under a home directory, a profile folder or a removable drive's folder, which keeps its file name.

A SUBJECT IS FOUND ANYWHERE by its words in their order, whatever the case, the spacing and the signs between them, when it is a phrase
(two words and ``_PHRASE_MIN`` characters; a Chinese or Japanese character is a word of two) or one long word; one of ``_CUT_MIN``
characters also when it is cut short, as the cards write it. A shorter one is left out only where a row names its article, because
"Test" or "News" would blank ordinary words. Every subject is read once, when the mask is made.

LIMITS, stated: a newsletter filed under a source the person also reads on the web leaves that source named, as every source is; a
subject reworded, or quoted from its middle, is not found; a library split into parts has only its main file read; and a streamed member (the keyword log: words and counts) is not read.
When the library cannot be read, or is split, e-mail addresses and paths are still left out and ``checked`` is false.
"""

from __future__ import annotations

import bisect
import contextlib
import logging
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from src.monitoring.path_tokens import HomePaths

_LOG = logging.getLogger("api.diagnostics")

ADDRESS_LEFT_OUT = "(address left out)"
SENDER_LEFT_OUT = "(sender left out)"
SUBJECT_LEFT_OUT = "(newsletter subject left out)"
LEFT_OUT = "(left out)"
#: What a file says about this, in its manifest.
SAYS = ("Left out of this file: e-mail addresses, the senders and subjects of imported newsletters, and folder paths under a "
        "home folder (the file's name stays).")

_IMAP = "imap:"
#: A newsletter's own address (``imap:<message id>``), also percent-encoded; a word that only ends a clause ("imap: refused") is not one.
_MAIL_ID = re.compile(r"\bimap:(?=[^\s]{0,400}?(?:[<@]|%3C|%40))[^\s\"']+", re.IGNORECASE)
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_BRACKETED = re.compile(r"(?:<|&lt;|\()[^<>()&@\s]{1,254}@[^<>()&\s]{1,254}(?:>|&gt;|\))")
#: A host name in ASCII, whatever letters stand beside it; and one with other letters, read only when a publisher has such a name.
_HOST = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_HOST_ANY = re.compile(r"(?<![\w-])[\w-]+(?:\.[\w-]+)+")
_ARTICLE_PAGE = re.compile(r"/api/articles/(\d+)\b")
#: The fields of an article that say who sent it, beside its title.
_SENDER_FIELDS = frozenset({"author", "newsletter_list_id", "list_id", "server_ip", "fetched_host"})
_TITLE_FIELDS = frozenset({"title", "subject", "headline"})
#: A subject is looked for inside other text only when it is a phrase this long: a one-word subject would blank ordinary words.
_PHRASE_MIN = 8
#: One this long is looked for whatever it holds, and also when it is cut short.
_CUT_MIN = 20
#: What stands after a text that was cut: nothing, an ellipsis, or the quote that closes it.
_CUT_AFTER = re.compile(r"[^\w]{0,4}?(?:$|…|\.\.\.|[”\"'’»」』])")
_WIDE = "\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
#: A word; a Chinese or Japanese character is one of its own, because those scripts put no space between words.
_WORD = re.compile(rf"[{_WIDE}]|(?:[^\W{_WIDE}][\u0300-\u036f]*)+")
_IS_WIDE = re.compile(f"[{_WIDE}]")
_CHUNK = 500
#: How many words before ``<address>`` can be the sender's name; the small words inside one; and the words that come before one.
_NAME_WORDS = 6
_INSIDE_A_NAME = frozenset({"van", "von", "der", "den", "de", "da", "di", "do", "dos", "du", "del", "della", "la", "le", "el", "al", "bin",
                             "ibn", "ben", "ten", "ter", "zu", "y", "e"})
_BEFORE_A_NAME = frozenset({"from", "by", "to", "for", "of", "sender", "author", "an", "par", "por"})


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _word(said: str) -> str:
    return said.lower() if said.isascii() else unicodedata.normalize("NFKC", said).casefold()


def _words(text: str) -> tuple[str, ...]:
    return tuple(_word(m) for m in _WORD.findall(text))


def _weight(words: tuple[str, ...]) -> int:
    """How much of a text these words are, in characters with the spaces between them; a wide one counts two and no space."""
    return sum(2 if _IS_WIDE.match(w) else len(w) + 1 for w in words) - (not _IS_WIDE.match(words[-1])) if words else 0


class _Phrases:
    """Texts looked for inside other texts, by their words, each with what is written in its place. A few look-ups per word of the text
    read, however many phrases there are and however alike they begin."""

    def __init__(self) -> None:
        self._said: dict[tuple[str, ...], str] = {}
        self._alike: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
        self._sizes: dict[tuple[str, ...], list[int]] = {}

    def add(self, phrase: str, said: str) -> None:
        words = _words(phrase)
        weight = _weight(words)
        if weight >= _CUT_MIN or (weight >= _PHRASE_MIN and len(words) > 1):
            self._said[words] = said

    def ready(self) -> None:
        for words in sorted(self._said):
            self._alike.setdefault(words[:2], []).append(words)
        self._sizes = {k: sorted({len(p) for p in listed}, reverse=True) for k, listed in self._alike.items()}

    def _hit(self, text: str, spans: list[tuple[int, int]], words: tuple[str, ...], at: int) -> tuple[int, str] | None:
        """How many words from ``at`` a phrase takes, and what is written for it; the longest one, whole or cut."""
        for first in (words[at:at + 2], words[at:at + 1]):   # a phrase of one long word is listed under that word alone
            listed = self._alike.get(first)
            if listed is None:
                continue
            here = words[at:at + self._sizes[first][0]]
            # in the sorted list the phrase that shares the most with this text stands right beside it
            near = bisect.bisect(listed, here)
            shared, part, phrase = max((*_shared(here, p), p) for p in listed[max(0, near - 1):near + 1])
            taken = shared + (part > 0)
            if _weight(phrase[:shared]) + part >= _CUT_MIN and _CUT_AFTER.match(text, spans[at + taken - 1][1]):
                return taken, self._said[phrase]
            for n in self._sizes[first]:
                if n <= shared and here[:n] in self._said:
                    return n, self._said[here[:n]]
        return None

    def __call__(self, text: str) -> str:
        if not self._said or len(text) < 4:
            return text
        spans = [m.span() for m in _WORD.finditer(text)]
        words = tuple(_word(text[a:b]) for a, b in spans)
        out: list[str] = []
        kept = at = 0
        while at < len(words):
            hit = self._hit(text, spans, words, at) if words[at:at + 2] in self._alike or words[at:at + 1] in self._alike else None
            if hit is None:
                at += 1
                continue
            out += [text[kept:spans[at][0]], hit[1]]
            at += hit[0]
            kept = spans[at - 1][1]
        return text if not out else "".join(out) + text[kept:]


def _shared(here: tuple[str, ...], phrase: tuple[str, ...]) -> tuple[int, int]:
    """How many words both begin with, and how many letters of the phrase's next word the text ends on when it is cut inside it."""
    n = next((i for i, (a, b) in enumerate(zip(here, phrase, strict=False)) if a != b), min(len(here), len(phrase)))
    part = len(here[n]) if n < len(here) and n < len(phrase) and phrase[n].startswith(here[n]) else 0
    return n, part


def _host_forms(host: str) -> set[str]:
    """A host as it is stored, and in its other spelling (punycode or Unicode)."""
    forms = {host}
    for turn in (lambda h: h.encode("idna").decode("ascii"), lambda h: h.encode("ascii").decode("idna")):
        with contextlib.suppress(UnicodeError):
            forms.add(turn(host))
    return forms


def _in_parts() -> bool:
    """The library is split into parts, or it cannot be told."""
    try:
        from src.analytics.split_gate import library_is_split

        return bool(library_is_split())
    except Exception:  # noqa: BLE001 - unknown is said as not checked
        return True


class SharedFileMask:
    """One per file made to be sent. ``read(statement)`` runs a select on the library and returns its rows."""

    def __init__(self, read: Callable[[Any], list] | None = None) -> None:
        self._read = read
        self._paths = HomePaths()
        self._hosts: dict[str, str] = {}
        self._labels = 0   # the most labels a publisher's host has
        self._web: set[str] = set()   # hosts read on the web that lie under a publisher's (``www.`` of it): these stay named
        self._names: dict[str, str] = {}
        self._senders: set[str] = set()   # the names senders give themselves, without their address
        self._letters: dict[int, str] = {}   # the id of every imported newsletter -> its subject
        self._phrases = _Phrases()
        self.checked = read is not None
        self._load_publishers()
        self._load_letters()
        self._phrases.ready()

    @classmethod
    def of(cls, db: Any = None) -> SharedFileMask:
        """The mask over the library ``db`` reads, or over the app's own. Its reads use a session of their own, closed at once, so
        the caller's session and its open reads are not touched."""

        def read(statement: Any) -> list:
            from sqlalchemy.orm import Session

            from src.database.session import SessionLocal

            with (Session(bind=db.get_bind()) if db is not None else SessionLocal()) as session:
                return list(session.execute(statement).all())

        mask = cls(read)
        if _in_parts():
            mask.checked = False   # only the main file is read
        return mask

    def _rows(self, statement: Any) -> list:
        if self._read is None:
            return []
        try:
            return self._read(statement)
        except Exception as exc:  # noqa: BLE001 - a diagnostics file is still made when the library cannot be read, and says so
            _LOG.warning("a diagnostics file is made without reading which articles are newsletters (%s)", type(exc).__name__)
            self.checked = False
            return []

    def _load_publishers(self) -> None:
        from sqlalchemy import or_, select

        from src.database.models import Source
        from src.ingest.email import _NEWSLETTER_SOURCE_TYPE

        rows = self._rows(select(Source.domain, Source.name).where(Source.source_type == _NEWSLETTER_SOURCE_TYPE).order_by(Source.id))
        for n, (domain, name) in enumerate(rows, 1):
            said = f"(newsletter {n} left out)"
            host = str(domain or "").strip().lower()
            if "." in host and not host.endswith(".local"):
                self._hosts.update(dict.fromkeys(_host_forms(host), said))
                self._labels = max(self._labels, host.count(".") + 1)
                called = str(name or "").strip()
                if called:
                    self._names[called] = said
        # A name a source read on the web has too says nothing of a newsletter, and that source stays named.
        for start in range(0, len(called_all := sorted(self._names)), _CHUNK):
            web = select(Source.name).where(Source.name.in_(called_all[start:start + _CHUNK]),
                                            or_(Source.source_type.is_(None), Source.source_type != _NEWSLETTER_SOURCE_TYPE))
            for (name,) in self._rows(web):
                self._names.pop(str(name).strip(), None)
        for called, said in self._names.items():
            if len(called.split()) > 1:
                self._phrases.add(called, said)
        self._any_script = any(not h.isascii() for h in self._hosts)
        if self._hosts:
            self._load_web_hosts()

    def _load_web_hosts(self) -> None:
        """A newsletter is filed under the registrable domain of its sender, and the app may read a host below it on the web: that
        source's own name says nothing of the newsletter, and a source report without it is of no use. Only a source the app really read: one it lists because an article links to it
        (``cited``, a newsletter's own links included) or that is only in the catalogue would tell where the newsletter leads."""
        from sqlalchemy import or_, select

        from src.database.models import Article, Source
        from src.ingest.email import _NEWSLETTER_SOURCE_TYPE, EMAIL_CANONICAL_HI, EMAIL_CANONICAL_LO

        below: dict[int, str] = {}   # not crawled as far as the source says (a restored library may not say): is there an article?
        for sid, domain, crawled in self._rows(select(Source.id, Source.domain, Source.last_crawled_at).where(
                or_(Source.source_type.is_(None), Source.source_type != _NEWSLETTER_SOURCE_TYPE))):
            parts = str(domain or "").strip().lower().split(".")
            if any(".".join(parts[i:]) in self._hosts for i in range(1, len(parts) - 1)):
                if crawled is None:
                    below[int(sid)] = ".".join(parts)
                else:
                    self._web.update(_host_forms(".".join(parts)))
        by_mail = Article.canonical_url.between(EMAIL_CANONICAL_LO, EMAIL_CANONICAL_HI)
        for start in range(0, len(ids := sorted(below)), _CHUNK):
            for (sid,) in self._rows(select(Source.id).where(Source.id.in_(ids[start:start + _CHUNK]), select(Article.id).where(
                    Article.source_id == Source.id, or_(Article.canonical_url.is_(None), ~by_mail)).exists())):
                self._web.update(_host_forms(below[int(sid)]))
        self._web -= self._hosts.keys()
        self._labels = max([self._labels, *(h.count(".") + 1 for h in self._web)])

    def _load_letters(self) -> None:
        """One range of the index on ``canonical_url`` (``src/ingest/email.py:EMAIL_CANONICAL_LO``): nothing else is read."""
        from sqlalchemy import select

        from src.database.models import Article
        from src.ingest.email import EMAIL_CANONICAL_HI, EMAIL_CANONICAL_LO

        rows = self._rows(select(Article.id, Article.title, Article.author)
                          .where(Article.canonical_url >= EMAIL_CANONICAL_LO, Article.canonical_url < EMAIL_CANONICAL_HI))
        for i, title, author in rows:
            self._letters[int(i)] = str(title or "").strip()
            called = _BRACKETED.sub("", str(author or "")).strip().strip("\"'").strip()
            if called and "@" not in called:
                self._senders.add(called)
        for subject in set(self._letters.values()):
            self._phrases.add(subject, SUBJECT_LEFT_OUT)

    def manifest(self) -> dict[str, Any]:
        """What a file's manifest says of this."""
        return {"left_out": SAYS, "newsletters_checked": self.checked}

    # ---- text -------------------------------------------------------------------------------------------------------------------
    def _host(self, match: re.Match[str]) -> str:
        text = match.group(0)
        parts = text.lower().split(".")
        for i in range(len(parts) - 1):
            for j in range(min(len(parts), i + self._labels), i + 1, -1):
                host = ".".join(parts[i:j])
                if host in self._web:
                    return text
                said = self._hosts.get(host)
                if said:   # a label before it is the publisher's own (``news.``); what follows is another name's (``.json``)
                    return ".".join([said, *text.split(".")[j:]])
        return text

    def _bracketed(self, text: str) -> str:
        """Every ``Name <address>`` of ``text``, the name with the address and the words around them kept."""
        out: list[str] = []
        kept = 0
        for match in _BRACKETED.finditer(text):
            before = text[max(kept, match.start() - 300):match.start()]
            name = self._name_at_the_end(before)
            out += [text[kept:match.start() - name], SENDER_LEFT_OUT if name else ADDRESS_LEFT_OUT]
            kept = match.end()
        return text if not out else "".join(out) + text[kept:]

    def _name_at_the_end(self, before: str) -> int:
        """How many characters at the end of ``before`` are the name of the address that follows: a known sender's, a quoted one, or the
        last words that do not start with a small letter."""
        held = before.rstrip()
        if not held:
            return 0
        if held[-1] == '"' and (opened := held.rfind('"', 0, -1)) >= 0:
            return len(before) - opened
        words = list(re.finditer(r"\S+", held))
        for word in words[-3 * _NAME_WORDS:]:
            if held[word.start():].strip("\"'") in self._senders:
                return len(before) - word.start()
        start = None
        for n, word in enumerate(reversed(words[-_NAME_WORDS:])):
            said, small = word.group(), word.group().lower()
            comma = said[-1] == "," and n > 0   # "O'Neil, Jo"
            if small in _BEFORE_A_NAME or said[0].isdigit() or (said[-1] in ":;,=(" and not comma):
                break
            if said[0].islower():
                if start is None or small not in _INSIDE_A_NAME:
                    break
                continue   # part of the name only when a word with a capital stands before it
            start = word.start()
            if comma:
                break
        return 0 if start is None else len(before) - start

    def text(self, value: str) -> str:
        """``value`` without what the module docstring lists; the same object when it holds none."""
        said = self._paths(self._phrases(value))   # before the addresses: a home named ``jo@example.org`` goes with its path
        if _IMAP in said or "IMAP:" in said:
            said = _MAIL_ID.sub(f"{_IMAP}{LEFT_OUT}", said)
        if "@" in said:
            said = _EMAIL.sub(ADDRESS_LEFT_OUT, self._bracketed(said))
        if self._hosts:
            named = self._names.get(said.strip())
            if named:
                return named
            if "." in said:
                said = _HOST.sub(self._host, said)
                if self._any_script:
                    said = _HOST_ANY.sub(self._host, said)
        return value if said == value else said

    # ---- values ----------------------------------------------------------------------------------------------------------------
    def value(self, at: Any) -> Any:
        """A JSON value as the file carries it. Never changes the one it is given."""
        if isinstance(at, str):
            return self.text(at)
        if isinstance(at, (list, tuple)):
            new = [self.value(v) for v in at]
            return new if any(a is not b for a, b in zip(new, at, strict=True)) else at
        if not isinstance(at, dict):
            return at
        letter, subjects = self._letter(at)
        out: dict = {}
        changed = False
        for key, value in at.items():
            if letter and value is not None and key in _SENDER_FIELDS:
                said: Any = LEFT_OUT
            elif key in _TITLE_FIELDS and isinstance(value, str) and (subjects is None or _is_of(value, subjects)):
                said = SUBJECT_LEFT_OUT
            elif key == "author" and isinstance(value, str) and value.strip() in self._senders:
                said = SENDER_LEFT_OUT
            elif isinstance(value, str) and value.startswith(_IMAP):
                said = f"{_IMAP}{LEFT_OUT}"
            else:
                said = self.value(value)
            name = self.text(key) if isinstance(key, str) else key
            if name is not key and name != key:
                name = _free(name, out, at)
            changed = changed or said is not value or name != key
            out[name] = said
        return out if changed else at

    #: One record of a long file: the same reading.
    row = value

    def _letter(self, row: dict) -> tuple[bool, set[str] | None]:
        """Whether this row is about a newsletter, and the subjects it may write as its title: ``None`` is "whatever its title says" (the
        row's own address says that it came by mail). A bare ``id`` may be another thing's number, so it only tells the subject."""
        if any(isinstance(row.get(k), str) and row[k].startswith(_IMAP) for k in ("url", "canonical_url")):
            return True, None
        named = {row["article_id"]} if _is_id(row.get("article_id")) else set()
        page = _ARTICLE_PAGE.search(row["url"]) if isinstance(row.get("url"), str) else None
        if page:
            named.add(int(page.group(1)))
        listed = row.get("article_ids")
        maybe = {i for i in listed if _is_id(i)} if isinstance(listed, (list, tuple)) else set()
        if _is_id(row.get("id")):
            maybe.add(row["id"])
        subjects = {self._letters[i] for i in named | maybe if i in self._letters}
        return any(i in self._letters for i in named), subjects


def _is_of(title: str, subjects: set[str]) -> bool:
    """``title`` is one of these subjects, whole or cut short by its producer."""
    words = _words(title)
    for subject in subjects:
        whole = _words(subject)
        if title.strip() == subject or (words and words == whole):
            return True
        shared, part = _shared(words, whole)
        if shared + (part > 0) == len(words) and _weight(whole[:shared]) + part >= 4:
            return True
    return False


def _free(name: str, taken: dict, given: dict) -> str:
    """``name``, numbered when another key of the same object already reads so: two keys never become one."""
    said, n = name, 2
    while said in taken or said in given:
        said, n = f"{name} {n}", n + 1
    return said
