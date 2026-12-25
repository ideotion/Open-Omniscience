"""
Wikipedia pages enter THE corpus — same aggregation as any other article.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The maintainer's ruling (2026-06-12, the living-source mandate made
concrete): a watched Wikipedia page is an ARTICLE like any other — it joins
full-text search, the keyword aggregator and the When×Where×Who anchoring —
with ONE structural difference: it has versions. The text ingested here is
always the NEWEST version the tracker has fetched (``latest_text``, falling
back to the baseline when no edit has landed yet), and re-syncing after new
revisions re-indexes idempotently, so the analytics always describe the
version the user is shown.

Honesty notes:
  * the corpus row's content is wikitext reduced to plain text by a bounded
    lexical strip (templates/refs/markup removed, link labels kept) — stated
    in the per-edition source name, never passed off as the rendered page;
  * provenance: each edition gets ONE catalog source ("Wikipedia (en)",
    domain en.wikipedia.org) so wiki-derived rows are filterable forever;
  * version anchoring: the revision the stored TEXT came from is recorded on the
    ARTICLE (``Article.source_revision``), written in the same transaction as the
    content it describes, for BOTH the watched-page sync and the offline dump
    ingest. The page row keeps ``latest_text_revid`` (the tracker's current
    state, which can legitimately run ahead of the last successful index); the
    article's anchor is what an analytic result can name, because every analytic
    is recomputed from that exact text through the one ``index_article`` hook.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, datetime
from urllib.parse import quote, unquote

from sqlalchemy.orm import Session

from src.database.models import Article, Source, WikiPage, WikiRevision
from src.database.source_lookup import source_for_domain
from src.ingest.held_text import release_hash
from src.monitoring.secret_scrub import log_failure
from src.utils.markup_blocks import (
    Resync,
    needs_char_resync,
    search_anchored,
    stop_char_resync,
    strip_one_block,
    sub_anchored,
)

_LOG = logging.getLogger(__name__)

# Editions whose code is also one of the app's analysis languages keep it as
# the article language; anything else stays NULL (never silently "en").
_KNOWN_LANGS = frozenset({
    "en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id",
    "nl", "sv", "it", "pl", "tr",
})


def wiki_article_url(wiki: str, title: str) -> str:
    w = (wiki or "en").strip().lower()
    return f"https://{w}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"


#: Exactly the shape ``wiki_article_url`` builds. The inverse below must never
#: accept a URL this app did not mint, or a hostile ``canonical_url`` could name a
#: "wiki page" that is not one.
_WIKI_URL_RE = re.compile(r"^https://([a-z0-9-]+)\.wikipedia\.org/wiki/(.+)$")


def wiki_page_ref(canonical_url: str) -> tuple[str, str] | None:
    """The (wiki, title) a canonical wiki URL was built FROM, or ``None``.

    The exact inverse of :func:`wiki_article_url` and kept beside it, because two
    functions answering one question from different sources drift — here into
    disagreeing about which page an article is.

    IT VERIFIES BY ROUND TRIP rather than by a hand-written rule about which
    characters are legal. Re-minting the URL from the candidate pair and requiring
    it back byte-for-byte accepts EXACTLY what the forward function can produce, by
    construction: a title containing ``/`` (``A/B testing``, ``OS/2``) survives,
    because ``quote`` leaves the slash and re-minting reproduces it, while nothing
    this app never minted can pass. A hand-maintained character rule would have to
    be kept in step with ``quote``'s ``safe`` set forever, and the first draft of
    this function got exactly that wrong — it refused every slash-bearing title,
    which would have silently withheld the history link from real pages.

    THE RETURNED TITLE IS A DATABASE LOOKUP KEY, NEVER A PATH. A page could
    legitimately be titled ``../../etc`` and the round trip therefore accepts it,
    which is correct here (no ``WikiPage`` carries that title, so the lookup finds
    nothing) and would be a traversal the moment a caller joined it onto a
    directory. Any such caller must run it through the same guard the dump reader
    uses; this function does not make it path-safe and does not claim to.
    """
    m = _WIKI_URL_RE.match((canonical_url or "").strip())
    if not m:
        return None
    wiki, raw = m.group(1), m.group(2)
    title = unquote(raw).replace("_", " ")
    if not title.strip():
        return None
    if wiki_article_url(wiki, title) != canonical_url.strip():
        return None
    return wiki, title


def wiki_version_url(wiki: str, title: str | None, revid: int) -> str:
    """The address of ONE revision of a page on its wiki (``R52``'s «Add to corpus»).

    NEVER the page's canonical ``/wiki/`` address. That one keys the corpus article of the
    page's NEWEST text (``upsert_wiki_corpus_article``), so an older version added under it
    would overwrite the page's current text, or be overwritten by the next sync. A version
    keyed on its own ``oldid`` is a second article beside the current one, which is what
    adding a version means. ``quote`` escapes ``&``, ``=``, ``?`` and ``#``, so the title
    cannot end the query early. Without a title it is the bare ``oldid`` form, which names
    the same revision; a corpus article is never keyed on that form (see the caller).
    """
    w = (wiki or "en").strip().lower()
    rev = int(revid)
    if not title:
        return f"https://{w}.wikipedia.org/w/index.php?oldid={rev}"
    return f"https://{w}.wikipedia.org/w/index.php?title={quote(title.replace(' ', '_'))}&oldid={rev}"


#: Exactly the titled shape ``wiki_version_url`` builds.
_WIKI_VERSION_URL_RE = re.compile(
    r"^https://([a-z0-9-]+)\.wikipedia\.org/w/index\.php\?title=([^&#]+)&oldid=([1-9][0-9]*)$"
)


def wiki_version_ref(url: str) -> tuple[str, str, int] | None:
    """The (wiki, title, revid) a titled version URL was built FROM, or ``None``.

    The exact inverse of :func:`wiki_version_url`, verified BY ROUND TRIP for the reason
    :func:`wiki_page_ref` gives: re-minting the URL from the candidate and requiring it back
    byte-for-byte accepts exactly what this app mints and nothing else. The title is a
    lookup key, never a path.
    """
    m = _WIKI_VERSION_URL_RE.match((url or "").strip())
    if not m:
        return None
    wiki, raw, rev = m.group(1), m.group(2), int(m.group(3))
    title = unquote(raw).replace("_", " ")
    if not title.strip():
        return None
    if wiki_version_url(wiki, title, rev) != url.strip():
        return None
    return wiki, title, rev


#: The three DELIMITED BLOCKS this strip removes. They are NOT written as
#: ``OPEN.*?CLOSE`` regexes, and that is the whole point: an opener with no closer
#: makes the lazy ``.*?`` scan to end-of-document, fail, and RESTART from the next
#: opener, so K openers cost K*N. MEASURED on this very function at 400,000 chars:
#: 0.014 s well-formed against **13.440 s** for unclosed-``<ref>`` spam and
#: 12.295 s for unclosed-``{|`` -- a ~960x cliff turning only on whether the
#: closers happen to be there, reached by ordinary broken wikitext, on the path
#: EVERY watched-page sync and EVERY dump ingest runs through. The recorded
#: 2026-08-05 lesson names this shape and asks for it to be grepped rather than
#: waited for; it was still here in three patterns on 2026-09-07.
#: ``src.utils.markup_blocks.strip_blocks`` walks each opener forward once and
#: retires a family that can no longer close: 14.16 s -> 0.0030 s, byte-identical
#: over 20,000 randomised documents (tests/test_markup_blocks.py).
#:
#: **THE OTHER SIX WERE THE SAME CLASS WEARING DIFFERENT CLOTHES, AND ARE FIXED
#: TOO (2026-09-09).** They read ``OPEN[^X]*CLOSE``: an opener with no closer makes
#: the character class consume to end-of-document and then backtrack position by
#: position, so K openers again cost K*N. They were the EXPENSIVE half. Measured on
#: this function, 100,000 -> 200,000 chars of opener-only spam, BEFORE:
#:
#:   ``<[^>]+>``          1.379 s -> 5.648 s   (4.1x for a 2x input)
#:   ``<ref[^>/]*/>``     4.237 s -> 17.100 s  (4.0x)
#:   ``[[File|Image|…]]`` 0.465 s -> 1.850 s   (4.0x)
#:   ``[[target|label]]`` 4.909 s -> 19.801 s  (4.0x)
#:   ``[[target]]``       7.290 s -> 29.177 s  (4.0x)
#:   ``[url label]``      2.290 s -> 9.067 s   (4.0x)
#:   ``{{templates}}``    LINEAR already, because ``[^{}]*`` cannot cross a brace.
#:
#: AFTER, on the same inputs: 0.0055 / 0.0057 / 0.0053 / 0.0055 / 0.0068 / 0.0042 s at
#: 100,000 chars and 0.0145 / 0.0127 / 0.0114 / 0.0117 / 0.0136 / 0.0079 s at 200,000 --
#: linear, and the worst shape went 59.445 s -> 0.0136 s. The ``<ref …>`` BLOCK OPENER
#: was carrying the shape too (12.774 s at 200,000 chars) and is fixed with it.
#:
#: They CAPTURE and rewrite rather than remove, which is why they are not hand-written
#: scanners: ``markup_blocks.sub_anchored`` keeps the pattern, its groups and the
#: replacement template in the regex engine and replaces only the "try again one
#: character to the right" loop. Five take the strong rule
#: (``stop_char_resync`` -- a failed attempt proves every opener before the next stop
#: character fails identically); ``[url label]`` takes the weak one, because ``\S+``
#: crosses ``]`` freely and a skip there would drop a real match. See the two
#: docstrings for the arguments and for the residue the weak rule leaves.
_WIKI_BLOCKS: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (re.compile(r"<!--"), re.compile(r"-->")),
    (re.compile(r"<ref[^>]*>", re.IGNORECASE), re.compile(r"</ref>", re.IGNORECASE)),
    (re.compile(r"\{\|"), re.compile(r"\|\}")),  # tables
)


#: The six CAPTURING/rewriting patterns, each with the cheap ANCHOR that marks every
#: position it could start at and the resync rule that makes a failure cheap. The
#: anchors carry no stop character of their own -- ``tests/test_markup_blocks.py``
#: proves it rather than trusting the reading, because the strong rule's skip is only
#: sound while that holds.
_SubRule = tuple[re.Pattern[str], str, re.Pattern[str] | str, Resync]


def _closer_resync(needed: str) -> Resync:
    """``needs_char_resync`` for the wiki File/Category and media rules, with the closer REMEMBERED.

    The shared helper searches forward for the closer on every failed attempt, which is
    K*N when one closer sits behind many openers; on a ``[[`` anchor that is ordinary
    text, measured at 1 MB: ``"[[a|" * 250000 + "]]"`` 45 s. This one remembers where it
    last found the closer in THIS text and answers from it while that closer is still at
    or after the anchor's end (the same answer: a closer exists after it), so the
    searches together walk the text once. Same rule otherwise: it never skips, it only
    stops when no closer is left. Kept here rather than in ``markup_blocks`` because that
    module is part of the indexer's engine identity. The memory is one tuple replaced
    whole, so threads sharing the rule never read a half-written pair; it holds the last
    text until the next call.
    """
    finder = re.compile(re.escape(needed))
    last: list[tuple[str, int]] = [("", -1)]

    def _resync(text: str, start: int, anchor_end: int) -> int | None:
        seen_text, seen_at = last[0]
        if seen_text is text and seen_at >= anchor_end:
            return start + 1
        hit = finder.search(text, anchor_end)
        if hit is None:
            return None
        last[0] = (text, hit.start())
        return start + 1

    _resync.needs = needed  # type: ignore[attr-defined]
    return _resync

#: Row 813. File (namespace 6) and Category (namespace 14) links are dropped by the
#: names THE EDITION gives those namespaces, not by the English ones alone: before this,
#: ``[[Datei:x.jpg|mini|250px|caption]]`` fell to the label rule below and left
#: ``mini|250px|caption`` in the text, and ``[[Kategorie:X]]`` left ``Kategorie:X``.
#:
#: A HAND TABLE, and why. A pages-articles dump carries every namespace's local name in
#: its ``<siteinfo>`` header, but that header sits in the dump's FIRST stream only, and
#: the reader decompresses one 100-page block at a time; the watched-page sync, the
#: lane and the version paths read the API and never see it. None of them can hand it
#: to this function. So the names come from MediaWiki's own message files (local name +
#: its aliases) for the editions listed here; the English canonical names stay valid on
#: every edition, as they are on the wikis themselves. An edition not listed keeps the
#: English names plus ``_MEDIA_LINK_SUB`` (files only); its category lines stay.
#:
#: PER EDITION, NEVER THE UNION: one edition's namespace word is another's ordinary
#: title (Romanian ``Imagine`` vs the English title "Imagine: John Lennon"), so only
#: the names of the edition being stripped are used. Without an edition, English only.
_CANONICAL_NS = ("File", "Image", "Category")
_LOCAL_NS: dict[str, tuple[str, ...]] = {
    "de": ("Datei", "Bild", "Kategorie"),
    "fr": ("Fichier", "Catégorie"),
    "es": ("Archivo", "Imagen", "Categoría"),
    "pt": ("Ficheiro", "Arquivo", "Imagem", "Categoria"),
    "it": ("Immagine", "Categoria"),
    "nl": ("Bestand", "Afbeelding", "Categorie"),
    "pl": ("Plik", "Grafika", "Kategoria"),
    "sv": ("Fil", "Bild", "Kategori"),
    "no": ("Fil", "Bilde", "Kategori"),
    "da": ("Fil", "Billede", "Kategori"),
    "fi": ("Tiedosto", "Kuva", "Luokka"),
    "ru": ("Файл", "Изображение", "Категория"),
    "uk": ("Файл", "Зображення", "Категорія"),
    "be": ("Файл", "Катэгорыя"),
    "bg": ("Файл", "Картинка", "Категория"),
    "sr": ("Датотека", "Слика", "Категорија", "Datoteka", "Slika", "Kategorija"),
    "hr": ("Datoteka", "Slika", "Kategorija"),
    "bs": ("Datoteka", "Slika", "Kategorija"),
    "sl": ("Slika", "Datoteka", "Kategorija"),
    "cs": ("Soubor", "Obrázek", "Kategorie"),
    "sk": ("Súbor", "Obrázok", "Kategória"),
    "hu": ("Fájl", "Kép", "Kategória"),
    "ro": ("Fișier", "Fişier", "Imagine", "Categorie"),
    "ca": ("Fitxer", "Imatge", "Categoria"),
    "gl": ("Ficheiro", "Imaxe", "Categoría"),
    "et": ("Fail", "Pilt", "Kategooria"),
    "el": ("Αρχείο", "Εικόνα", "Κατηγορία"),
    "tr": ("Dosya", "Resim", "Kategori"),
    "id": ("Berkas", "Gambar", "Kategori"),
    "ms": ("Fail", "Imej", "Kategori"),
    "vi": ("Tập tin", "Hình", "Thể loại"),
    "ar": ("ملف", "صورة", "تصنيف"),
    "fa": ("پرونده", "تصویر", "رده"),
    "ur": ("فائل", "تصویر", "زمرہ"),
    "he": ("קובץ", "תמונה", "קטגוריה"),
    "hi": ("चित्र", "फ़ाइल", "श्रेणी"),
    "bn": ("চিত্র", "ফাইল", "বিষয়শ্রেণী"),
    "th": ("ไฟล์", "ภาพ", "หมวดหมู่"),
    "ja": ("ファイル", "画像", "カテゴリ"),
    "zh": ("文件", "檔案", "图像", "圖像", "分类", "分類"),
    "ko": ("파일", "그림", "분류"),
}

#: A File link's body: plain text, one level of nested ``[[link]]`` (captions carry
#: them, and the old ``[^\]]*`` body stopped at the inner link's ``]]`` and left the
#: rest of the caption plus ``]]`` behind), or a ``[url label]``. Possessive, so a
#: failed attempt never backtracks into the body.
_NS_BODY = r"(?:[^\[\]]++|\[\[[^\[\]]*+\]\]|\[[^\[\]]*+\])*+"


def _ns_rule(names: tuple[str, ...]) -> _SubRule:
    """The drop rule for links into the given namespace names.

    The body tries the nested form first and falls back to the old ``[^\\]]*`` body, so
    it matches everything the English-only rule matched. A colon is REQUIRED after the
    name: the old rule had none and dropped ``[[Category theory]]`` and ``[[File
    Transfer Protocol]]`` whole. The WEAK resync rule, because the nested body crosses
    ``]`` (see ``needs_char_resync`` and ``_closer_resync``)."""
    alt = "|".join("[ _]".join(map(re.escape, n.split(" "))) for n in sorted(set(names), key=len, reverse=True))
    head = r"\[\[ *(?:" + alt + r") *:"
    return (
        re.compile(head + r"(?:" + _NS_BODY + r"\]\]|[^\]]*\]\])", re.I),
        " ",
        re.compile(head, re.I),
        _closer_resync("]]"),
    )


#: :func:`plain_from_wikitext` reads the namespace links and the two web-link rows by position (:func:`_drop_namespace_links`,
#: :func:`_label_web_links`, :func:`_drop_web_links`); their patterns stay here as what those three stand for.
_WIKI_SUBS: tuple[_SubRule, ...] = (
    (re.compile(r"<ref[^>/]*/>"), " ", "<ref", stop_char_resync(">/")),
    _ns_rule(_CANONICAL_NS),
    (re.compile(r"\[\[[^\]|]*\|([^\]]+)\]\]"), r"\1", "[[", stop_char_resync("]")),
    (re.compile(r"\[\[([^\]]+)\]\]"), r"\1", "[[", stop_char_resync("]")),
    (
        re.compile(r"\[https?://\S+\s+([^\]]+)\]"),
        r"\1",
        re.compile(r"\[https?://"),
        needs_char_resync("]"),
    ),
    (re.compile(r"\[https?://\S+\]"), " ", re.compile(r"\[https?://"), needs_char_resync("]")),
    (re.compile(r"<[^>]+>"), " ", "<", stop_char_resync(">")),
)


_NS_RULES: dict[str, _SubRule] = {
    code: _ns_rule(_CANONICAL_NS + names) for code, names in _LOCAL_NS.items()
}


def _ns_rule_for(wiki: str | None) -> _SubRule:
    """The File/Category drop rule for one edition; English names only when unknown."""
    return _NS_RULES.get((wiki or "").strip().lower(), _WIKI_SUBS[1])


#: Row 813, the language-blind half: a link whose target is ``<prefix>:<name>.<media
#: extension>`` is a file link in any edition, so its parameters and caption go too.
#: The prefix is 1 to 30 characters with no digit, bracket, pipe or colon, and the
#: extension a media type Commons hosts; an article title of that shape is not
#: expected. Categories have no such mark, so an edition missing from ``_LOCAL_NS``
#: keeps its category lines. Anchored on ``[[`` with the weak rule (sound for any
#: anchor that marks every start; it never skips).
_MEDIA_LINK_SUB: _SubRule = (
    re.compile(
        r"\[\[[^\[\]|:\n{}<>0-9]{1,30}:[^\[\]|\n]{1,240}\."
        r"(?:jpe?g|png|gif|svg|tiff?|webp|xcf|ogg|ogv|oga|opus|webm|mp3|wav|flac|midi?|pdf|djvu)"
        r" *(?:\|" + _NS_BODY + r")?\]\]",
        re.I,
    ),
    " ",
    "[[",
    _closer_resync("]]"),
)


_NS_INSIDE = re.compile(_NS_BODY + r"\]\]")
_WEB_LINK_OPEN = re.compile(r"\[https?://")
_NOT_BLANK = re.compile(r"\S*")
_BLANKS = re.compile(r"\s*")


def _drop_namespace_links(text: str, wiki: str | None) -> str:
    """File and Category links of one edition as a space: the answer of :func:`_ns_rule_for`'s pattern."""
    head = _ns_rule_for(wiki)[2]
    assert not isinstance(head, str)  # noqa: S101 - a namespace head is always a pattern
    last = text.rfind("]]")
    out: list[str] = []
    copied = pos = 0
    close = -1  # the first "]" at or after the last place asked about
    while (m := head.search(text, pos)) is not None and m.end() <= last:
        pos = m.end()
        inside = _NS_INSIDE.match(text, pos)
        if inside is not None:
            end = inside.end()
        else:
            if close < pos:
                close = text.find("]", pos)
            if not text.startswith("]]", close):
                continue
            end = close + 2
        out.append(text[copied : m.start()])
        out.append(" ")
        copied = pos = end
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


def _label_web_links(text: str) -> str:
    """``[https://host/path the label]`` as its label; a link without one stays."""
    out: list[str] = []
    copied = pos = 0
    while (m := _WEB_LINK_OPEN.search(text, pos)) is not None:
        address_end = _NOT_BLANK.match(text, m.end()).end()  # type: ignore[union-attr]  # an empty match is a match
        label = _BLANKS.match(text, address_end).end()  # type: ignore[union-attr]
        pos = max(address_end, m.end())
        if address_end == m.end() or label == address_end:
            continue
        close = text.find("]", label)
        if close < 0:
            break  # no later one can close either
        if close == label:  # nothing but blanks: the last of them is the label, when one is left to part it from the address
            label -= 1
            if label == address_end:
                continue
        out.append(text[copied : m.start()])
        out.append(text[label:close])
        copied = pos = close + 1
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


def _drop_web_links(text: str) -> str:
    """``[https://host/path]`` as a space, up to the last bracket its address holds."""
    out: list[str] = []
    copied = pos = 0
    while (m := _WEB_LINK_OPEN.search(text, pos)) is not None:
        address_end = _NOT_BLANK.match(text, m.end()).end()  # type: ignore[union-attr]
        close = text.rfind("]", m.end() + 1, address_end)
        if close < 0:
            pos = max(address_end, m.end())
            continue
        out.append(text[copied : m.start()])
        out.append(" ")
        copied = pos = close + 1
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


#: The `<ref …>` block OPENER, found linearly. `_WIKI_BLOCKS[1]`'s opener carries the
#: same `ANCHOR [^X]* CLOSER` shape as the substitutions above, and `strip_blocks`
#: calls `.search` with it, so the block scanner inherited the cliff it exists to fix.
_REF_OPEN_ANCHOR = re.compile(r"<ref", re.IGNORECASE)
_REF_OPEN_RESYNC = stop_char_resync(">")


def _ref_open_search(text: str, pos: int) -> re.Match[str] | None:
    return search_anchored(
        text, _WIKI_BLOCKS[1][0], pos, anchor=_REF_OPEN_ANCHOR, resync=_REF_OPEN_RESYNC
    )


_HEADING_START = re.compile(r"^=", re.M)
_EQUALS = re.compile(r"=*")


def _closing_run_end(text: str, pos: int) -> int | None:
    """Where a heading ends when an ``=`` run at ``pos`` closes it: the end of the last line its blanks reach. ``None`` when it does not."""
    run = _EQUALS.match(text, pos).end()  # type: ignore[union-attr]  # an empty match is a match
    if run == pos:
        return None
    blanks = _BLANKS.match(text, run).end()  # type: ignore[union-attr]
    if blanks == len(text):
        return blanks
    line_end = text.rfind("\n", run, blanks)
    return None if line_end < 0 else line_end


def _unwrap_headings(text: str) -> str:
    """``== Title ==`` lines as their title.

    The answer is that of ``re.sub(r"^=+\\s*(.*?)\\s*=+\\s*$", r"\\1", text, flags=re.M)``, blanks that run over a line end included
    (the title or the closing run may sit on the next line that is not blank); ``tests/test_wiki_text_scans.py`` compares the two.
    """
    out: list[str] = []
    copied = pos = 0
    while (m := _HEADING_START.search(text, pos)) is not None:
        start = m.start()
        opened = _EQUALS.match(text, start).end()  # type: ignore[union-attr]
        title = _BLANKS.match(text, opened).end()  # type: ignore[union-attr]
        line_end = text.find("\n", title)
        if line_end < 0:
            line_end = len(text)
        kept = text[title:line_end].rstrip()
        bare = kept.rstrip("=")
        if len(bare) < len(kept):  # the title's own line closes it
            kept, closes_at = bare.rstrip(), title + len(bare)
        else:  # the next line that is not blank may be the closing run
            closes_at = _BLANKS.match(text, title + len(kept)).end()  # type: ignore[union-attr]
        end = _closing_run_end(text, closes_at)
        if end is None and opened - start > 1:  # a line of "=" alone: its last "=" closes it, with nothing between
            kept, end = "", _closing_run_end(text, opened - 1)
        if end is None:
            pos = opened
            continue
        out.append(text[copied:start])
        out.append(kept)
        copied = pos = end
    if not out:
        return text
    out.append(text[copied:])
    return "".join(out)


def plain_from_wikitext(text: str, *, max_passes: int = 4, wiki: str | None = None) -> str:
    """Reduce wikitext to analyzable plain text (bounded lexical strip).

    Deliberately simple and stated: nested templates are peeled in a few
    passes, refs/comments/tables/files dropped, link labels kept. The goal is
    keyword/WWW-quality text, not rendering fidelity.

    ``wiki`` is the edition code; File and Category links are recognised by that
    edition's namespace names (``_LOCAL_NS``), by the English ones without it.

    Comment, ``<ref>`` and table BLOCKS go through the shared linear scanner
    rather than a lazy regex -- see ``_WIKI_BLOCKS`` for the measurement.
    """
    t = text or ""
    comment_open, comment_close = _WIKI_BLOCKS[0]
    t = strip_one_block(t, comment_open, comment_close)
    # self-closing <ref …/>: not a block, no closer to find -- but the same K*N
    # shape, so it goes through the anchored driver like the rest.
    _sc_pat, _sc_repl, _sc_anchor, _sc_resync = _WIKI_SUBS[0]
    t = sub_anchored(t, _sc_pat, _sc_repl, anchor=_sc_anchor, resync=_sc_resync)
    ref_open, ref_close = _WIKI_BLOCKS[1]
    # The OPENER is `<ref[^>]*>` -- the same K*N shape, inside the function written
    # to remove it: a document with many `<ref` and no `>` costs one full scan per
    # opener (2.5 s per 200,000 chars). Found only because the end-to-end timing
    # stayed quadratic after the six substitutions were fixed.
    t = strip_one_block(t, ref_open, ref_close, find_opener=_ref_open_search)
    for _ in range(max_passes):  # peel nested {{templates}} inside-out
        t2 = re.sub(r"\{\{[^{}]*\}\}", " ", t)
        if t2 == t:
            break
        t = t2
    table_open, table_close = _WIKI_BLOCKS[2]
    t = strip_one_block(t, table_open, table_close)
    t = _drop_namespace_links(t, wiki)
    for pat, repl, anchor, resync in (_MEDIA_LINK_SUB, *_WIKI_SUBS[2:4]):
        t = sub_anchored(t, pat, repl, anchor=anchor, resync=resync)
    t = _drop_web_links(_label_web_links(t))
    tag, repl, anchor, resync = _WIKI_SUBS[6]
    t = sub_anchored(t, tag, repl, anchor=anchor, resync=resync)
    t = t.replace("'''", "").replace("''", "")
    t = _unwrap_headings(t)  # ==headings==
    return re.sub(r"[ \t]+", " ", t).strip()


def ensure_wiki_source(session: Session, wiki: str) -> Source:
    """ONE catalog source per edition — wiki-derived rows stay filterable."""
    w = (wiki or "en").strip().lower()
    domain = f"{w}.wikipedia.org"
    src = source_for_domain(session, domain)
    if src is None:
        src = Source(
            name=f"Wikipedia ({w})",
            domain=domain,
            rss_url=None,
            # channel-implied tags (provenance.CLASS_IMPLIED_TAGS) so tag-based
            # filters find wiki articles; the boot heal covers older rows.
            tags="wikipedia,encyclopedia",
        )
        session.add(src)
        session.flush()
    return src


def _page_text(page: WikiPage) -> tuple[str | None, int | None]:
    """The newest text we hold + the revid it corresponds to (honest pair)."""
    if page.latest_text:
        return page.latest_text, (page.latest_text_revid or page.last_revid)
    if page.baseline_text:
        return page.baseline_text, page.baseline_revid
    return None, None


def sync_page_to_corpus(session: Session, page: WikiPage, *, extractor=None) -> dict:
    """Upsert the page's NEWEST text as one corpus article and (re-)index it.

    Idempotent: keyed on the canonical wiki URL; unchanged content is skipped
    (hash compare), changed content replaces the row's text and re-runs the
    ONE ``index_article`` hook — keywords and When×Where×Who follow the
    latest version automatically.
    """
    if page.missing:
        return {"page": page.title, "status": "skipped-missing"}
    raw, revid = _page_text(page)
    if not raw:
        return {"page": page.title, "status": "skipped-no-text"}

    last_rev_ts = (
        session.query(WikiRevision.timestamp)
        .filter(WikiRevision.page_id == page.id, WikiRevision.timestamp.isnot(None))
        .order_by(WikiRevision.revid.desc())
        .limit(1)
        .scalar()
    )
    return upsert_wiki_corpus_article(
        session,
        wiki=page.wiki,
        title=page.title,
        plain=plain_from_wikitext(raw, wiki=page.wiki),
        published_at=last_rev_ts or page.last_checked_at,
        revid=revid,
        extractor=extractor,
    )


def upsert_wiki_corpus_article(
    session: Session,
    *,
    wiki: str,
    title: str,
    plain: str,
    published_at=None,
    revid: int | None = None,
    extractor=None,
) -> dict:
    """Upsert ONE wiki page's plain text as a corpus Article and index it.

    Keyed on the canonical wiki URL; idempotent on the content hash (unchanged
    content is skipped). Shared by the watched-page sync (live text) and the
    OFFLINE dump ingest (dump text) so both follow the exact same path through
    the single ``index_article`` hook (keywords + When×Where×Who).
    """
    if not plain:
        return {"page": title, "status": "skipped-empty-after-strip"}
    content_hash = hashlib.sha256(plain.encode()).hexdigest()
    release_hash(session, content_hash)  # row 1313: a row holding another text under this hash gives it up
    url = wiki_article_url(wiki, title)

    # The version anchor travels WITH the text, in the same transaction, because it is
    # only meaningful beside it: `source_revision` claims "this is the revision `content`
    # came from", never "the analytics are current". A revid we were not given stays
    # NULL rather than becoming a guess.
    revision = str(revid) if revid is not None else None

    art = session.query(Article).filter(Article.canonical_url == url).first()
    created = False
    if art is None:
        src = ensure_wiki_source(session, wiki)
        art = Article(
            url=url,
            canonical_url=url,
            source_id=src.id,
            title=title,
            content=plain,
            language=(wiki if wiki in _KNOWN_LANGS else None),
            hash=content_hash,
            published_at=published_at or datetime.now(UTC),
            source_revision=revision,
        )
        session.add(art)
        session.flush()
        created = True
    elif art.hash == content_hash:
        # Unchanged TEXT. The revision may still be newly known (an older row stored
        # before this column existed, or a dump ingest that first learned the revid), so
        # fill a NULL -- but never OVERWRITE a recorded one from an identical body: two
        # revisions producing byte-identical text are both true answers, and replacing
        # the recorded one would silently rewrite what a past analysis was anchored to.
        if revision and not art.source_revision:
            art.source_revision = revision
            session.commit()
        return {
            "page": title, "status": "unchanged", "article_id": art.id, "revid": revid,
            "source_revision": art.source_revision,
        }
    else:
        art.content = plain
        art.hash = content_hash
        art.title = title
        # New text, so the anchor is replaced -- including with NULL when this path did
        # not learn a revision, because keeping the previous revid beside different text
        # would be a fabricated version, which is worse than an honest absence.
        art.source_revision = revision
        if published_at:
            art.published_at = published_at
    session.commit()

    if extractor is None:
        from src.analytics.extract import BaselineExtractor

        extractor = BaselineExtractor()
    from src.analytics.store import index_article

    tally = index_article(session, art, extractor=extractor)
    return {
        "page": title,
        "status": "created" if created else "updated",
        "article_id": art.id,
        "revid": revid,
        "source_revision": art.source_revision,
        "mentions": tally.get("mentions", 0),
    }


def add_wiki_version_article(
    session: Session,
    *,
    wiki: str,
    title: str,
    plain: str,
    revid: int,
    published_at=None,
    extractor=None,
) -> dict:
    """Add ONE held version of a Wikipedia page to the corpus as its own article.

    ``R52``'s «Add to corpus»: a term found in a text the Wikipedia lane holds -- a changed
    page's latest text, or an older version of a page -- becomes corpus material for analysis
    only when the operator asks, and then as THAT version: keyed on the version's own address
    (:func:`wiki_version_url`), its ``source_revision`` the revid, its date the date the wiki
    gave that revision (``None`` when the lane never learned it, rather than today's date,
    which would place an old text in the present). It goes through the ONE ``index_article``
    hook like every other article.

    NOTHING IS STORED TWICE. An article already keyed on this version answers ``exists``. A
    version whose plain text is byte-identical to an article the corpus already holds -- often
    the page's own current article, when the edit changed only markup the strip drops --
    answers ``same_text`` with THAT article (``Article.hash`` is unique, and a second row for
    the same words would count them twice in every figure).
    """
    from sqlalchemy.exc import IntegrityError

    w = (wiki or "en").strip().lower()
    rev = int(revid)
    if not plain or not plain.strip():
        return {"status": "skipped-empty-after-strip", "title": title, "revid": rev}
    url = wiki_version_url(w, title, rev)
    existing = session.query(Article.id, Article.title).filter(Article.canonical_url == url).first()
    if existing is not None:
        return {"status": "exists", "article_id": existing[0], "title": existing[1], "revid": rev}
    content_hash = hashlib.sha256(plain.encode()).hexdigest()
    release_hash(session, content_hash)  # row 1313: a row holding another text under this hash gives it up
    same = session.query(Article.id, Article.title).filter(Article.hash == content_hash).first()
    if same is not None:
        return {"status": "same_text", "article_id": same[0], "title": same[1], "revid": rev}
    src = ensure_wiki_source(session, w)
    art = Article(
        url=url,
        canonical_url=url,
        source_id=src.id,
        title=title,
        content=plain,
        language=(w if w in _KNOWN_LANGS else None),
        hash=content_hash,
        published_at=published_at,
        source_revision=str(rev),
    )
    session.add(art)
    try:
        session.commit()
    except IntegrityError:
        # Two clicks at once: the other one stored it first. Name what is there.
        session.rollback()
        again = (
            session.query(Article.id, Article.title)
            .filter((Article.canonical_url == url) | (Article.hash == content_hash))
            .first()
        )
        if again is None:
            raise
        return {"status": "exists", "article_id": again[0], "title": again[1], "revid": rev}

    if extractor is None:
        from src.analytics.extract import BaselineExtractor

        extractor = BaselineExtractor()
    from src.analytics.store import index_article

    tally = index_article(session, art, extractor=extractor)
    return {
        "status": "created",
        "article_id": art.id,
        "title": title,
        "revid": rev,
        "source_revision": art.source_revision,
        "mentions": tally.get("mentions", 0),
    }


def sync_watched(session: Session, *, extractor=None, limit: int = 200) -> dict:
    """Sync every watched page that has text — the backfill for existing
    watchlists (new revisions sync automatically from the tracker)."""
    pages = (
        session.query(WikiPage)
        .filter(WikiPage.watched.is_(True))
        .limit(limit)
        .all()
    )
    out = {"pages": 0, "created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    for page in pages:
        try:
            res = sync_page_to_corpus(session, page, extractor=extractor)
        except Exception as exc:  # noqa: BLE001 - one bad page must not abort the batch
            session.rollback()
            log_failure(_LOG, f"corpus sync failed for {page.wiki}:{page.title}", exc, level=logging.WARNING)
            out["skipped"] += 1
            continue
        out["pages"] += 1
        st = res.get("status", "")
        if st == "created":
            out["created"] += 1
        elif st == "updated":
            out["updated"] += 1
        elif st == "unchanged":
            out["unchanged"] += 1
        else:
            out["skipped"] += 1
    return out


def ingest_dump_page(
    session: Session, wiki: str, title: str, *, extractor=None, base_dir=None
) -> dict:
    """Ingest ONE page from a DOWNLOADED dump into the corpus (offline; no network).

    Reads the page's raw wikitext from the local multistream dump via
    ``dumpread.find_page``, strips it, and upserts it as a corpus Article through
    the SAME path watched-page sync uses (``upsert_wiki_corpus_article`` → the one
    ``index_article`` hook). The article is a snapshot as of the dump date; the
    canonical wiki URL keys it, so a later live sync of the same page updates the
    SAME row (no duplicate). Returns the upsert tally, or an honest skip reason
    (e.g. ``no-multistream-dump`` / ``title-not-in-index``) from the reader.
    """
    from src.wiki import dumpread

    res = dumpread.find_page(wiki, title, base_dir=base_dir)
    if not res.get("found"):
        return {"page": title, "status": res.get("reason") or "not-found",
                "found": False}
    published_at = None
    ts = res.get("rev_timestamp")
    if ts:
        try:
            published_at = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            published_at = None
    revid = res.get("revid")
    return upsert_wiki_corpus_article(
        session,
        wiki=wiki,
        title=title,
        plain=plain_from_wikitext(res.get("wikitext") or "", wiki=wiki),
        published_at=published_at,
        revid=int(revid) if revid and str(revid).isdigit() else None,
        extractor=extractor,
    )


def ingest_dump_pages(
    session: Session, wiki: str, titles: list[str], *, extractor=None, limit: int = 1000,
    base_dir=None,
) -> dict:
    """Ingest a BOUNDED list of titles from the downloaded dump (offline).

    The bound (``limit``) is deliberate: a full edition is millions of pages, so
    this slice ingests an explicit, operator-chosen set (e.g. a watch list or a
    curated top-N) rather than the whole dump in one pass. One bad page never
    aborts the batch. Returns per-title results + a tally.
    """
    counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    results: list[dict] = []
    for title in titles[: max(0, limit)]:
        try:
            res = ingest_dump_page(session, wiki, title, extractor=extractor, base_dir=base_dir)
        except Exception as exc:  # noqa: BLE001 - one bad page must not abort the batch
            session.rollback()
            log_failure(_LOG, f"dump corpus ingest failed for {wiki}:{title}", exc, level=logging.WARNING)
            res = {"page": title, "status": "error"}
        st = res.get("status", "")
        counts[st if st in counts else "skipped"] += 1
        results.append(res)
    return {"wiki": wiki.lower(), "requested": len(titles), **counts, "results": results}
